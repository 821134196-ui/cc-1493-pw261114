"""基于源端链接组（hardlink group）的本地文件树增量复制引擎。

问题背景
--------
两个源路径可能引用同一个文件（同一 ``(st_dev, st_ino)``，即硬链接组）。
增量同步如果只按“相对路径 + 元数据”逐文件处理，会出现两类事故：

1. 上一轮已经在目标端把一组路径建成了硬链接；源树随后发生目录改名或
   链接关系拆分（例如编辑器用“写临时文件 + rename”保存），某条路径
   的内容变成了新实体。若同步程序对目标路径做原地截断写
   （``open(path, "wb")``），写入会穿透共享 inode，把另一条仍应保留
   旧内容的兄弟路径一起覆盖。
2. 复制中途被杀掉/失败后，目标树里可能已有部分组提交完成、部分只留下
   临时文件。下一轮如果只看路径增量，可能重复传输或误判状态。

本模块的对策
------------
* 扫描源树时按 ``(dev, ino)`` 把常规文件归为**链接组**，组的处理顺序
  就是源端深度优先遍历中首次观察到该组的顺序（确定性、可复现）。
* 每个链接组作为一个整体执行：数据只从源端稳定读取一次到目标文件
  系统内的暂存规范文件；组内每个成员通过 ``hardlink + os.replace``
  原子地指向该规范 inode，从而在保留共享关系的同时保证每个路径的
  提交都是原子替换，绝不原地写共享 inode。
* 每轮都重新扫描源树与目标树。若某个目标成员已具备正确元数据且
  哈希与源一致，它会被当作“捐赠者”直接复用，其余成员链接到它，
  因此部分复制后的重扫可以只补链接、不重传数据。
* 共享关系只按**源端观察到的 inode 身份**建立；内容相同但实体不同
  的文件默认保持独立（``link_mode="group"``），避免把未来会独立
  演化的两个实体错误地绑在一起。``link_mode="copy"`` 则完全不建
  硬链接，用于对比“共享”与“隔离”的取舍。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import stat as stat_mod
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 工具在目标树内使用的保留目录（状态、日志、暂存区）。
STATE_DIRNAME = ".migrate-tree"
#: 提交用临时文件名中携带的标记，扫描目标树时忽略、启动时清理。
TMP_MARKER = ".migtmp-"
JOURNAL_NAME = "journal.jsonl"
REPORT_NAME = "last-report.json"

DEFAULT_CHUNK_SIZE = 1 << 20  # 1 MiB


class MigrateError(Exception):
    """迁移过程中的可预期错误。"""


class SourceModified(MigrateError):
    """源文件在稳定窗口内持续变化，超过等待预算仍未稳定。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SrcFile:
    """源树中的一个常规文件。"""

    rel: str
    dev: int
    ino: int
    size: int
    mtime_ns: int
    atime_ns: int
    mode: int

    @property
    def fid(self) -> tuple[int, int]:
        return (self.dev, self.ino)


@dataclass(frozen=True)
class DstEntry:
    """目标树中扫描到的一个文件或符号链接。"""

    rel: str
    kind: str  # "file" | "symlink"
    dev: int
    ino: int
    nlink: int
    size: int
    mtime_ns: int
    mode: int
    target: str | None = None


