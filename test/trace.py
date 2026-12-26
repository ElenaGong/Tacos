"""Run trace tests or capture a user program's serial log with build/disk.img."""

import argparse
from collections import defaultdict
import csv
from itertools import groupby
from pathlib import Path
import re
import shutil
from statistics import median, quantiles
import subprocess
import sys

TARGET = Path("target/trace-check")
KERNEL = TARGET / "riscv64gc-unknown-none-elf/release/tacos"
# U1–U7: user ecall counts from QEMU and expected normal returns.
CASES = {
    "exit": (1, 0),
    "close-stdio": (4, 3),
    "open-invalid": (4, 3),
    "wait-simple": (7, 5),
    "wait-twice": (8, 6),
    "wait-killed": (3, 2),
    "exec-multiple": (31, 25),
}
VM = ["mmap-read", "mmap-write", "page-merge-mm"]


def build(features):
    subprocess.run(["cargo", "build", "--quiet", "--release", "--message-format=short", "--target-dir",
                    TARGET, "--features", features], check=True)


class KernelFailure(RuntimeError):
    """The guest exited without completing the test."""


def run(name, kernel=KERNEL, disk="build/disk.img"):
    print(f"Running {name}", file=sys.stderr, flush=True)
    result = subprocess.run([
        "qemu-system-riscv64", "-machine", "virt", "-display", "none",
        "-serial", "stdio", "-monitor", "none", "-bios", "fw_jump.bin",
        "-global", "virtio-mmio.force-legacy=false",
        "-drive", f"file={disk},format=raw,if=none,id=disk,snapshot=on",
        "-device", "virtio-blk-device,drive=disk,bus=virtio-mmio-bus.0",
        "-kernel", kernel, "-append", name,
    ], stdout=subprocess.PIPE, text=True, timeout=60, check=True)
    output = result.stdout
    if not output.rstrip().endswith("Goodbye, World!"):
        raise KernelFailure(output[-1000:])
    return output


def parse(output, allow_wrap=False):
    assert output.count("TRACE_BEGIN ") == output.count("TRACE_END") == 1, output[-500:]
    lines = output.split("TRACE_BEGIN ")[1].split("TRACE_END")[0].splitlines()
    capacity, total, retained, lost = map(int, lines[0].split())
    assert capacity == 2048 and total >= 0 and retained == min(total, capacity)
    assert total == retained + lost and retained == len(lines) - 1
    assert allow_wrap or lost == 0
    events = []
    last = 0
    for n, line in enumerate(lines[1:], lost + 1):
        seq, ticks, kind, *data = line.split()
        assert int(seq) == n and int(ticks) >= last, line
        last = int(ticks)
        if kind == "PAGE_FAULT":
            tid, addr, access, result = data
            assert access in ("R", "W", "X")
            assert result in ("MMAP", "ELF", "SWAP", "STACK", "INVALID", "LOAD_FAILED")
            events.append((kind, int(tid), int(addr), access, result))
            continue
        assert kind in ("SYS_ENTER", "SYS_EXIT", "SCHED_SWITCH")
        assert len(data) == (2 if kind == "SCHED_SWITCH" else 3)
        events.append((kind, *map(int, data)))
    return events


def check_user(name, events):
    # Pair by TID so a blocked wait can span another thread's syscalls.
    pending = {}
    calls = defaultdict(list)
    counts = [0, 0]
    for kind, tid, number, *data in events:
        if kind in ("SCHED_SWITCH", "PAGE_FAULT"):
            continue
        value, = data
        if kind == "SYS_ENTER":
            counts[0] += 1
            assert tid not in pending
            pending[tid] = (number, value)
            if number == 2:
                calls[tid].append((number, value, None))
        else:
            counts[1] += 1
            entered, arg = pending.pop(tid)
            assert entered == number and number != 2
            calls[tid].append((number, arg, value))
    assert tuple(counts) == CASES[name], counts
    assert all(number == 2 for number, _ in pending.values())
    parents = [tid for tid, rows in calls.items() if rows[-1] == (2, 0, None)]
    assert len(parents) == 1, calls
    parent = calls.pop(parents[0])[:-1]
    if name == "exit":
        assert not parent and not calls
    elif name == "close-stdio":
        assert parent == [(11, fd, 0) for fd in range(3)] and not calls
    elif name == "open-invalid":
        assert [(nr, ret) for nr, _, ret in parent] == [(6, -1)] * 3 and not calls
    else:
        children = [ret for nr, _, ret in parent if nr == 3]
        assert len(set(children)) == len(children) == (5 if name == "exec-multiple" else 1)
        waits = [(arg, ret) for nr, arg, ret in parent if nr == 4]
        expected = [(tid, -1 if name == "wait-killed" else 81) for tid in children]
        if name == "wait-twice":
            expected.append((children[0], -1))
        assert waits == expected, waits
        if name == "wait-killed":
            assert not calls
        else:
            assert set(calls) == set(children)
            for rows in calls.values():
                assert rows == [(8, 1, 1)] * 3 + [(2, 81, None)], rows


