"""Run from the repository root with an existing build/disk.img, e.g. python3 test/trace.py 1a."""

import argparse
from collections import defaultdict
from itertools import groupby
from pathlib import Path
import subprocess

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


def run(name):
    print(f"Running {name}", flush=True)
    result = subprocess.run([
        "qemu-system-riscv64", "-machine", "virt", "-display", "none",
        "-serial", "stdio", "-monitor", "none", "-bios", "fw_jump.bin",
        "-global", "virtio-mmio.force-legacy=false",
        "-drive", "file=build/disk.img,format=raw,if=none,id=disk,snapshot=on",
        "-device", "virtio-blk-device,drive=disk,bus=virtio-mmio-bus.0",
        "-kernel", KERNEL, "-append", name,
    ], stdout=subprocess.PIPE, text=True, timeout=60, check=True)
    output = result.stdout
    assert output.rstrip().endswith("Goodbye, World!"), output[-1000:]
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
        if kind == "SCHED_SWITCH":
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
            for kind, tid, nr, value in group:
                field = "arg0" if kind == "SYS_ENTER" else "return"
                print(f"  T{tid} {names[nr]} {field}={value}")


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
    parser.add_argument("stage", choices=["1a", "1b", "1c"], default="1a", nargs="?")
    main(parser.parse_args().stage)
