use alloc::string::String;

use crate::mem::malloc::Heap;
use crate::sbi::interrupt;
use crate::trace::{Event, Recorder, Snapshot, DEFAULT_CAPACITY};

fn dump(snapshot: &Snapshot) -> String {
    let mut out = String::new();
    snapshot.dump(&mut out).unwrap();
    out
}

fn enter(arg: usize) -> Event {
    Event::SysEnter {
        tid: 7,
        id: 11,
        arg,
    }
}

// 固定时间戳，逐行核对序号、顺序和内容。
fn capture(count: usize) -> String {
    let recorder = Recorder::new(4);
    recorder.start();
    for n in 1..=count {
        recorder.record_with_clock(enter(n), || n * 10);
    }
    dump(&recorder.stop())
}

fn empty() {
    assert_eq!(capture(0), "TRACE_BEGIN 4 0 0 0\nTRACE_END\n");
}

fn boundary() {
    let middle = "2 20 SYS_ENTER 7 11 2\n3 30 SYS_ENTER 7 11 3\n4 40 SYS_ENTER 7 11 4\n";
    assert_eq!(
        capture(4),
        alloc::format!("TRACE_BEGIN 4 4 4 0\n1 10 SYS_ENTER 7 11 1\n{middle}TRACE_END\n")
    );
    assert_eq!(
        capture(5),
        alloc::format!("TRACE_BEGIN 4 5 4 1\n{middle}5 50 SYS_ENTER 7 11 5\nTRACE_END\n")
    );
}

fn wrap() {
    assert_eq!(
        capture(11),
        "TRACE_BEGIN 4 11 4 7\n\
         8 80 SYS_ENTER 7 11 8\n\
         9 90 SYS_ENTER 7 11 9\n\
         10 100 SYS_ENTER 7 11 10\n\
         11 110 SYS_ENTER 7 11 11\nTRACE_END\n"
    );

    // 多次绕回后，默认队列的堆占用应保持在启动时的水平。
    // 使用独立记录器，避免真实的调度事件混入人工序列。
    let recorder = Recorder::new(DEFAULT_CAPACITY);
    recorder.start();
    let allocated = Heap::get().allocated();
    for n in 1..=4097 {
        recorder.record_with_clock(enter(n), || n);
    }
    let snapshot = recorder.stop();
    assert_eq!(Heap::get().allocated(), allocated);
    let text = dump(&snapshot);
    assert!(text.starts_with("TRACE_BEGIN 2048 4097 2048 2049\n2050 2050 SYS_ENTER 7 11 2050\n"));
    assert!(text.ends_with("4097 4097 SYS_ENTER 7 11 4097\nTRACE_END\n"));
    assert_eq!(text.lines().count(), 2050);
}

fn lifecycle() {
    let recorder = Recorder::new(4);
    recorder.record_with_clock(enter(1), || panic!("clock read before start"));
    recorder.start();
    recorder.record_with_clock(enter(2), || 30);
    let first = recorder.stop();
    recorder.record_with_clock(enter(3), || panic!("clock read after stop"));
    let text = dump(&first);
    assert_eq!(
        text,
        "TRACE_BEGIN 4 1 1 0\n1 30 SYS_ENTER 7 11 2\nTRACE_END\n"
    );
    recorder.start();
    recorder.record_with_clock(enter(4), || 50);
    assert_eq!(
        dump(&recorder.stop()),
        "TRACE_BEGIN 4 1 1 0\n1 50 SYS_ENTER 7 11 4\nTRACE_END\n"
    );
    assert_eq!(dump(&first), text);
}

fn interrupt_state() {
    let recorder = Recorder::new(4);
    recorder.start();
    let old = interrupt::get();
    for enabled in [true, false] {
        interrupt::set(enabled);
        recorder.record(enter(enabled as usize));
        assert_eq!(interrupt::get(), enabled);
    }
    interrupt::set(old);
    let text = dump(&recorder.stop());
    let mut ticks = text.lines().skip(1).take(2).map(|line| {
        line.split_whitespace()
            .nth(1)
            .unwrap()
            .parse::<usize>()
            .unwrap()
    });
    assert!(ticks.next().unwrap() <= ticks.next().unwrap());

    // 同时检查相同时间的事件和负返回值。
    let recorder = Recorder::new(DEFAULT_CAPACITY);
    recorder.start();
    recorder.record_with_clock(
        Event::SysExit {
            tid: 7,
            id: 6,
            result: -1,
        },
        || 42,
    );
    recorder.record_with_clock(Event::Switch { prev: 7, next: 8 }, || 42);
    let sample = recorder.stop();
    assert_eq!(
        dump(&sample),
        "TRACE_BEGIN 2048 2 2 0\n1 42 SYS_EXIT 7 6 -1\n2 42 SCHED_SWITCH 7 8\nTRACE_END\n"
    );
    sample.dump(crate::sbi::console::stdout()).unwrap();
}

pub fn main() {
    empty();
    kprintln!("[PASS] B1 empty");
    boundary();
    kprintln!("[PASS] B2 boundary");
    wrap();
    kprintln!("[PASS] B3 wrap");
    lifecycle();
    kprintln!("[PASS] B4 lifecycle");
    interrupt_state();
    kprintln!("[PASS] B5 interrupt state and timestamps");
}
