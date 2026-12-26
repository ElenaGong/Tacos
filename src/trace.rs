//! Kernel Tracing
//! 单核事件追踪。采集时只写入预分配的环形队列，停止后再格式化。

use alloc::collections::VecDeque;
use core::fmt::{self, Write};
use core::sync::atomic::{AtomicBool, Ordering};

use crate::mem::mmap::FaultAccess;
use crate::sbi::timer;
use crate::sync::{Intr, Lazy, Mutex};
use crate::trap::pagefault::{FaultError, FaultSource};

pub const DEFAULT_CAPACITY: usize = 2048;
pub static TRACE: Lazy<Recorder> = Lazy::new(|| Recorder::new(DEFAULT_CAPACITY));

pub enum Event {
    SysEnter {
        tid: isize,
        id: usize,
        arg: usize,
    },
    SysExit {
        tid: isize,
        id: usize,
        result: isize,
    },
    Switch {
        prev: isize,
        next: isize,
    },
    PageFault {
        tid: isize,
        addr: usize,
        access: FaultAccess,
        result: Result<FaultSource, FaultError>,
    },
}

pub struct Recorder {
    capacity: usize,
    // 关闭时跳过关中断和加锁。队列本身仍由 Intr 保护。
    enabled: AtomicBool,
    // None 表示已停止。停止时把整个队列交给导出方，无需复制。
    active: Mutex<Option<Snapshot>, Intr>,
}

pub struct Snapshot {
    capacity: usize,
    total: usize,
    entries: VecDeque<(usize, Event)>,
}

impl Recorder {
    pub fn new(capacity: usize) -> Self {
        assert!(capacity > 0);
        Self {
            capacity,
            enabled: AtomicBool::new(false),
            active: Mutex::new(None),
        }
    }

    pub fn start(&self) {
        let buffer = Snapshot {
            capacity: self.capacity,
            total: 0,
            entries: VecDeque::with_capacity(self.capacity),
        };
        // 在临界区外分配新队列和释放旧队列。
        let previous = {
            let mut active = self.active.lock();
            let previous = active.replace(buffer);
            self.enabled.store(true, Ordering::Relaxed);
            previous
        };
        drop(previous);
    }

    pub fn record(&self, event: Event) {
        self.record_with_clock(event, timer::clock);
    }

    pub(crate) fn record_with_clock(&self, event: Event, clock: impl FnOnce() -> usize) {
        if !self.enabled.load(Ordering::Relaxed) {
            return;
        }
        let mut active = self.active.lock();
        if let Some(buffer) = active.as_mut() {
            // 读时钟和写记录在同一临界区，防止抢占造成时间倒序。
            let ticks = clock();
            if buffer.entries.len() == buffer.capacity {
                buffer.entries.pop_front();
            }
            buffer.entries.push_back((ticks, event));
            buffer.total += 1;
        }
    }

    pub fn stop(&self) -> Snapshot {
        let mut active = self.active.lock();
        self.enabled.store(false, Ordering::Relaxed);
        active.take().expect("trace is not running")
    }
}

impl Snapshot {
    /// 队列预留的事件存储字节数，按元素实际布局计算。
    #[cfg(feature = "test-trace-bench")]
    pub fn buffer_bytes(&self) -> usize {
        self.entries.capacity() * core::mem::size_of::<(usize, Event)>()
    }

    /// 首行依次为容量、累计写入、当前保留和覆盖条数。
    pub fn dump(&self, out: &mut impl Write) -> fmt::Result {
        let retained = self.entries.len();
        let lost = self.total - retained;
        writeln!(
            out,
            "TRACE_BEGIN {} {} {retained} {lost}",
            self.capacity, self.total
        )?;
        for (index, (ticks, event)) in self.entries.iter().enumerate() {
            let seq = lost + index + 1;
            match event {
                Event::SysEnter { tid, id, arg } => {
                    writeln!(out, "{seq} {ticks} SYS_ENTER {tid} {id} {arg}")?
                }
                Event::SysExit { tid, id, result } => {
                    writeln!(out, "{seq} {ticks} SYS_EXIT {tid} {id} {result}")?
                }
                Event::Switch { prev, next } => {
                    writeln!(out, "{seq} {ticks} SCHED_SWITCH {prev} {next}")?
                }
                Event::PageFault {
                    tid,
                    addr,
                    access,
                    result,
                } => {
                    let access = match access {
                        FaultAccess::Read => "R",
                        FaultAccess::Write => "W",
                        FaultAccess::Execute => "X",
                    };
                    let result = match result {
                        Ok(FaultSource::Mmap) => "MMAP",
                        Ok(FaultSource::Elf) => "ELF",
                        Ok(FaultSource::Stack) => "STACK",
                        Ok(FaultSource::Swap) => "SWAP",
                        Err(FaultError::InvalidAccess) => "INVALID",
                        Err(FaultError::LoadFailed) => "LOAD_FAILED",
                    };
                    writeln!(
                        out,
                        "{seq} {ticks} PAGE_FAULT {tid} {addr} {access} {result}"
                    )?
                }
            }
        }
        writeln!(out, "TRACE_END")
    }
}
