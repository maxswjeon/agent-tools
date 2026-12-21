"""Integration tests for install.py using a disposable HOME."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import admission
import sizing

PACKAGE = Path(__file__).resolve().parent


class InstallerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.env = os.environ | {"HOME": str(self.home)}
        self.env.pop("CODEX_HOME", None)
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.package = self.home / "package"
        self.package.mkdir()
        (self.package / "install.py").write_bytes((PACKAGE / "install.py").read_bytes())
        (self.package / "heavy-run").write_bytes(b"#!/bin/sh\nexec true\n")
        (self.package / "run_profiles.py").write_bytes(b"#!/usr/bin/python3\n")
        (self.package / "guard.py").write_bytes(b"#!/usr/bin/python3\n")
        for helper in ("measured_jobs.py", "history.py", "capture.py", "admission.py", "sizing.py"):
            (self.package / helper).write_bytes((PACKAGE / helper).read_bytes())
        (self.package / "stats.py").write_bytes((PACKAGE / "stats.py").read_bytes())
        self.extra = self.home / ".claude-work"
        codex = self.home / ".codex/hooks.json"
        claude = self.home / ".claude/settings.json"
        codex.parent.mkdir(parents=True)
        claude.parent.mkdir(parents=True)
        codex.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "keep"}]}]}, "keep": 1}))
        claude.write_text(json.dumps({"env": {"KEEP": "yes"}}))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_installer(self, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, str(self.package / "install.py"), "--claude-dir", str(self.extra), *arguments],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        if check and result.returncode:
            self.fail(result.stdout + result.stderr)
        return result

    def document(self, path: Path) -> dict:
        return json.loads(path.read_text())

    def test_install_check_idempotence_and_uninstall(self) -> None:
        self.run_installer()
        runners = (
            "auto-run",
            "micro-run",
            "small-run",
            "medium-run",
            "large-run",
            "xlarge-run",
            "2xlarge-run",
            "light-run",
            "heavy-run",
        )
        for name in runners:
            target = self.home / ".local/bin" / name
            self.assertEqual(target.read_bytes(), (self.package / "heavy-run").read_bytes())
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
        helper = self.home / ".local/libexec/heavy-run/run_profiles.py"
        self.assertEqual(helper.read_bytes(), (self.package / "run_profiles.py").read_bytes())
        self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((self.home / ".local/libexec/heavy-run/guard.py").stat().st_mode), 0o644)
        self.assertEqual((self.home / ".local/libexec/heavy-run/stats.py").read_bytes(), (PACKAGE / "stats.py").read_bytes())
        codex = self.home / ".codex/hooks.json"
        claude = self.home / ".claude/settings.json"
        extra = self.extra / "settings.json"
        self.assertEqual(self.document(codex)["keep"], 1)
        self.assertEqual(self.document(claude)["env"], {"KEEP": "yes"})
        self.assertEqual(self.document(codex)["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "keep")
        snapshots = {path: path.read_bytes() for path in (codex, claude, extra)}
        self.run_installer()
        self.assertEqual(snapshots, {path: path.read_bytes() for path in snapshots})
        self.run_installer("--check")
        for missing in (self.home / ".local/bin/xlarge-run", helper, helper.with_name("measured_jobs.py"),
                        helper.with_name("history.py"), helper.with_name("capture.py"),
                        helper.with_name("sizing.py"), helper.with_name("host-memory.json")):
            missing.unlink()
            result = self.run_installer("--check", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f"Missing or different: {missing}", result.stdout)
            self.run_installer()
        self.run_installer("--uninstall")
        self.assertEqual(self.document(codex)["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "keep")
        self.assertFalse(self.document(claude)["hooks"]["PreToolUse"])
        self.assertTrue((self.home / ".local/bin/heavy-run").exists())
        self.assertTrue((self.home / ".local/bin/light-run").exists())
        self.assertTrue((self.home / ".local/bin/2xlarge-run").exists())
        self.assertTrue(helper.exists())
        self.assertTrue((self.home / ".local/libexec/heavy-run/guard.py").exists())
        self.assertNotEqual(self.run_installer("--check", check=False).returncode, 0)
        backup_dir = self.home / ".local/state/heavy-run"
        self.assertEqual(stat.S_IMODE(backup_dir.stat().st_mode), 0o700)
        backups = list(backup_dir.iterdir())
        self.assertTrue(backups)
        self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in backups))

    def test_plan_prints_json_and_writes_nothing(self) -> None:
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        snapshot = sorted(self.home.rglob("*"))
        result = self.run_installer("--plan", "--ram", "16", "--zram", "0", "--disk-swap", "2.5")
        plan = sizing.derive(sizing.Host(16384, 0, 2560))
        self.assertEqual(json.loads(result.stdout), {
            "ram_mib": 16384, "zram_mib": 0, "disk_swap_mib": 2560,
            "high_mib": plan.high, "max_mib": plan.max, "reserve_mib": plan.reserve, "heavy_mib": plan.heavy,
            "heavy_start_mib": plan.heavy_start, "moderate_start_mib": plan.moderate_start,
            "profiles": {name: {"mib": mib, "slots": slots} for name, (mib, slots) in plan.profiles.items()},
            "aliases": plan.aliases,
        })
        self.assertIn("ram_mib", json.loads(self.run_installer("--plan").stdout))
        self.assertIn("too small", self.run_installer("--plan", "--ram", "1", check=False).stdout)
        for arguments in (("--ram", "16"), ("--check", "--zram", "0"), ("--plan", "--check"), ("--plan", "--ram", "-1"),
                          ("--plan", "--ram", "nan"), ("--plan", "--ram", "1", "--zram", "0", "--ram", "x")):
            self.assertEqual(self.run_installer(*arguments, check=False).returncode, 2, arguments)
        self.assertEqual(sorted(self.home.rglob("*")), snapshot)

    def test_existing_install_keeps_reference_plan(self) -> None:
        legacy = self.home / ".local/libexec/heavy-run/admission.py"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"# installed before host-memory.json\n")
        self.run_installer()
        saved = json.loads((legacy.parent / "host-memory.json").read_text())
        self.assertEqual(saved, sizing.inputs(sizing.REFERENCE))

    def test_saved_host_memory_is_kept(self) -> None:
        self.run_installer()
        saved = self.home / ".local/libexec/heavy-run/host-memory.json"
        self.assertEqual(set(json.loads(saved.read_text())), {"ram_mib", "zram_mib", "disk_swap_mib"})
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o644)
        self.assertEqual(self.run_installer("--check").stderr, "")
        saved.write_text('{"ram_mib": 16084, "zram_mib": 0, "disk_swap_mib": 0}')
        self.run_installer()
        self.assertEqual(json.loads(saved.read_text())["ram_mib"], 16084)
        result = self.run_installer("--check")
        self.assertTrue(result.stdout.startswith("Verified files"))
        changed = sizing.derive(sizing.detect()) != sizing.derive(sizing.Host(16084))
        self.assertEqual("Host memory changed" in result.stderr, changed)
        # The pool unit follows the saved inputs, not the reference plan.
        self.env["XDG_CONFIG_HOME"] = str(self.home / ".config")
        unit = self.home / ".config/systemd/user/app-heavy_run.slice"
        unit.parent.mkdir(parents=True)
        unit.write_text(admission.unit_text(sizing.derive(sizing.REFERENCE)))
        self.assertIn("conflicting unit", self.run_installer("--pool-parent", "app.slice", check=False).stdout)
        unit.write_text(admission.unit_text(sizing.derive(sizing.Host(16084))))
        result = self.run_installer("--check", "--pool-parent", "app.slice", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(str(unit), result.stdout)
        saved.write_text('{"ram_mib": 16084}')
        self.assertEqual(self.run_installer(check=False).returncode, 2)

    def test_deduplicates_same_claude_directory(self) -> None:
        result = subprocess.run(
            [sys.executable, str(self.package / "install.py"), "--claude-dir", str(self.home / ".claude")],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        document = self.document(self.home / ".claude/settings.json")
        matching = [g for g in document["hooks"]["PreToolUse"] if g.get("matcher") == "Bash" and any(h.get("command", "").endswith("guard.py\"") for h in g["hooks"])]
        self.assertEqual(len(matching), 1)

    def test_invalid_pool_parent_and_conflicting_service_abort(self) -> None:
        for value in ("../escape", "user.slice", "app-a.slice/b.slice", "app-b..slice"):
            self.assertEqual(self.run_installer("--pool-parent", value, check=False).returncode, 2)
        self.env["XDG_CONFIG_HOME"] = str(self.home / ".config")
        unit = self.home / ".config/systemd/user/app-heavy_run.slice"
        unit.parent.mkdir(parents=True)
        unit.write_text("owned elsewhere")
        self.assertEqual(self.run_installer("--pool-parent", "app.slice", check=False).returncode, 2)
        self.assertEqual(unit.read_text(), "owned elsewhere")
        self.assertFalse((self.home / ".local/bin/medium-run").exists())

    def test_invalid_config_aborts_before_any_write(self) -> None:
        (self.extra / "settings.json").parent.mkdir(parents=True)
        (self.extra / "settings.json").write_text("not json")
        result = self.run_installer(check=False)
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.home / ".local/bin/heavy-run").exists())
        self.assertNotIn("heavy-run", (self.home / ".codex/hooks.json").read_text())

    def test_follows_symlinked_settings_file(self) -> None:
        actual = self.home / "actual-settings.json"
        actual.write_text("{}")
        link = self.extra / "settings.json"
        link.parent.mkdir(parents=True)
        link.symlink_to(actual)
        self.run_installer()
        self.assertTrue(link.is_symlink())
        self.assertIn("PreToolUse", self.document(actual)["hooks"])

    def test_normalizes_an_old_nonstandalone_registration(self) -> None:
        command = '/usr/bin/python3 -I "$HOME/.local/libexec/heavy-run/guard.py"'
        codex = self.home / ".codex/hooks.json"
        codex.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": command, "timeout": 1},
            {"type": "command", "command": "keep"},
        ]}]}}))
        self.run_installer()
        groups = self.document(codex)["hooks"]["PreToolUse"]
        matches = [hook for group in groups for hook in group["hooks"] if hook.get("command") == command]
        self.assertEqual(matches, [{"type": "command", "command": command, "timeout": 5}])
        self.assertTrue(any(hook.get("command") == "keep" for group in groups for hook in group["hooks"]))


if __name__ == "__main__":
    unittest.main()
