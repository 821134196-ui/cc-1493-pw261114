"""migrate_tree 的验证套件。

覆盖题目要求的三类测试树：
  * 目录改名 + 硬链接关系拆分（test_rename_split_*）
  * 相同内容但不同实体（test_same_content_distinct_entities_*）
  * 复制中写入（test_writer_during_copy_*）
另外覆盖：硬链接组只传一次、copy 模式对比、部分复制后的重扫恢复
（捐赠者复用 + SIGKILL 子进程）、镜像清理、符号链接、dry-run、
CLI/演示脚本端到端，以及一个带随机改名/拆分/写入序列的不变量测试。

运行：
    python3 -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import signal
import stat as stat_mod
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from migrate_tree.engine import (  # noqa: E402
    SourceModified,
    SyncOptions,
    build_link_groups,
    scan_source,
    stable_read,
    sync_tree,
)
from migrate_tree import scenarios as sc  # noqa: E402


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def inode_key(path: Path) -> tuple[int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino)


class TempTreeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="migrate-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def path(self, *parts: str) -> Path:
        return self.tmp.joinpath(*parts)

    def assertBytesEqual(self, path: Path, expected: bytes, msg: str | None = None) -> None:  # noqa: N802
        self.assertTrue(path.is_file(), f"文件不存在: {path}")
        self.assertEqual(path.read_bytes(), expected, msg or f"内容不一致: {path}")


class BasicCopyTests(TempTreeTestCase):
    def test_fresh_copy_preserves_bytes_mode_and_mtime(self) -> None:
        src = self.path("src")
        dst = self.path("dst")
        (src / "d1/d2").mkdir(parents=True)
        payload = b"hello migration\n" * 100
        sc.write_file(src / "d1/a.txt", payload)
        script = src / "d1/run.sh"
        sc.write_file(script, b"#!/bin/sh\necho hi\n", mode=0o755)
        sst = os.stat(script)

        report = sync_tree(src, dst, SyncOptions())
        self.assertTrue(report.ok, report.errors)
        self.assertBytesEqual(dst / "d1/a.txt", payload)
        self.assertBytesEqual(dst / "d1/run.sh", b"#!/bin/sh\necho hi\n")

        dst_script = dst / "d1/run.sh"
        self.assertEqual(stat_mod.S_IMODE(os.stat(dst_script).st_mode), 0o755)
        self.assertEqual(os.stat(dst_script).st_mtime_ns, sst.st_mtime_ns)
        self.assertEqual(os.stat(dst / "d1/a.txt").st_size, len(payload))

        # 第二轮全部增量跳过，且目标 inode 稳定。
        ino_before = os.stat(dst / "d1/a.txt").st_ino
        report2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(report2.ok, report2.errors)
        self.assertEqual(sum(g.bytes_copied for g in report2.groups), 0)
        self.assertTrue(all(g.status == "unchanged" for g in report2.groups))
        self.assertEqual(os.stat(dst / "d1/a.txt").st_ino, ino_before)

    def test_dry_run_writes_nothing(self) -> None:
        src = self.path("src")
        dst = self.path("dst")
        sc.seed_equal_content_tree(src)
        report = sync_tree(src, dst, SyncOptions(dry_run=True))
        self.assertTrue(report.dry_run)
        self.assertTrue(all(g.status == "planned" for g in report.groups))
        self.assertFalse(dst.exists(), "dry-run 不应创建目标目录")
        # 计划里应能看到 add 动作。
        actions = {a["path"]: a["action"] for g in report.groups for a in g.actions}
        self.assertEqual(actions.get("entities/x.txt"), "add")


class HardlinkGroupTests(TempTreeTestCase):
    def _make_triple_group(self, root: Path, payload: bytes) -> Path:
        g = root / "g"
        g.mkdir(parents=True)
        a = g / "a"
        sc.write_file(a, payload)
        os.link(a, g / "b")
        os.link(a, g / "c")
        return g

    def test_group_mode_transfers_once_and_rebuilds_sharing(self) -> None:
        src = self.path("src")
        dst = self.path("dst")
        payload = b"hardlink-group-payload-0123456789\n" * 4000  # ~136 KB
        self._make_triple_group(src, payload)

        report = sync_tree(src, dst, SyncOptions())
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.link_groups, 1)
        gr = report.groups[0]
        self.assertEqual(gr.paths, ["g/a", "g/b", "g/c"])
        self.assertEqual(gr.status, "transferred")
        # 整组只传输一次数据，而不是 3 份。
        self.assertEqual(gr.bytes_copied, len(payload))
        self.assertEqual(gr.hardlinked_commits, 3)
        self.assertEqual(gr.copy_fallback, 0)

        keys = {inode_key(dst / "g" / n) for n in ("a", "b", "c")}
        self.assertEqual(len(keys), 1, "组内三个目标路径必须指向同一 inode")
        self.assertEqual(os.stat(dst / "g/a").st_nlink, 3)
        for n in ("a", "b", "c"):
            self.assertBytesEqual(dst / "g" / n, payload)

        # 第二轮：拓扑与内容都一致 -> 完全跳过。
        report2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(report2.ok, report2.errors)
        self.assertEqual(report2.groups[0].status, "unchanged")
        self.assertEqual(report2.groups[0].bytes_copied, 0)
        self.assertEqual(len({inode_key(dst / "g" / n) for n in "abc"}), 1)

    def test_copy_mode_keeps_entities_independent(self) -> None:
        src = self.path("src")
        dst = self.path("dst")
        payload = b"copy-mode-payload\n" * 1000
        self._make_triple_group(src, payload)

        report = sync_tree(src, dst, SyncOptions(link_mode="copy"))
        self.assertTrue(report.ok, report.errors)
        gr = report.groups[0]
        self.assertEqual(gr.status, "copied")
        self.assertEqual(gr.bytes_copied, 3 * len(payload))
        keys = {inode_key(dst / "g" / n) for n in ("a", "b", "c")}
        self.assertEqual(len(keys), 3, "copy 模式不应重建硬链接共享")
        for n in ("a", "b", "c"):
            self.assertBytesEqual(dst / "g" / n, payload)

    def test_copy_then_group_coalesces_existing_independent_copies(self) -> None:
        """目标端已是三份独立但内容正确的副本时，group 模式重扫应哈希
        复用其中一个作为捐赠者，把其余路径硬链接合并，且零传输。"""
        src = self.path("cross-src")
        dst = self.path("cross-dst")
        payload = b"cross-mode-coalesce-payload\n" * 3000
        self._make_triple_group(src, payload)

        r1 = sync_tree(src, dst, SyncOptions(link_mode="copy"))
        self.assertTrue(r1.ok, r1.errors)
        self.assertEqual(len({inode_key(dst / "g" / n) for n in "abc"}), 3)

        r2 = sync_tree(src, dst, SyncOptions(link_mode="group"))
        self.assertTrue(r2.ok, r2.errors)
        gr = r2.groups[0]
        self.assertEqual(gr.status, "reused")
        self.assertEqual(gr.reused_donor, "g/a")
        self.assertEqual(gr.bytes_copied, 0)
        self.assertEqual(gr.hardlinked_commits, 2)
        self.assertEqual(len({inode_key(dst / "g" / n) for n in "abc"}), 1)
        self.assertEqual(os.stat(dst / "g/a").st_nlink, 3)
        for n in ("a", "b", "c"):
            self.assertBytesEqual(dst / "g" / n, payload)

    def test_inplace_write_through_group_updates_all_with_one_transfer(self) -> None:
        src = self.path("src")
        dst = self.path("dst")
        payload1 = b"group-v1-payload\n" * 5000
        g = self._make_triple_group(src, payload1)
        r1 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r1.ok, r1.errors)

        # 通过其中一个硬链接名原地重写：源端同一 inode 的所有名字一起变。
        payload2 = b"group-v2-CHANGED-PAYLOAD\n" * 5000
        with open(g / "a", "wb") as fh:
            fh.write(payload2)
            fh.flush()
            os.fsync(fh.fileno())

        r2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r2.ok, r2.errors)
        gr = r2.groups[0]
        self.assertEqual(gr.status, "transferred")
        self.assertEqual(gr.bytes_copied, len(payload2), "整组更新仍只传一次")
        for n in ("a", "b", "c"):
            self.assertBytesEqual(dst / "g" / n, payload2)
        self.assertEqual(len({inode_key(dst / "g" / n) for n in "abc"}), 1)
        self.assertEqual(os.stat(dst / "g/a").st_nlink, 3)


class RenameSplitScenarioTests(TempTreeTestCase):
    """场景一：目录改名 + 关系拆分 —— 本工具的核心安全性质。"""

    def test_group_aware_sync_survives_rename_and_split(self) -> None:
        src = self.path("rename-src")
        dst = self.path("rename-dst")
        sc.seed_rename_split_tree(src)

        r1 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r1.ok, r1.errors)
        old_a = dst / "projects/alpha/data.bin"
        old_archive = dst / "archive/alpha-copy.bin"
        self.assertEqual(inode_key(old_a), inode_key(old_archive))
        self.assertEqual(os.stat(old_a).st_nlink, 2)
        self.assertBytesEqual(old_a, sc.SHARED_V1)

        # 源树演进：projects -> work（目录改名），data.bin 被原子替换（拆分）。
        sc.evolve_rename_split(src)

        # 第 2 轮：默认 merge（不删除目标端多余路径）。
        r2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r2.ok, r2.errors)

        # 关键不变量 1：新实体拿到新内容。
        self.assertBytesEqual(dst / "work/alpha/data.bin", sc.SPLIT_V2)
        # 关键不变量 2：旧实体那份内容绝不能被连带覆盖。
        self.assertBytesEqual(dst / "archive/alpha-copy.bin", sc.SHARED_V1)
        # 关键不变量 3：拆分后目标端必须正确断开共享 inode。
        self.assertNotEqual(
            inode_key(dst / "work/alpha/data.bin"),
            inode_key(dst / "archive/alpha-copy.bin"),
        )

        # merge 模式下旧路径仍在，且仍与旧实体兄弟共享同一 inode
        # （“剩余共享关系”在它仍代表正确的旧数据时被保留）。
        legacy = dst / "projects/alpha/data.bin"
        self.assertTrue(legacy.exists())
        self.assertBytesEqual(legacy, sc.SHARED_V1)
        self.assertEqual(inode_key(legacy), inode_key(old_archive))
        self.assertTrue((dst / "work/alpha/notes.txt").is_file())
        self.assertBytesEqual(dst / "work/alpha/notes.txt", b"alpha notes (v1)\n")
        self.assertTrue((dst / "work/beta/intro.txt").is_file())
        self.assertBytesEqual(dst / "work/beta/intro.txt", b"beta intro\n")
        self.assertTrue((dst / "work/alpha/new-in-work.txt").is_file())

        # 再跑一轮：完全收敛、零传输、inode 不再变化。
        ino_work = os.stat(dst / "work/alpha/data.bin").st_ino
        ino_arch = os.stat(dst / "archive/alpha-copy.bin").st_ino
        r2b = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r2b.ok, r2b.errors)
        self.assertEqual(sum(g.bytes_copied for g in r2b.groups), 0)
        self.assertEqual(os.stat(dst / "work/alpha/data.bin").st_ino, ino_work)
        self.assertEqual(os.stat(dst / "archive/alpha-copy.bin").st_ino, ino_arch)

        # 第 3 轮：mirror --delete 清理改名前的旧目录树。
        r3 = sync_tree(src, dst, SyncOptions(delete=True))
        self.assertTrue(r3.ok, r3.errors)
        self.assertFalse((dst / "projects").exists(), "旧目录改名后应被镜像清理")
        self.assertIn("projects/alpha/data.bin", r3.pruned_files)
        self.assertIn("projects/alpha", r3.pruned_dirs)
        # 清理一个硬链接名字不影响另一个名字的数据。
        self.assertBytesEqual(dst / "archive/alpha-copy.bin", sc.SHARED_V1)
        self.assertEqual(os.stat(dst / "archive/alpha-copy.bin").st_nlink, 1)
        self.assertBytesEqual(dst / "work/alpha/data.bin", sc.SPLIT_V2)
        # 工具状态目录在镜像清理中保留。
        self.assertTrue((dst / ".migrate-tree/journal.jsonl").is_file())

    def test_naive_inplace_rename_sync_reproduces_corruption(self) -> None:
        """证明测试树确实能复现题目描述的误覆盖，且问题出在提交方式。"""
        src = self.path("naive-src")
        dst = self.path("naive-dst")
        sc.seed_rename_split_tree(src)
        r1 = sync_tree(src, dst, SyncOptions())  # 先由本工具建立正确的共享拓扑
        self.assertTrue(r1.ok, r1.errors)
        self.assertBytesEqual(dst / "archive/alpha-copy.bin", sc.SHARED_V1)

        sc.evolve_rename_split(src)
        # 反面基线：改名映射 + 原地截断写。
        sc.naive_rename_aware_inplace_sync(src, dst)

        # 新路径内容正确……
        self.assertBytesEqual(dst / "work/alpha/data.bin", sc.SPLIT_V2)
        # ……但共享旧 inode 的另一份文件被误覆盖成了新内容。
        self.assertBytesEqual(
            dst / "archive/alpha-copy.bin",
            sc.SPLIT_V2,
            msg="反面基线应当复现共享 inode 被穿透覆盖的事故",
        )


class EqualContentDistinctEntityTests(TempTreeTestCase):
    """场景二：相同内容、不同实体 —— 共享与正确数据之间的取舍。"""

    def test_equal_bytes_but_distinct_inodes_stay_independent(self) -> None:
        src = self.path("eq-src")
        dst = self.path("eq-dst")
        sc.seed_equal_content_tree(src)

        r = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r.ok, r.errors)

        # 内容相同的两个独立实体：目标端也必须是两个独立 inode。
        x = dst / "entities/x.txt"
        y = dst / "entities/y.txt"
        self.assertBytesEqual(x, sc.IDENTICAL_PAYLOAD)
        self.assertBytesEqual(y, sc.IDENTICAL_PAYLOAD)
        self.assertNotEqual(inode_key(x), inode_key(y),
                            "不能仅凭内容哈希合并不同源实体")

        # 真正的源硬链接组则照常重建共享。
        self.assertEqual(inode_key(dst / "linked/p.txt"),
                         inode_key(dst / "linked/q.txt"))

        # 只演化其中一个实体（原子替换），另一个必须保持自己的数据。
        sc.mutate_one_equal_entity(src)
        r2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r2.ok, r2.errors)
        self.assertBytesEqual(y, sc.IDENTICAL_PAYLOAD)
        self.assertNotEqual(x.read_bytes(), sc.IDENTICAL_PAYLOAD)
        self.assertNotEqual(inode_key(x), inode_key(y))

        # 用 copy 模式跑一个全新目标：同样正确，但连真链接组也不共享，
        # 直观展示“共享程度”是一个可选择的取舍。
        dst_copy = self.path("eq-dst-copy")
        r3 = sync_tree(src, dst_copy, SyncOptions(link_mode="copy"))
        self.assertTrue(r3.ok, r3.errors)
        self.assertBytesEqual(dst_copy / "entities/y.txt", sc.IDENTICAL_PAYLOAD)
        self.assertNotEqual(inode_key(dst_copy / "linked/p.txt"),
                            inode_key(dst_copy / "linked/q.txt"))


class ResumeAndRescanTests(TempTreeTestCase):
    def test_rescan_reuses_committed_donor_and_finishes_group(self) -> None:
        """模拟“上一轮只提交了组内第一个成员就中断”后的重扫恢复。"""
        src = self.path("resume-src")
        dst = self.path("resume-dst")
        g = src / "g"
        g.mkdir(parents=True)
        payload = b"resume-after-partial-copy-payload\n" * 300
        a = g / "a"
        sc.write_file(a, payload)
        os.link(a, g / "b")
        os.link(a, g / "c")
        sst = os.stat(a)

        # ---- 手工布置一个“部分复制后”的目标树 ----
        (dst / "g").mkdir(parents=True)
        donor = dst / "g/a"
        sc.write_file(donor, payload)  # 已完整提交的成员
        os.chmod(donor, stat_mod.S_IMODE(sst.st_mode))
        os.utime(donor, ns=(sst.st_atime_ns, sst.st_mtime_ns))
        # 上一轮崩溃留下的旧暂存半成品。
        old_tmp = dst / ".migrate-tree/tmp/old-run-dead"
        old_tmp.mkdir(parents=True)
        (old_tmp / "g0.data").write_bytes(b"partial-staging-bytes")
        # 目标目录里残留的提交临时文件。
        (dst / "g/.a.migtmp-oldrun-0").write_bytes(b"junk-temp")

        r = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r.ok, r.errors)
        gr = r.groups[0]
        self.assertEqual(gr.status, "reused")
        self.assertEqual(gr.reused_donor, "g/a")
        self.assertEqual(gr.bytes_copied, 0, "应复用已提交成员，不重新传输")
        self.assertEqual(gr.commits, ["g/b", "g/c"])

        for n in ("a", "b", "c"):
            self.assertBytesEqual(dst / "g" / n, payload)
        self.assertEqual(len({inode_key(dst / "g" / n) for n in "abc"}), 1)
        self.assertEqual(os.stat(dst / "g/a").st_nlink, 3)

        # 崩溃残留被清理，本轮暂存目录也已删除。
        self.assertFalse((dst / "g/.a.migtmp-oldrun-0").exists())
        self.assertFalse(old_tmp.exists())
        self.assertEqual(list((dst / ".migrate-tree/tmp").glob("*")), [])

        # 再跑一轮幂等。
        r2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r2.ok, r2.errors)
        self.assertEqual(r2.groups[0].status, "unchanged")

    def test_kill_process_mid_transfer_then_rescan(self) -> None:
        """真实 SIGKILL 杀掉复制中的子进程，再用新进程重扫续跑。"""
        src = self.path("kill-src")
        dst = self.path("kill-dst")
        big_dir = src / "big"
        big_dir.mkdir(parents=True)
        size = 4 * 1024 * 1024
        big = big_dir / "link1.bin"
        with open(big, "wb") as fh:
            fh.truncate(size)  # 稀疏零文件；配合小分块+延迟制造长复制窗口
        os.link(big, big_dir / "link2.bin")

        env = {
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT),
            "MIGRATE_IO_DELAY": "0.05",  # 每个 64KiB 分块睡 50ms
        }
        cmd = [
            sys.executable, "-m", "migrate_tree", "sync",
            str(src), str(dst), "--chunk-size", "65536",
        ]
        proc = subprocess.Popen(
            cmd, cwd=str(REPO_ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        # 等待暂存规范文件开始写入。
        canon: Path | None = None
        deadline = time.time() + 20
        tmp_root = dst / ".migrate-tree/tmp"
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"子进程提前退出 rc={proc.returncode}\n{out}\n{err}")
            candidates = list(tmp_root.glob("*/g*.data")) if tmp_root.exists() else []
            if candidates and candidates[0].stat().st_size > 0:
                canon = candidates[0]
                break
            time.sleep(0.05)
        self.assertIsNotNone(canon, "未观察到暂存传输文件")
        time.sleep(0.3)  # 让它处于复制中途
        proc.send_signal(signal.SIGKILL)
        proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0)

        # 传输未完成时组成员尚未提交。
        self.assertFalse((dst / "big/link1.bin").exists())
        self.assertFalse((dst / "big/link2.bin").exists())

        # 重新扫描续跑（去掉注入延迟）。
        env2 = {k: v for k, v in os.environ.items() if k != "MIGRATE_IO_DELAY"}
        env2["PYTHONPATH"] = str(REPO_ROOT)
        rerun = subprocess.run(
            [sys.executable, "-m", "migrate_tree", "sync", str(src), str(dst),
             "--chunk-size", "65536", "--json"],
            cwd=str(REPO_ROOT), env=env2, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        report = json_loads(rerun.stdout)
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["groups"][0]["bytes_copied"], size)

        self.assertEqual(sha256_file(dst / "big/link1.bin"), sha256_file(big))
        self.assertEqual(sha256_file(dst / "big/link2.bin"), sha256_file(big))
        self.assertEqual(inode_key(dst / "big/link1.bin"),
                         inode_key(dst / "big/link2.bin"))
        self.assertEqual(os.stat(dst / "big/link1.bin").st_nlink, 2)
        # 崩溃残留暂存与本轮暂存均已清理。
        self.assertEqual(list((dst / ".migrate-tree/tmp").glob("*")), [])


class WriterDuringCopyTests(TempTreeTestCase):
    """场景三：复制过程中源文件被持续写入。"""

    def test_concurrent_writer_converges_on_rescan(self) -> None:
        src = self.path("write-src")
        dst = self.path("write-dst")
        _tree, target = sc.build_writer_tree(src, size=65_536)

        writer = sc.VersionWriter(target, rounds=240, period=0.002, size=65_536)
        writer.start()
        try:
            r1 = sync_tree(
                src, dst, SyncOptions(stable_timeout=15.0, chunk_size=65_536)
            )
        finally:
            writer.join(timeout=20)
        self.assertFalse(writer.is_alive(), "写入线程未在预期时间内结束")
        self.assertTrue(r1.ok, r1.errors)

        # 第一轮落盘的每个文件都必须是某个完整版本（定长、版本头合法），
        # 且组内两路径共享同一 inode —— 不允许撕裂/串写。
        for name in ("a.dat", "b.dat"):
            data = (dst / "live" / name).read_bytes()
            self.assertEqual(len(data), 65_536)
            self.assertEqual(data[:1], b"V")
            self.assertEqual(data[9:10], b"|")
            version = int(data[1:9])
            self.assertGreaterEqual(version, 0)
            self.assertLess(version, 240)
        self.assertEqual(inode_key(dst / "live/a.dat"),
                         inode_key(dst / "live/b.dat"))

        # 写入停止后再次重扫，必须精确收敛到最终版本且共享关系保持。
        r2 = sync_tree(
            src, dst, SyncOptions(stable_timeout=15.0, chunk_size=65_536)
        )
        self.assertTrue(r2.ok, r2.errors)
        final = writer.final_payload()
        self.assertBytesEqual(dst / "live/a.dat", final)
        self.assertBytesEqual(dst / "live/b.dat", final)
        self.assertEqual(inode_key(dst / "live/a.dat"),
                         inode_key(dst / "live/b.dat"))

    def test_stable_read_retries_until_midcopy_rewrite_settles(self) -> None:
        """用 io_delay 人为拉长首次读取窗口，期间源文件被改写一次：
        stable_read 必须作废首次尝试并重试，最终拿到改写后的完整内容。"""
        src = self.path("stable-src")
        dst_tmp = self.path("stable-tmp.data")
        src.mkdir(parents=True)
        original = b"A" * (256 * 1024)
        rewritten = b"B" * (256 * 1024)
        target = src / "live.dat"
        target.write_bytes(original)

        def rewrite_once() -> None:
            time.sleep(0.1)  # 落在第一次尝试的分块睡眠窗口内
            with open(target, "wb") as fh:
                fh.write(rewritten)
                fh.flush()
                os.fsync(fh.fileno())

        t = threading.Thread(target=rewrite_once, daemon=True)
        t.start()
        opts = SyncOptions(stable_timeout=10.0, chunk_size=64 * 1024, io_delay=0.15)
        digest, size, attempts = stable_read(target, opts, dst_tmp=dst_tmp)
        t.join(timeout=5)

        self.assertEqual(size, len(rewritten))
        self.assertEqual(digest, hashlib.sha256(rewritten).hexdigest())
        self.assertEqual(dst_tmp.read_bytes(), rewritten)
        self.assertGreaterEqual(attempts, 2, "首次尝试应检测到写入并重试")

    def test_unstable_group_failure_is_contained_without_partial_commit(self) -> None:
        """传输阶段抛出 SourceModified 时：报告记错误、同组不提交、
        其他组不受影响，目标路径不会出现半成品。"""
        src = self.path("fail-src")
        dst = self.path("fail-dst")
        sc.build_writer_tree(src, size=4096)
        # 再加一个不受故障影响的普通组。
        sc.write_file(src / "ok/keep.txt", b"other-group-ok\n")

        import migrate_tree.engine as engine_mod

        real_stable_read = engine_mod.stable_read

        def fake_stable_read(source, options, dst_tmp=None):
            if "live" in str(source):
                raise SourceModified("simulated persistent change")
            return real_stable_read(source, options, dst_tmp=dst_tmp)

        with mock.patch.object(engine_mod, "stable_read", side_effect=fake_stable_read):
            r = sync_tree(src, dst, SyncOptions())

        self.assertFalse(r.ok)
        self.assertTrue(any("simulated persistent change" in e for e in r.errors))
        failed = [g for g in r.groups if g.status == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].paths, ["live/a.dat", "live/b.dat"])
        # 故障组的成员路径尚未提交。
        self.assertFalse((dst / "live/a.dat").exists())
        self.assertFalse((dst / "live/b.dat").exists())
        # 其他组照常完成。
        self.assertBytesEqual(dst / "ok/keep.txt", b"other-group-ok\n")
        # 下一轮（不再故障）重扫即可收敛。
        r2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r2.ok, r2.errors)
        self.assertTrue((dst / "live/a.dat").is_file())
        self.assertEqual(inode_key(dst / "live/a.dat"),
                         inode_key(dst / "live/b.dat"))


class PruneAndSymlinkTests(TempTreeTestCase):
    def test_delete_prunes_stale_paths_and_empty_dirs(self) -> None:
        src = self.path("prune-src")
        dst = self.path("prune-dst")
        sc.write_file(src / "keep.txt", b"keep\n")
        dst.mkdir(parents=True)
        sc.write_file(dst / "stale.txt", b"stale\n")
        sc.write_file(dst / "olddir/deep/gone.txt", b"gone\n")
        sc.write_file(dst / "keep.txt", b"keep\n")  # 同内容占位

        r = sync_tree(src, dst, SyncOptions(delete=True))
        self.assertTrue(r.ok, r.errors)
        self.assertTrue((dst / "keep.txt").is_file())
        self.assertFalse((dst / "stale.txt").exists())
        self.assertFalse((dst / "olddir").exists())
        self.assertIn("stale.txt", r.pruned_files)

        # 不带 --delete 时多余路径保留。
        dst2 = self.path("prune-dst2")
        sc.write_file(dst2 / "extra.txt", b"extra\n")
        r2 = sync_tree(src, dst2, SyncOptions(delete=False))
        self.assertTrue(r2.ok, r2.errors)
        self.assertTrue((dst2 / "extra.txt").exists())
        self.assertTrue((dst2 / "keep.txt").is_file())

    def test_symlinks_are_recreated_and_not_followed(self) -> None:
        src = self.path("link-src")
        dst = self.path("link-dst")
        sc.write_file(src / "real.txt", b"real bytes\n")
        os.symlink("real.txt", src / "alias.txt")
        os.symlink("does-not-exist", src / "dangle.txt")

        r = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r.ok, r.errors)
        self.assertTrue((dst / "alias.txt").is_symlink())
        self.assertEqual(os.readlink(dst / "alias.txt"), "real.txt")
        self.assertEqual((dst / "alias.txt").read_bytes(), b"real bytes\n")
        self.assertTrue((dst / "dangle.txt").is_symlink())
        self.assertEqual(os.readlink(dst / "dangle.txt"), "does-not-exist")

        r2 = sync_tree(src, dst, SyncOptions())
        self.assertTrue(r2.ok, r2.errors)
        self.assertEqual(r2.symlinks_synced, [])


class FuzzSequenceTests(TempTreeTestCase):
    """随机执行改名/拆分/硬链接/原地写/删除，每步后同步并校验不变量。"""

    def test_randomized_evolution_keeps_data_and_groups(self) -> None:
        rng = random.Random(20261207)
        src = self.path("fuzz-src")
        dst = self.path("fuzz-dst")
        src.mkdir(parents=True)
        (src / "root-file.txt").write_bytes(b"seed\n")
        os.link(src / "root-file.txt", src / "root-link.txt")

        def all_files() -> list[Path]:
            return [p for p in src.rglob("*") if p.is_file() and not p.is_symlink()]

        def all_dirs() -> list[Path]:
            return [p for p in src.rglob("*") if p.is_dir()]

        for step in range(18):
            op = rng.randrange(6)
            files = all_files()
            if op == 0 or not files:
                p = src / f"newdir{step}" / f"file_{rng.randrange(1000)}.bin"
                sc.write_file(p, rng.randbytes(rng.randrange(1, 4096)))
            elif op == 1:  # 原地重写
                p = rng.choice(files)
                with open(p, "wb") as fh:
                    fh.write(rng.randbytes(rng.randrange(1, 4096)))
            elif op == 2:  # 原子替换 -> 关系拆分
                p = rng.choice(files)
                tmp = p.parent / f".tmp-{step}-{rng.randrange(1 << 30)}"
                sc.write_file(tmp, rng.randbytes(rng.randrange(1, 4096)))
                os.replace(tmp, p)
            elif op == 3:  # 新增硬链接名
                p = rng.choice(files)
                new_rel_dir = src / f"linkdir{step % 3}"
                new_rel_dir.mkdir(exist_ok=True)
                np = new_rel_dir / f"hard-{rng.randrange(100000)}.dat"
                if not np.exists():
                    os.link(p, np)
            elif op == 4 and all_dirs():  # 目录改名
                d = rng.choice(all_dirs())
                nd = d.parent / f"{d.name}_renamed_{step}"
                if not nd.exists():
                    os.rename(d, nd)
            elif op == 5 and files:  # 删除一个路径
                rng.choice(files).unlink()

            delete = bool(rng.getrandbits(1))
            r = sync_tree(src, dst, SyncOptions(delete=delete))
            self.assertTrue(r.ok, f"step {step} op {op}: {r.errors}")

            # 不变量 A：源端每个现存文件在目标端都有逐字节一致的副本。
            for sp in all_files():
                rel = sp.relative_to(src)
                dp = dst / rel
                self.assertTrue(dp.is_file(), f"step {step}: 缺少目标 {rel}")
                self.assertEqual(dp.read_bytes(), sp.read_bytes(),
                                 f"step {step}: 内容不一致 {rel}")

            # 不变量 B：源端观察到的每个多路径链接组，目标端必须同 inode。
            _dirs, sf, _symlinks, _skipped = scan_source(src)
            groups = build_link_groups(sf)
            for fid, members in groups.items():
                if len(members) < 2:
                    continue
                keys = set()
                for m in members:
                    dp = dst / m.rel
                    self.assertTrue(dp.is_file(), f"step {step}: 组路径缺失 {m.rel}")
                    keys.add(inode_key(dp))
                self.assertEqual(len(keys), 1,
                                 f"step {step}: 链接组 {fid} 共享丢失: "
                                 f"{[m.rel for m in members]}")

            # 不应残留任何提交临时文件。
            leftovers = [p for p in dst.rglob("*") if ".migtmp-" in p.name]
            self.assertEqual(leftovers, [])


class CliAndScenarioTests(TempTreeTestCase):
    def test_cli_sync_json_and_inspect(self) -> None:
        src = self.path("cli-src")
        dst = self.path("cli-dst")
        sc.seed_rename_split_tree(src)

        proc = subprocess.run(
            [sys.executable, "-m", "migrate_tree", "sync", str(src), str(dst), "--json"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json_loads(proc.stdout)
        self.assertTrue(report["ok"], report["errors"])
        # 一个硬链接组 + notes.txt + intro.txt 两个单文件组。
        self.assertEqual(report["link_groups"], 3)

        inspect = subprocess.run(
            [sys.executable, "-m", "migrate_tree", "inspect", str(src), "--json"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        )
        self.assertEqual(inspect.returncode, 0, inspect.stderr)
        view = json_loads(inspect.stdout)
        hard = [g for g in view["groups"] if g["hardlinked"]]
        self.assertEqual(len(hard), 1)
        self.assertEqual(set(hard[0]["paths"]),
                         {"projects/alpha/data.bin", "archive/alpha-copy.bin"})

    def test_scenario_demo_module_runs_end_to_end(self) -> None:
        root = self.path("demo-root")
        proc = subprocess.run(
            [sys.executable, "-m", "migrate_tree.scenarios", str(root)],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("事故复现: True", proc.stdout)
        self.assertIn("== 演示完成 ==", proc.stdout)
        # 演示目录确实留下了三轮迁移后的正确树。
        self.assertEqual(
            (root / "rename-split/dst-good/archive/alpha-copy.bin").read_bytes(),
            sc.SHARED_V1,
        )


def json_loads(text: str):
    import json

    # CLI --json 时 stdout 只有 JSON；宽容地截取首个 '{' 起的内容。
    start = text.find("{")
    return json.loads(text[start:])


if __name__ == "__main__":
    unittest.main(verbosity=2)