def check_switches(events):
    current = None
    switches = []
    for kind, tid, value, *_ in events:
        if current is not None:
            assert current == tid, (current, tid)
        if kind == "SCHED_SWITCH":
            assert tid != value
            switches.append((tid, value))
            current = value
    return switches


def show_wait_simple(events):
    """Fold consecutive switches for display, keeping the full trace for checks."""
    names = {2: "exit", 3: "exec", 4: "wait", 8: "write"}
    for switching, group in groupby(events, lambda row: row[0] == "SCHED_SWITCH"):
        if switching:
            rows = list(group)
            print(f"  {len(rows)} switches, now running T{rows[-1][2]}")
        else:
            for kind, tid, nr, *values in group:
                if kind == "PAGE_FAULT":
                    access, result = values
                    print(f"  T{tid} {access} {nr:#x} page fault ({result})")
                    continue
                value, = values
                field = "arg0" if kind == "SYS_ENTER" else "return"
                print(f"  T{tid} {names[nr]} {field}={value}")


def measure(name, group, kernel, disk):
    output = run(f"{group} {name}", kernel, disk)
    hz = int(re.search(r"Platform Timer Device.*?([0-9]+)Hz", output)[1])
    ticks, = re.findall(rf"TRACE_BENCH {group} {name} (\d+)", output)
    assert int(ticks) > 0 and hz > 0
    total = retained = lost = dump = size = 0
    if group == "C":
        events = parse(output, allow_wrap=True)
        check_switches(events)
        header, = re.findall(r"TRACE_BEGIN (.*)", output)
        _, total, retained, lost = map(int, header.split())
        stats, = re.findall(r"TRACE_DUMP (\d+) (\d+)", output)
        dump, size = map(int, stats)
        assert dump > 0 and size > 0 and lost > 0
        if name == "trace-close":
            assert total >= 200001
            assert any(row[0] == "SYS_EXIT" and row[2:] == (11, 0) for row in events)
    else:
        assert "TRACE_BEGIN" not in output and "TRACE_DUMP" not in output
    return dict(workload=name, group=group, hz=hz, ticks=int(ticks), written=total,
                retained=retained, lost=lost, buffer_bytes=size, dump_ticks=dump)


def summarize(rows):
    for name in dict.fromkeys(row["workload"] for row in rows):
        print(name)
        workload = [row for row in rows if row["workload"] == name]
        times = {}
        for group in "ABC":
            ms = [1000 * r["ticks"] / r["hz"] for r in workload if r["group"] == group]
            q1, times[group], q3 = quantiles(ms, n=4, method="inclusive")
            print(f"  {group} {times[group]:.3f} ms [{q1:.3f}, {q3:.3f}]")
        for a, b in ("BA", "CB", "CA"):
            print(f"  {a}/{b} {times[a] / times[b] - 1:+.2%}")
        captured = [r for r in workload if r["group"] == "C"]
        dump_ms = median(1000 * r["dump_ticks"] / r["hz"] for r in captured)
        written = median(r["written"] for r in captured)
        lost = median(r["lost"] for r in captured)
        print(f"  C written {written}, lost {lost}, dump {dump_ms:.3f} ms, "
              f"buffer {captured[0]['buffer_bytes']} bytes")


