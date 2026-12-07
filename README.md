# migrate-tree —— 链接组感知的本地文件树增量迁移工具

一个只用 Python 标准库实现的本地文件树增量复制工具。它把**源端观察到的硬链接组
（同一 `(st_dev, st_ino)` 的所有路径）**作为扫描、传输、提交的调度单位，
在目录改名、链接关系拆分、部分复制中断、复制中写入等情况下，保证
**每个目标路径的数据正确**，并在源树仍共享的前提下尽量保留目标端的共享关系。

## 它解决什么问题

普通的“按相对路径做增量”的复制逻辑（`rsync` 式路径比对 + 原地写）在下面的
演化序列中会出事故：

1. 第一轮源树里 `projects/alpha/data.bin` 与 `archive/alpha-copy.bin` 是
   硬链接（同一 inode，内容 `V1`）。工具据此在目标端也建成硬链接
   `D/projects/alpha/data.bin` ⇄ `D/archive/alpha-copy.bin`（目标 inode `J`）。
2. 第二轮源树演化：
   - 目录改名 `projects/` → `work/`；
   - `work/alpha/data.bin` 被编辑器用“写临时文件 + rename”替换成新实体
     （内容 `V2`，新 inode）；`archive/alpha-copy.bin` 仍是旧实体 `V1`。
3. 一个**路径增量 + 改名映射 + 原地截断写**的实现会把目标端目录 rename 成
   `D/work/`，然后 `open("D/work/alpha/data.bin", "wb")` 直接写 `V2`。
   该路径与 `D/archive/alpha-copy.bin` 共享 inode `J`，于是**另一份本应保留
   `V1` 的文件被一起覆盖**。

测试 `test_naive_inplace_rename_sync_reproduces_corruption` 用一个最小反面基线
复现了这次覆盖；`test_group_aware_sync_survives_rename_and_split` 验证本工具
在同一棵测试树上两轮/三轮同步后所有数据正确、共享关系按源端新拓扑正确地
断开或保留。

## 设计：扫描、传输、提交都由源端链接组决定

```
扫描源树（确定性深度优先，排序目录项）
   └─ 按 (dev, ino) 归组，按首次观察顺序给组编号 seq=0,1,2,…
扫描目标树（跳过 .migrate-tree/ 状态目录与 *.migtmp-* 崩溃残留）
   └─ 对每个链接组（严格按 seq 顺序）执行：
        1. 快速路径：所有成员元数据(size,mtime_ns)一致且目标已统一 inode → skip
        2. 捐赠者复用：某个目标成员元数据一致且 SHA-256 与源一致
                       → 直接以它为规范 inode（断点续跑，0 传输）
        3. 否则把组数据稳定读取一次到 D/.migrate-tree/tmp/<run>/g<seq>.data
           （读取前后比对 dev/ino/size/mtime/ctime，变化则重试）
        4. 组内每个成员：在其所在目录建指向规范 inode 的临时硬链接
           （失败则退化为独立复制），再 os.replace 原子替换目标路径
        5. 删除暂存规范名；所有成员最终指向同一 inode
   └─ 符号链接重建 → 可选 --delete 镜像清理 → 自底向上恢复目录权限/时间戳
每轮都重新扫描两侧；JSONL 日志记录 scan:groups 顺序与每组 transfer/commit 事件
```

关键安全性质：

- **提交永远是“临时名 + `os.replace`”，绝不 `O_TRUNC` 原地写目标路径。**
  `replace` 只替换目录项，旧 inode 若还被兄弟路径引用，其数据原样保留。
- **一组只传一次数据**，再用硬链接把组内所有路径指向同一规范 inode；
  报告里 `bytes_copied` 是组大小而不是“路径数 × 大小”
  （见 `test_group_mode_transfers_once_and_rebuilds_sharing`、
  `test_inplace_write_through_group_updates_all_with_one_transfer`）。
- **共享权威是 inode 身份，不是内容哈希。** 内容相同但不同 inode 的两个实体
  默认在目标端保持独立（`--link group`），避免把未来会独立演化的文件绑死；
  `--link copy` 则连源端真硬链接也不重建，用于显式选择“完全隔离”。
