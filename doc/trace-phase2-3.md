# TacOS Trace 第二、三阶段开发计划

**先交付两段能讲清楚的演示。** 用 `wait-simple` 回答“父进程等了多久，期间 CPU 在运行谁”。用 `mmap-exit` 回答“映射成功后，子进程何时第一次访问文件页”。有余力再展示退出写回。

## 1. 范围和工时

按一个人熟悉现有代码、有可用 QEMU 环境估算。每行对应一次可独立验收的增量，包含实现、调试和回归。估算不含排查既有并发异常的时间。

| 阶段 | 交付内容 | 可行性 | 工时 | 完成标志 |
| --- | --- | --- | ---: | --- |
| 2A | 宿主机解析、事件计数、系统调用耗时 | 高 | 1～2 h | 交错调用配对正确，时间单位正确，显示丢失条数 |
| 2B | 用户态缺页事件 | 高 | 1～2 h | 区分读、写和取指，显示映射页加载结果或失败原因 |
| 2C | Perfetto 时间线 | 高 | 2～3 h | 能打开两份真实轨迹，读出 CPU 归属、wait 区间和缺页时刻 |
| 3A | 宿主机按 TID 和事件类别筛选 | 高 | 0.5～1 h | 选择父进程后仍能看到它离开和重新获得 CPU 的时刻 |
| 3B | mmap 脏页写回，再扩展到页面驱逐 | 中 | 2～4 h | 证明脏页写回先于 wait 返回，干净页无写回；记录驱逐结果及页面所有者 |
| 3C | 内核记录前按事件类别与 TID 筛选 | 高 | 1～2 h | 长负载只采集系统调用时，八个子进程的 exec 和 wait 均完整 |
| 3D | 用户态 enable、disable、dump | 中 | 3～5 h | 一个用户程序能独立完成一次采集，控制和导出不污染结果 |
| 3E | 扩展 1D 性能实验 | 高 | 1.5～3 h | 对比关闭、全量、筛选三种模式，报告内存、时间、覆盖与异常次数 |

第二阶段约 4～7 小时，第三阶段再加 8～15 小时。只有半天时先做 2A 和 2C 的 CPU、系统调用部分，缺页标记在 2B 完成后补上。主讲并行归并时，把 3C 提到 3B 前面。用户态控制最后做。

## 2. 为什么这样排

在当前 release 内核、单核 QEMU、默认 FCFS 下重新采集了一次。事件数随调度交错变化。

| 负载 | 写入 | 保留 | 覆盖 | 适合展示 |
| --- | ---: | ---: | ---: | --- |
| wait-simple | 592 | 592 | 0 | 7 次系统调用进入、5 次返回、580 次切换 |
| mmap-read | 533 | 533 | 0 | 第一次读映射页 |
| mmap-exit | 1248 | 1248 | 0 | 写映射页、退出、父进程等到结果 |
| exec-multiple | 1864 | 1864 | 0 | 多个子进程，接近容量上限 |
| page-merge-mm | 65934 | 2048 | 63886 | 测试覆盖和采集前筛选 |

最后一项的保留窗口里有 2047 次切换和 1 次系统调用进入。宿主机筛选可以简化展示，内核采集前筛选才能避免早期事件被挤出。默认保持 2048 条，新增事件后复查单条大小和队列总字节数。

## 3. 第二阶段的接口与判断规则

### 2A　先让现有日志回答问题

已实现[宿主机分析脚本](../scripts/trace_report.py)。在仓库根目录运行以下命令。采集使用现有的 `build/disk.img`。后两条命令分析同一次运行，方便核对数字。

```sh
python3 test/trace.py capture wait-twice > wait.log
python3 scripts/trace_report.py --format text < wait.log
python3 scripts/trace_report.py < wait.log > wait.json
```

演示时看最后两行。父进程第一次调用 `wait` 等到子进程退出，返回 81。再次等待同一个子进程时，内核返回 -1。可以对比两次调用的耗时。把程序名换成 `page-merge-mm` 可演示缓冲区覆盖。

