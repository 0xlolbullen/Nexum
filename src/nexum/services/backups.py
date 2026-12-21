"""Database backups: SQLite snapshots through the backup API, ``pg_dump`` for PostgreSQL."""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from nexum.errors import NexumError

TIMESTAMP = "%Y%m%dT%H%M%SZ"
BACKUP_NAME = re.compile(r"^nexum-\d{8}T\d{6}Z\.(sqlite3|dump)$")


class BackupError(NexumError):
    status_code = 500


def sqlite_path(url: str) -> Path | None:
    """The file behind a ``sqlite:///`` URL, or ``None`` for an in-memory database."""
    if not url.startswith("sqlite"):
        return None
    _, _, rest = url.partition(":///")
    rest = rest.split("?", 1)[0]
    if not rest or rest == ":memory:":
        return None
    return Path(rest)


def is_postgres(url: str) -> bool:
    return url.startswith(("postgresql", "postgres://"))


def postgres_dsn(url: str) -> str:
    """Strip the SQLAlchemy driver suffix so the libpq tools accept the URL."""
    return re.sub(r"^postgres(?:ql)?\+[a-z0-9_]+://", "postgresql://", url)


def create(url: str, out_dir: Path, *, keep: int = 14, now: datetime | None = None) -> Path:
    """Write ``nexum-<timestamp>.sqlite3`` or ``.dump`` into *out_dir* and prune old copies."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(UTC)).strftime(TIMESTAMP)
    if url.startswith("sqlite"):
        source = sqlite_path(url)
        if source is None or not source.exists():
            raise BackupError(f"No SQLite database file to back up ({url})")
        target = out_dir / f"nexum-{stamp}.sqlite3"
        _copy_sqlite(source, target)
    elif is_postgres(url):
        target = out_dir / f"nexum-{stamp}.dump"
        _run_tool(
            "pg_dump", ["--format=custom", "--no-owner", "--file", str(target), postgres_dsn(url)]
        )
    else:
        raise BackupError(f"Backups are not supported for {url.split(':', 1)[0]} databases")
    prune(out_dir, keep)
    return target


def restore(url: str, backup: Path) -> None:
    """Replace the database behind *url* with *backup*. Stop the application first."""
    if not backup.exists():
        raise BackupError(f"{backup} does not exist")
    if url.startswith("sqlite"):
        target = sqlite_path(url)
        if target is None:
            raise BackupError(f"Cannot restore into an in-memory database ({url})")
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_sqlite(backup, target, check_source=True)
    elif is_postgres(url):
        _run_tool(
            "pg_restore",
            ["--clean", "--if-exists", "--no-owner", "--dbname", postgres_dsn(url), str(backup)],
        )
    else:
        raise BackupError(f"Restores are not supported for {url.split(':', 1)[0]} databases")


def prune(out_dir: Path, keep: int) -> list[Path]:
    """Delete all but the *keep* newest backup files in *out_dir* (``keep <= 0`` keeps all)."""
    if keep <= 0:
        return []
    files = sorted(path for path in out_dir.iterdir() if BACKUP_NAME.match(path.name))
    removed = files[:-keep] if len(files) > keep else []
    for path in removed:
        path.unlink()
    return removed


def _integrity_ok(connection: sqlite3.Connection) -> bool:
    row = connection.execute("PRAGMA integrity_check").fetchone()
    return row is not None and row[0] == "ok"


def _copy_sqlite(source: Path, target: Path, *, check_source: bool = False) -> None:
    try:
        with closing(sqlite3.connect(source)) as src:
            if check_source and not _integrity_ok(src):
                raise BackupError(f"{source} is not a healthy SQLite database")
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                if not _integrity_ok(dst):
                    raise BackupError(f"Integrity check failed after copying to {target}")
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"SQLite error while copying {source}: {exc}") from exc


def _run_tool(name: str, args: list[str]) -> None:
    tool = shutil.which(name)
    if tool is None:
        raise BackupError(
            f"{name} is not installed; install postgresql-client or run it on the database host"
        )
    result = subprocess.run([tool, *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise BackupError(f"{name} failed: {detail}")
