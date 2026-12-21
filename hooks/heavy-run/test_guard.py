"""Representative agent shell requests. These strings must never be evaluated."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import guard
import sizing

DENY = [
    "python train.py",
    "uv run python process.py",
    "uv run --project app --with pandas python3 data.py",
    "uv run --script process.py",
    "uv --directory repo run -m trainer",
    "torchrun --nproc_per_node=2 train.py",
    "env DEVICE=cpu .venv/bin/python3.12 -u train.py 2>&1",
    "X=1 timeout 2m nice -n 5 /usr/bin/python3 -X dev -m worker",
    "python -c 'import pandas as pd; pd.read_csv(path)'",
    "python3 -c 'print(len(open(path).read()))'",
    "python3 -c 'print(\"x\" * 10**11)'",
    "python3 - <<'PY'\nimport torch\nmodel = load()\nPY",
    'uv run python <<"EOF" | head\nload()\nEOF',
    "cat data | python",
    "python < big.py",
    "cd project && python input.py | tee out",
    "echo heavy-run ; python input.py # heavy-run",
    "heavy-run python a.py && python b.py",
    "heavy-run python a.py | python b.py",
    "heavy-run python a.py # check\npython b.py",
    "cat <<'NOTE'\nheavy-run\nNOTE\npython foo.py",
    "git status\n# don't run multiple jobs\npython -m torch.distributed.run",
    "bash -lc 'cd repo && uv run python batch.py'",
    'sh -c "pnpm build"',
    "bash -o pipefail -c 'python batch.py | tee out.log'",
    "pnpm -w build",
    "pnpm --filter @org/app run build",
    "pnpm --filter @org/app test",
    "pnpm run build",
    "pnpm -r test:unit",
    "npm run test -- --coverage",
    "pnpm exec vitest run",
    "pnpm exec vitest run --config vitest.config.ts",
    "npx playwright test --config=playwright.config.ts",
    "pytest tests/*.py",
    "pytest tests/test_one.py tests/test_two.py",
    "pytest -n auto",
    "python3 -m pytest tests/",
    "python -m unittest discover",
    "cargo build --release",
    "make -j8",
    "go test ./...",
    "(cd repo; pnpm build)",
    "for file in *.json; do python process.py \"$file\"; done",
    "find . -name '*.csv' | xargs -P 4 python process.py",
]

PASS = [
    '"$HOME/.local/bin/2xlarge-run" uv run python process.py',
    '"$HOME/.local/bin/heavy-run" uv run python process.py',
    "~/.local/bin/heavy-run python3 train.py",
    "env A=x heavy-run bash -o pipefail -c 'python a.py | python b.py'",
    "cd repo && heavy-run pnpm build && git status",
    "heavy-run python - <<'PY'\nimport torch\nPY",
    "python --version",
    "command -v python",
    "python -Ic 'print(1+2)'",
    "uv run python3 -V",
    "python -c 'import sys; print(sys.version)'",
    "python -c 'from pathlib import Path; print(Path.cwd())'",
    "python - <<'PY'\nprint(42)\nPY",
    "python -m pip list",
    "python -m venv .venv",
    "python -m http.server 8000",
    "python -m compileall src",
    "python -m ruff check .",
    "uv run -m mypy .",
    "pytest -q tests/test_api.py::test_one",
    "python -m unittest test_guard.GuardTest",
    "python -m pytest -k test_widget",
    "pnpm --filter @org/app test -- src/lib/example.test.ts",
    "pnpm exec vitest run foo.spec.tsx",
    "pnpm exec vitest run --config vitest.config.ts foo.spec.ts",
    "pnpm exec playwright test smoke.spec.ts",
    "pnpm --filter app lint",
    "git status --short",
    "git commit -m 'docs: use python train.py; pnpm build'",
    'rg "python -c" README.md',
    "echo python train.py",
    "cat <<'NOTE'\npython a.py\nthis isn't shell\nNOTE",
    "echo ok # run python train.py",
    "sh -lc 'git status && pwd'",
    "printf '%s' '$(python job.py)'",
]


class GuardTest(unittest.TestCase):
    def test_reviewed_tier_blocks_only_record_shell_indicator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("run_profiles.runtime_dir", return_value=Path(tmp)):
            for source in ("medium-run bash -c 'python private.py'", "large-run python -c 'import torch'",
                           "xlarge-run python -I private.py"):
                event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": source}}
                self.assertEqual(guard.decision(event, record=True), guard.decision(event))
            lines = (Path(tmp) / "guard-blocks.jsonl").read_text().splitlines()
            self.assertEqual([json.loads(line)["via_shell"] for line in lines], [True, False])
            for line in lines:
                self.assertEqual(set(json.loads(line)), {"time", "policy", "required", "outer", "measured", "via_shell"})

    def test_private_block_evidence_does_not_change_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("run_profiles.runtime_dir", return_value=Path(tmp)):
            path = Path(tmp) / "guard-blocks.jsonl"
            for cmd in ("small-run python private.py", "python private.py", "true | python private.py",
                        "2xlarge-run python private.py", "echo harmless"):
                event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}
                self.assertEqual(guard.decision(event, record=True), guard.decision(event))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            records = [json.loads(s) for s in path.read_text().splitlines()]
            self.assertEqual([r["outer"] for r in records], [2, 0, -1])
            for row in records:
                self.assertEqual(set(row), {"time", "policy", "outer", "required", "measured"})
                self.assertEqual((row["policy"], row["required"], row["measured"]), (7, 6, False))
                self.assertIs(type(row["time"]), int)

    def test_block_diagnostics_are_bounded_and_optional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("run_profiles.runtime_dir", return_value=Path(tmp)):
            path = Path(tmp) / "guard-blocks.jsonl"
            original = Path(tmp) / "unrelated"
            original.write_bytes(b"original")
            path.symlink_to(original)
            event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pytest"}}
            expected = guard.decision(event)
            self.assertEqual(guard.decision(event, record=True), expected)
            self.assertEqual(original.read_bytes(), b"original")
            path.unlink()
            path.write_bytes(b"x" * 1024**2)
            path.chmod(0o600)
            with patch("measured_jobs.measured_runner", return_value="medium-run"):
                event["cwd"] = tmp
                self.assertEqual(guard.decision(event, record=True), guard.decision(event))
            row = json.loads(path.read_bytes())
            self.assertEqual((row["required"], row["measured"]), (3, True))
            path.chmod(0o644)
            self.assertEqual(guard.decision(event, record=True), guard.decision(event))
            self.assertEqual(json.loads(path.read_bytes()), row)

    def test_block(self) -> None:
        for command in DENY:
            with self.subTest(command=command):
                self.assertTrue(guard.blocked(command))

    def test_pass(self) -> None:
        for command in PASS:
            with self.subTest(command=command):
                self.assertFalse(guard.blocked(command))

    def run_hook(self, command: str, tool: str = "Bash", event: str = "PreToolUse") -> str:
        payload = {"hook_event_name": event, "tool_name": tool, "tool_input": {"command": command}}
        process = subprocess.run(
            [sys.executable, "-I", str(Path(guard.__file__))],
            input=json.dumps(payload), capture_output=True, check=True, text=True,
        )
        self.assertEqual(process.stderr, "")
        return process.stdout

    def test_review_bounded_script_before_requesting_an_exception(self) -> None:
        command = "python3 -B compare.py --write"
        result = json.loads(self.run_hook(command))["hookSpecificOutput"]
        self.assertEqual(result["permissionDecision"], "deny")
        self.assertIn("without asking", result["permissionDecisionReason"])
        self.assertIn("2xlarge-run", result["permissionDecisionReason"])
        for runner in ("medium-run", "large-run", "xlarge-run"):
            self.assertEqual(self.run_hook(runner + " " + command), "")
        for other in ("python -m pytest", "python -c 'import pandas'", command + " | python train.py"):
            self.assertNotIn("without asking", self.run_hook(other))

    def test_contract(self) -> None:
        payload = self.run_hook("uv run python batch.py --key secret-value")
        result = json.loads(payload)["hookSpecificOutput"]
        self.assertEqual(result["hookEventName"], "PreToolUse")
        self.assertEqual(result["permissionDecision"], "deny")
        self.assertIn("$HOME/.local/bin/2xlarge-run", result["permissionDecisionReason"])
        self.assertNotIn("secret-value", payload)
        self.assertNotIn("updatedInput", payload)
        self.assertEqual(self.run_hook("heavy-run python batch.py"), "")
        self.assertEqual(self.run_hook("2xlarge-run python batch.py"), "")
        self.assertEqual(self.run_hook("python batch.py", tool="Read"), "")
        self.assertEqual(self.run_hook("python batch.py", event="PostToolUse"), "")
        self.assertEqual(self.run_hook(r"""python -c 'print("\q")'"""), "")

    def test_small_host_tiers_and_advice(self) -> None:
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "python3 -B compare.py"}}

        def reason() -> str:
            response = guard.decision(event)
            if response is None:
                self.fail("expected a denial")
            return response["hookSpecificOutput"]["permissionDecisionReason"]

        self.assertIn("choose 4, 8 or 16 GiB without asking for a memory exception. Keep 24 GiB for unknown", reason())
        limits, runners, wrappers = guard.tiers(sizing.derive(sizing.Host(16084)))
        self.assertEqual((wrappers["large-run"], wrappers["xlarge-run"], wrappers["light-run"]),
                         (guard.Scope.XXLARGE, guard.Scope.XXLARGE, guard.Scope.SMALL))
        with patch.multiple(guard, LIMITS=limits, RUNNERS=runners, WRAPPERS=wrappers):
            message = guard.retry(guard.Scope.XLARGE)
            self.assertIn("needs a 6 GiB, zero-swap scope", message)
            self.assertIn('"$HOME/.local/bin/2xlarge-run"', message)
            self.assertIn("choose 4 GiB without asking for a memory exception. Keep 6 GiB for unknown", reason())
        limits, runners, wrappers = guard.tiers(sizing.derive(sizing.Host(8192)))
        with patch.multiple(guard, LIMITS=limits, RUNNERS=runners, WRAPPERS=wrappers):
            self.assertNotIn("choose", reason())
            self.assertIn("Keep 3 GiB for unknown", reason())

    def test_installed_guard_reads_saved_host_memory(self) -> None:
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s", "tool_use_id": "t",
                 "tool_input": {"command": "python batch.py"}}
        with tempfile.TemporaryDirectory() as tmp:
            for path in Path(guard.__file__).parent.glob("[!t]*.py"):
                shutil.copy(path, tmp)
            # A damaged file must still produce a denial, sized for the reference host.
            for saved, size in (('{"ram_mib": 16084, "zram_mib": 0, "disk_swap_mib": 0}', "6 GiB"), ("{}", "24 GiB")):
                Path(tmp, "host-memory.json").write_text(saved)
                process = subprocess.run(
                    [sys.executable, "-I", str(Path(tmp, "guard.py"))], input=json.dumps(event),
                    capture_output=True, check=True, text=True, env=os.environ | {"HOME": tmp, "XDG_RUNTIME_DIR": tmp},
                )
                result = json.loads(process.stdout)["hookSpecificOutput"]
                self.assertEqual(result["permissionDecision"], "deny")
                self.assertIn(f"needs a {size}, zero-swap scope", result["permissionDecisionReason"])

    def test_large_quoted_script(self) -> None:
        script = "python -c '" + "x = 1\n" * 100_000 + "'"
        self.assertTrue(guard.blocked(script))
        self.assertFalse(guard.blocked("heavy-run " + script))


if __name__ == "__main__":
    unittest.main()