@dataclass
class GroupResult:
    """一个源端链接组的执行结果（顺序即源端观察顺序）。"""

    seq: int
    fid: list[int]
    paths: list[str]
    status: str = "pending"
    # unchanged | transferred | reused | copied | planned | failed
    bytes_copied: int = 0
    hardlinked_commits: int = 0
    copy_fallback: int = 0
    already_shared: int = 0
    reused_donor: str | None = None
    attempts: int = 0
    commits: list[str] = field(default_factory=list)
    actions: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class SyncOptions:
    """同步选项。

    ``link_mode``:
        - ``"group"``（默认）：按源端链接组建硬链接，组内只传一次数据；
        - ``"copy"``：每个路径独立复制，不保留任何硬链接共享。
    ``delete``: 镜像模式，删除目标端存在而源端已没有的路径。
    ``dry_run``: 只扫描与规划，不做任何修改。
    ``verify``: 提交后重新哈希目标文件校验。
    ``stable_timeout``: 遇到复制中写入时，等待源文件稳定的最长秒数。
    ``chunk_size``: 复制/哈希分块大小。
    ``io_delay``: 每个分块后的睡眠秒数，仅用于测试制造复制窗口。
    """

    link_mode: str = "group"
    delete: bool = False
    dry_run: bool = False
    verify: bool = False
    stable_timeout: float = 20.0
    chunk_size: int = DEFAULT_CHUNK_SIZE
    io_delay: float = 0.0
    max_attempts: int = 10_000


@dataclass
class SyncReport:
    source: str
    destination: str
    run_id: str
    started_at: float
    finished_at: float = 0.0
    dry_run: bool = False
    link_mode: str = "group"
    delete: bool = False
    source_files: int = 0
    source_dirs: int = 0
    source_symlinks: int = 0
    link_groups: int = 0
    bytes_copied: int = 0
    groups: list[GroupResult] = field(default_factory=list)
    symlinks_synced: list[str] = field(default_factory=list)
    pruned_files: list[str] = field(default_factory=list)
    pruned_dirs: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    journal: str | None = None

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data["ok"] = self.ok  # property，asdict 不会包含
        return data


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------


