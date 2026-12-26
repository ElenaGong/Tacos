"""Summarize one TacOS serial log from stdin, including blocked syscall time."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys

HEADER = Path(__file__).resolve().parents[1] / "user/lib/syscall.h"
SYSCALLS = {int(number): name.lower() for name, number in
            re.findall(r"^#define\s+SYS_(\w+)\s+(\d+)", HEADER.read_text(), re.MULTILINE)}
FIELD_COUNTS = {"SCHED_SWITCH": 2, "SYS_ENTER": 3, "SYS_EXIT": 3}


@dataclass(frozen=True)
class Event:
    seq: int
    ticks: int
    kind: str
    fields: tuple


def parse(log):
    if log.count("TRACE_BEGIN ") != 1 or log.count("TRACE_END") != 1:
        raise ValueError("需要一段完整的 TRACE_BEGIN 到 TRACE_END 日志")
    block, end, _ = log.split("TRACE_BEGIN ")[1].partition("TRACE_END")
    if not end or not block:
        raise ValueError("快照缺少头部或结束标记")
    header, *rows = block.splitlines()
    capacity, total, retained, lost = map(int, header.split())
    if (capacity <= 0 or retained != min(total, capacity) or
            retained != len(rows) or total != retained + lost):
        raise ValueError("快照条数与 TRACE_BEGIN 不符")

    events = []
    last_ticks = 0
    for expected, row in enumerate(rows, lost + 1):
        seq, ticks, kind, *fields = row.split()
        if int(seq) != expected or int(ticks) < last_ticks:
            raise ValueError(f"序号不连续或时间倒退，预期第 {expected} 条，收到 {row}")
        if FIELD_COUNTS.get(kind) != len(fields):
            raise ValueError(f"无法识别事件 {row}")
        last_ticks = int(ticks)
        events.append(Event(expected, last_ticks, kind, tuple(map(int, fields))))
    return dict(capacity=capacity, total=total, retained=retained, lost=lost), events


def clock_hz(log, hz):
    if hz is None:
        timer = re.search(r"Platform Timer Device.*?(\d+)\s*Hz", log)
        if not timer:
            raise ValueError("找不到 OpenSBI 时钟频率，请用 --hz 指定")
        hz = int(timer[1])
    if hz <= 0:
        raise ValueError("时钟频率必须大于 0")
    return hz


def summarize(events, hz):
    pending = {}
    calls = []
    durations = defaultdict(list)
    nonreturning = Counter()
    unmatched = {"enter": 0, "exit": 0}

    for event in events:
        if event.kind not in ("SYS_ENTER", "SYS_EXIT"):
            continue
        tid, number, value = event.fields
        name = SYSCALLS.get(number, f"sys_{number}")
        # 同一线程同时只能有一个系统调用。其他线程可以在它阻塞时进入内核。
        start = pending.pop(tid, None)
        if event.kind == "SYS_ENTER":
            if start:
                unmatched["enter"] += 1
            if name in ("exit", "halt"):
                nonreturning[name] += 1
            else:
                pending[tid] = event
            continue

        if not start or start.fields[1] != number:
            unmatched["exit"] += 1
            if start:
                unmatched["enter"] += 1
            continue
        elapsed = (event.ticks - start.ticks) * 1_000_000 / hz
        durations[name].append(elapsed)
        calls.append(dict(tid=tid, id=number, name=name, arg0=start.fields[2], result=value,
                          start_seq=start.seq, end_seq=event.seq, start_ticks=start.ticks,
                          end_ticks=event.ticks, duration_us=elapsed))

    unmatched["enter"] += len(pending)
    calls.sort(key=lambda call: call["start_seq"])
    stats = {name: dict(count=len(us), avg_us=sum(us) / len(us), max_us=max(us))
             for name, us in durations.items()}
    return dict(counts=Counter(event.kind for event in events), calls=calls, syscalls=stats,
                nonreturning=nonreturning, unmatched=unmatched)


def show_text(data):
    print(f"时钟 {data['hz']} Hz  |  累计 {data['total']} 条  |  已覆盖 {data['lost']} 条")
    if data["lost"]:
        print(f"以下统计范围为最近 {data['retained']} 条记录")
    print("事件数  " + "  ".join(f"{k}={v}" for k, v in data["counts"].items()))
    unmatched = data["unmatched"]
    print(f"未配对  进入 {unmatched['enter']}  返回 {unmatched['exit']}")
    if data["nonreturning"]:
        print("无返回  " + "  ".join(f"{k}={v}" for k, v in data["nonreturning"].items()))
    if not data["syscalls"]:
        print("没有完整的系统调用")
        return
    print("\n系统调用       完成次数    平均耗时 (μs)    最大耗时 (μs)")
    for name, stats in sorted(data["syscalls"].items()):
        print(f"{name:<14} {stats['count']:8} {stats['avg_us']:15.3f} {stats['max_us']:15.3f}")
    for call in data["calls"]:
        if call["name"] == "wait":
            print(f"T{call['tid']} wait({call['arg0']}) = {call['result']}"
                  f"    耗时 {call['duration_us']:.3f} μs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hz", type=int, help="override the OpenSBI timer frequency in Hz")
    parser.add_argument("--format", choices=["json", "text"], default="json")
    args = parser.parse_args()
    log = sys.stdin.read()
    try:
        header, events = parse(log)
        hz = clock_hz(log, args.hz)
    except ValueError as error:
        parser.error(str(error))
    data = dict(**header, hz=hz, **summarize(events, hz))
    if args.format == "text":
        show_text(data)
    else:
        print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
