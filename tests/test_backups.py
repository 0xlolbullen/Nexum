"""``nexum backup`` and ``nexum restore``."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from nexum.cli import app
from nexum.config import reset_settings_cache
from nexum.db import configure_engine, session_factory
from nexum.models import Role
from nexum.services import backups, people

runner = CliRunner()


@pytest.fixture
def file_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite:///{tmp_path / 'live.db'}"
    monkeypatch.setenv("NEXUM_DATABASE_URL", url)
    reset_settings_cache()
    configure_engine(url)
    result = runner.invoke(app, ["init-db", "--no-recipes"])
    assert result.exit_code == 0, result.output
    return url


def test_sqlite_backup_and_restore_round_trip(file_db: str, tmp_path: Path) -> None:
    with session_factory()() as db:
        people.create_user(
            db, email="a@x.test", full_name="A", password="password123", role=Role.ADMIN
        )
        db.commit()
    out = tmp_path / "backups"
    result = runner.invoke(app, ["backup", "--out", str(out), "--keep", "3"])
    assert result.exit_code == 0 and "Backup written to" in result.output, result.output
    files = list(out.glob("nexum-*.sqlite3"))
    assert len(files) == 1
    with sqlite3.connect(files[0]) as copy:
        assert copy.execute("select count(*) from users").fetchone()[0] == 1

    with session_factory()() as db:  # lose the data
        user = people.get_user_by_email(db, "a@x.test")
        assert user is not None
        db.delete(user)
        db.commit()
    declined = runner.invoke(app, ["restore", str(files[0])], input="n\n")
    assert declined.exit_code != 0
    result = runner.invoke(app, ["restore", str(files[0])], input="y\n")
    assert result.exit_code == 0 and "Database restored" in result.output, result.output
    configure_engine(file_db)  # a fresh connection pool, as after a restart
    with session_factory()() as db:
        assert people.get_user_by_email(db, "a@x.test") is not None
    assert runner.invoke(app, ["restore", "--yes", str(files[0])]).exit_code == 0


def test_prune_keeps_the_newest(file_db: str, tmp_path: Path) -> None:
    out = tmp_path / "b"
    for day in (1, 2, 3, 4):
        backups.create(file_db, out, keep=3, now=datetime(2026, 9, day, 2, 17, tzinfo=UTC))
    names = sorted(path.name for path in out.iterdir())
    assert names == [
        "nexum-20260902T021700Z.sqlite3",
        "nexum-20260903T021700Z.sqlite3",
        "nexum-20260904T021700Z.sqlite3",
    ]
    (out / "notes.txt").write_text("unrelated files are never touched")
    assert backups.prune(out, 1) == [out / names[0], out / names[1]]
    assert (out / "notes.txt").exists() and backups.prune(out, 0) == []


def test_sqlite_edge_cases(tmp_path: Path) -> None:
    assert backups.sqlite_path("sqlite:///:memory:") is None
    assert backups.sqlite_path("sqlite://") is None
    assert backups.sqlite_path("sqlite:////data/nexum.db") == Path("/data/nexum.db")
    assert backups.sqlite_path("sqlite:///./nexum.db?mode=rw") == Path("./nexum.db")
    with pytest.raises(backups.BackupError, match="No SQLite database file"):
        backups.create("sqlite:///:memory:", tmp_path)
    with pytest.raises(backups.BackupError, match="not supported"):
        backups.create("mysql://x/y", tmp_path)
    with pytest.raises(backups.BackupError, match="does not exist"):
        backups.restore(f"sqlite:///{tmp_path / 't.db'}", tmp_path / "nope.sqlite3")
    with pytest.raises(backups.BackupError, match="in-memory"):
        backups.restore("sqlite:///:memory:", Path(__file__))
    damaged = tmp_path / "damaged.sqlite3"
    damaged.write_bytes(b"not a database at all")
    with pytest.raises(backups.BackupError):
        backups.restore(f"sqlite:///{tmp_path / 't.db'}", damaged)
    result = runner.invoke(app, ["restore", "--yes", str(tmp_path / "missing.sqlite3")])
    assert result.exit_code == 1 and "does not exist" in result.output


def test_postgres_uses_the_libpq_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        backups.postgres_dsn("postgresql+psycopg://u:p@h:5432/db") == "postgresql://u:p@h:5432/db"
    )
    assert backups.postgres_dsn("postgresql://u@h/db") == "postgresql://u@h/db"
    url = "postgresql+psycopg://u:p@h/db"
    monkeypatch.setenv("PATH", str(tmp_path))  # no pg_dump anywhere
    with pytest.raises(backups.BackupError, match="pg_dump is not installed"):
        backups.create(url, tmp_path / "out")
    fake = tmp_path / "pg_dump"
    fake.write_text(
        '#!/bin/sh\nwhile [ $# -gt 1 ]; do if [ "$1" = --file ]; then echo "dump of $#" > "$2"; fi; '
        "shift; done\n"
    )
    fake.chmod(0o755)
    path = backups.create(url, tmp_path / "out", now=datetime(2026, 9, 1, tzinfo=UTC))
    assert path.name == "nexum-20260901T000000Z.dump" and path.read_text().startswith("dump of")
    failing = tmp_path / "pg_restore"
    failing.write_text("#!/bin/sh\necho boom >&2\nexit 2\n")
    failing.chmod(0o755)
    with pytest.raises(backups.BackupError, match="pg_restore failed: boom"):
        backups.restore(url, path)
