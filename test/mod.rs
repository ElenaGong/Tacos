#![allow(dead_code, static_mut_refs)]

use alloc::sync::Arc;

use crate::sync::Semaphore;

mod schedule;
#[cfg(feature = "test-trace-bench")]
mod trace_bench;
mod unit;
pub mod user;

pub fn main(sema: Arc<Semaphore>, _bootargs: &str) {
    #[cfg(feature = "test-trace-bench")]
    trace_bench::main(_bootargs);

    #[cfg(feature = "test-unit")]
    unit::main();

    #[cfg(all(
        feature = "trace",
        any(feature = "test-user", feature = "test-schedule")
    ))]
    crate::trace::TRACE.start();

    #[cfg(feature = "test-user")]
    user::main(_bootargs);

    #[cfg(feature = "test-schedule")]
    schedule::main(_bootargs);

    #[cfg(all(
        feature = "trace",
        any(feature = "test-user", feature = "test-schedule")
    ))]
    {
        let snapshot = crate::trace::TRACE.stop();
        // 用户程序的最后一行可能没有换行。
        kprint!("\n");
        snapshot
            .dump(&mut crate::sbi::console::stdout().lock())
            .unwrap();
    }

    kprintln!("Leaving test...");
    sema.up();
}
