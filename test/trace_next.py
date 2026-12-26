"""Run one milestone from the repo root, e.g. python3 test/trace_next.py baseline."""
import argparse
from functools import lru_cache
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest

# Reuse the existing builder and QEMU snapshot runner without importing stdlib trace.
runner = runpy.run_path(str(Path(__file__).with_name("trace.py")))
REPORT = Path("scripts/trace_report.py")
PAGE = 0x10000000

# T3 and T4 both have wait in flight. T4 exits without a SYS_EXIT.
INTERLEAVED = """boot output
TRACE_BEGIN 2048 9 9 0
1 100 SCHED_SWITCH 0 3
2 110 SYS_ENTER 3 4 4
3 120 SCHED_SWITCH 3 4
4 130 SYS_ENTER 4 4 99
5 140 SYS_EXIT 4 4 -1
6 160 SYS_ENTER 4 2 81
7 170 SCHED_SWITCH 4 3
8 200 SYS_EXIT 3 4 81
9 210 SCHED_SWITCH 3 0
TRACE_END
Goodbye, World!
"""


@lru_cache(maxsize=1)
def build_kernel():
    runner["build"]("test-user,trace")


@lru_cache(maxsize=None)
def serial_log(program):
    build_kernel()
    return runner["run"](program)


def capture(program):
    output = serial_log(program)
    _, header = output.split("TRACE_BEGIN ")
    data, _ = header.split("TRACE_END")
    lines = data.splitlines()
    capacity, total, retained, lost = map(int, lines[0].split())
    assert len(lines) - 1 == retained == min(total, capacity)
    assert lost == total - retained
    rows = [line.split() for line in lines[1:]]
    assert [int(row[0]) for row in rows] == list(range(lost + 1, total + 1))
    ticks = [int(row[1]) for row in rows]
    assert ticks == sorted(ticks)
    return lost, rows


class KernelTests(unittest.TestCase):
    def complete(self, program):
        lost, rows = capture(program)
        self.assertEqual(lost, 0, program)
        return rows


class Baseline(KernelTests):
    def test_real_wait(self):
        rows = self.complete("wait-simple")
        enters = [r for r in rows if r[2] == "SYS_ENTER"]
        exits = [r for r in rows if r[2] == "SYS_EXIT"]
        self.assertEqual((len(enters), len(exits)), (7, 5))
        start, = [r for r in enters if r[4] == "4"]
        end, = [r for r in exits if r[3:5] == start[3:5]]
        self.assertEqual(end[5], "81")
        self.assertLess(int(start[0]), int(end[0]))
        self.assertLessEqual(int(start[1]), int(end[1]))
        self.assertIn([start[5], "2", "81"], [r[3:] for r in enters])

    def test_mmap_exit(self):
        rows = self.complete("mmap-exit")
        child, = [r[5] for r in rows if r[2] == "SYS_EXIT" and r[4] == "3"]
        calls = [r[4] for r in rows if r[2:4] == ["SYS_ENTER", child]]
        self.assertIn("13", calls)
        self.assertNotIn("14", calls)
        self.assertNotIn("8", calls)
        self.assertEqual(calls[-1], "2")
        self.assertIn(["4", "0"], [r[4:] for r in rows if r[2] == "SYS_EXIT"])

    def test_wrap_on_large_workload(self):
        lost, rows = capture("page-merge-mm")
        self.assertGreater(lost, 0)
        self.assertEqual(len(rows), 2048)


def report(text, *options, hz=10_000_000):
    clock = [] if hz is None else ["--hz", str(hz)]
    proc = subprocess.run([sys.executable, REPORT, *clock, *options],
                          text=True, input=text, capture_output=True)
    if proc.returncode:
        raise AssertionError(proc.stderr)
    return json.loads(proc.stdout)