- **中断可恢复**：传输中途被 SIGKILL 只留下暂存半成品（不会有目标半成品，
  因为提交在传输+校验之后）；已提交的组成员可被下一轮哈希校验后复用为
  捐赠者，只补链接、不重传。测试覆盖了“手工布置部分复制状态”和
  “子进程传输中 SIGKILL 后重跑”两种恢复路径。
- **复制中写入**：稳定读取带身份比对与重试预算；写入停止后的下一次重扫
  精确收敛到最终版本（`test_concurrent_writer_converges_on_rescan`）。

### 共享关系 vs 正确数据的取舍

| 情形 | 工具行为 | 取舍含义 |
| --- | --- | --- |
| 源端同 inode 的多路径，内容稳定 | 目标端重建硬链接，组内一次传输 | 最大化共享、节省空间与 I/O |
| 源端关系拆分（改名/原子替换后成员 inode 不同） | 新实体走新规范 + 原子替换；旧共享 inode 只被仍代表旧实体的路径持有 | **正确性优先**：主动断开错误的共享，而不是穿透覆盖 |
| `merge`（默认，不加 `--delete`） | 改名前的旧路径保留；若它与存活的旧实体路径仍共享 inode，共享继续存在 | 残留共享可能包含“源树已改名走的旧路径”，但数据仍正确 |
| `--delete`（mirror） | 清理源端已不存在的路径与空目录；删除一个硬链接名不影响其他名字的数据 | 目标拓扑收敛到源端当前观察到的链接组 |
| 相同内容、不同实体 | 不按哈希合并，目标端是独立 inode | 放弃“内容去重”的省空间收益，换取实体独立演化的安全 |
| `--link copy` | 每个路径独立复制 | 完全不保留共享，隔离最强、占用最多 |

## 用法

要求 Python 3.9+，**无第三方依赖**。

```bash
# 直接在仓库根目录运行（或 pip install -e . 后使用 migrate-tree 命令）
python3 -m migrate_tree sync /path/to/source /path/to/destination [选项]

# 查看源端观察到的链接组顺序（扫描结果，不写任何东西）
python3 -m migrate_tree inspect /path/to/source [--json]

# 只看计划，不写目标
python3 -m migrate_tree sync SRC DST --dry-run

# 机器可读报告
python3 -m migrate_tree sync SRC DST --json
```

`sync` 选项：

| 选项 | 默认 | 说明 |
| --- | --- | --- |
| `--link {group,copy}` | `group` | `group`=按源链接组重建硬链接并组内单次传输；`copy`=逐路径独立复制 |
| `--delete` | 关 | 镜像模式，删除目标端多余文件/符号链接/空目录（保留 `.migrate-tree/`） |
| `--dry-run` | 关 | 只扫描与输出每个路径的 `add/update/relink/skip` 计划，不创建任何文件 |
| `--verify` | 关 | 提交后重新哈希目标文件与组规范内容比对 |
| `--stable-timeout SEC` | `20` | 复制期间源文件持续变化时等待稳定的预算 |
| `--chunk-size N` | `1048576` | 复制/哈希分块大小 |
| `--json` | 关 | 输出完整 `SyncReport` JSON（含每组状态、字节数、提交方式、错误） |

环境变量 `MIGRATE_IO_DELAY`（每个分块睡眠秒数）仅用于测试制造复制窗口；
`MIGRATE_STABLE_TIMEOUT` 可覆盖默认稳定预算。

退出码：`0` 成功；`1` 参数/路径错误；`3` 有链接组或条目失败（报告 `errors`
非空，已成功的组照常落盘，重跑即可续收敛）。

工具在目标树内维护 `.migrate-tree/`：`journal.jsonl`（有序事件日志）与
`last-report.json`（最近一次报告），以及 `tmp/<run-id>/` 暂存区（每轮开始
重置、结束清理）。扫描与 `--delete` 都不会触碰该目录。

## 测试树与验证

```bash
./scripts/run_tests.sh                 # 等价于下面的 unittest 发现
# 或：
python3 -m unittest discover -s tests -t . -v
```

