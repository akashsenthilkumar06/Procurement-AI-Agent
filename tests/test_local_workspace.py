import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from research_agent import accounts
from research_agent.config import DEFAULT
from research_agent.server import AppServer
from research_agent.store import Store, uid


class LocalWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.directory.name) / "study.sqlite3")
        self.server = AppServer(("127.0.0.1", 0), self.store, "local-fixture-key", local_mode=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.directory.cleanup()

    def request(self, path, data=None, headers=None):
        values = {"Content-Type":"application/json", "X-Research-Request":"1", **(headers or {})}
        request = urllib.request.Request(self.origin + path, headers=values,
            data=None if data is None else json.dumps(data).encode())
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response), response.headers
        except urllib.error.HTTPError as response:
            return response.code, json.load(response), response.headers

    def test_local_setup_and_chat_work_without_login_or_cookies(self):
        code, health, _ = self.request("/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["local_workspace"])
        code, account, headers = self.request("/api/admin/account")
        self.assertEqual(code, 200, account)
        self.assertEqual(account["id"], 1)
        self.assertNotIn("Set-Cookie", headers)
        code, slot, _ = self.request("/api/admin/setup-slots", {"label":"Created without sign-in", "config":copy.deepcopy(DEFAULT)})
        self.assertEqual(code, 200, slot)
        self.assertEqual(self.store.setup_slot(slot["id"])["label"], "Created without sign-in")
        code, chat, _ = self.request("/api/admin/chats/ask", {"request_id":uid(), "question":"Who hasn't completed?", "scope":"study",
            "query":{"view":"list", "scope":"study", "status":"not_completed", "condition":"", "study":"", "participant":""}})
        self.assertEqual(code, 200, chat)
        self.assertEqual(chat["turn"]["result"]["total"], 0)
        self.assertEqual(self.request("/api/admin/account/preferences", {"theme":"light", "display_name":"Local researcher"})[0], 200)
        self.assertEqual(self.request("/api/admin/account")[1]["display_name"], "Local researcher")
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM researcher_logins").fetchone()[0], 0)

    def test_previously_configured_accounts_do_not_block_local_access(self):
        accounts.claim_owner(self.store, "owner", "local-fixture-password")
        with self.store.db() as db:
            db.execute("DELETE FROM researcher_logins")
        code, health, _ = self.request("/api/health")
        self.assertTrue(health["accounts_configured"])
        self.assertTrue(health["local_workspace"])
        self.assertEqual(self.request("/api/admin/account", headers={"Cookie":"research_admin=expired-fixture"})[0], 200)
        self.assertEqual(self.request("/api/admin/setup-slots", {"label":"After login expiry", "config":copy.deepcopy(DEFAULT)})[0], 200)

    def test_local_access_accepts_localhost_and_same_origin(self):
        port = self.server.server_port
        for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            with self.subTest(host=host):
                self.assertEqual(self.request("/api/admin/account", headers={"Host":host, "Origin":"http://" + host})[0], 200)

    def test_local_access_rejects_foreign_origins_hosts_and_bearer_tokens(self):
        cases = ({"Origin":"https://unrelated.example"}, {"Origin":"null"},
                 {"Host":f"unrelated.example:{self.server.server_port}"}, {"Host":"localhost:1"},
                 {"Sec-Fetch-Site":"cross-site"}, {"Authorization":"Bearer participant-fixture"})
        for headers in cases:
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/api/admin/account", headers=headers)[0], 403)
                self.assertEqual(self.request("/api/admin/setup-slots", {"label":"Blocked", "config":copy.deepcopy(DEFAULT)}, headers=headers)[0], 403)
        self.assertFalse(any(slot["label"] == "Blocked" for slot in self.store.setup_slots()))
        self.assertEqual(self.request("/api/admin/setup-slots", {"label":"Missing protection", "config":copy.deepcopy(DEFAULT)},
                                      headers={"X-Research-Request":""})[0], 403)

    def test_hosted_workspace_still_requires_researcher_access(self):
        self.server.local_mode = False
        self.assertFalse(self.request("/api/health")[1]["local_workspace"])
        self.assertEqual(self.request("/api/admin/account")[0], 403)
        self.assertEqual(self.request("/api/admin/setup-slots", {"label":"Not public", "config":copy.deepcopy(DEFAULT)})[0], 403)
        code, _, headers = self.request("/api/login", {"token":"local-fixture-key"})
        self.assertEqual(code, 200)
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertEqual(self.request("/api/admin/account", headers={"Cookie":headers["Set-Cookie"].split(";", 1)[0]})[0], 200)

    def test_fresh_install_includes_a_working_ozer_preview_for_both_roles(self):
        code, slots, _ = self.request("/api/admin/setup-slots")
        self.assertEqual(code, 200)
        ozer = next(slot for slot in slots if (slot["case_study"] or {}).get("id") == "ozer_game")
        self.assertEqual(ozer["label"], "Ozer Game")
        self.assertEqual(ozer["provider"], "demo")
        self.assertEqual(ozer["condition_count"], 2)
        self.assertEqual(self.store.export("sessions"), [])
        current = self.store.current()
        for role in ("supplier", "retailer"):
            code, launch, _ = self.request("/api/admin/launch", {"participant_id":"preview-" + role, "preview":True,
                "condition_id":"human_" + role, "assignment_method":"external", "slot_id":ozer["id"], "expected_slot_revision":ozer["revision"]})
            self.assertEqual(code, 200, launch)
            code, credentials, _ = self.request("/api/participant/start", {"launch_token":launch["launch_token"], "consent":True})
            self.assertEqual(code, 200, credentials)
            code, view, _ = self.request("/api/participant/session", headers={"Authorization":"Bearer " + credentials["session_token"]})
            self.assertEqual(code, 200, view)
            self.assertEqual(view["ozer"]["participant_role"], role)
            self.assertEqual(view["public"]["case_study"]["id"], "ozer_game")
        self.assertEqual(self.store.current(), current)


class DefaultSetupTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "study.sqlite3"
        self.store = Store(self.path)

    def ozer(self, store=None):
        return next(slot for slot in (store or self.store).setup_slots() if (slot["case_study"] or {}).get("id") == "ozer_game")

    def test_restart_preserves_edits_without_duplicate_defaults(self):
        slot = self.ozer()
        config = self.store.setup_slot(slot["id"])["config"]
        config["conditions"][0]["prompt"] = "A researcher's custom instructions."
        edited = self.store.save_setup_slot("My Ozer protocol", config, slot["id"], slot["revision"])
        reopened = Store(self.path)
        self.assertEqual(reopened.setup_slot(edited["id"]), edited)
        self.assertEqual(len([slot for slot in reopened.setup_slots() if (slot["case_study"] or {}).get("id") == "ozer_game"]), 1)

    def test_deleted_default_stays_deleted(self):
        slot = self.ozer()
        self.store.delete_setup_slot(slot["id"], slot["revision"])
        reopened = Store(self.path)
        self.assertFalse(any((slot["case_study"] or {}).get("id") == "ozer_game" for slot in reopened.setup_slots()))

    def test_existing_workspace_gets_the_default_without_changing_its_study(self):
        slot = self.ozer()
        self.store.delete_setup_slot(slot["id"], slot["revision"])
        current = self.store.current()
        with self.store.db() as db:
            db.execute("DROP TABLE workspace_defaults")
            db.execute("PRAGMA user_version=14")
        reopened = Store(self.path)
        self.assertEqual(self.ozer(reopened)["label"], "Ozer Game")
        self.assertEqual(reopened.current(), current)
        self.assertEqual(reopened.export("sessions"), [])

    def test_existing_ozer_setup_is_preserved_during_upgrade(self):
        slot = self.ozer()
        config = self.store.setup_slot(slot["id"])["config"]
        config["conditions"][0]["prompt"] = "Keep these existing instructions."
        saved = self.store.save_setup_slot("Existing Ozer setup", config, slot["id"], slot["revision"])
        with self.store.db() as db:
            db.execute("DROP TABLE workspace_defaults")
        reopened = Store(self.path)
        self.assertEqual(reopened.setup_slot(saved["id"]), saved)
        self.assertEqual(len(reopened.setup_slots()), 2)


if __name__ == "__main__":
    unittest.main()