class Summary(unittest.TestCase):
    def test_interleaved_wait_and_counts(self):
        data = report(INTERLEAVED)
        self.assertEqual(data["counts"], {"SCHED_SWITCH": 4, "SYS_ENTER": 3, "SYS_EXIT": 2})
        self.assertEqual(data["lost"], 0)
        self.assertEqual(data["nonreturning"], {"exit": 1})
        self.assertEqual(data["unmatched"], {"enter": 0, "exit": 0})
        self.assertEqual(data["syscalls"]["wait"], {"count": 2, "avg_us": 5, "max_us": 9})
        calls = [(c["tid"], c["name"], c["result"], c["duration_us"]) for c in data["calls"]]
        self.assertCountEqual(calls, [(3, "wait", 81, 9), (4, "wait", -1, 1)])

    def test_wrap_and_equal_timestamps(self):
        data = report("""TRACE_BEGIN 4 11 4 7
8 30 SYS_EXIT 3 4 81
9 40 SYS_ENTER 3 11 0
10 40 SYS_EXIT 3 11 0
11 50 SYS_ENTER 3 7 3
TRACE_END
""")
        self.assertEqual(data["lost"], 7)
        self.assertEqual(data["unmatched"], {"enter": 1, "exit": 1})
        self.assertEqual(sum(data["counts"].values()), 4)
        call, = data["calls"]
        self.assertEqual((call["name"], call["duration_us"]), ("close", 0))

    def test_clock_frequency(self):
        data = report(INTERLEAVED, hz=12_500_000)
        parent, = [c for c in data["calls"] if c["tid"] == 3]
        self.assertAlmostEqual(parent["duration_us"], 7.2)

    def test_opensbi_and_explicit_override(self):
        log = "Platform Timer Device     : aclint-mtimer @ 10000000Hz\r\n" + INTERLEAVED
        self.assertEqual(report(log, hz=None)["hz"], 10_000_000)
        self.assertEqual(report(log, hz=12_500_000)["hz"], 12_500_000)

    def test_empty_snapshot(self):
        data = report("TRACE_BEGIN 2048 0 0 0\nTRACE_END\n")
        self.assertEqual((data["counts"], data["calls"], data["syscalls"]), ({}, [], {}))

    def test_mismatched_id(self):
        data = report("TRACE_BEGIN 2 2 2 0\n1 0 SYS_ENTER 3 4 5\n2 1 SYS_EXIT 3 8 1\nTRACE_END\n")
        self.assertEqual(data["calls"], [])
        self.assertEqual(data["unmatched"], {"enter": 1, "exit": 1})

    def test_text_summary(self):
        log = INTERLEAVED.replace("2048 9 9 0\n1 100 SCHED_SWITCH 0 3", "8 9 8 1")
        proc = subprocess.run([sys.executable, REPORT, "--hz", "10000000", "--format", "text"],
                              text=True, input=log, capture_output=True, check=True)
        self.assertIn("最近 8 条", proc.stdout)
        self.assertIn("T3 wait(4) = 81", proc.stdout)
        self.assertIn("T4 wait(99) = -1", proc.stdout)

    def test_missing_or_invalid_frequency(self):
        for options in ([], ["--hz", "0"], ["--hz", "-1"]):
            with self.subTest(options=options):
                proc = subprocess.run([sys.executable, REPORT, *options],
                                      text=True, input=INTERLEAVED, capture_output=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(proc.stdout)
                self.assertNotIn("Traceback", proc.stderr)

    def test_incomplete_logs(self):
        for text in (INTERLEAVED.replace("TRACE_END", ""),
                     INTERLEAVED.replace("5 140", "6 140"),
                     INTERLEAVED.replace("5 140", "5 119"),
                     INTERLEAVED.replace("9 9 0", "10 10 0")):
            with self.subTest(text=text):
                proc = subprocess.run([sys.executable, REPORT, "--hz", "10000000"],
                                      text=True, input=text, capture_output=True)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(proc.stdout)
                self.assertNotIn("Traceback", proc.stderr)


class Faults(KernelTests):
    def check_mmap(self, program, access):
        rows = self.complete(program)
        mapped, = [r for r in rows if r[2] == "SYS_EXIT" and r[4] == "13"]
        self.assertGreater(int(mapped[5]), 0)
        faults = [r for r in rows if r[2:4] == ["PAGE_FAULT", mapped[3]]
                  and int(r[4], 0) // 4096 == PAGE // 4096]
        self.assertEqual(len(faults), 1, program)
        self.assertEqual(faults[0][5:], [access, "MMAP"])
        self.assertLess(int(mapped[0]), int(faults[0][0]))
        finish = next(r for r in rows if r[2:4] == ["SYS_ENTER", mapped[3]]
                      and r[4] in ("14", "2"))
        self.assertLess(int(faults[0][0]), int(finish[0]))

    def test_first_read(self):
        self.check_mmap("mmap-read", "R")

    def test_first_write(self):
        self.check_mmap("mmap-exit", "W")

    def test_grow_stack(self):
        rows = self.complete("pt-grow-stack")
        self.assertTrue(any(r[2] == "PAGE_FAULT" and r[5:] == ["W", "STACK"] for r in rows))
        self.assertIn(["2", "0"], [r[4:] for r in rows if r[2] == "SYS_ENTER"])

    def test_failed_fault(self):
        rows = self.complete("wait-killed")
        child, = [r[5] for r in rows if r[2] == "SYS_EXIT" and r[4] == "3"]
        fault, = [r for r in rows if r[2:4] == ["PAGE_FAULT", child] and r[5:] == ["W", "INVALID"]]
        returned, = [r for r in rows if r[2] == "SYS_EXIT" and r[4:] == ["4", "-1"]]
        self.assertLess(int(fault[0]), int(returned[0]))

    def test_fault_summary(self):
        data = report(serial_log("mmap-exit"), hz=None)
        faults = data["faults"]
        self.assertEqual(data["counts"]["PAGE_FAULT"], len(faults))
        self.assertTrue(any(f["access"] == "X" and f["result"] == "ELF" for f in faults))
        mapped, = [f for f in faults if f["result"] == "MMAP"]
        self.assertEqual((mapped["addr"], mapped["access"]), (PAGE, "W"))
        self.assertEqual(data["unmatched"], {"enter": 0, "exit": 0})


class Timeline(unittest.TestCase):
    def test_cpu_and_syscall_tracks(self):
        events = report(INTERLEAVED, "--format", "timeline")["traceEvents"]
        spans = [e for e in events if e["ph"] == "X"]
        cpu = [e for e in spans if e["cat"] == "cpu"]
        self.assertEqual([(e["args"]["tid"], e["ts"], e["dur"]) for e in cpu],
                         [(3, 0, 2), (4, 2, 5), (3, 7, 4)])
        self.assertEqual(len({(e["pid"], e["tid"]) for e in cpu}), 1)
        waits = [e for e in spans if e["name"] == "wait"]
        self.assertCountEqual([(e["tid"], e["ts"], e["dur"]) for e in waits],
                              [(3, 1, 9), (4, 3, 1)])
        self.assertFalse(any(e["name"] == "exit" for e in spans))

    def test_fault_marker(self):
        text = "TRACE_BEGIN 2048 1 1 0\n1 50 PAGE_FAULT 4 268435456 W MMAP\nTRACE_END\n"
        events = report(text, "--format", "timeline")["traceEvents"]
        marker, = [e for e in events if e["ph"] == "i"]
        self.assertEqual((marker["tid"], marker["ts"], marker["args"]["addr"]), (4, 0, PAGE))
        self.assertEqual(marker["s"], "t")
        self.assertEqual((marker["args"]["access"], marker["args"]["result"]), ("W", "MMAP"))

    def test_partial_window(self):
        log = """TRACE_BEGIN 4 10 4 6
7 10 SYS_EXIT 3 4 81
8 15 SCHED_SWITCH 3 4
9 20 PAGE_FAULT 4 4097 X ELF
10 25 SYS_ENTER 4 7 3
TRACE_END
"""
        data = report(log, "--format", "timeline")
        self.assertEqual(data["metadata"]["lost"], 6)
        self.assertFalse(any(e["ph"] == "X" for e in data["traceEvents"]))
        marker, = [e for e in data["traceEvents"] if e["ph"] == "i"]
        self.assertEqual((marker["ts"], marker["args"]["addr"]), (1, 4097))

    def test_empty_timeline(self):
        data = report("TRACE_BEGIN 2048 0 0 0\nTRACE_END\n", "--format", "timeline")
        self.assertEqual(data["traceEvents"], [])

    def test_equal_ticks_keep_sequence(self):
        log = """TRACE_BEGIN 3 3 3 0
1 50 PAGE_FAULT 4 4097 R ELF
2 50 SYS_ENTER 4 11 2
3 50 SYS_EXIT 4 11 0
TRACE_END
"""
        events = report(log, "--format", "timeline")["traceEvents"]
        self.assertEqual([e["ph"] for e in events if e["ph"] != "M"], ["i", "X"])
        self.assertEqual(events[-1]["dur"], 0)


class Filters(unittest.TestCase):
    def test_tid_keeps_both_boundaries(self):
        events = report(INTERLEAVED, "--format", "timeline", "--tid", "3")["traceEvents"]
        spans = [e for e in events if e["ph"] == "X"]
        self.assertEqual([(e["ts"], e["dur"]) for e in spans if e["cat"] == "cpu"],
                         [(0, 2), (7, 4)])
        self.assertEqual([e["tid"] for e in spans if e["name"] == "wait"], [3])

    def test_event_class(self):
        data = report(INTERLEAVED, "--event", "syscall")
        self.assertEqual(data["counts"], {"SYS_ENTER": 3, "SYS_EXIT": 2})
        self.assertEqual(len(data["calls"]), 2)


class Writeback(KernelTests):
    def test_dirty_exit_before_wait_returns(self):
        rows = self.complete("mmap-exit")
        child, = [r[5] for r in rows if r[2] == "SYS_EXIT" and r[4] == "3"]
        writes = [r for r in rows if r[2:4] == ["WRITEBACK", child] and int(r[4], 0) == PAGE]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][5:], ["239", "UNMAP", "OK"])
        exit_call, = [r for r in rows if r[2:5] == ["SYS_ENTER", child, "2"]]
        returned, = [r for r in rows if r[2] == "SYS_EXIT" and r[4] == "4"]
        self.assertLess(int(exit_call[0]), int(writes[0][0]))
        self.assertLess(int(writes[0][0]), int(returned[0]))

    def test_clean_mapping(self):
        dirty = self.complete("mmap-write")
        self.assertTrue(any(r[2] == "WRITEBACK" and r[5:] == ["239", "UNMAP", "OK"]
                            for r in dirty), "缺少脏页写回对照")
        rows = self.complete("mmap-clean")
        self.assertTrue(any(r[2] == "SYS_ENTER" and r[4] == "14" for r in rows))
        self.assertFalse(any(r[2] == "WRITEBACK" for r in rows))


