"""Host-derived pool limits and profiles."""
import tempfile
import unittest
from pathlib import Path

import sizing
from sizing import Host, derive

GIB = 1024
CAPS = {name: cap for name, _, _, cap in sizing.LADDER}
LADDER = {name: mib for name, mib, _, _ in sizing.LADDER}


class SizingTest(unittest.TestCase):
    def test_reference_host_keeps_current_values(self) -> None:
        self.assertEqual(sizing.REFERENCE, Host(70260, 32767, 0))
        plan = derive(sizing.REFERENCE)
        self.assertEqual((plan.high, plan.max, plan.reserve, plan.heavy, plan.heavy_start, plan.moderate_start),
                         (34816, 38912, 4096, 24576, 16384, 20480))
        self.assertEqual(plan.profiles, {
            "micro-run": (256, 8), "small-run": (1024, 4), "medium-run": (4096, 4),
            "large-run": (8192, 3), "xlarge-run": (16384, 2), "2xlarge-run": (24576, 2),
        })
        self.assertEqual(plan.aliases, sizing.LEGACY)

    def test_sixteen_gib_without_swap(self) -> None:
        plan = derive(Host(16084))
        self.assertEqual((plan.high, plan.max, plan.reserve, plan.heavy, plan.heavy_start, plan.moderate_start),
                         (8064, 9216, 1024, 6144, 4096, 5120))
        self.assertEqual(plan.profiles, {
            "micro-run": (256, 8), "small-run": (1024, 4), "medium-run": (4096, 2), "2xlarge-run": (6144, 2),
        })
        self.assertEqual(plan.aliases, {**sizing.LEGACY, "large-run": "2xlarge-run", "xlarge-run": "2xlarge-run"})

    def test_larger_host_gets_more_slots_not_larger_tiers(self) -> None:
        self.assertEqual(derive(Host(128000)).profiles, {
            "micro-run": (256, 8), "small-run": (1024, 4), "medium-run": (4096, 4),
            "large-run": (8192, 4), "xlarge-run": (16384, 3), "2xlarge-run": (24576, 3),
        })

    def test_disk_swap_never_changes_the_plan(self) -> None:
        for host in (sizing.REFERENCE, Host(16084), Host(8 * GIB, 4 * GIB)):
            self.assertEqual(derive(host), derive(Host(host.ram, host.zram, 64 * GIB)))

    def test_too_small_host_raises(self) -> None:
        for host in (Host(3 * GIB), Host(4 * GIB, 4 * GIB), Host(0)):
            with self.assertRaisesRegex(ValueError, "too small"):
                derive(host)

    def test_invariants_across_hosts(self) -> None:
        for ram in range(4 * GIB, 513 * GIB, GIB):
            for zram in (0, ram // 2, ram):
                for disk in (0, 8 * GIB):
                    host = Host(ram, zram, disk)
                    if (ram - zram * 2 // 9) * 5 // 8 < 4096:
                        with self.subTest(host=host), self.assertRaises(ValueError):
                            derive(host)
                        continue
                    plan = derive(host)
                    sizes = [mib for mib, _ in plan.profiles.values()]
                    with self.subTest(host=host):
                        self.assertEqual(list(plan.profiles), [n for n in LADDER if n in plan.profiles])
                        self.assertEqual(sizes, sorted(set(sizes)))
                        self.assertLessEqual(sizes[-1], plan.max)
                        self.assertEqual(sizes[-1], plan.heavy)
                        self.assertLess(plan.high, plan.max)
                        self.assertLess(plan.heavy, plan.high)
                        self.assertLessEqual(plan.heavy, 24576)
                        self.assertLessEqual(plan.moderate_start, plan.heavy)
                        self.assertLessEqual(plan.heavy_start, plan.moderate_start)
                        for name, (_, slots) in plan.profiles.items():
                            self.assertTrue(1 <= slots <= CAPS[name])
                        self.assertTrue(set(plan.aliases.values()) <= set(plan.profiles))
                        self.assertEqual(set(plan.aliases), set(sizing.LEGACY) | (set(LADDER) - set(plan.profiles)))

    def test_detect_reads_meminfo_and_swaps(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            meminfo, swaps = Path(temp, "meminfo"), Path(temp, "swaps")
            meminfo.write_text("MemTotal:       16470016 kB\nMemFree:         1000 kB\n")
            swaps.write_text(
                "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
                "/dev/zram0                              partition\t8388604\t\t0\t\t100\n"
                "/swapfile                               file\t\t2097148\t\t0\t\t-2\n"
                "/dev/nvme0n1p3                          partition\t4194300\t\t0\t\t-3\n"
            )
            self.assertEqual(sizing.detect(meminfo, swaps), Host(16084, 8191, 6143))
            swaps.write_text("Filename\tType\tSize\tUsed\tPriority\n")
            self.assertEqual(sizing.detect(meminfo, swaps), Host(16084))

    def test_load(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "host-memory.json")
            self.assertEqual(sizing.load(path), derive(sizing.REFERENCE))
            path.write_text('{"ram_mib": 16084, "zram_mib": 0, "disk_swap_mib": 2048}')
            self.assertEqual(sizing.load(path), derive(Host(16084)))
            for text in ('{"ram_mib": 16084, "zram_mib": 0}', '{"ram_mib": 16084, "zram_mib": 0, "disk_mib": 0}',
                         '{"ram_mib": 16084, "zram_mib": -1, "disk_swap_mib": 0}',
                         '{"ram_mib": 16084.0, "zram_mib": 0, "disk_swap_mib": 0}',
                         '{"ram_mib": "16084", "zram_mib": 0, "disk_swap_mib": 0}',
                         '{"ram_mib": 16084, "zram_mib": true, "disk_swap_mib": 0}',
                         '{"ram_mib": 1099511627776, "zram_mib": 0, "disk_swap_mib": 0}',
                         '[16084, 0, 0]', 'null', 'not json', ' ' * 5000 + '{}'):
                path.write_text(text)
                with self.subTest(text=text[:60]), self.assertRaises(ValueError):
                    sizing.load(path)

    def test_formats(self) -> None:
        self.assertEqual([sizing.limit(m) for m in (38912, 256, 8064)], ["38G", "256M", "8064M"])
        self.assertEqual([sizing.human(m) for m in (38912, 256, 8064)], ["38 GiB", "256 MiB", "8064 MiB"])


if __name__ == "__main__":
    unittest.main()