class Journal:
    """追加式 JSONL 事件日志，记录扫描分组与有序提交，便于事后核对顺序。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a", encoding="utf-8")

    def event(self, event: str, **data: Any) -> None:
        record = {"ts": round(time.time(), 6), "event": event, **data}
        try:
            self._fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            self._fh.flush()
        except OSError:
            pass

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------


def scan_source(
    root: Path,
) -> tuple[list[tuple[str, int, int, int]], list[SrcFile], list[tuple[str, str, int]], list[str]]:
    """递归扫描源树。

    返回 ``(dirs, files, symlinks, skipped)``：
      - dirs: ``(相对路径, mode, mtime_ns, atime_ns)``，父目录先于子目录；
      - files: 常规文件，按确定性的深度优先遍历顺序；
      - symlinks: ``(相对路径, readlink 目标, mode)``；
      - skipped: 无法处理的条目说明。
    """
    dirs: list[tuple[str, int, int, int]] = []
    files: list[SrcFile] = []
    symlinks: list[tuple[str, str, int]] = []
    skipped: list[str] = []

    def walk(dir_abs: Path, rel_dir: str) -> None:
        try:
            with os.scandir(dir_abs) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            skipped.append(f"{rel_dir or '.'}: 无法扫描目录: {exc}")
            return

        for entry in entries:
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                skipped.append(f"{rel}: 无法 stat: {exc}")
                continue

            if entry.is_dir(follow_symlinks=False):
                dirs.append((rel, st.st_mode, st.st_mtime_ns, st.st_atime_ns))
                walk(Path(entry.path), rel)
            elif entry.is_symlink():
                try:
                    target = os.readlink(entry.path)
                except OSError as exc:
                    skipped.append(f"{rel}: 无法读取符号链接: {exc}")
                    continue
                symlinks.append((rel, target, st.st_mode))
            elif entry.is_file(follow_symlinks=False):
                files.append(
                    SrcFile(
                        rel=rel,
                        dev=st.st_dev,
                        ino=st.st_ino,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        atime_ns=st.st_atime_ns,
                        mode=st.st_mode,
                    )
                )
            else:
                skipped.append(f"{rel}: 非常规文件/目录/符号链接，已跳过")

    walk(root, "")
    return dirs, files, symlinks, skipped


def scan_dest(root: Path) -> tuple[dict[str, DstEntry], set[str]]:
    """扫描目标树，返回路径 -> 条目（不含保留状态目录与提交临时文件）。"""
    entries: dict[str, DstEntry] = {}
    dirs: set[str] = set()
    if not root.exists():
        return entries, dirs

    def walk(dir_abs: Path, rel_dir: str) -> None:
        try:
            with os.scandir(dir_abs) as it:
                entries_list = sorted(it, key=lambda e: e.name)
        except OSError:
            return

        for entry in entries_list:
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            # 工具自身的状态/暂存目录只在目标树根下。
            if rel_dir == "" and entry.name == STATE_DIRNAME:
                continue
            # 崩溃残留的提交临时名。
            if TMP_MARKER in entry.name:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue

            if entry.is_dir(follow_symlinks=False):
                dirs.add(rel)
                walk(Path(entry.path), rel)
            elif entry.is_symlink():
                target: str | None
                try:
                    target = os.readlink(entry.path)
                except OSError:
                    target = None
                entries[rel] = DstEntry(
                    rel=rel,
                    kind="symlink",
                    dev=st.st_dev,
                    ino=st.st_ino,
                    nlink=st.st_nlink,
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    mode=st.st_mode,
                    target=target,
                )
            elif entry.is_file(follow_symlinks=False):
                entries[rel] = DstEntry(
                    rel=rel,
                    kind="file",
                    dev=st.st_dev,
                    ino=st.st_ino,
                    nlink=st.st_nlink,
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    mode=st.st_mode,
                )

    walk(root, "")
    return entries, dirs


def build_link_groups(files: list[SrcFile]) -> dict[tuple[int, int], list[SrcFile]]:
    """按源端观察顺序把文件归入链接组（有序 dict）。"""
    groups: dict[tuple[int, int], list[SrcFile]] = {}
    for f in files:
        groups.setdefault(f.fid, []).append(f)
    return groups


# ---------------------------------------------------------------------------
# 稳定读取 / 哈希
# ---------------------------------------------------------------------------


def _identity(st: os.stat_result) -> tuple[Any, ...]:
    """足以判断“这次读取期间源路径是否发生过变化”的身份元组。"""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def hash_file(path: Path, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def stable_read(
    src: Path,
    opts: SyncOptions,
    dst_tmp: Path | None = None,
) -> tuple[str, int, int]:
    """稳定地读取源文件（可选同时写入 ``dst_tmp``）。

    每次尝试前后比较源路径的身份元组；若读取期间源被写入/替换，或读出
    字节数与大小不符，则整次尝试作废并重试，直到源稳定或超过
    ``stable_timeout``。成功时返回 ``(sha256, 字节数, 尝试次数)``。

    写入 ``dst_tmp`` 时每次尝试都以 ``"wb"`` 重新打开（截断旧内容），
    因此失败尝试留下的半成品不会被提交。
    """
    deadline = time.monotonic() + max(0.1, opts.stable_timeout)
    attempt = 0
    last_problem = "unknown"

    while True:
        attempt += 1
        if attempt > opts.max_attempts:
            raise SourceModified(f"{src}: 尝试次数超过上限 {opts.max_attempts}")

        st_before: os.stat_result | None = None
        written = 0
        digest = hashlib.sha256()
        try:
            st_before = os.stat(src)
            fout = open(dst_tmp, "wb") if dst_tmp is not None else None
            try:
                with open(src, "rb") as fin:
                    while True:
                        chunk = fin.read(opts.chunk_size)
                        if not chunk:
                            break
                        digest.update(chunk)
                        written += len(chunk)
                        if fout is not None:
                            fout.write(chunk)
                        if opts.io_delay:
                            time.sleep(opts.io_delay)
                if fout is not None:
                    fout.flush()
                    os.fsync(fout.fileno())
            finally:
                if fout is not None:
                    fout.close()

            st_after = os.stat(src)
            if _identity(st_before) == _identity(st_after) and written == st_after.st_size:
                return digest.hexdigest(), written, attempt
            last_problem = "读取期间源文件元数据/大小发生变化"
        except OSError as exc:  # 源可能正被替换/删除
            last_problem = f"{type(exc).__name__}: {exc}"

        if time.monotonic() >= deadline:
            raise SourceModified(
                f"{src}: 在 {opts.stable_timeout:.1f}s 内未能获得稳定副本"
                f"（attempts={attempt}, 最后问题: {last_problem}）"
            )
        time.sleep(min(0.02 * attempt, 0.2))


# ---------------------------------------------------------------------------
# 提交原语
# ---------------------------------------------------------------------------


def make_writable(path: Path) -> None:
    """若目录/文件属主没有写位则补上（兼容上一轮以只读模式落盘的目录）。"""
    try:
        st = os.stat(path)
        if not (st.st_mode & stat_mod.S_IWUSR):
            os.chmod(path, st.st_mode | stat_mod.S_IWUSR)
    except OSError:
        pass


def ensure_directory(path: Path) -> None:
    """确保 ``path`` 是真实目录；若该路径被文件/符号链接占用则移除后创建。

    源树中某路径是目录而目标端同路径是文件时（目标端历史拓扑不同），
    以源端类型为准消除冲突；不递归删除非空目录。
    """
    if path.is_dir() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        try:
            make_writable(path.parent)
            path.unlink()
        except OSError:
            pass
    path.mkdir(parents=True, exist_ok=True)


def fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def commit_via_hardlink(canonical: Path, target: Path, tag: str) -> str:
    """把已验证正确的规范内容原子提交到 ``target``。

    做法：在 ``target`` 所在目录建一个指向 ``canonical`` 的临时硬链接，
    再 ``os.replace`` 覆盖目标路径。``replace`` 只替换目录项，绝不会
    截断任何现存 inode；因此即使旧目标与其他路径共享 inode，兄弟路径
    的数据也不受影响。硬链接失败（跨设备/文件系统不支持）时退化为
    独立复制。返回实际提交方式 ``"hardlink"`` 或 ``"copy"``。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}{TMP_MARKER}{tag}"
    try:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
    except FileNotFoundError:
        pass

    try:
        os.link(canonical, tmp)
        via = "hardlink"
    except OSError:
        shutil.copyfile(canonical, tmp)
        shutil.copystat(canonical, tmp, follow_symlinks=True)
        via = "copy"

    os.replace(tmp, target)
    fsync_directory(target.parent)
    return via


