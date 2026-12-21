"""Synthetic records only. Never read actual session history in the test suite."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit_sessions as audit
import sizing


# The audit reads this machine's installed plan. Pin it for the suite.
@patch.object(audit, "PLAN", sizing.derive(sizing.REFERENCE))
class AuditTest(unittest.TestCase):
    def test_guard_diagnostics_are_separate_and_reject_untrusted_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("audit_sessions.runtime_dir", return_value=Path(tmp)):
            query = audit.Audit([10, 20, 30])
            query.guard_blocks()
            self.assertEqual(query.coverage["missing_guard_log"], 1)
            self.assertNotIn("guard_diagnostics", query.windows[0].report())
            record = {"time": 20, "policy": 1, "required": 6, "outer": 2, "measured": False}
            samples = [record, dict(record, time=19, outer=-1), dict(record, measured=True, outer=0),
                       dict(record, policy=2, outer=-1, required=1),
                       dict(record, policy=3, outer=3),
                       dict(record, policy=4, outer=1, required=2),
                       dict(record, policy=5, outer=0, required=1),
                       dict(record, policy=5, outer=3, via_shell=True),
                       dict(record, policy=5, outer=4, via_shell=False),
                       dict(record, policy=6, outer=3, via_shell=True),
                       dict(record, policy=7, outer=3, via_shell=False),
                       dict(record, policy=5, outer=4, via_shell="private"),
                       dict(record, time=30), dict(record, required="private"), dict(record, policy=99)]
            path = Path(tmp) / "guard-blocks.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in samples))
            path.chmod(0o600)
            query.guard_blocks()
            self.assertEqual(query.coverage["invalid_guard_block"], 3)
            first, second = (w.report() for w in query.windows)
            self.assertEqual(first["guard_diagnostics"], {"v1 mixed -> 2xlarge": 1})
            self.assertEqual(second["guard_diagnostics"], {"v1 small -> 2xlarge": 1,
                                                            "v1 none -> 2xlarge measured": 1,
                                                            "v2 mixed -> micro": 1,
                                                            "v3 medium -> 2xlarge": 1,
                                                            "v4 micro -> small": 1,
                                                            "v5 none -> micro": 1,
                                                            "v5 medium -> 2xlarge shell": 1,
                                                            "v5 large -> 2xlarge non-shell": 1,
                                                            "v6 medium -> 2xlarge shell": 1,
                                                            "v7 medium -> 2xlarge non-shell": 1})
            self.assertFalse(second["provider_hook_blocks"])
            self.assertEqual(second["admissions"]["n"], 0)

    def test_guarded_memory_admissions_have_explicit_coverage(self) -> None:
        event = {"profile": "heavy-job", "wait_ms": 8, "admitted": True, "memory": {}, "start_bytes": 16 * 1024**3}
        report = audit.waits([event, dict(event, prior_block="host or ancestor headroom"),
                              dict(event, admitted=False, reason="memory pressure"),
                              {"wait_ms": 10, "admitted": True}])
        self.assertEqual(report["memory"], {"n": 3, "reduced_starts": 2,
                                            "admitted_over_prior_gate": {"headroom": 1}})
        self.assertEqual(audit.classify(True, True, "auto-run: memory sample unavailable", 75), "sample")

    def test_reduced_starts_follow_the_installed_plan(self) -> None:
        event = {"profile": "heavy-job", "wait_ms": 8, "admitted": True, "policy": "cache-tiers-v3"}
        rows = [dict(event, start_bytes=4 * 1024**3, memory={"psi": 0.0}),
                dict(event, start_bytes=5 * 1024**3, memory={"psi": 2.0}),
                dict(event, start_bytes=6 * 1024**3, memory={"psi": 2.0})]
        with patch.object(audit, "PLAN", sizing.derive(sizing.Host(16084))):
            data = audit.waits(rows)["memory"]
        self.assertEqual((data["reduced_starts"], data["moderate_psi"]["starts_at_20g"]), (2, 1))

    def test_damaged_host_memory_is_reported_and_does_not_stop_the_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            saved = Path(tmp, ".local/libexec/heavy-run/host-memory.json")
            saved.parent.mkdir(parents=True)
            saved.write_text("{}")
            result = subprocess.run([sys.executable, "-I", audit.__file__, "--help"], env=os.environ | {"HOME": tmp},
                                    capture_output=True, text=True, check=True)
        self.assertIn(f"invalid {saved}", result.stderr)

    def test_admission_times_and_reason_precedence(self) -> None:
        rows: list[dict] = [
            {"admitted": True, "wait_ms": 1200, "learning": "eligible"},
            {"admitted": True, "wait_ms": 152, "sleep_ms": 100, "retries": 1, "first_block": "admission lock busy"},
            {"admitted": False, "wait_ms": 10006, "reason": "슬롯 4개가 모두 사용 중입니다.", "learning": "eligible",
             "retries": 11, "sleep_ms": 9700, "first_block": "host or ancestor headroom"},
        ]
        report = audit.waits(rows)
        self.assertEqual((report["n"], report["ge_1s"], report["admitted_ge_1s"]), (3, 2, 1))
        self.assertEqual((report["exact_n"], report["admitted_after_retry"], report["retried"]), (2, 1, 2))
        self.assertEqual(report["reasons"], {"slots": 1})
        self.assertEqual(report["first_blocks"], {"lock": 1, "headroom": 1})
        self.assertEqual(report["learning_admitted"], {"eligible": 1, "unknown": 1})
        self.assertEqual(report["learning_denied"], {"eligible": 1})
        self.assertEqual((report["p50_ms"], report["p95_ms"], report["sleep_ms"]), (1200, 10006, 9800))
        self.assertIsNone(audit.waits([])["p95_ms"])

    def test_moderate_pressure_keeps_old_snapshots_out_of_new_policy_counts(self) -> None:
        event = {"profile": "heavy-job", "wait_ms": 8, "admitted": True, "start_bytes": 20 * 1024**3,
                 "memory": {"psi": 1.0}, "policy": "psi-tiers-v1", "prior_block": "34 GiB admission threshold"}
        rows = [event, dict(event, profile="medium-job", start_bytes=4 * 1024**3, memory={"psi": 2.99},
                            prior_block="host or ancestor headroom"),
                dict(event, admitted=False, reason="host or ancestor headroom"),
                dict(event, memory={"psi": 3.0}, start_bytes=24 * 1024**3, prior_block=""),
                dict(event, memory={"psi": 0.99}, start_bytes=16 * 1024**3),
                {"profile": "heavy-job", "wait_ms": 10, "admitted": True, "memory": {"psi": 2.0}}]
        data = audit.waits(rows)["memory"]
        self.assertEqual((data["n"], data["reduced_starts"]), (6, 2))
        self.assertEqual(data["moderate_psi"], {"n": 3, "denied": 1, "starts_at_20g": 1,
                                               "admitted_over_prior_gate": {"threshold": 1, "headroom": 1}})

    def test_cache_grants_count_only_new_samples_and_preserve_pressure_history(self) -> None:
        event = {"profile": "heavy-job", "wait_ms": 8, "admitted": True, "start_bytes": 16 * 1024**3,
                 "memory": {"psi": 0.0}, "policy": "cache-aware-v2", "over_raw_max": True, "used_pool_cache": True}
        data = audit.waits([event, dict(event, admitted=False, reason="host or ancestor headroom"),
                            dict(event, policy="psi-tiers-v1", memory={"psi": 1.6}),
                            dict(event, over_raw_max=False, used_pool_cache=False, memory={"psi": 2.0}),
                            dict(event, policy="cache-tiers-v3", over_raw_max=False, memory={"psi": 1.5}),
                            dict(event, policy="cache-tiers-v3", admitted=False,
                                 reason="memory pressure", memory={"psi": 5.0})])["memory"]
        self.assertEqual(data["cache_aware"], {"n": 5, "denied": 2, "admitted_over_raw_max": 1,
                                               "admitted_using_pool_cache": 2})
        self.assertEqual(data["moderate_psi"]["n"], 3)

    def test_do_not_label_ordinary_failures_or_printed_logs_as_capacity(self) -> None:
        hook = "This job needs a 24 GiB, zero-swap scope."
        assertion = "Traceback (most recent call last):\n  File ...\nAssertionError: " + hook
        self.assertEqual(audit.classify(True, True, assertion, 1), "other_failure")
        self.assertEqual(audit.classify(True, False, assertion, None), "other_failure")
        self.assertEqual(audit.classify(True, True, hook + "\n" + assertion, 1), "hook")
        text = "medium-run: 34 GiB admission threshold (wait=10s)"
        self.assertEqual(audit.classify(True, True, text, 75), "threshold")
        self.assertEqual(audit.classify(True, False, text, 75), "other_failure")
        self.assertEqual(audit.classify(True, True, text, 1), "other_failure")
        self.assertEqual(audit.classify(False, True, text, 0), "ok")
        self.assertEqual(audit.classify(True, True, "Running as unit: x\n" + text, 75), "other_failure")
        self.assertEqual(audit.classify(True, True, "Failed to connect to user bus", 1), "bus")
        for text, label in (("medium-run: 8064 MiB admission threshold (x)", "threshold"),
                            ("small-run: 공용 한도 9 GiB 초과 (x)", "budget")):
            self.assertEqual(audit.classify(True, True, text, 75), label)

    def test_spacing_separates_wait_from_final_refusal(self) -> None:
        message = "2xlarge-run: 2xlarge start spacing (interval=5s) (wait=1s)"
        self.assertEqual(audit.classify(True, True, message, 75), "spacing")
        self.assertEqual(audit.classify(True, True, message, 1), "other_failure")
        window = audit.Window()
        window.sources["union"]["spacing"] = 1
        window.admissions = [
            {"profile": "heavy-job", "admitted": True, "wait_ms": 100},
            {"profile": "heavy-job", "admitted": True, "wait_ms": 5100, "spacing_seconds": 5,
             "spacing_sleep_ms": 2590, "retries": 6, "first_block": "host or ancestor headroom", "sleep_ms": 4900},
            {"profile": "heavy-job", "admitted": False, "wait_ms": 1000, "spacing_seconds": 5,
             "reason": "2xlarge start spacing", "spacing_sleep_ms": 980, "retries": 3,
             "sleep_ms": 980, "first_block": "2xlarge start spacing"},
            {"profile": "heavy-job", "admitted": False, "wait_ms": 10000, "spacing_seconds": 4,
             "reason": "34 GiB admission threshold", "spacing_sleep_ms": 300, "retries": 9,
             "sleep_ms": 9500, "first_block": "2xlarge start spacing"},
        ]
        report = window.report()
        self.assertEqual(report["commands"]["union"]["denied"], 1)
        jobs = report["by_profile"]["2xlarge"]
        self.assertEqual(jobs["reasons"], {"spacing": 1, "threshold": 1})
        self.assertEqual(jobs["sleep_ms"], 15380)
        self.assertEqual(jobs["spacing"], {"seconds": {5: 2, 4: 1}, "sleep_ms": 3870,
                                           "admitted_after_wait": 1, "denied_after_wait": 2})
        self.assertNotIn("spacing", audit.waits(window.admissions[:1]))

    def test_snapshots_and_mirrors_never_add_an_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            t = "2020-01-01T00:00:00.000Z"
            second = audit.stamp(t)
            query = audit.Audit([second - 1, second, second + 1])
            with sqlite3.connect(home / "statev2.sqlite") as db:
                db.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id, updated_at)")
                db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (1,?)", (t,))
                db.execute("CREATE TABLE orchestration_v2_projection_turn_items (thread_id, type, updated_at, payload_json)")
                row = {"type": "command_execution", "status": "failed", "input": "medium-run secret",
                       "updatedAt": t, "output": "medium-run: legacy reservations",
                       "nativeItemRef": {"nativeId": "exec-1"}, "exitCode": 75}
                db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (1,?,?,?)",
                           (row["type"], t, json.dumps(row)))
            hook = "This job needs a 24 GiB, zero-swap scope."
            cmd = {"type": "CommandExecution", "id": "exec-1", "exit_code": 75,
                   "command": ["medium-run", "secret"], "aggregated_output": "medium-run: legacy reservations"}
            data = [
                {"type": "api-request-blob", "message": {"content": [{"type": "tool_result"}]}},
                {"type": "assistant", "timestamp": audit.iso(second-2), "message": {
                    "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": "secret"}]}},
                {"type": "user", "timestamp": t, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True, "content": hook}]}},
            ]
            claude = home / ".claude/projects/one.jsonl"
            claude.parent.mkdir(parents=True)
            claude.write_text("".join(json.dumps(r) + "\n" for r in data))
            codex = home / ".codex/sessions/two.jsonl"
            codex.parent.mkdir(parents=True)
            codex.write_text(json.dumps({"type": "event_msg", "timestamp": t, "payload": {"item": cmd}}) + "\n")
            backup = home / "audit/sessions/codex/copy.jsonl"
            backup.parent.mkdir(parents=True)
            backup.write_bytes(codex.read_bytes())
            provider = home / "logs/provider/events.test.log"
            provider.parent.mkdir(parents=True)
            event = {"event": {"payload": {"method": "hook/completed",
                                           "params": {"run": {"id": "abc", "text": hook}}}}}
            provider.write_text((f"[{t}]: " + json.dumps(event) + "\n") * 2)
            with patch.multiple(audit, HOME=home, T3=home, AUDIT=home/"audit"), \
                    patch.object(audit.history, "_path", return_value=home / "usage.sqlite3"):
                query.t3()
                query.transcripts()
                query.hooks()
                query.finish("codex", "after", second+1, "ok")
                result = query.report()
            self.assertNotIn("secret", json.dumps(result))
            self.assertNotIn("invalid_claude", result["coverage"])
            left, right = result["windows"]
            self.assertEqual(right["learning"]["state"], "missing")
            self.assertEqual(left["commands"]["union"]["outcomes"], 0)
            self.assertEqual(right["commands"]["union"]["breakdown"], {"legacy": 1, "hook": 1})
            self.assertEqual(right["commands"]["codex"]["denied"], 1)
            self.assertEqual(right["provider_hook_blocks"], {"24 GiB": 1})
            self.assertEqual(result["coverage"]["mirrored"], 1)
