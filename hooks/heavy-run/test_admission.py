"""Regression cases for shared cgroup admission. No live systemd changes."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import admission
import run_profiles as run
import sizing
from admission import GIB, HIGH, MAX, MIB, Usage


class AdmissionTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pool = self.root / "pool"
        self.pool.mkdir()
        self.locks = self.root / "heavy-run"
        self.locks.mkdir()
        self.heavy = run.PROFILES["2xlarge-run"]
        self.medium = run.PROFILES["medium-run"]

    def test_reference_unit_matches_existing_installs(self) -> None:
        # The installer compares these bytes and refuses any other unit.
        self.assertEqual(admission.unit_text(sizing.derive(sizing.REFERENCE)), (
            "[Unit]\nDescription=Shared memory limit for bounded shell jobs\n\n[Slice]\nMemoryAccounting=yes\n"
            "MemoryHigh=34G\nMemoryMax=38G\nMemorySwapMax=0\n"))

    def test_observed_snapshot_admits_a_second_heavy_and_medium(self) -> None:
        usage = Usage(4258336768, 0, 0, MAX, 32 * GIB, 0)
        self.assertFalse(usage.reason(24 * GIB))
        self.assertFalse(usage.reason(4 * GIB))
        self.assertEqual((self.heavy.slots, self.medium.slots), (2, 4))
        self.assertEqual(self.heavy.units[1], "heavy-job-2.scope")
        self.assertEqual(self.medium.units[3], "medium-job-4.scope")

    def test_boundaries_host_pressure_and_old_scopes(self) -> None:
        request = 4 * GIB
        u = Usage(HIGH - request, 0, 0, 48 * GIB, request, 0)
        self.assertEqual(u.reason(request), "")
        self.assertIn("threshold", Usage(HIGH - request, 1, 0, MAX, MAX, 0).reason(request))
        self.assertIn("headroom", u.reason(request + 1))
        self.assertIn("pressure", Usage(0, 0, 0, 0, MAX, 5).reason(request))
        self.assertIn("legacy", Usage(0, 0, GIB, MAX, MAX, 0).reason(request))
        self.assertIn("threshold", Usage(0, 0, 32 * GIB, 32 * GIB, MAX, 0).reason(request))

    def test_early_job_and_invisible_lock_count_once(self) -> None:
        unit = "heavy-job.scope"
        (self.pool / unit).mkdir()
        (self.pool / unit / "memory.current").write_text(str(GIB))
        (self.pool / "memory.current").write_text(str(2 * GIB))
        stamp = self.locks / f"{unit}.lock"
        stamp.write_text(str(time.monotonic()))
        with patch.object(admission, "headroom", return_value=admission.Headroom(MAX, 0)):
            fresh = admission.sample(self.pool, {unit, "medium-job.scope"}, run.UNIT_MIB, self.locks, {unit})
            self.assertEqual((fresh.current, fresh.pending, fresh.outside), (2*GIB, 23*GIB, 4*GIB))
            self.assertEqual((fresh.room, fresh.outside_current), (MAX-4*GIB, 4*GIB))
            self.assertIn("headroom", fresh.reason(12*GIB))
            self.assertTrue(fresh.reason(24 * GIB))
            stamp.write_text(str(time.monotonic() - 10))
            stable = admission.sample(self.pool, {unit}, run.UNIT_MIB, self.locks, {unit})
            self.assertEqual(stable.pending, 0)
            self.assertFalse(stable.reason(24 * GIB))

    def legacy_scope(self, unit: str, limit: int, current: int) -> str:
        scope = self.root / "app.slice" / unit
        scope.mkdir(parents=True, exist_ok=True)
        (scope / "memory.max").write_text(str(limit))
        (scope / "memory.swap.max").write_text("0")
        return (f"Id={unit}\nActiveState=active\nControlGroup=/app.slice/{unit}\n"
                f"MemoryMax={limit}\nMemoryCurrent={current}\n")

    def test_verified_live_limits_release_capacity_without_reprofiling(self) -> None:
        busy = {"heavy-job.scope", "large-job.scope", "medium-job.scope"}
        (self.pool / "memory.current").write_text(str(GIB))
        output = "\n".join((
            self.legacy_scope("heavy-job.scope", 24*GIB, 3*GIB),
            self.legacy_scope("large-job.scope", 4*GIB, GIB),
            self.legacy_scope("medium-job.scope", 512*MIB, 94*MIB),
        ))
        result = subprocess.CompletedProcess([], 0, output)
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "headroom", return_value=admission.Headroom(MAX, 0)), \
                patch.object(admission.subprocess, "run", return_value=result):
            view = admission.sample(self.pool, busy, run.UNIT_MIB, self.locks, busy)
            self.assertTrue(view.bridge)
            self.assertEqual(MAX - view.outside, 9728*MIB)
            self.assertEqual(view.outside_current, 4*GIB + 94*MIB)
            self.assertFalse(view.reason(8*GIB))
            self.assertTrue(view.reason(9*GIB))
            # The original medium job exits and its name is reused at full size.
            result.stdout = self.legacy_scope("medium-job.scope", 4*GIB, 10*MIB)
            active = {"medium-job.scope"}
            later = admission.sample(self.pool, active, run.UNIT_MIB, self.locks, active)
            self.assertEqual(later.outside, 4*GIB)
            self.assertEqual(run.PROFILES["large-run"].limit, "8G")
            self.assertEqual(run.PROFILES["medium-run"].limit, "4G")

    def test_never_lend_on_stale_or_unverified_reduction(self) -> None:
        unit = "medium-job.scope"
        caps = {unit: 4*GIB}
        output = self.legacy_scope(unit, 512*MIB, 90*MIB)
        result = subprocess.CompletedProcess([], 0, output)
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission.subprocess, "run", return_value=result):
            self.assertEqual(admission.legacy_memory(caps), (512*MIB, 90*MIB))
            for value in ("", output.replace("=active", "=inactive"),
                          output.replace("app.slice", "missing"), output.replace("/app.slice/", "/../"),
                          output.replace(str(90*MIB), str(600*MIB)),
                          output.replace(str(512*MIB), str(256*MIB))):
                result.stdout = value
                self.assertEqual(admission.legacy_memory(caps)[0], 4*GIB)
            result.stdout = output
            (self.root/"app.slice"/unit/"memory.swap.max").write_text("max")
            self.assertEqual(admission.legacy_memory(caps)[0], 4*GIB)
            result.returncode = 1
            self.assertEqual(admission.legacy_memory(caps), (4*GIB, 4*GIB))

    def test_remaining_server_releases_only_its_verified_reduction(self) -> None:
        unit = "medium-job.scope"
        (self.pool / "memory.current").write_text(str(8*GIB))
        output = self.legacy_scope(unit, 512*MIB, 94*MIB)
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "headroom", return_value=admission.Headroom(MAX, 0)), \
                patch.object(admission.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)), \
                patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={unit}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "bridge_limit", return_value=True) as limit, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.heavy, 0), ("heavy-job.scope", "--slice=pool-drain.slice"))
            limit.assert_called_once_with(admission.bridge_path(self.pool), MAX - 512*MIB)

    def test_wrong_memory_controller_values_never_enable_pool(self) -> None:
        for key, wanted in (("memory.high", HIGH), ("memory.max", MAX), ("memory.swap.max", 0),
                            ("memory.oom.group", 0)):
            (self.pool / key).write_text(str(wanted))
        admission.verify(self.pool)
        for path in self.pool.iterdir():
            saved = path.read_text()
            path.write_text("max")
            with self.assertRaises(ValueError):
                admission.verify(self.pool)
            path.write_text(saved)

    def test_child_of_stricter_slice_stays_there(self) -> None:
        with patch.object(admission, "CGROUP", self.root):
            path = admission.pool_path(admission.pool_name("app-t3code-agents.slice"))
            env = path.parent / "app-t3code-agents-example.slice"
            env.mkdir(parents=True)
            caller = "/" + str(env.relative_to(self.root)) + "/worker.scope"
            for key in ("memory.max", "memory.high", "memory.swap.max"):
                (env / key).write_text("max")
            self.assertTrue(admission.compatible(path, caller))
            (env / "memory.max").write_text(str(4 * GIB))
            self.assertFalse(admission.compatible(path, caller))
            self.assertFalse(admission.compatible(path, "/../worker.scope"))
            self.assertFalse(admission.compatible(path, "/" + str(path.relative_to(self.root)) + "/job.scope"))

    def test_headroom_uses_lowest_finite_ancestor(self) -> None:
        parent = self.root / "ancestor"
        pool = parent / "pool"
        pool.mkdir(parents=True)
        (parent / "memory.high").write_text(str(12*GIB))
        (parent / "memory.max").write_text(str(14*GIB))
        (parent / "memory.current").write_text(str(11*GIB))
        with patch.object(admission, "CGROUP", self.root), patch.object(admission, "pressure", return_value=1):
            limits = admission.headroom(pool)
        self.assertLessEqual(limits.room, GIB)
        self.assertEqual(limits.psi, 1)

    def cache_stats(self, group: Path) -> Path:
        (group / "memory.min").write_text("0")
        (group / "memory.low").write_text("0")
        return group / "memory.stat"

    def test_cache_bound_user_group_can_start_reviewed_or_unknown_job(self) -> None:
        parent = self.root / "user"
        pool = parent / "pool"
        pool.mkdir(parents=True)
        (pool / "memory.current").write_text(str(6067 * MIB))
        (parent / "memory.high").write_text(str(56 * GIB))
        (parent / "memory.max").write_text(str(64 * GIB))
        (parent / "memory.current").write_text(str(56 * GIB - 610 * MIB))
        stats = self.cache_stats(parent)
        (parent / "memory.low").write_text(str(2 * GIB))
        stats.write_text(f"file {46*GIB}\ninactive_file {44*GIB}\nshmem 0\nfile_dirty 0\nfile_writeback 0\n")

        def check() -> Usage:
            return admission.sample(pool, set(), run.UNIT_MIB, self.locks, set())

        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "host_room", return_value=57250 * MIB) as host, \
                patch.object(admission, "pressure", return_value=0.0) as psi:
            view = check()
            self.assertEqual(view.room, 610 * MIB + 42 * GIB)
            self.assertEqual(view.start_charge(24 * GIB), 16 * GIB)
            self.assertFalse(view.reason(24 * GIB))
            self.assertFalse(view.reason(8 * GIB))
            self.assertIsNotNone(view.limits)
            assert view.limits
            self.assertEqual(view.limits.hard, 8802 * MIB)
            self.assertEqual(view.limits.hard_credit, 42 * GIB)
            host.return_value = 24 * GIB - 1
            self.assertIn("headroom", check().reason(24 * GIB))
            host.return_value = 57250 * MIB
            psi.return_value = 1.0
            self.assertEqual(check().room, 8802 * MIB)  # Raw max still binds at 1% PSI.
            self.assertIn("headroom", check().reason(24 * GIB))
            psi.return_value = 0.0
            (parent / "memory.max").write_text(str(60 * GIB - 611 * MIB))
            self.assertIn("headroom", check().reason(8 * GIB))
            (parent / "memory.max").write_text(str(64 * GIB))
            stats.unlink()
            self.assertEqual(check().room, 610 * MIB)

    def test_pool_uses_only_its_own_cache_and_keeps_the_full_job_limit(self) -> None:
        (self.pool / "memory.current").write_text(str(24 * GIB))
        stats = self.cache_stats(self.pool)
        stats.write_text(f"file {12*GIB}\ninactive_file {12*GIB}\nshmem 0\nfile_dirty 0\nfile_writeback 0\n")
        with patch.object(admission, "headroom", return_value=admission.Headroom(MAX, 0)) as limits:
            def check() -> Usage:
                return admission.sample(self.pool, set(), run.UNIT_MIB, self.locks, set())

            self.assertEqual(check().pool_credit, 10 * GIB)
            self.assertFalse(check().reason(24 * GIB))
            unit = "medium-job.scope"
            def busy(active: set[str]) -> Usage:
                return admission.sample(self.pool, {unit}, run.UNIT_MIB, self.locks, active)
            self.assertEqual(busy(set()).pool_credit, 0)
            with patch.object(admission, "legacy_memory", return_value=(4 * GIB, GIB)):
                self.assertEqual(busy({unit}).pool_credit, 0)
            (self.pool / unit).mkdir()
            (self.pool / unit / "memory.current").write_text("0")
            (self.locks / f"{unit}.lock").write_text(str(time.monotonic()))
            self.assertEqual(busy({unit}).pool_credit, 0)
            (self.pool / "memory.current").write_text(str(24 * GIB + 1))
            self.assertIn("38 GiB", check().reason(24 * GIB))
            (self.pool / "memory.current").write_text(str(HIGH))
            self.assertIn("threshold", check().reason(GIB))
            (self.pool / "memory.current").write_text(str(24 * GIB))
            limits.return_value = admission.Headroom(MAX, 1)
            self.assertEqual(check().pool_credit, 9 * GIB)
            self.assertIn("38 GiB", check().reason(24 * GIB))
            limits.return_value = admission.Headroom(MAX, 0)
            stats.unlink()
            self.assertIn("38 GiB", check().reason(24 * GIB))

    def test_history_cache_is_eligible_with_or_without_a_running_job(self) -> None:
        (self.pool / "memory.current").write_text(str(21837 * MIB))
        self.cache_stats(self.pool).write_text(
            "file 15739600896\ninactive_file 15145799680\nfile_dirty 0\nfile_writeback 0\n"
            "shmem 52658176\nslab_reclaimable 7146278880\n")
        with patch.object(admission, "headroom", return_value=admission.Headroom(MAX, 0)) as limits:
            def check() -> Usage:
                return admission.sample(self.pool, set(), run.UNIT_MIB, self.locks, set())

            self.assertEqual(check().pool_credit, 15145799680 - 2 * GIB)
            self.assertFalse(check().reason(24 * GIB))
            unit = "medium-job.scope"
            (self.pool / unit).mkdir()
            (self.pool / unit / "memory.current").write_text("0")
            (self.locks / f"{unit}.lock").write_text(str(time.monotonic() - 10))
            busy = admission.sample(self.pool, {unit}, run.UNIT_MIB, self.locks, {unit})
            self.assertEqual(busy.pool_credit, check().pool_credit)
            self.assertFalse(busy.reason(24 * GIB))
            for psi, credit, allowed in ((1, 15145799680 * 3 // 4, True),
                                         (3, 15145799680 // 2, False), (5, 0, False)):
                limits.return_value = admission.Headroom(MAX, psi)
                self.assertEqual(check().pool_credit, credit)
                self.assertEqual(not check().reason(24 * GIB), allowed)

    def test_credit_monotone_across_psi_and_cache_sizes(self) -> None:
        stat = self.cache_stats(self.pool)
        for clean in (0, 1, 3, GIB, 4 * GIB, 8 * GIB - 1, 8 * GIB, 8 * GIB + 1, 40 * GIB):
            stat.write_text(f"file {clean}\ninactive_file {clean}\nshmem 0\nfile_dirty 0\nfile_writeback 0\n")
            calm = max(clean * 3 // 4, clean - 2 * GIB)
            expected = [calm, calm, clean * 3 // 4, clean * 3 // 4, clean // 2, clean // 2, 0]
            actual = [admission.cache_credit(self.pool, clean, psi) for psi in (0, 0.99, 1, 2.99, 3, 4.99, 5)]
            with self.subTest(clean=clean):
                self.assertEqual(actual, expected)
                self.assertEqual(actual, sorted(actual, reverse=True))

    def test_pool_keeps_pending_and_external_reservations_at_all_pressures(self) -> None:
        (self.pool / "memory.current").write_text(str(26 * GIB))
        self.cache_stats(self.pool).write_text(
            f"file {18*GIB}\ninactive_file {18*GIB}\nshmem 0\nfile_dirty 0\nfile_writeback 0\n")
        unit = "medium-job.scope"
        (self.pool / unit).mkdir()
        (self.pool / unit / "memory.current").write_text(str(GIB))
        (self.locks / f"{unit}.lock").write_text(str(time.monotonic()))
        for psi in (0, 1, 3, 5):
            with self.subTest(psi=psi), patch.object(admission, "headroom", return_value=admission.Headroom(MAX, psi)), \
                    patch.object(admission, "legacy_memory", side_effect=[(0, 0), (8 * GIB, GIB)]):
                for name in (unit, "large-job.scope"):
                    usage = admission.sample(self.pool, {name}, run.UNIT_MIB, self.locks, {name})
                    self.assertEqual(usage.pool_credit, 0)
                    self.assertTrue(usage.reason(24 * GIB))

    def test_nested_hard_margins_never_borrow_another_groups_cache(self) -> None:
        top = self.root / "user"
        child = top / "app"
        pool = child / "pool"
        pool.mkdir(parents=True)
        for path, margin, cache in ((top, 8, 44), (child, 10, 2)):
            (path / "memory.current").write_text(str(48 * GIB))
            (path / "memory.high").write_text("max")
            (path / "memory.max").write_text(str((48 + margin) * GIB))
            self.cache_stats(path).write_text(f"file {cache*GIB}\ninactive_file {cache*GIB}\n"
                                              "shmem 0\nfile_dirty 0\nfile_writeback 0\n")
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "host_room", return_value=40 * GIB), \
                patch.object(admission, "pressure", return_value=0.0):
            limits = admission.headroom(pool)
            self.assertEqual((limits.hard, limits.room), (8 * GIB, 11 * GIB + 512 * MIB))
            self.assertFalse(limits.peak_safe)
            (child / "memory.stat").unlink()
            self.assertEqual(admission.headroom(pool).room, 10 * GIB)

    def test_idle_cache_and_guarded_heavy_start(self) -> None:
        parent = self.root / "user.slice"
        pool = parent / "pool"
        pool.mkdir(parents=True)
        (pool / "memory.current").write_text("6292459520")
        (parent / "memory.high").write_text(str(56 * GIB))
        (parent / "memory.max").write_text(str(64 * GIB))
        (parent / "memory.current").write_text("49483001856")
        stats = self.cache_stats(parent)
        stats.write_text("inactive_file 23651782656\nfile 29191098368\nshmem 4061843456\n"
                         "file_dirty 4718592\nfile_writeback 0\nslab_reclaimable 7107420976\n")

        def check() -> Usage:
            return admission.sample(pool, set(), run.UNIT_MIB, self.locks, set())

        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "host_room", return_value=37 * GIB) as host, \
                patch.object(admission, "pressure", return_value=0.0) as psi:
            view = check()
            credit = 23651782656 - 4718592 - 2 * GIB
            self.assertEqual(view.room, 56 * GIB - 49483001856 + credit)
            self.assertEqual(view.start_charge(24 * GIB), 16 * GIB)
            self.assertFalse(view.reason(24 * GIB))
            self.assertEqual(view.start_charge(8 * GIB), 8 * GIB)
            with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                    patch.object(run, "running_units", return_value=set()), \
                    patch.object(admission, "open_pool", return_value=pool), \
                    patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
                self.assertEqual(run.reserve(self.heavy, 0)[0], self.heavy.units[0])
                data = json.loads((self.locks / "admissions.jsonl").read_text())
                self.assertEqual(data["prior_block"], "host or ancestor headroom")
                self.assertEqual(data["start_bytes"], 16 * GIB)
                self.assertEqual(data["memory"]["limits"]["credit"], credit)
                self.assertEqual(data["memory"]["limits"]["hard_credit"], credit)
                self.assertTrue(data["over_raw_max"])
                self.assertFalse(data["used_pool_cache"])
            host.return_value = 24 * GIB - 1
            self.assertIn("headroom", check().reason(24 * GIB))
            host.return_value = 37 * GIB
            psi.side_effect = lambda path: 1.0 if path == parent / "memory.pressure" else 0.0
            self.assertEqual(check().room, 64 * GIB - 49483001856)
            # Hard margin is below the moderate start charge even with ample cache.
            self.assertEqual(check().start_charge(24 * GIB), 20 * GIB)
            self.assertIn("headroom", check().reason(24 * GIB))
            psi.side_effect = None
            psi.return_value = 5.0
            self.assertEqual(check().reason(GIB), "memory pressure")
            psi.return_value = 0.0
            (parent / "memory.max").write_text(str(62 * GIB))
            self.assertFalse(check().reason(24 * GIB))
            (parent / "memory.max").write_text(str(50 * GIB))
            self.assertLess(check().room, 16 * GIB)
            self.assertIn("headroom", check().reason(24 * GIB))
            (parent / "memory.max").write_text(str(64 * GIB))
            (parent / "memory.current").write_text(str(56 * GIB))
            self.assertEqual(check().room, 0)
            (parent / "memory.current").write_text(str(46 * GIB))
            stats.write_text("invalid")
            self.assertEqual(check().room, 10 * GIB)
            self.assertIn("headroom", check().reason(24 * GIB))

    def test_nested_credits_never_stack_or_ignore_pressure(self) -> None:
        top = self.root / "user"
        child = top / "agents"
        pool = child / "pool"
        pool.mkdir(parents=True)
        for parent, margin, cache in ((top, 10, 20), (child, 13, 4)):
            (parent / "memory.high").write_text(str((32 + margin) * GIB))
            (parent / "memory.max").write_text(str(64 * GIB))
            (parent / "memory.current").write_text(str(32 * GIB))
            self.cache_stats(parent).write_text(f"file {cache*GIB}\ninactive_file {cache*GIB}\n"
                                                "file_writeback 0\nfile_dirty 0\nshmem 0\n")
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "host_room", return_value=40 * GIB), \
                patch.object(admission, "pressure", return_value=0.0) as psi:
            self.assertEqual(admission.headroom(pool).room, 16 * GIB)
            psi.side_effect = lambda path: 1 if path == top / "memory.pressure" else 0
            self.assertEqual(admission.headroom(pool).room, 16 * GIB)
            psi.side_effect = lambda path: 3 if path == top / "memory.pressure" else 0
            self.assertEqual(admission.headroom(pool).room, 15 * GIB)

    def test_pressure_bands_replay_idle_24g_refusal(self) -> None:
        # No running jobs, 3,532 MiB pool charge and 22,953 MiB high margin.
        parent = self.root / "user"
        pool = parent / "pool"
        pool.mkdir(parents=True)
        (pool / "memory.current").write_text(str(3532 * MIB))
        (parent / "memory.high").write_text(str(56 * GIB))
        (parent / "memory.max").write_text(str(64 * GIB))
        (parent / "memory.current").write_text(str(56 * GIB - 22953 * MIB))
        self.cache_stats(parent).write_text(f"file {20*GIB}\ninactive_file {20*GIB}\n"
                                            "shmem 0\nfile_dirty 0\nfile_writeback 0\n")
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "host_room", return_value=39 * GIB), \
                patch.object(admission, "pressure") as pressure:
            for psi, start, credit, blocked in (
                (0.99, 16, 18, ""), (1.0, 20, 15, ""), (1.27, 20, 15, ""), (2.99, 20, 15, ""),
                (3.0, 24, 10, ""), (4.99, 24, 10, ""),
                (5.0, 24, 0, "memory pressure"),
            ):
                with self.subTest(psi=psi):
                    pressure.side_effect = lambda path, value=psi: value if path == parent / "memory.pressure" else 0.0
                    view = admission.sample(pool, set(), run.UNIT_MIB, self.locks, set())
                    self.assertEqual(view.start_charge(24 * GIB), start * GIB)
                    assert view.limits
                    self.assertEqual(view.limits.credit, credit * GIB)
                    self.assertEqual(view.limits.hard_credit, credit * GIB if psi < 1 else 0)
                    self.assertEqual(view.room, min(39 * GIB, 22953 * MIB + credit * GIB,
                                                    64 * GIB if psi < 1 else 22953 * MIB + 8 * GIB))
                    self.assertEqual(view.reason(24 * GIB), blocked)
                    self.assertEqual(view.start_charge(16 * GIB), 16 * GIB)
                    if psi == 1.27:
                        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                                patch.object(run, "running_units", return_value=set()), \
                                patch.object(admission, "open_pool", return_value=pool), \
                                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
                            self.assertEqual(run.reserve(self.heavy, 0)[0], self.heavy.units[0])
                            data = json.loads((self.locks / "admissions.jsonl").read_text())
                            self.assertEqual(data["policy"], "cache-tiers-v3")
                            self.assertEqual(data["start_bytes"], 20 * GIB)
                            self.assertEqual(data["prior_block"], "host or ancestor headroom")

    def test_moderate_pressure_still_requires_room_for_peak(self) -> None:
        parent = self.root / "user"
        pool = parent / "pool"
        pool.mkdir(parents=True)
        (parent / "memory.current").write_text(str(32 * GIB))
        (parent / "memory.high").write_text(str(50 * GIB))
        (parent / "memory.max").write_text(str(54 * GIB))
        self.cache_stats(parent).write_text(f"file {12*GIB}\ninactive_file {12*GIB}\n"
                                            f"shmem 0\nfile_dirty {2*GIB}\nfile_writeback {2*GIB}\n")

        def check(current: int = 0, pending: int = 0, outside: int = 0) -> Usage:
            limits = admission.headroom(pool)
            return Usage(current, pending, outside, 0, limits.room, limits.psi, limits=limits)

        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "host_room", return_value=24 * GIB) as host, \
                patch.object(admission, "pressure", return_value=2.0):
            self.assertEqual(check().room, 22 * GIB)
            self.assertFalse(check(14 * GIB).reason(24 * GIB))
            self.assertIn("38 GiB", check(14 * GIB + 1).reason(24 * GIB))
            self.assertIn("headroom", check(pending=1).reason(24 * GIB))
            self.assertIn("headroom", check(outside=1).reason(24 * GIB))
            host.return_value -= 1
            self.assertIn("headroom", check().reason(24 * GIB))
            host.return_value += 1
            (parent / "memory.high").write_text("max")
            self.assertEqual(check().room, 22 * GIB)
            self.assertEqual(check().start_charge(24 * GIB), 20 * GIB)
            (parent / "memory.max").write_text(str(54 * GIB - 1))
            (parent / "memory.low").write_text(str(6 * GIB))
            self.assertEqual(check().start_charge(24 * GIB), 24 * GIB)
            self.assertIn("headroom", check().reason(24 * GIB))

    def test_unavailable_sample_does_not_bypass_pool(self) -> None:
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                patch.object(run, "running_units", return_value=set()), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", side_effect=ValueError("invalid pressure")):
            self.assertEqual(run.reserve(self.heavy, 0), (None, "memory sample unavailable"))

    def test_credit_excludes_dirty_shmem_and_slab(self) -> None:
        path = self.cache_stats(self.root)
        path.write_text(f"inactive_file {12*GIB}\nfile {18*GIB}\nshmem {8*GIB}\n"
                        f"file_dirty {GIB}\nfile_writeback {GIB}\nslab_reclaimable {9*GIB}\n")
        self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 0), 6 * GIB)
        self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 1), 6 * GIB)
        self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 3), 4 * GIB)
        for field in ("memory.low", "memory.min"):
            (self.root / field).write_text(str(7 * GIB))
            self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 0), GIB)
            (self.root / field).unlink()
            self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 0), 0)
            (self.root / field).write_text("0")
        path.write_text(f"inactive_file {8*GIB}\nfile {8*GIB}\nshmem {8*GIB}\nfile_dirty 0\nfile_writeback 0\n")
        self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 0), 0)
        for bad in ("", "file -1", "inactive_file 99999999\n", "invalid 4 4"):
            path.write_text(bad)
            self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 0), 0)
            self.assertEqual(admission.cache_credit(self.root, 32 * GIB, 2), 0)

    def test_startup_keeps_peak_guard_and_other_reservations(self) -> None:
        limits = admission.Headroom(40 * GIB, 0)
        for current, pending, outside, allowed in ((14*GIB, 0, 0, True), (14*GIB+1, 0, 0, False),
                                                    (10*GIB, GIB, 0, False), (11*GIB, 0, GIB, False)):
            usage = Usage(current, pending, outside, MAX, limits.room, 0, limits=limits)
            self.assertEqual(not usage.reason(24*GIB), allowed)
            if outside or pending:
                self.assertEqual(usage.start_charge(24*GIB), 24*GIB)

    def test_old_limits_reserved_while_smaller_jobs_can_fill_remaining_space(self) -> None:
        original = Usage(0, 0, MAX, MAX, MAX, 0, 4*GIB, True)
        self.assertIn("legacy", original.reason(256*MIB))
        freed = Usage(0, 0, 36*GIB, 36*GIB, MAX, 0, 4*GIB, True)
        self.assertFalse(freed.reason(GIB))
        self.assertTrue(freed.reason(4*GIB))
        # The child is capped at 14 GiB while one old 24 GiB job remains.
        mixed = Usage(2*GIB, 0, 24*GIB, 36*GIB, MAX, 0, 4*GIB, True)
        self.assertFalse(mixed.reason(8*GIB))
        self.assertTrue(mixed.reason(16*GIB))

    def test_never_lower_live_bridge_limit_and_verify_changes(self) -> None:
        path = admission.bridge_path(self.pool)
        path.mkdir()
        maximum = path / "memory.max"
        maximum.write_text(str(14*GIB))
        (path / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        with patch.object(admission, "control") as ctl:
            self.assertFalse(admission.bridge_limit(path, 8*GIB))
            self.assertTrue(admission.bridge_limit(path, 14*GIB))
            ctl.assert_not_called()
            self.assertFalse(admission.bridge_limit(path, 16*GIB))
            ctl.assert_called_once_with("set-property", "--runtime", path.name, f"MemoryMax={16*GIB}")

    def test_final_legacy_exit_releases_child_capacity_and_routes_to_parent(self) -> None:
        child = admission.bridge_path(self.pool)
        child.mkdir()
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"medium-job.scope"}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=Usage(GIB, 0, 0, 4*GIB, MAX, 0)), \
                patch.object(admission, "bridge_limit", return_value=True) as limit, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.medium, 0), ("medium-job-2.scope", "--slice=pool"))
            limit.assert_called_once_with(child, MAX)

    def test_bridge_cannot_lend_until_kernel_cap_is_verified(self) -> None:
        view = Usage(2*GIB, 0, 24*GIB, 36*GIB, MAX, 0, 4*GIB, True)
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"heavy-job.scope","large-job.scope","medium-job.scope"}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=view), \
                patch.object(admission, "bridge_limit", return_value=False) as limit, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertIsNone(run.reserve(self.medium, 0)[0])
            limit.side_effect = OSError("manager unavailable")
            self.assertIsNone(run.reserve(self.medium, 0)[0])
            self.assertEqual(run.reserve(run.PROFILES["small-run"], 0)[1], "--slice=pool")
            limit.side_effect = None
            limit.return_value = True
            self.assertEqual(run.reserve(self.medium, 0), ("medium-job-2.scope", "--slice=pool-drain.slice"))

    def test_second_heavy_uses_pool_and_holds_distinct_slot(self) -> None:
        fds: list[int] = []
        real_dup = os.dup

        def retain(fd: int) -> int:
            new = real_dup(fd)
            fds.append(new)
            return new

        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"heavy-job.scope"}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=Usage(GIB, 0, 0, 24*GIB, MAX, 0)), \
                patch.object(os, "dup", side_effect=retain):
            try:
                self.assertEqual(run.reserve(self.heavy, 0), ("heavy-job-2.scope", "--slice=pool"))
                self.assertIsNone(run.reserve(self.heavy, 0)[0])
            finally:
                for fd in fds:
                    os.close(fd)

    def test_stagger_only_overlapping_heavy_grants(self) -> None:
        (self.pool / "memory.events").write_text("high 0\noom_kill 0\n")
        unit = self.heavy.units[1]
        stamp = self.locks / f"{unit}.lock"
        stamp.write_text("97.0")
        view = Usage(GIB, 0, 0, 24*GIB, MAX, 0)
        busy = {unit}
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                patch.object(run, "running_units", return_value=busy), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=view) as sample, \
                patch.object(time, "monotonic", return_value=100.0) as clock, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            blocked, detail = run.reserve(self.heavy, 0)
            self.assertIsNone(blocked)
            self.assertIn("2xlarge start spacing", detail)
            self.assertEqual(stamp.read_text(), "97.0")
            self.assertIn("2xlarge_spacing=5s", run.reserve(self.medium, 0, True)[1])
            self.assertEqual(run.reserve(self.medium, 0)[0], "medium-job.scope")
            busy.clear()
            self.assertEqual(run.reserve(self.heavy, 0)[0], "heavy-job.scope")
            busy.add(unit)
            clock.return_value = 102.0
            self.assertEqual(run.reserve(self.heavy, 0)[0], "heavy-job.scope")
            clock.return_value = 103.0
            stamp.write_text("102.0")
            sample.return_value = Usage(HIGH, 0, 0, 24*GIB, MAX, 0)
            self.assertIn("threshold", run.reserve(self.heavy, 0)[1])
            busy.add("heavy-job.scope")
            self.assertIn("슬롯", run.reserve(self.heavy, 0)[1])

    def test_spacing_sleep_releases_locks_and_obeys_original_deadline(self) -> None:
        unit = self.heavy.units[0]
        (self.locks / f"{unit}.lock").write_text("97.25")
        now = 100.0

        def advance(seconds: float) -> None:
            nonlocal now
            for name in ("admission", "heavy-job-2.scope", "medium-job.scope"):
                with (self.locks / f"{name}.lock").open("a") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            now += seconds

        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                patch.object(run, "running_units", return_value=set()), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=Usage(GIB, 0, 0, 24*GIB, MAX, 0)), \
                patch.object(time, "monotonic", side_effect=lambda: now), \
                patch.object(time, "sleep", side_effect=advance), \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"), \
                (self.locks / f"{unit}.lock").open("rb") as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)
            self.assertIsNone(run.reserve(self.heavy, 1)[0])
            self.assertAlmostEqual(now, 101.0)
            self.assertEqual(run.reserve(self.heavy, 10)[0], "heavy-job-2.scope")
            self.assertAlmostEqual(now, 102.25)
        denied, admitted = map(json.loads, (self.locks / "admissions.jsonl").read_text().splitlines())
        self.assertEqual(denied["spacing_sleep_ms"], 1000)
        self.assertEqual(admitted["spacing_sleep_ms"], 1250)
        self.assertEqual(admitted["sleep_ms"], 1250)
        self.assertEqual(admitted["first_block"], "2xlarge start spacing")

    def test_capacity_first_then_spacing_until_early_exit(self) -> None:
        unit = self.heavy.units[0]
        (self.locks / f"{unit}.lock").write_text("100")
        (self.pool / unit).mkdir()
        (self.pool / unit / "memory.current").write_text(str(GIB))
        (self.pool / "memory.current").write_text(str(GIB))
        now = 101.95
        busy = {unit}

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds
            if now > 102.1:
                busy.clear()

        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                patch.object(run, "running_units", return_value=busy), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "headroom", return_value=admission.Headroom(64 * GIB, 0)), \
                patch.object(time, "monotonic", side_effect=lambda: now), \
                patch.object(time, "sleep", side_effect=advance), \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.heavy, 10)[0], unit)
        event = json.loads((self.locks / "admissions.jsonl").read_text())
        self.assertIn("threshold", event["first_block"])
        self.assertEqual((event["sleep_ms"], event["spacing_sleep_ms"]), (300, 200))
        self.assertEqual(event["spacing_seconds"], 5)

    def test_spacing_setting_is_bounded_private_and_optional(self) -> None:
        path = self.root / ".config/heavy-run/2xlarge-start-seconds"
        path.parent.mkdir(parents=True)
        with patch.dict(os.environ, HOME=str(self.root)):
            self.assertEqual(run.heavy_spacing(), 5)
            path.touch(mode=0o600)
            for value in ("0", "6", "bad", "9" * 80):
                path.write_text(value)
                self.assertEqual(run.heavy_spacing(), 5)
            path.write_text("3\n")
            path.chmod(0o600)
            self.assertEqual(run.heavy_spacing(), 3)
            path.chmod(0o666)
            self.assertEqual(run.heavy_spacing(), 5)
            path.rename(self.root / "other")
            (self.root / "other").chmod(0o600)
            path.symlink_to(self.root / "other")
            self.assertEqual(run.heavy_spacing(), 5)

    def test_wait_does_not_block_other_profiles_or_execute(self) -> None:
        def check_free(_: float) -> None:
            for name in ("admission", "heavy-job.scope", "medium-job.scope"):
                with (self.locks / f"{name}.lock").open("a") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", side_effect=[{"heavy-job.scope"}, set()]), \
                patch.object(admission, "open_pool", return_value=None), \
                patch.object(run.time, "sleep", side_effect=check_free) as wait, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.heavy, 1), ("heavy-job.scope", "--slice-inherit"))
            wait.assert_called_once()
        event = json.loads((self.locks / "admissions.jsonl").read_text())
        self.assertEqual(event["retries"], 1)
        self.assertIn("슬롯", event["first_block"])
        self.assertGreaterEqual(event["sleep_ms"], 0)

    def test_pool_verification_failure_does_not_launch_in_inherited_slice(self) -> None:
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"heavy-job.scope"}), \
                patch.object(admission, "open_pool", side_effect=ValueError("bad cap")):
            unit, error = run.reserve(run.PROFILES["xlarge-run"], 0)
            self.assertIsNone(unit)
            self.assertEqual(error, "memory sample unavailable")
            self.assertEqual(run.reserve(self.medium, 0), (None, "memory sample unavailable"))
            self.assertEqual(run.UNIT_MIB["heavy-job.scope"] * MIB, 24 * GIB)


if __name__ == "__main__":
    unittest.main()