19 个测试全部基于标准库 `unittest`，在 `/tmp`（overlay）与 `/workspace`
（9p 挂载，已手工验证硬链接/原子 rename 语义）均可运行。覆盖矩阵：

| 题目要求 | 测试 |
| --- | --- |
| 目录改名 + 关系拆分 | `RenameSplitScenarioTests.test_group_aware_sync_survives_rename_and_split`（三轮：初迁→改名拆分 merge→mirror；断言 V1/V2 各归各位、inode 正确分合、幂等、清理） |
| 事故反面复现 | `...test_naive_inplace_rename_sync_reproduces_corruption`（最小危险基线证明测试树能触发误覆盖） |
| 相同内容不同实体 | `EqualContentDistinctEntityTests.test_equal_bytes_but_distinct_inodes_stay_independent`（同字节不同 inode 不合并；改一个不影响另一个；`copy` 模式对照） |
| 复制中写入 | `WriterDuringCopyTests.test_concurrent_writer_converges_on_rescan`（后台线程 240 版原地重写；断言无撕裂、组内共享、停写后重扫精确收敛）；`...test_stable_read_retries_until_midcopy_rewrite_settles`（确定性重试收敛）；`...test_unstable_group_failure_is_contained_without_partial_commit`（故障隔离 + 下轮恢复） |
| 部分复制后重新扫描 | `ResumeAndRescanTests.test_rescan_reuses_committed_donor_and_finishes_group`（伪造“提交一个成员后崩溃”，断言零传输复用捐赠者补齐链接、残留清理）；`...test_kill_process_mid_transfer_then_rescan`（子进程大文件+分块延迟，传输中 `SIGKILL`，新进程重跑成功且共享为 2 链接） |
| 链接组语义 | 组内只传一次、三成员同 inode、nlink=3；`--link copy` 全独立；组内原地写一次更新全组且仍共享；`copy` 首轮产生的三份独立副本在 `group` 次轮被哈希复用捐赠者合并（零传输） |
| 其他 | 字节/权限/mtime 保持；dry-run 零写入；`--delete` 清理；符号链接不跟随；CLI JSON/inspect；演示模块端到端；**18 步随机改名/拆分/硬链接/原地写/删除序列后的逐文件字节不变量与链接组拓扑不变量**（`FuzzSequenceTests`，固定种子可复现） |

手动查看同一套场景的叙述性演示（会在指定目录构造两棵完整测试树并运行
正确工具与反面基线）：

```bash
python3 -m migrate_tree.scenarios /tmp/migrate-demo
```

## 代码结构

```
migrate_tree/
  engine.py       # 扫描、链接组归组、稳定读取、组执行/原子提交、清理、报告
  cli.py          # argparse CLI：sync / inspect / --json / --dry-run
  __main__.py     # python -m migrate_tree
  scenarios.py    # 三类测试树构造器、反面基线、可运行演示 main()
tests/
  test_engine.py  # 18 个 unittest（含子进程 SIGKILL、并发写入、随机序列）
scripts/run_tests.sh
pyproject.toml    # 无依赖打包；可选 pip install -e . 提供 migrate-tree 命令
```

## 边界与限制

- 并发写入是“尽力获得稳定快照 + 重扫收敛”：若源文件在整个同步期间持续
  变化且超过 `--stable-timeout`，对应组报错且不提交半成品；写入停止后重跑
  即收敛（这也是“处理部分复制后的重新扫描”的一般机制）。
- 硬链接提交要求规范文件与目标成员在同一文件系统（规范暂存区位于目标树
  内，天然满足）；`os.link` 失败（如某些网络文件系统不支持硬链接）时
  自动退化为逐成员复制，数据正确性不受影响，仅共享降级（报告中
  `copy_fallback` 计数）。
- 符号链接按链接本身复制（不跟随）；FIFO/socket/设备等特殊条目跳过并
  记入报告 `skipped`。
- 工具不做跨内容的去重合并（即使哈希相同），这是刻意的正确性优先选择；
  若未来需要内容寻址去重，应在确认写入模式（所有更新都走原子替换）后
  作为独立显式模式加入，而不是改变 inode 身份分组的默认语义。
