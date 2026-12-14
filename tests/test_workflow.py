import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from order_agent import classify, current, database, history, ingest, update_pending
from order_agent.ollama import suggest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "overdue.json"
SAMPLE = json.loads(FIXTURE.read_text(encoding="utf-8"))
KEY = "demo", "A-101"


def changed(**updates):
    return {**SAMPLE, "delivery_id": "d2", "as_of": "2026-12-12T05:00:00Z", **updates}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        scope = database(":memory:")
        self.db = scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        self.case = ingest(self.db, SAMPLE)["case"]

    def test_deadline_in_timezone_is_inclusive(self):
        at_limit = classify(changed(as_of="2026-12-12T01:00:00Z"))
        self.assertEqual(at_limit["reason"], "within_sla")
        self.assertEqual(self.case["evidence"]["due_at"], "2026-12-12T01:00:00+00:00")
        self.assertEqual(self.case["state"], "pending")
        self.assertIn("shipping date", self.case["draft"])

    def test_unknown_evidence_never_produces_a_draft(self):
        for values in [{"available": None}, {"payment": None}, {"paid_at": "bad"},
                       {"sla_hours": True}, {"available": -1}, {"fulfillment": "partial"},
                       {"paid_at": "2026-12-13T00:00:00Z"}]:
            with self.subTest(values=values):
                result = classify(changed(**values))
                self.assertEqual(result["state"], "manual")
                self.assertNotIn("draft", result)
        ingest(self.db, changed(available=None))
        with self.assertRaises(ValueError):
            update_pending(self.db, KEY, 2, review="approve")

    def test_zero_stock_is_not_unknown(self):
        self.assertEqual(classify(changed(available=0))["action"], "verify_restock")

    def test_invalid_input_does_not_consume_delivery_id(self):
        for values in [{"shop": ""}, {"customer": "redacted"}, {"as_of": "2026-12-12T05:00:00"}]:
            with self.assertRaises(ValueError):
                ingest(self.db, changed(**values))
        self.assertEqual(ingest(self.db, changed())["result"], "unchanged")

    def test_distinguish_duplicate_collision_and_shop(self):
        self.assertEqual(ingest(self.db, SAMPLE)["result"], "duplicate")
        with self.assertRaisesRegex(ValueError, "reused"):
            ingest(self.db, {**SAMPLE, "available": 0})
        self.assertEqual(ingest(self.db, {**SAMPLE, "shop": "second"})["result"], "created")
        self.assertEqual(len(history(self.db, KEY)), 1)

    def test_unchanged_does_not_reopen_reviewed_case(self):
        update_pending(self.db, KEY, 1, review="reject")
        seen = ingest(self.db, changed())["case"]
        self.assertEqual((seen["version"], seen["state"]), (2, "rejected"))
        with self.assertRaises(ValueError):
            update_pending(self.db, KEY, 2, review="approve")
        revised = ingest(self.db, changed(delivery_id="d3", as_of="2026-12-12T07:00:00Z",
                                          available=0))["case"]
        self.assertEqual((revised["version"], revised["state"]), (3, "pending"))

    def test_older_events_cannot_reopen_shipped_order(self):
        ingest(self.db, changed(fulfillment="shipped"))
        older = ingest(self.db, {**SAMPLE, "delivery_id": "old"})
        self.assertEqual(older["result"], "stale")
        self.assertEqual(older["case"]["state"], "clear")
        self.assertNotIn("draft", older["case"])
        with self.assertRaises(ValueError):
            update_pending(self.db, KEY, 1, review="approve")

    def test_simultaneous_conflicting_snapshots_are_manual(self):
        conflict = ingest(self.db, {**SAMPLE, "delivery_id": "other", "available": 0})
        self.assertEqual(conflict["case"]["reason"], "conflicting_snapshots")
        self.assertEqual(conflict["case"]["state"], "manual")
        self.assertEqual(ingest(self.db, changed())["case"]["state"], "pending")

    def test_failed_audit_rolls_back_delivery_and_case(self):
        self.db.execute("""CREATE TRIGGER failure BEFORE INSERT ON history
                           BEGIN SELECT RAISE(ABORT, 'forced'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            ingest(self.db, changed(available=0))
        self.assertEqual(current(self.db, KEY), self.case)
        self.db.execute("DROP TRIGGER failure")
        self.assertEqual(ingest(self.db, changed(available=0))["result"], "updated")

    def test_stale_review_cannot_approve_new_suggestion(self):
        with self.assertRaises(ValueError):
            update_pending(self.db, KEY, 1, action="refund")
        newer = update_pending(self.db, KEY, 1, action="check_handover")
        self.assertEqual(newer["version"], 2)
        self.assertEqual(newer["source"], "ollama")
        with self.assertRaises(ValueError):
            update_pending(self.db, KEY, 1, review="approve")

    @patch("order_agent.ollama.HTTPConnection")
    def test_model_contract_omits_ids_and_rejects_unlisted_actions(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200

        def answer(value):
            response.read.return_value = json.dumps({"message": {"content": json.dumps(value)}})

        answer({"action": "check_handover"})
        self.assertEqual(suggest(self.case, "local"), "check_handover")
        connection.assert_called_once_with("127.0.0.1", 11434, timeout=60)
        body = connection.return_value.request.call_args.kwargs["body"]
        self.assertNotIn(b"A-101", body)
        for bad in [{"action": "refund"}, {"action": "verify_pick", "extra": "hello"}, []]:
            answer(bad)
            with self.assertRaises(ValueError):
                suggest(self.case, "local")
        response.status = 503
        with self.assertRaises(ValueError):
            suggest(self.case, "local")
        self.assertEqual(current(self.db, KEY), self.case)


class PersistenceTests(unittest.TestCase):
    def test_parallel_retries_create_one_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.sqlite3"
            with database(path):
                pass

            def worker(_):
                with database(path) as db:
                    return ingest(db, SAMPLE)["result"]

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(worker, range(8)))
            self.assertEqual(results.count("created"), 1)
            self.assertEqual(results.count("duplicate"), 7)
            with database(path) as db:
                self.assertEqual(len(history(db, KEY)), 1)

    def test_restart_review_via_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            def cli(*args, expected=0):
                result = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", "-m", "order_agent",
                     "--db", str(Path(tmp) / "tests.sqlite3"), *args],
                    cwd=ROOT, capture_output=True, encoding="utf-8", timeout=20)
                self.assertEqual(result.returncode, expected, result.stderr)
                return json.loads(result.stdout) if expected == 0 else result.stderr

            self.assertEqual(cli("demo")["replay"], "duplicate")
            self.assertEqual(cli("list"), [])
            self.assertEqual(cli("ingest", str(FIXTURE))["case"]["state"], "pending")
            self.assertEqual(cli("ingest", str(FIXTURE))["result"], "duplicate")
            self.assertEqual(cli("review", *KEY, "approve", "--version", "1")["state"], "approved")
            cli("review", *KEY, "approve", "--version", "1", expected=2)
            saved = cli("show", *KEY)
            self.assertEqual(saved["case"]["state"], "approved")
            self.assertEqual([x["kind"] for x in saved["history"]], ["created", "approve"])


if __name__ == "__main__":
    unittest.main()
