#!/usr/bin/env python3
"""Atomic native/child/retry budget and private-worker acceptance, no inference."""
import json
import os
from pathlib import Path
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from execution_ledger import ExecutionLedger, BudgetExceeded
from runtime_store import RuntimeStore
from runtime_lease import WorkerLease
from repo_services import ArtifactStore


def form_row(path, state):
    """GET /form/:id as V2 serves it: the state sits inside the form, there is no /state route."""
    parts = path.split("/")
    assert len(parts) == 6 and parts[4] == "form", path
    return {"data": {"id": parts[5], "state": state if "status" in state else state[parts[5]]}}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(
            os.environ,
            {
                "OPENCODE_ROOT_BUDGET_JSON": json.dumps(
                    {
                        "calls": 3,
                        "outputTokens": 1000,
                        "toolAttempts": 3,
                        "seconds": 60,
                        "finishTokens": 100,
                    }
                )
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = RuntimeStore(Path(self.tmp.name) / "state.sqlite3")
        self.ledger = ExecutionLedger(self.store)
        self.root = self.ledger.bind(
            session_id="root",
            turn_id="turn1",
            parent_id=None,
            directory=self.tmp.name,
            model_ref="provider/model",
        )

    def bind(self, sid, parent="root"):
        return self.ledger.bind(
            session_id=sid,
            turn_id="child-turn",
            parent_id=parent,
            directory=self.tmp.name,
            model_ref="provider/reader",
        )

    def test_nested_reader_builder_repair_review_one_root(self):
        for child, parent in [
            ("reader", "root"),
            ("builder", "reader"),
            ("repair", "builder"),
            ("review", "repair"),
        ]:
            self.assertEqual(self.bind(child, parent)["rootID"], self.root["rootID"])
        for n, sid in enumerate(["reader", "builder", "repair"]):
            self.ledger.reserve(sid, f"req{n}", output_limit=200)
        with self.assertRaises(BudgetExceeded):
            self.ledger.reserve("review", "extra", output_limit=200)
        self.assertIsNotNone(self.store.cache_get("native-budget-checkpoint", self.root["rootID"]))
        self.assertEqual(
            self.ledger.reserve("root", "finish", output_limit=100, finish=True)["maxOutputTokens"],
            100,
        )
        with self.assertRaises(BudgetExceeded):
            self.ledger.tool("review")
        with self.assertRaises(BudgetExceeded):
            self.ledger.reserve("root", "finish-again", output_limit=100, finish=True)

    def test_reservations_not_usage_and_idempotency(self):
        self.ledger.reserve("root", "one", output_limit=400)
        self.ledger.reserve("root", "one", output_limit=400)
        self.assertEqual(self.ledger.snapshot("root")["calls"], 1)
        self.assertEqual(self.ledger.summary()["usageUnknownRequests"], 1)
        self.ledger.finish(
            "root",
            "one",
            usage={"input": 90, "output": 40, "reasoning": 30, "cacheRead": 20},
            status=200,
        )
        self.ledger.finish("root", "one", usage={"input": 900, "output": 400}, status=200)
        self.assertEqual(self.ledger.snapshot("root")["output_reserved"], 40)
        self.assertEqual(self.ledger.summary()["knownUsage"]["output"], 40)
        self.assertIsNone(self.ledger.summary()["cost"])

    def test_unknown_provider_error_retains_reservation_and_retry_spends_call(self):
        self.ledger.reserve("root", "fail", output_limit=400)
        self.ledger.finish("root", "fail", usage=None, status=503, error="transient")
        self.ledger.reserve("root", "retry", output_limit=400)
        self.assertEqual(self.ledger.snapshot("root")["calls"], 2)
        self.assertEqual(self.ledger.snapshot("root")["output_reserved"], 800)

    def test_concurrent_atomic_limits(self):
        def reserve(i):
            try:
                self.ledger.reserve("root", str(i), output_limit=20)
                return 1
            except BudgetExceeded:
                return 0

        with ThreadPoolExecutor(max_workers=20) as pool:
            self.assertEqual(sum(pool.map(reserve, range(20))), 3)

    def test_no_borrowing_by_cwd_or_unbound_parent(self):
        with self.assertRaises(PermissionError):
            self.bind("child", "nonexistent")
        other = self.ledger.bind(
            session_id="neighbor",
            turn_id="a",
            parent_id=None,
            directory=self.tmp.name,
            model_ref="provider/model",
        )
        self.assertNotEqual(other["rootID"], self.root["rootID"])
        self.ledger.reserve("root", "owned", output_limit=100)
        with self.assertRaises(PermissionError):
            self.ledger.finish("neighbor", "owned", usage={"output": 0}, status=200)

    def test_new_turn_new_root_but_live_child_retains_old_root(self):
        self.bind("child")
        nextroot = self.ledger.bind(
            session_id="root",
            turn_id="turn2",
            parent_id=None,
            directory=self.tmp.name,
            model_ref="provider/model2",
        )
        self.assertNotEqual(nextroot["rootID"], self.root["rootID"])
        self.assertEqual(self.bind("child")["rootID"], self.root["rootID"])

    def test_resumed_child_turn_shares_current_parent_budget(self):
        self.bind("child")
        self.bind("live-grandchild", "child")
        self.ledger.reserve("child", "old-finish", output_limit=100, finish=True)
        nextroot = self.ledger.bind(
            session_id="root", turn_id="turn2", parent_id=None,
            directory=self.tmp.name, model_ref="provider/model",
        )
        self.ledger.reserve("root", "parent-work", output_limit=200)
        # Continuing a running turn, including an id-less auxiliary request,
        # must not borrow a newer parent budget or bypass the finish reserve.
        for turn in ("child-turn", ""):
            live = self.ledger.bind(
                session_id="child", turn_id=turn, parent_id="root",
                directory=self.tmp.name, model_ref="provider/reader",
            )
            self.assertEqual(live["rootID"], self.root["rootID"])
            with self.assertRaises(BudgetExceeded):
                self.ledger.tool("child")
        resumed = self.ledger.bind(
            session_id="child", turn_id="new-delegation", parent_id="root",
            directory=self.tmp.name, model_ref="provider/reader",
        )
        self.assertEqual(resumed["rootID"], nextroot["rootID"])
        self.assertEqual(resumed["calls"], 1)
        self.assertEqual(resumed["output_reserved"], 200)
        self.assertEqual(resumed["finish_used"], 0)
        self.assertEqual(resumed["limits"], nextroot["limits"])
        self.assertEqual(self.bind("live-grandchild", "child")["rootID"], self.root["rootID"])
        self.ledger.reserve("child", "resumed-work", output_limit=200)
        self.assertEqual(self.ledger.snapshot("root")["calls"], 2)
        self.assertEqual(self.ledger.snapshot("root")["output_reserved"], 400)
        self.assertEqual(self.ledger.approval_owner("child"), "root")

    def test_new_child_turn_cannot_reset_unchanged_parent_budget(self):
        self.bind("child")
        for n in range(3):
            self.ledger.reserve("child", f"work-{n}", output_limit=100)
        for turn in ("new-delegation", "another-delegation"):
            resumed = self.ledger.bind(
                session_id="child", turn_id=turn, parent_id="root",
                directory=self.tmp.name, model_ref="provider/reader",
            )
            self.assertEqual(resumed["rootID"], self.root["rootID"])
            self.assertEqual(resumed["calls"], 3)
            with self.assertRaises(BudgetExceeded):
                self.ledger.reserve("child", "over-budget", output_limit=100)

    def test_rebind_before_spending_transaction_charges_current_root(self):
        for index, operation in enumerate(("reserve", "tool")):
            with self.subTest(operation=operation):
                child = f"child-{index}"
                oldroot = self.bind(child)["rootID"]
                with self.store.connect() as db:
                    before = dict(db.execute("SELECT * FROM execution_roots WHERE id=?", (oldroot,)).fetchone())
                current = self.ledger.bind(
                    session_id="root", turn_id=f"parent-turn-{index}", parent_id=None,
                    directory=self.tmp.name, model_ref="provider/model",
                )
                transaction = self.store.transaction

                @contextmanager
                def rebind_before_transaction():
                    # Deterministically commit the rebind just before spending
                    # acquires its transaction, after any non-atomic read.
                    with patch.object(self.store, "transaction", transaction):
                        self.ledger.bind(
                            session_id=child, turn_id="new-delegation", parent_id="root",
                            directory=self.tmp.name, model_ref="provider/reader",
                        )
                        with transaction() as db:
                            yield db

                with patch.object(self.store, "transaction", rebind_before_transaction):
                    if operation == "reserve":
                        self.assertEqual(self.ledger.reserve(child, "racing-request", output_limit=200)["rootID"], current["rootID"])
                    else:
                        self.ledger.tool(child)
                spent = self.ledger.snapshot(child)
                self.assertEqual(spent["calls"], int(operation == "reserve"))
                self.assertEqual(spent["tools"], int(operation == "tool"))
                with self.store.connect() as db:
                    after = dict(db.execute("SELECT * FROM execution_roots WHERE id=?", (oldroot,)).fetchone())
                self.assertEqual(after, before)

    def test_tool_and_time_limits(self):
        self.bind("child")
        for _ in range(3):
            self.ledger.tool("child")
        with self.assertRaises(BudgetExceeded):
            self.ledger.tool("root")
        with patch("execution_ledger.now_ms", return_value=self.root["started_at"] + 61000):
            with self.assertRaises(BudgetExceeded):
                self.ledger.reserve("root", "late", output_limit=100)

    def test_extension_requires_fresh_native_form_and_is_idempotent(self):
        class Forms:
            def __init__(self): self.states = {}; self.posts = 0
            def _data(self, value): return value.get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                if method == "POST":
                    self.posts += 1; fid=payload["id"]
                    assert fid.startswith("frm_")
                    with self_outer.store.connect() as db:
                        row = db.execute("SELECT form_id,state FROM budget_approvals WHERE form_id=?", (fid,)).fetchone()
                    assert tuple(row) == (fid, "posting"), row
                    self.states[fid]={"status":"pending"}; return {"data":{"id":fid,"sessionID":"root"}}
                return form_row(path, self.states)
        self_outer = self
        forms = Forms()
        for n in range(3): self.ledger.reserve("root", f"full{n}", output_limit=100)
        before = self.ledger.snapshot("root")["limits"]
        self.assertFalse(self.ledger.extension_request(forms, "root", "extension-one")["granted"])
        self.assertEqual(forms.posts, 1)
        form_id = next(iter(forms.states))
        forms.states[form_id] = {"status": "answered", "answer": {"decision": "approve"}}
        self.assertTrue(self.ledger.extension_check(forms, "root", "extension-one")["granted"])
        self.assertTrue(self.ledger.extension_apply("root", "extension-one")["granted"])
        # Every retry of the same request/proposal observes the already-applied
        # root grant; it never consumes a second tranche.
        self.assertTrue(self.ledger.extension_apply("root", "extension-one")["granted"])
        self.assertTrue(self.ledger.extension_check(forms, "root", "extension-one")["granted"])
        self.assertTrue(self.ledger.extension_request(forms, "root", "extension-one")["granted"])
        after = self.ledger.snapshot("root")["limits"]
        self.assertEqual(after["calls"], before["calls"] + 128)
        self.assertEqual(after["finishTokens"], before["finishTokens"])
        self.assertEqual(self.ledger.reserve("root", "resumed", output_limit=100)["maxOutputTokens"], 100)

    def test_concurrent_approval_creates_one_informed_native_form(self):
        class Forms:
            def __init__(self):
                self.posts = 0
                self.payloads = []
            def _data(self, value): return value.get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                if method == "POST":
                    self.posts += 1
                    self.payloads.append(payload)
                    return {"data": {"id": payload["id"], "sessionID": "root"}}
                return form_row(path, {"status": "pending"})
        forms = Forms()
        proposal = {"increment": {"calls": 3, "toolAttempts": 3, "outputTokens": 1000, "seconds": 60}, "revision": 1}
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: self.ledger.approval(forms, session_id="root", subject=self.root["rootID"], kind="execution", proposal=proposal), range(12)))
        self.assertEqual(forms.posts, 1)
        self.assertTrue(all(item["state"] in {"pending", "creating"} for item in results), results)
        description = forms.payloads[0]["fields"][0]["description"]
        self.assertIn("calls", description)
        self.assertIn("1000", description)
        self.assertIn("at least", description)
        self.assertTrue(forms.payloads[0]["id"].startswith("frm_"))

    def test_execution_request_id_is_one_shot_and_status_is_pure(self):
        class Forms:
            def __init__(self): self.posts = self.gets = 0; self.state = {"status": "pending"}
            def _data(self, value): return value.get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                if method == "POST": self.posts += 1; return {"data": {"id": payload["id"], "sessionID": "root"}}
                self.gets += 1; return form_row(path, self.state)
        forms = Forms()
        before = self.ledger.snapshot("root")["limits"]["calls"]
        self.assertEqual(self.ledger.extension_status("root")["state"], "status")
        self.assertEqual(forms.posts + forms.gets, 0)
        self.ledger.extension_request(forms, "root", "request-one")
        self.assertEqual(forms.posts, 1)
        self.assertEqual(self.ledger.extension_status("root")["state"], "status")
        self.assertEqual(forms.gets, 1, "status must not poll or consume")
        forms.state = {"status": "answered", "answer": {"decision": "approve"}}
        self.assertTrue(self.ledger.extension_check(forms, "root", "request-one")["granted"])
        self.assertTrue(self.ledger.extension_apply("root", "request-one")["granted"])
        self.assertTrue(self.ledger.extension_apply("root", "request-one")["granted"])
        self.assertEqual(self.ledger.snapshot("root")["limits"]["calls"], before + 128)
        self.assertTrue(self.ledger.extension_request(forms, "root", "request-one")["granted"])
        self.assertEqual(forms.posts, 1)

    def test_rejected_automatic_request_reuses_until_explicit_retry(self):
        class Forms:
            def __init__(self): self.posts = 0; self.states = {}
            def _data(self, value): return value.get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                if method == "POST":
                    self.posts += 1; fid = payload["id"]
                    self.states[fid] = {"status": "pending"}
                    return {"data": {"id": fid, "sessionID": "root"}}
                return form_row(path, self.states)
        forms = Forms()
        self.ledger.extension_request(forms, "root", "automatic-one")
        forms.states[next(iter(forms.states))] = {"status": "answered", "answer": {"decision": "reject"}}
        self.assertEqual(self.ledger.extension_check(forms, "root", "automatic-one")["state"], "denied")
        self.assertEqual(self.ledger.extension_request(forms, "root", "automatic-two")["state"], "denied")
        self.assertEqual(forms.posts, 1, "automatic recovery must not re-prompt after rejection")
        self.assertFalse(self.ledger.extension_request(forms, "root", "explicit-one", explicit=True)["granted"])
        self.assertEqual(forms.posts, 2, "an explicit model request receives a fresh form")

    def test_request_id_cannot_cross_execution_root(self):
        class Forms:
            def _data(self, value): return value.get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                return {"data": {"id": payload["id"], "sessionID": "root"}} if method == "POST" else form_row(path, {"status": "pending"})
        self.ledger.extension_request(Forms(), "root", "shared-request")
        self.ledger.bind(session_id="other", turn_id="other-turn", parent_id=None, directory=self.tmp.name, model_ref="provider/model")
        with self.assertRaises(PermissionError):
            self.ledger.extension_request(Forms(), "other", "shared-request")

    def test_expired_approved_extension_cannot_apply_later(self):
        from execution_ledger import APPROVAL_TTL_MS
        class Forms:
            def __init__(self): self.state = {"status": "pending"}
            def _data(self, value): return value.get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                return {"data": {"id": payload["id"], "sessionID": "root"}} if method == "POST" else form_row(path, self.state)
        forms = Forms()
        with patch("execution_ledger.now_ms", return_value=1000):
            self.ledger.extension_request(forms, "root", "old-approval")
            forms.state = {"status": "answered", "answer": {"decision": "approve"}}
            self.assertTrue(self.ledger.extension_check(forms, "root", "old-approval")["granted"])
        with patch("execution_ledger.now_ms", return_value=1000 + APPROVAL_TTL_MS + 1):
            result = self.ledger.extension_apply("root", "old-approval")
        self.assertFalse(result["granted"])
        self.assertEqual(result["state"], "expired")

    def test_expired_pending_form_is_deleted_remotely(self):
        from execution_ledger import APPROVAL_TTL_MS
        calls = []
        class Forms:
            def _data(self, value): return (value or {}).get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                calls.append((method, path))
                if method == "DELETE": return None  # 204
                return {"data": {"id": payload["id"], "sessionID": "root"}} if method == "POST" else form_row(path, {"status": "pending"})
        with patch("execution_ledger.now_ms", return_value=1000):
            form_id = self.ledger.extension_request(Forms(), "root", "slow-human")["formID"]
        with patch("execution_ledger.now_ms", return_value=1000 + APPROVAL_TTL_MS + 1):
            self.assertEqual(self.ledger.extension_check(Forms(), "root", "slow-human")["state"], "expired")
        self.assertEqual(calls[-1], ("DELETE", f"/api/session/root/form/{form_id}"))

    def test_child_cannot_grant_stale_parent_root(self):
        self.bind("child")
        self.ledger.bind(session_id="root", turn_id="turn2", parent_id=None, directory=self.tmp.name, model_ref="provider/model")
        class Forms:
            def _data(self, value): return value
            def _backend_request_json(self, *args, **kwargs): raise AssertionError("stale child must not create a form")
        self.assertEqual(self.ledger.extension_request(Forms(), "child", "stale-request")["state"], "stale")

    def test_unrelated_or_rejected_form_cannot_grant(self):
        class Forms:
            def __init__(self): self.state={"status":"answered","answer":{"decision":"reject"}}
            def _data(self, value): return value.get("data", value)
            def _backend_request_json(self, method, path, payload=None, timeout=10):
                return {"data":{"id":payload["id"],"sessionID":"root"}} if method == "POST" else form_row(path, self.state)
        forms=Forms()
        self.ledger.extension_request(forms,"root", "rejected")
        # Neither a caller-provided boolean nor an unrelated receipt is a grant.
        self.assertFalse(self.ledger.extension_check(forms,"root", "rejected")["granted"])

    def test_summary_sql_matches_reference_loop(self):
        # /client-runtime-v3.json aggregates in SQLite; the result must be the
        # reference Python loop's, including bool/float/string/null usage
        # values, NULL/''/"unknown" model refs and first-seen model order.
        import random

        rng = random.Random(7)
        with self.store.transaction() as db:
            values = [None, 0, 1, 7, 2.5, True, False, "12", {"x": 1}, [1], None]
            for index in range(400):
                usage = {}
                for key in ("input", "output", "reasoning", "cacheRead", "cacheWrite"):
                    if rng.random() < 0.7:
                        usage[key] = rng.choice(values)
                raw = None if rng.random() < 0.1 else json.dumps(usage)
                db.execute(
                    "INSERT INTO execution_requests(id,root_id,session_id,model_ref,started_at,state,reserved,usage_json) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        f"r{index}",
                        rng.choice(["root-a", "root-b"]),
                        "s",
                        rng.choice([None, "", "unknown", "p/m1", "p/m2"]),
                        index,
                        "completed",
                        10,
                        raw,
                    ),
                )
        self.assertTrue(self.store.json_sql_available())
        for root in (None, "root-a"):
            expected = self.ledger._summary_python(root)
            actual = self.ledger.summary(root)
            self.assertEqual(actual, expected)
            self.assertEqual(list(actual["byModel"]), list(expected["byModel"]))
        self.store._json_sql = False  # SQLite without JSON1: reference path
        self.assertEqual(self.ledger.summary(), self.ledger._summary_python())

    def test_review_same_change_has_one_owner(self):
        self.assertTrue(self.ledger.claim_review(self.root["rootID"], "diff", "orchestrator"))
        self.assertFalse(self.ledger.claim_review(self.root["rootID"], "diff", "server"))
        self.assertTrue(self.ledger.claim_review(self.root["rootID"], "new-diff", "server"))

    def test_worker_exclusivity_and_handover(self):
        one = WorkerLease(Path(self.tmp.name))
        two = WorkerLease(Path(self.tmp.name))
        try:
            self.assertTrue(one.acquire())
            self.assertFalse(two.acquire())
            one.release()
            self.assertTrue(two.acquire())
        finally:
            one.release()
            two.release()

    def test_native_artifact_owned_and_search_bounded(self):
        artifacts = ArtifactStore(self.store)
        artifact = artifacts.put(
            task_id=None,
            project_dir=self.tmp.name,
            owner_session="root",
            kind="test",
            title="large",
            content="error " + "x" * 30000,
        )
        with self.assertRaises(PermissionError):
            artifacts.get(artifact["id"], session_id="neighbor")
        result = artifacts.get(artifact["id"], session_id="root", query="error", limit=100)
        self.assertLessEqual(sum(len(item["context"]) for item in result["content"]), 100)

    def test_invalid_limits_fail_closed(self):
        with patch.dict(os.environ, {"OPENCODE_ROOT_BUDGET_JSON": '{"calls":0}'}):
            with self.assertRaises(ValueError):
                self.ledger.limits()


if __name__ == "__main__":
    unittest.main(verbosity=2)
