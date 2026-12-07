"""题目要求的测试树构造器与教学用反面基线。

这些构造器同时被 ``tests/test_engine.py`` 和 ``python -m migrate_tree.scenarios``
演示脚本使用，保证“测试树”与文档演示是同一套场景。

覆盖场景
--------
1. ``seed_rename_split_tree`` + ``evolve_rename_split``：
   目录改名（projects -> work）+ 硬链接关系拆分（编辑器式原子替换）。
2. ``seed_equal_content_tree``：相同内容、不同 inode 的独立实体，
   外加一组真正的硬链接作为对照。
3. ``build_writer_tree`` + :class:`VersionWriter`：复制过程中持续写入。
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

# 固定、可识别的内容，便于断言“没有撕裂/串数据”。
SHARED_V1 = b"ALPHA-SHARED-V1-CONTENT\n" * 256          # 16 * 256 = 4096 B
SPLIT_V2 = b"ALPHA-SPLIT-V2-NEW-ENTITY-CONTENT\n" * 300  # 28 * 300 = 8400 B
IDENTICAL_PAYLOAD = b"IDENTICAL-CONTENT-BUT-DISTINCT-INODES\n" * 128  # 34*128
LINK_PAYLOAD = b"REAL-HARDLINK-GROUP-PAYLOAD\n" * 200


def write_file(path: Path, data: bytes, mode: int | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    if mode is not None:
        os.chmod(path, mode)
    return path


def reset_dir(root: str | Path) -> Path:
    root = Path(root)
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# 场景一：目录改名 + 链接关系拆分
# ---------------------------------------------------------------------------


def seed_rename_split_tree(root: str | Path) -> Path:
    """构造第 1 轮源树：

    ``projects/alpha/data.bin`` 与 ``archive/alpha-copy.bin`` 是同一 inode
    的硬链接（内容 SHARED_V1）；另有 notes/intro 等普通文件。
    """
    root = reset_dir(root)
    write_file(root / "projects/alpha/data.bin", SHARED_V1)
    (root / "archive").mkdir(parents=True, exist_ok=True)
    os.link(root / "projects/alpha/data.bin", root / "archive/alpha-copy.bin")
    write_file(root / "projects/alpha/notes.txt", b"alpha notes (v1)\n")
    write_file(root / "projects/beta/intro.txt", b"beta intro\n")
    return root


def evolve_rename_split(src: str | Path, split_content: bytes = SPLIT_V2) -> None:
    """把源树演进到第 2 轮：

    1. 整个 ``projects`` 目录改名为 ``work``（目录改名，inode 不变）；
    2. 用“写临时文件 + rename”的编辑器方式替换
       ``work/alpha/data.bin``，使其成为新 inode（关系拆分）；
       ``archive/alpha-copy.bin`` 仍指向旧 inode、保留 SHARED_V1。
    """
    src = Path(src)
    os.rename(src / "projects", src / "work")

    target = src / "work/alpha/data.bin"
    tmp = target.parent / ".data.bin.editor-tmp"
    write_file(tmp, split_content)
    os.replace(tmp, target)

    write_file(src / "work/alpha/new-in-work.txt", b"created after rename\n")


def naive_rename_aware_inplace_sync(src: str | Path, dst: str | Path) -> None:
    """教学用**反面基线**：路径增量 + 改名映射 + 原地截断写。

    它先把源端的目录改名直接映射成目标端 ``projects -> work`` 的 rename
    （于是目标端 ``work/alpha/data.bin`` 与 ``archive/alpha-copy.bin``
    仍共享旧 inode），随后对变化文件以 ``open(path, "wb")`` 原地写入。
    写入会穿透共享 inode，把兄弟路径 ``archive/alpha-copy.bin`` 的
    旧内容一起覆盖 —— 这正是题目要求防范的事故。
    """
    src = Path(src)
    dst = Path(dst)
    dst.mkdir(parents=True, exist_ok=True)

    old_dir = dst / "projects"
    new_dir = dst / "work"
    if old_dir.is_dir() and (src / "work").is_dir() and not new_dir.exists():
        os.rename(old_dir, new_dir)

    for sp in sorted(src.rglob("*")):
        if sp.is_dir() or sp.is_symlink():
            continue
        rel = sp.relative_to(src)
        dp = dst / rel
        dp.parent.mkdir(parents=True, exist_ok=True)
        with open(dp, "wb") as fh:  # 危险：原地截断写共享 inode
            fh.write(sp.read_bytes())


# ---------------------------------------------------------------------------
# 场景二：相同内容、不同实体
# ---------------------------------------------------------------------------


def seed_equal_content_tree(root: str | Path) -> Path:
    """``entities/x.txt`` 与 ``entities/y.txt`` 内容完全相同但分别创建
    （不同 inode）；``linked/p.txt`` 与 ``linked/q.txt`` 是真正的硬链接组。
    """
    root = reset_dir(root)
    write_file(root / "entities/x.txt", IDENTICAL_PAYLOAD)
    write_file(root / "entities/y.txt", IDENTICAL_PAYLOAD)
    write_file(root / "linked/p.txt", LINK_PAYLOAD)
    os.link(root / "linked/p.txt", root / "linked/q.txt")
    return root


def mutate_one_equal_entity(src: str | Path) -> None:
    """只改写相同内容对中的一个实体（原子替换，形成新 inode）。"""
    src = Path(src)
    target = src / "entities/x.txt"
    tmp = target.parent / ".x.editor-tmp"
    write_file(tmp, b"X-ONLY-NEW-CONTENT-AFTER-SPLIT\n" * 64)
    os.replace(tmp, target)


# ---------------------------------------------------------------------------
# 场景三：复制中写入
# ---------------------------------------------------------------------------


def version_payload(version: int, size: int = 65_536) -> bytes:
    head = f"V{version:08d}|".encode("ascii")
    fill = bytes([65 + (version % 26)])
    return head + fill * (size - len(head))


class VersionWriter(threading.Thread):
    """在指定路径上反复以“整文件原地重写”方式写入带版本号的定长内容。

    每个版本都是一次完整的 ``write`` + fsync；线程结束后源文件停在
    最后一个版本。用于制造“复制过程中源文件持续变化”的窗口。
    """

    def __init__(
        self,
        path: str | Path,
        rounds: int = 300,
        period: float = 0.002,
        size: int = 65_536,
    ) -> None:
        super().__init__(name="version-writer", daemon=True)
        self.path = Path(path)
        self.rounds = rounds
        self.period = period
        self.size = size
        self.last_version = rounds - 1

    def run(self) -> None:
        for i in range(self.rounds):
            payload = version_payload(i, self.size)
            with open(self.path, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if self.period:
                time.sleep(self.period)

    def final_payload(self) -> bytes:
        return version_payload(self.last_version, self.size)


def build_writer_tree(root: str | Path, size: int = 65_536) -> tuple[Path, Path]:
    """构造一个包含硬链接组 ``live/a.dat``、``live/b.dat`` 的写入测试树。

    返回 ``(root, 被写入的路径)``；两个成员初始为同一 inode。
    """
    root = reset_dir(root)
    target = root / "live/a.dat"
    write_file(target, version_payload(0, size))
    os.link(target, root / "live/b.dat")
    return root, target


# ---------------------------------------------------------------------------
# 可执行演示：python -m migrate_tree.scenarios [root]
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    import sys

    from .engine import SyncOptions, sync_tree

    root = Path(argv[0] if argv else "/tmp/migrate-tree-demo")
    root = root.resolve()
    print(f"=== 演示根目录: {root} ===")

    # --- 场景一：正确工具两轮迁移 vs 反面基线 ---
    good_src = root / "rename-split/src"
    good_dst = root / "rename-split/dst-good"
    seed_rename_split_tree(good_src)
    r1 = sync_tree(good_src, good_dst, SyncOptions())
    print(f"[good] 第 1 轮: {r1.link_groups} 个链接组, "
          f"{r1.bytes_copied} B 传输, errors={len(r1.errors)}")
    ino_a1 = os.stat(good_dst / "projects/alpha/data.bin").st_ino
    ino_c1 = os.stat(good_dst / "archive/alpha-copy.bin").st_ino
    print(f"[good] 第 1 轮后共享检查: projects/alpha/data.bin ino={ino_a1}, "
          f"archive/alpha-copy.bin ino={ino_c1}, 相同={ino_a1 == ino_c1}")

    naive_src = root / "rename-split/src-naive"
    naive_dst = root / "rename-split/dst-naive"
    seed_rename_split_tree(naive_src)
    sync_tree(naive_src, naive_dst, SyncOptions())

    evolve_rename_split(good_src)
    evolve_rename_split(naive_src)

    r2 = sync_tree(good_src, good_dst, SyncOptions())  # merge 模式
    print(f"[good] 第 2 轮(改名+拆分, merge): errors={len(r2.errors)}")
    good_new = (good_dst / "work/alpha/data.bin").read_bytes()
    good_old = (good_dst / "archive/alpha-copy.bin").read_bytes()
    print(f"[good] work/alpha/data.bin == SPLIT_V2: {good_new == SPLIT_V2}")
    print(f"[good] archive/alpha-copy.bin == SHARED_V1: {good_old == SHARED_V1}")
    ino_new = os.stat(good_dst / "work/alpha/data.bin").st_ino
    ino_old = os.stat(good_dst / "archive/alpha-copy.bin").st_ino
    print(f"[good] 拆分后 inode 已分离: {ino_new != ino_old}")
    legacy = good_dst / "projects/alpha/data.bin"
    print(f"[good] merge 模式保留旧路径 {legacy} 且仍与 archive 共享: "
          f"{os.stat(legacy).st_ino == ino_old}")

    r3 = sync_tree(good_src, good_dst, SyncOptions(delete=True))
    print(f"[good] 第 3 轮(mirror --delete): 清理文件 {len(r3.pruned_files)}, "
          f"目录 {len(r3.pruned_dirs)}; projects 存在={ (good_dst/'projects').exists() }")

    naive_rename_aware_inplace_sync(naive_src, naive_dst)
    corrupted = (naive_dst / "archive/alpha-copy.bin").read_bytes()
    print(f"[naive] 反面基线后 archive 内容被覆盖成 SPLIT_V2: {corrupted == SPLIT_V2} "
          f"（预期事故复现: {corrupted != SHARED_V1}）")

    # --- 场景二：相同内容不同实体 ---
    eq_src = root / "equal-content/src"
    eq_dst = root / "equal-content/dst"
    seed_equal_content_tree(eq_src)
    sync_tree(eq_src, eq_dst, SyncOptions())
    print("[equal] x/y 内容相同但目标 inode 不同: "
          f"{os.stat(eq_dst/'entities/x.txt').st_ino != os.stat(eq_dst/'entities/y.txt').st_ino}")
    print("[equal] linked/p,q 按源链接组共享: "
          f"{os.stat(eq_dst/'linked/p.txt').st_ino == os.stat(eq_dst/'linked/q.txt').st_ino}")
    mutate_one_equal_entity(eq_src)
    sync_tree(eq_src, eq_dst, SyncOptions())
    print(f"[equal] 只改 x 后 y 仍为原始内容: "
          f"{(eq_dst/'entities/y.txt').read_bytes() == IDENTICAL_PAYLOAD}")

    print("=== 演示完成 ===")
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
