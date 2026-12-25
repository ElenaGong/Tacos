//! 用相同的执行和等待路径测量三组负载。只在测试内核中编译。
use alloc::string::ToString;
use alloc::vec;

use crate::fs::{disk::DISKFS, FileSys};
use crate::sbi::timer::clock;
#[cfg(feature = "trace")]
use crate::trace::TRACE;
use crate::userproc;

pub fn main(args: &str) {
    let (group, name) = args.split_once(' ').expect("expected group and program");
    let argv = vec![name.to_string()];
    let file = DISKFS.open(name.into()).unwrap();

    #[cfg(not(feature = "trace"))]
    assert_eq!(group, "A");
    #[cfg(feature = "trace")]
    match group {
        "B" => {
            // 预先初始化记录器，计时期间保持关闭。
            TRACE.start();
            drop(TRACE.stop());
        }
        "C" => TRACE.start(),
        _ => panic!("expected B or C"),
    }

    let start = clock();
    let status = userproc::wait(userproc::execute(file, argv));
    let elapsed = clock() - start;
    assert_eq!(status, Some(0));

    #[cfg(feature = "trace")]
    if group == "C" {
        let snapshot = TRACE.stop();
        let start = clock();
        snapshot
            .dump(&mut crate::sbi::console::stdout().lock())
            .unwrap();
        let dump_ticks = clock() - start;
        kprint!("TRACE_DUMP {} {}\n", dump_ticks, snapshot.buffer_bytes());
    }
    kprint!("TRACE_BENCH {} {} {}\n", group, name, elapsed);
}