def benchmark(disk, rounds):
    assert disk.is_file(), f"Missing {disk}. Build the benchmark disk first."
    build("test-trace-bench")
    baseline = TARGET / "bench-baseline"
    shutil.copyfile(KERNEL, baseline)
    build("test-trace-bench,trace")
    traced = TARGET / "bench-traced"
    shutil.copyfile(KERNEL, traced)
    kernels = {"A": baseline, "B": traced, "C": traced}
    path = TARGET / "trace-bench.csv"
    rows = []
    failures = path.with_suffix(".failures.log")
    with path.open("w", newline="") as out, failures.open("w") as log:
        fields = "round workload group hz ticks written retained lost buffer_bytes dump_ticks"
        writer = csv.DictWriter(out, fieldnames=fields.split(), lineterminator="\n")
        writer.writeheader()
        for name in ("trace-close", "page-merge-mm"):
            for i in range(rounds + 1):
                order = "ABC" if i == 0 else ("ABC", "BCA", "CAB")[(i - 1) % 3]
                # 某组内核异常退出时保留记录，整轮重测一次，避免只重测某一组。
                for attempt in (1, 2):
                    batch = []
                    try:
                        for group in order:
                            sample = measure(name, group, kernels[group], disk)
                            batch.append(dict(round=i, **sample))
                    except KernelFailure as error:
                        failure = f"{name} round {i} group {group} attempt {attempt}"
                        print(failure, error, file=log, flush=True)
                        if attempt == 2:
                            raise
                        print(f"{failure} failed. Repeating full round. See {failures}")
                    else:
                        break
                writer.writerows(batch)
                out.flush()
                if i > 0:  # 第 0 轮预热，只保存原始数据。
                    rows.extend(batch)
    summarize(rows)
    print(f"PASS 1d. Raw data: {path}")


def main(stage):
    if stage == "1a":
        build("test-trace")
        output = run("test-trace")
        for i in range(1, 6):
            assert output.count(f"[PASS] B{i} ") == 1
        assert parse(output) == [("SYS_EXIT", 7, 6, -1), ("SCHED_SWITCH", 7, 8)]
        print(output[output.index("[PASS] B1"):].strip())

    # S3 also checks that the original kernel runs without any trace markers.
    build("test-user")
    workloads = list(CASES) + VM if stage == "1c" else ["exit"]
    for name in workloads:
        output = run(name)
        assert "TRACE_BEGIN" not in output and "TRACE_END" not in output

    if stage in ("1b", "1c"):
        build("test-user,trace")
        for name in CASES:
            events = parse(run(name))
            check_user(name, events)
            if stage == "1c":
                targets = {new for _, new in check_switches(events)}
                assert {row[1] for row in events if row[0] == "SYS_ENTER"} <= targets
            if name == "wait-simple":
                show_wait_simple(events)

    if stage == "1c":
        for name in VM:
            events = parse(run(name), allow_wrap=True)
            assert events
            check_switches(events)
        build("test-schedule,trace")
        output = run("priority-preempt")
        assert "[PASS]" in output and output.count("Child thread yield") == 5
        switches = check_switches(parse(output))
        # Only the higher-priority child can run until it exits.
        assert len(switches) == 2 and switches[0] == switches[1][::-1], switches

    print(f"PASS {stage}")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so Python checks the test assertions.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["1a", "1b", "1c", "1d", "capture"], default="1a", nargs="?")
    parser.add_argument("program", nargs="?", help="user program for capture, e.g. wait-simple")
    parser.add_argument("--disk", type=Path, default=Path("target/trace-bench/disk/disk.img"),
                        help="1d disk containing trace-close and page-merge-mm")
    parser.add_argument("--rounds", type=int, default=9, help="1d measured rounds per workload")
    args = parser.parse_args()
    if args.stage == "capture":
        if not args.program:
            parser.error("capture requires a program name")
        build("test-user,trace")
        sys.stdout.write(run(args.program))
    elif args.program:
        parser.error("program is only valid for capture")
    elif args.stage == "1d":
        if args.rounds < 3 or args.rounds % 3:
            parser.error("--rounds must be a positive multiple of 3")
        benchmark(args.disk, args.rounds)
    else:
        main(args.stage)
