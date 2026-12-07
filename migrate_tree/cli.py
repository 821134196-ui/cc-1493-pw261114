"""命令行入口：``python -m migrate_tree sync SRC DST``。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Sequence

from .engine import MigrateError, SyncOptions, inspect_source, sync_tree


def _human_report(report) -> None:
    mode = "dry-run" if report.dry_run else "sync"
    print(
        f"[migrate-tree] {mode} run={report.run_id} "
        f"link={report.link_mode} delete={report.delete}"
    )
    print(f"  source      : {report.source}")
    print(f"  destination : {report.destination}")
    print(
        f"  scanned     : {report.source_files} files / "
        f"{report.source_dirs} dirs / {report.source_symlinks} symlinks / "
        f"{report.link_groups} link-groups"
    )
    for g in report.groups:
        if g.status == "planned":
            actions = ", ".join(f"{a['path']}={a['action']}" for a in g.actions)
            print(f"  #{g.seq} group {g.fid[1]} [{len(g.paths)} paths] PLAN {actions}")
            continue
        detail = [g.status]
        if g.bytes_copied:
            detail.append(f"copied {g.bytes_copied}B")
        if g.reused_donor:
            detail.append(f"donor={g.reused_donor}")
        if g.hardlinked_commits:
            detail.append(f"hardlink+replace x{g.hardlinked_commits}")
        if g.copy_fallback:
            detail.append(f"copy-fallback x{g.copy_fallback}")
        if g.already_shared:
            detail.append(f"already-ok x{g.already_shared}")
        if g.error:
            detail.append(f"ERROR={g.error}")
        print(f"  #{g.seq} group ino={g.fid[1]} paths={g.paths} -> {' '.join(detail)}")
    if report.symlinks_synced:
        print(f"  symlinks synced: {len(report.symlinks_synced)}")
    if report.pruned_files:
        print(f"  pruned files ({len(report.pruned_files)}):")
        for rel in report.pruned_files:
            print(f"    - {rel}")
    if report.pruned_dirs:
        print(f"  pruned dirs ({len(report.pruned_dirs)}):")
        for rel in report.pruned_dirs:
            print(f"    - {rel}/")
    if report.skipped:
        print(f"  skipped entries: {len(report.skipped)}")
        for item in report.skipped:
            print(f"    ? {item}")
    if report.errors:
        print(f"  ERRORS ({len(report.errors)}):", file=sys.stderr)
        for err in report.errors:
            print(f"    ! {err}", file=sys.stderr)
    elapsed = report.finished_at - report.started_at if report.finished_at else 0.0
    print(
        f"  summary: {report.bytes_copied} bytes transferred, "
        f"{len(report.errors)} error(s), {elapsed:.2f}s, "
        f"journal={report.journal}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate-tree",
        description="按源端链接组有序提交的本地文件树增量复制工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="增量同步源树到目标树")
    p_sync.add_argument("source", help="源文件树路径")
    p_sync.add_argument("destination", help="目标文件树路径（可不存在）")
    p_sync.add_argument(
        "--link",
        choices=("group", "copy"),
        default="group",
        help="group=按源端硬链接组在目标端重建共享（默认）；copy=逐路径独立复制",
    )
    p_sync.add_argument(
        "--delete",
        action="store_true",
        help="镜像模式：删除目标端中源树已不存在的路径",
    )
    p_sync.add_argument(
        "--dry-run",
        action="store_true",
        help="只扫描并打印计划，不写入目标树",
    )
    p_sync.add_argument(
        "--verify",
        action="store_true",
        help="提交后重新哈希每个目标文件进行校验",
    )
    p_sync.add_argument(
        "--stable-timeout",
        type=float,
        default=float(os.environ.get("MIGRATE_STABLE_TIMEOUT", "20")),
        help="复制期间遇到源文件写入时等待稳定的秒数（默认 20）",
    )
    p_sync.add_argument(
        "--chunk-size",
        type=int,
        default=1 << 20,
        help="复制/哈希分块字节数（默认 1048576）",
    )
    p_sync.add_argument("--json", action="store_true", help="以 JSON 输出完整报告")

    p_inspect = sub.add_parser("inspect", help="查看源树观察到的链接组顺序")
    p_inspect.add_argument("source", help="源文件树路径")
    p_inspect.add_argument("--json", action="store_true", help="以 JSON 输出")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "inspect":
        try:
            view = inspect_source(args.source)
        except MigrateError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(view, ensure_ascii=False, indent=2))
        else:
            print(f"source: {view['source']}")
            for g in view["groups"]:
                tag = "HARDLINK-GROUP" if g["hardlinked"] else "single"
                print(f"  #{g['seq']:>2} {tag} dev={g['dev']} ino={g['ino']} "
                      f"size={g['size']}")
                for p in g["paths"]:
                    print(f"        {p}")
            for s in view["symlinks"]:
                print(f"  symlink: {s}")
            for s in view["skipped"]:
                print(f"  skipped: {s}")
        return 0

    if args.command == "sync":
        opts = SyncOptions(
            link_mode=args.link,
            delete=args.delete,
            dry_run=args.dry_run,
            verify=args.verify,
            stable_timeout=args.stable_timeout,
            chunk_size=args.chunk_size,
            io_delay=float(os.environ.get("MIGRATE_IO_DELAY", "0") or "0"),
        )
        try:
            report = sync_tree(args.source, args.destination, opts)
        except MigrateError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            _human_report(report)
        return 0 if report.ok else 3

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