class CaptureFilter(KernelTests):
    def test_filter_before_recording(self):
        # 保留所有调用，丢弃高频调度事件；导出后再过滤无法找回早期的 exec。
        rows = self.complete("page-merge-mm trace-events=syscall")
        self.assertEqual({r[2] for r in rows}, {"SYS_ENTER", "SYS_EXIT"})
        children = [r[5] for r in rows if r[2] == "SYS_EXIT" and r[4] == "3"]
        self.assertEqual(len(children), 8)
        self.assertEqual(len(set(children)), 8)
        self.assertTrue(all(int(tid) > 0 for tid in children))
        wait_results = [r[5] for r in rows if r[2] == "SYS_EXIT" and r[4] == "4"]
        self.assertEqual(wait_results, ["80"] * 8)


class UserControl(KernelTests):
    def test_capture_window(self):
        # 用户用例在采集前、中、后分别 close(0)、close(1)、close(2)。
        self.assertTrue(Path("user/userprogs/trace-control.c").is_file(), "请先实现 3D 用户用例")
        rows = self.complete("trace-control trace-mode=manual")
        calls = [r[2:] for r in rows if r[2].startswith("SYS_")]
        self.assertEqual(len(calls), 2)
        tid = calls[0][1]
        self.assertEqual(calls, [["SYS_ENTER", tid, "11", "1"], ["SYS_EXIT", tid, "11", "0"]])


if __name__ == "__main__":
    stages = {"baseline": Baseline, "2a": Summary, "2b": Faults, "2c": Timeline,
              "3a": Filters, "3b": Writeback, "3c": CaptureFilter, "3d": UserControl}
    if not __debug__:
        raise SystemExit("Run without -O so Python checks the test assertions.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=stages)
    args = parser.parse_args()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(stages[args.stage])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(not result.wasSuccessful())