def commit_fresh_copy(
    src_path: Path, target: Path, opts: SyncOptions, tag: str
) -> tuple[str, int, int]:
    """``link_mode="copy"`` 下：稳定复制源文件到目标旁临时名并原子替换。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}{TMP_MARKER}{tag}"
    digest, size, attempts = stable_read(src_path, opts, dst_tmp=tmp)
    sst = os.lstat(src_path)
    os.chmod(tmp, stat_mod.S_IMODE(sst.st_mode))
    os.utime(tmp, ns=(sst.st_atime_ns, sst.st_mtime_ns))
    os.replace(tmp, target)
    fsync_directory(target.parent)
    return digest, size, attempts


def cleanup_marker_temps(dst: Path) -> None:
    """删除历史崩溃残留在目标树中的提交临时文件（不动保留状态目录）。"""
    for dirpath, dirnames, filenames in os.walk(dst):
        # 状态目录里的暂存区由调用方整体重置。
        if Path(dirpath) == dst / STATE_DIRNAME or str(dirpath).startswith(
            str(dst / STATE_DIRNAME) + os.sep
        ):
            dirnames[:] = []
            continue
        for name in filenames:
            if TMP_MARKER in name:
                try:
                    os.unlink(Path(dirpath) / name)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# 分组执行
# ---------------------------------------------------------------------------


def _plan_group(
    gr: GroupResult,
    rels: list[str],
    sst: os.stat_result,
    dst_map: dict[str, DstEntry],
    opts: SyncOptions,
) -> None:
    """dry-run：仅根据元数据与目标拓扑给出每个路径的计划动作。"""
    for p in rels:
        d = dst_map.get(p)
        if d is None:
            action = "add"
        elif d.kind != "file":
            action = "replace-non-file"
        elif d.size != sst.st_size or d.mtime_ns != sst.st_mtime_ns:
            action = "update"
        elif opts.link_mode == "group" and len(rels) > 1:
            first = dst_map.get(rels[0])
            if first is None or any(
                (dst_map.get(q) is None or (dst_map[q].dev, dst_map[q].ino) != (first.dev, first.ino))
                for q in rels
            ):
                action = "relink"
            else:
                action = "skip"
        else:
            action = "skip"
        gr.actions.append({"path": p, "action": action})
    gr.status = "planned"


def _sync_group(
    gr: GroupResult,
    rels: list[str],
    src_root: Path,
    dst_root: Path,
    dst_map: dict[str, DstEntry],
    opts: SyncOptions,
    run_tmp: Path,
    run_tag: str,
    journal: Journal | None,
) -> None:
    """按源端链接组执行一个组的传输与有序提交。"""
    src0 = src_root / rels[0]
    sst = os.lstat(src0)
    tag = f"{run_tag}-g{gr.seq:04d}"
    current = {p: dst_map.get(p) for p in rels}

    def meta_current(p: str) -> bool:
        d = current[p]
        return (
            d is not None
            and d.kind == "file"
            and d.size == sst.st_size
            and d.mtime_ns == sst.st_mtime_ns
        )

    # ---- 独立复制模式：逐路径增量复制，不追求共享 -----------------------
    if opts.link_mode == "copy":
        if all(meta_current(p) for p in rels):
            gr.status = "unchanged"
            gr.already_shared = len(rels)
            return
        for i, p in enumerate(rels):
            if meta_current(p):
                gr.already_shared += 1
                continue
            target = dst_root / p
            _digest, size, attempts = commit_fresh_copy(
                src_root / p, target, opts, f"{tag}-c{i}"
            )
            gr.bytes_copied += size
            gr.attempts = max(gr.attempts, attempts)
            gr.commits.append(p)
            if journal is not None:
                journal.event(
                    "group:commit", seq=gr.seq, path=p, via="copy-stream", bytes=size
                )
        gr.status = "copied" if gr.commits else "unchanged"
        return

    # ---- 链接组模式：快速跳过“元数据一致且目标已统一 inode”的组 ---------
    def topology_unified() -> bool:
        first = current[rels[0]]
        if first is None or first.kind != "file":
            return False
        fid = (first.dev, first.ino)
        return all(
            current[p] is not None
            and current[p].kind == "file"
            and (current[p].dev, current[p].ino) == fid
            for p in rels
        )

    if all(meta_current(p) for p in rels) and topology_unified():
        gr.status = "unchanged"
        gr.already_shared = len(rels)
        return

    if journal is not None:
        journal.event("group:start", seq=gr.seq, paths=rels)

    canonical: Path | None = None
    canon_hash: str | None = None
    donor = next((p for p in rels if meta_current(p)), None)

    # 1) 尝试复用一个已完整提交且哈希校验通过的目标成员（断点续跑关键）。
    if donor is not None:
        donor_path = dst_root / donor
        try:
            src_hash, _src_size, attempts = stable_read(src0, opts)
            donor_hash = hash_file(donor_path, opts.chunk_size)
            gr.attempts = max(gr.attempts, attempts)
            if donor_hash == src_hash:
                os.chmod(donor_path, stat_mod.S_IMODE(sst.st_mode))
                os.utime(donor_path, ns=(sst.st_atime_ns, sst.st_mtime_ns))
                canonical = donor_path
                canon_hash = src_hash
                gr.reused_donor = donor
                gr.status = "reused"
                if journal is not None:
                    journal.event(
                        "group:donor", seq=gr.seq, donor=donor, sha256=src_hash
                    )
            else:
                gr.warnings.append(f"捐赠成员 {donor} 哈希与源不一致，改为重新传输")
        except SourceModified:
            raise
        except OSError as exc:
            gr.warnings.append(f"捐赠成员校验失败（{exc}），改为重新传输")

    # 2) 组内只传输一次到目标文件系统内的暂存规范文件。
    if canonical is None:
        canon_tmp = run_tmp / f"g{gr.seq:04d}.data"
        canon_hash, size, attempts = stable_read(src0, opts, dst_tmp=canon_tmp)
        os.chmod(canon_tmp, stat_mod.S_IMODE(sst.st_mode))
        os.utime(canon_tmp, ns=(sst.st_atime_ns, sst.st_mtime_ns))
        canonical = canon_tmp
        gr.bytes_copied += size
        gr.attempts = max(gr.attempts, attempts)
        gr.status = "transferred"
        if journal is not None:
            journal.event(
                "group:transfer",
                seq=gr.seq,
                bytes=size,
                attempts=attempts,
                sha256=canon_hash,
            )

    cst = os.stat(canonical)
    canon_id = (cst.st_dev, cst.st_ino)

    # 3) 按组内排序后的路径逐个原子提交，全部指向同一规范 inode。
    for i, p in enumerate(rels):
        target = dst_root / p
        d = current[p]
        if d is not None and d.kind == "file" and (d.dev, d.ino) == canon_id:
            gr.already_shared += 1
            continue

        make_writable(target.parent)
        via = commit_via_hardlink(canonical, target, f"{tag}-m{i}")
        gr.commits.append(p)
        if via == "hardlink":
            gr.hardlinked_commits += 1
        else:
            gr.copy_fallback += 1

        if opts.verify and canon_hash is not None:
            actual = hash_file(target, opts.chunk_size)
            if actual != canon_hash:
                raise MigrateError(f"校验失败：{target} 的哈希与组规范内容不一致")

        if journal is not None:
            try:
                committed_ino = os.stat(target).st_ino
            except OSError:
                committed_ino = -1
            journal.event(
                "group:commit", seq=gr.seq, path=p, via=via, ino=committed_ino
            )

    # 暂存规范文件只是额外的一个目录项；成员都已链接到该 inode，删除它
    # 不会影响任何已提交路径的数据。
    if gr.reused_donor is None:
        try:
            canonical.unlink()
        except OSError:
            pass


def _sync_symlink(
    rel: str,
    target: str,
    dst_root: Path,
    run_tag: str,
    index: int,
    dst_map: dict[str, DstEntry],
) -> bool:
    dest = dst_root / rel
    existing = dst_map.get(rel)
    if existing is not None and existing.kind == "symlink" and existing.target == target:
        return False
    if dest.is_symlink() and os.readlink(dest) == target:
        return False

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}{TMP_MARKER}sym-{run_tag}-{index}"
    try:
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    os.replace(tmp, dest)
    fsync_directory(dest.parent)
    return True


def _prune(
    dst_root: Path,
    dst_map: dict[str, DstEntry],
    source_rels: set[str],
    report: SyncReport,
) -> None:
    """镜像清理：删除目标端多余的文件/符号链接与空目录。"""
    for rel in sorted(dst_map, key=lambda r: (r.count("/"), r)):
        if rel in source_rels:
            continue
        path = dst_root / rel
        try:
            if path.is_symlink() or path.is_file():
                make_writable(path.parent)
                os.unlink(path)
                report.pruned_files.append(rel)
        except FileNotFoundError:
            pass
        except OSError as exc:
            report.errors.append(f"删除多余路径失败 {rel}: {exc}")

    state_dir = (dst_root / STATE_DIRNAME).resolve()
    for dirpath, _dirnames, _filenames in os.walk(dst_root, topdown=False):
        dp = Path(dirpath)
        try:
            dp.resolve().relative_to(state_dir)
            continue  # 工具状态目录永不清理
        except ValueError:
            pass
        rel = os.path.relpath(dp, dst_root)
        if rel == ".":
            continue
        if rel in source_rels:
            continue
        try:
            make_writable(dp.parent)
            os.rmdir(dp)
            report.pruned_dirs.append(rel)
        except OSError:
            # 非空（例如含未纳入扫描的条目）则保留。
            pass


def _finalize_directories(
    dir_modes: list[tuple[str, int, int, int]], dst_root: Path
) -> None:
    """所有写入与清理完成后，自底向上恢复源目录的权限与时间戳。"""
    for rel, mode, mtime_ns, atime_ns in sorted(
        dir_modes, key=lambda item: item[0].count("/"), reverse=True
    ):
        path = dst_root / rel
        try:
            os.chmod(path, stat_mod.S_IMODE(mode))
            os.utime(path, ns=(atime_ns, mtime_ns))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 顶层入口
# ---------------------------------------------------------------------------


def sync_tree(
    source: str | Path,
    destination: str | Path,
    options: SyncOptions | None = None,
) -> SyncReport:
    """把 ``source`` 增量迁移到 ``destination``，按源端链接组有序提交。

    每次调用都重新扫描两侧树，可在中断/部分复制后重复调用直到收敛。
    """
    opts = options or SyncOptions()
    if opts.link_mode not in ("group", "copy"):
        raise MigrateError(f"未知 link_mode: {opts.link_mode!r}")

    src = Path(source).resolve()
    dst = Path(destination).resolve()
    if not src.is_dir():
        raise MigrateError(f"源路径不是目录: {src}")
    if dst == src:
        raise MigrateError("源目录与目标目录相同，拒绝执行")
    try:
        dst.resolve().relative_to(src)
        raise MigrateError(f"目标目录 {dst} 位于源目录 {src} 之内，拒绝递归复制")
    except ValueError:
        pass

    started = time.time()

    # dry-run：只扫描与规划，不创建目标目录、状态目录或日志。
    if opts.dry_run:
        report = SyncReport(
            source=str(src),
            destination=str(dst),
            run_id="dry-run",
            started_at=started,
            dry_run=True,
            link_mode=opts.link_mode,
            delete=opts.delete,
        )
        dir_modes, src_files, src_symlinks, skipped = scan_source(src)
        report.source_files = len(src_files)
        report.source_dirs = len(dir_modes)
        report.source_symlinks = len(src_symlinks)
        report.skipped.extend(skipped)
        dst_map, _dst_dirs = scan_dest(dst)
        groups = build_link_groups(src_files)
        report.link_groups = len(groups)
        for seq, (fid, members) in enumerate(groups.items()):
            rels = sorted(f.rel for f in members)
            gr = GroupResult(seq=seq, fid=list(fid), paths=rels)
            sst = os.lstat(src / rels[0])
            _plan_group(gr, rels, sst, dst_map, opts)
            report.groups.append(gr)
        report.finished_at = time.time()
        return report

    dst.mkdir(parents=True, exist_ok=True)

    run_id = uuid.uuid4().hex[:12]
    report = SyncReport(
        source=str(src),
        destination=str(dst),
        run_id=run_id,
        started_at=started,
        dry_run=False,
        link_mode=opts.link_mode,
        delete=opts.delete,
    )

    state_dir = dst / STATE_DIRNAME
    tmp_root = state_dir / "tmp"
    # 重置上一轮崩溃遗留的暂存区；已提交的目标路径持有 inode，不受影响。
    shutil.rmtree(tmp_root, ignore_errors=True)
    run_tmp = tmp_root / run_id
    run_tmp.mkdir(parents=True, exist_ok=True)

    journal = Journal(state_dir / JOURNAL_NAME)
    report.journal = str(state_dir / JOURNAL_NAME)

    try:
        journal.event(
            "run:start",
            run=run_id,
            source=str(src),
            destination=str(dst),
            link_mode=opts.link_mode,
            delete=opts.delete,
            dry_run=opts.dry_run,
        )

        cleanup_marker_temps(dst)

        dir_modes, src_files, src_symlinks, skipped = scan_source(src)
        report.source_files = len(src_files)
        report.source_dirs = len(dir_modes)
        report.source_symlinks = len(src_symlinks)
        report.skipped.extend(skipped)

        dst_map, _dst_dirs = scan_dest(dst)

        groups = build_link_groups(src_files)
        report.link_groups = len(groups)
        journal.event(
            "scan:groups",
            run=run_id,
            groups=[
                {"seq": seq, "fid": list(fid), "paths": sorted(f.rel for f in members)}
                for seq, (fid, members) in enumerate(groups.items())
            ],
        )

        # 阶段一：创建全部源目录（权限/时间戳最后统一恢复，避免只读目录
        # 妨碍后续写入）。
        for rel, _mode, _mt, _at in dir_modes:
            ensure_directory(dst / rel)

        source_rels = {f.rel for f in src_files}
        source_rels.update(rel for rel, _t, _m in src_symlinks)
        source_rels.update(rel for rel, _m, _mt, _at in dir_modes)

        # 阶段二：严格按源端观察到的链接组顺序执行扫描内规划的传输+提交。
        for seq, (fid, members) in enumerate(groups.items()):
            rels = sorted(f.rel for f in members)
            gr = GroupResult(seq=seq, fid=list(fid), paths=rels)
            report.groups.append(gr)

            if opts.dry_run:
                sst = os.lstat(src / rels[0])
                _plan_group(gr, rels, sst, dst_map, opts)
                continue

            try:
                _sync_group(
                    gr, rels, src, dst, dst_map, opts, run_tmp, run_id, journal
                )
                report.bytes_copied += gr.bytes_copied
            except Exception as exc:  # 单组失败不阻断其他组，下轮重扫续跑
                gr.status = "failed"
                gr.error = f"{type(exc).__name__}: {exc}"
                report.errors.append(f"链接组 #{seq} {rels}: {gr.error}")
                journal.event("group:error", seq=seq, paths=rels, error=gr.error)

        # 阶段三：符号链接。
        if not opts.dry_run:
            for idx, (rel, target, _mode) in enumerate(src_symlinks):
                try:
                    changed = _sync_symlink(rel, target, dst, run_id, idx, dst_map)
                    if changed:
                        report.symlinks_synced.append(rel)
                except Exception as exc:
                    report.errors.append(f"符号链接 {rel}: {type(exc).__name__}: {exc}")
                    journal.event("symlink:error", path=rel, error=str(exc))

            # 阶段四：镜像清理（先于目录元数据恢复）。
            if opts.delete:
                _prune(dst, dst_map, source_rels, report)

            # 阶段五：恢复目录权限与时间戳。
            _finalize_directories(dir_modes, dst)

        report.finished_at = time.time()
        journal.event(
            "run:finish",
            run=run_id,
            ok=report.ok,
            groups=len(report.groups),
            bytes_copied=report.bytes_copied,
            pruned_files=len(report.pruned_files),
            pruned_dirs=len(report.pruned_dirs),
            errors=len(report.errors),
        )

        try:
            (state_dir / REPORT_NAME).write_text(
                json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

        return report
    finally:
        journal.close()
        # 本轮暂存目录整体删除；已提交成员持有的 inode 不受影响。
        shutil.rmtree(run_tmp, ignore_errors=True)


def inspect_source(source: str | Path) -> list[dict[str, Any]]:
    """供 CLI inspect 使用：返回源端观察到的链接组顺序视图。"""
    src = Path(source).resolve()
    _dirs, files, symlinks, skipped = scan_source(src)
    groups = build_link_groups(files)
    view = [
        {
            "seq": seq,
            "dev": fid[0],
            "ino": fid[1],
            "hardlinked": len(members) > 1,
            "size": members[0].size,
            "paths": sorted(f.rel for f in members),
        }
        for seq, (fid, members) in enumerate(groups.items())
    ]
    return {"source": str(src), "groups": view, "symlinks": [r for r, _t, _m in symlinks],
            "skipped": skipped}