脚本从 OpenSBI 启动日志读取时钟频率。若输入只含 TRACE_BEGIN 到 TRACE_END 的快照，使用 `--hz` 指定频率。沿用 [1D 的计时口径](trace-phase1.md)，本机为 `--hz 10000000`，10 个原始计数等于 1 μs。

- 保留序号和时间戳。[现有测试解析器](../test/trace.py) 会丢弃这两列，适合做事件顺序检查。新分析器需要保留它们。
- 默认输出 JSON。字段 `lost` 表示已覆盖条数，`counts` 按事件类型统计保留记录，`calls` 列出完整调用，至少包括 tid、name、result、duration_us。另列未配对条数和不返回的 exit、halt。
- 每个 TID 单独配对，返回时核对调用号。相同时间戳用序号定先后，零耗时合法。缺失任意端点的调用不参与延迟统计。耗时为进入至返回的经过时间，包含阻塞和被抢占时间。
- 终端摘要列出各调用的完成次数、平均耗时和最大耗时。发生覆盖时明确标记“最近 N 条”，记录总数仍使用头部的累计值。

### 2B　分清缺页和页面加载

在 [用户态缺页分支](../src/trap/pagefault.rs#L200) 记录一次处理结果。保留对 supervisor 异常的原有处理。成功时返回前记录，失败时在进程退出前记录。标记时间代表处理完成时刻。

事件格式为 `seq ticks PAGE_FAULT tid addr access result`。地址保留页内偏移。R、W、X 分别表示读、写、取指。MMAP、ELF、STACK、SWAP 表示页面来源，INVALID、LOAD_FAILED 表示无效访问或加载失败。复用加载前的 SPT 快照，优先识别交换页。默认 JSON 的 `faults` 列出所有保留的缺页事件，终端摘要以十六进制显示地址。

[用户缓冲区预加载](../src/mem/userbuf.rs#L190)也会调用页面加载函数。把事件放在用户缺页处理路径，可以避免将预加载计入硬件缺页。新增事件后，用 1D 的 C 组检查了两种负载，每条仍占 40 字节，2048 条共 80 KiB。

### 2C　把时间线分成两层

复用 2A 的解析结果，增加 `--format timeline`，输出 [Perfetto 可导入的 Chrome JSON](https://perfetto.dev/docs/getting-started/other-formats)。在宿主机生成文件，内核继续导出紧凑的文本记录。

- **CPU 轨**用相邻两次切换之间的区间表示谁在运行。单核只有一条 CPU 轨。起止边界缺失时不外推。
- **线程轨**用区间表示系统调用，用瞬时标记表示缺页。wait 跨越调度切换时，父线程的调用区间保持连续。展开子线程可以同时看到运行情况。
- 第一条保留记录为时间零点。所有轨道共用微秒单位。完整区间用 `ph=X`，CPU 区间带 `cat=cpu` 和 `args.tid`，缺页标记带 `ph=i` 和数值地址 `args.addr`。时间线中的 PID 1、2 用于分组，线程轨的 TID 沿用内核编号。快照计数保存在 `metadata` 中。

#### 在仓库根目录生成演示文件

```sh
mkdir -p target/trace-demo
for name in wait-simple mmap-exit; do
    base="target/trace-demo/$name"
    python3 test/trace.py capture "$name" > "$base.log"
    python3 scripts/trace_report.py --format text < "$base.log"
    python3 scripts/trace_report.py --format timeline < "$base.log" > "$base.timeline.json"
done
```

在 [Perfetto](https://ui.perfetto.dev/) 选择 **Open trace file**，打开一个 `*.timeline.json`。展开 TacOS CPU 和 TacOS threads。选中区间后按 F 放大。以下结果来自同一版内核的两次采集，每次运行的时间会变化。

- 打开 `wait-simple`，选中父进程 T3 的 `wait`。这次等待持续 2351 μs，期间子进程 T4 完成三次 `write`。CPU 轨显示了切换过程，父进程最后得到返回值 81。
- 打开 `mmap-exit`，找到 T4 的 `mmap`。它在 28.415 ms 返回。向右看，先有一次 ELF 读缺页，然后在 28.801 ms 出现 `PAGE_FAULT W MMAP 0x10000000`。两者相隔 386 μs，包含返回后执行的指令和缺页处理时间。

已用 Perfetto Trace Processor v60.0 读回以上两份文件，以及 `mmap-read`、`wait-killed` 和 `pt-grow-stack`。逐条核对了 CPU 区间、系统调用和缺页标记的轨道、名称、起点与时长。

## 4. 第三阶段的设计边界

**3A 筛选显示。** 先重建完整区间，再用 `--tid 3` 或 `--event syscall` 选择显示内容。当前用户程序可用 exec 返回的 TID 和线程轨关联。保留原始时间零点，避免筛选后改变时间含义。

**3B 写回与驱逐。** 先覆盖 [解除映射写回](../src/userproc.rs#L580) 和 [驱逐写回](../src/mem/frame.rs#L270)。约定 `WRITEBACK owner_tid page_va bytes UNMAP|EVICT OK|ERROR`。按实际 I/O 结果记录。驱逐事件还要区分发起线程与被驱逐页面的所有者。单独统计 swap 和映射文件写回。使用 mmap-write 验证文件内容确实改变，用 mmap-clean 做对照。

**3C 筛选采集。** 测试入口解析 `trace-events=syscall`，从传给用户程序的参数中移除。筛选在写入缓冲前完成。被筛掉的事件单列，和覆盖条数分开。TID 筛选对切入和切出都生效。缺少完整调度记录时只展示选中线程的已知区间。

**3D 用户控制。** 使用手动模式 `trace-mode=manual`，关闭测试入口的自动启停。先用一个用户程序完成采集、停止、导出。复用 [用户库](../user/lib/usys.pl)、[调用号定义](../user/lib/syscall.h) 和 [分发入口](../src/trap/syscall.rs#L415)，避开已占用的 15、16。控制调用自身排除在追踪外。停止时冻结快照，第一版由内核一次性导出到控制台。原始记录只交给采集发起者。需要返回用户缓冲区时再增加分块读取。

**3E 评测。** 复用 1D 的两种负载、轮换顺序和原始 CSV。增加缺页密集的工作负载、内核过滤对照、每类事件计数、覆盖率和失败次数。采集与导出分开计时。重新测基线，避免把不同版本的内核直接作比。

## 5. 测试入口

在仓库根目录运行 `python3 test/trace_next.py baseline`。将最后一个参数换成下表中的阶段名。测试文件为 [trace_next.py](../test/trace_next.py)。目前应通过 baseline、2a、2b 和 2c。后续测试会在功能缺失时明确报错。

| 参数 | 用例数 | 核心断言 |
| --- | ---: | --- |
| baseline | 3 | 真实 wait 返回 81、子进程无显式写回调用、长任务发生覆盖 |
| 2a | 9 | 交错 wait、端点缺失、相同时间戳、时基检测与换算、空快照、调用号不匹配、覆盖提示和日志校验 |
| 2b | 5 | mmap 首读和首写、非法访问、栈增长、ELF 取指及真实日志摘要 |
| 2c | 5 | CPU 与 wait 区间、缺页标记、截断窗口、空快照、同一时刻的事件顺序 |
| 3a | 2 | 筛选后保留切入和切出边界，调用类别保留进入与返回 |
| 3b | 2 | 子进程退出写回早于 wait 返回，脏页写回而干净页不写回 |
| 3c | 1 | 只采集系统调用后，八个子进程记录完整、覆盖为零 |
| 3d | 1 | 用户程序依次在采集前、中、后执行 close(0)、close(1)、close(2)，日志中只保留 close(1) |

2A、2C、3A 使用已知时间戳的人工输入，便于手算。其余用例在 QEMU 中运行。3D 需要先把新增用户程序编入磁盘镜像。每次变更内核后继续跑 1A～1C，3E 在 1D 上扩展。
