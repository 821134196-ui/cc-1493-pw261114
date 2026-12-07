"""migrate_tree 包：基于源端链接组的本地文件树增量复制工具。"""

from .engine import (
    MigrateError,
    SyncOptions,
    SyncReport,
    SourceModified,
    inspect_source,
    sync_tree,
)

__version__ = "1.0.0"

__all__ = [
    "MigrateError",
    "SyncOptions",
    "SyncReport",
    "SourceModified",
    "inspect_source",
    "sync_tree",
    "__version__",
]
