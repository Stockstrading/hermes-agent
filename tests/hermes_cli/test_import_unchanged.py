"""Minimal import re-run regressions; the broader matrix is owned by QA."""
import argparse
import sqlite3
import zipfile
from contextlib import closing

from hermes_cli import backup


def _archive(tmp_path):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("CREATE TABLE sample(value TEXT)")
        conn.execute("INSERT INTO sample VALUES ('fixture')")
        conn.commit()
    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(source, "state.db")
        zf.writestr("config.yaml", "# fixture\n")
    return archive


def _run(archive, force=False):
    return backup.run_import(argparse.Namespace(zipfile=str(archive), force=force))


def test_identical_rerun_never_prompts_or_rewrites(tmp_path, monkeypatch, capsys):
    home = tmp_path / "restored"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(backup, "_revive_gateway_after_import", lambda root: None)
    archive = _archive(tmp_path)
    assert _run(archive) is None
    before = [(home / name).stat() for name in ("state.db", "config.yaml")]

    def unexpected_prompt(prompt):
        raise EOFError("non-interactive import")

    monkeypatch.setattr("builtins.input", unexpected_prompt)
    assert _run(archive) is None
    after = [(home / name).stat() for name in ("state.db", "config.yaml")]
    assert [(s.st_ino, s.st_mtime_ns) for s in before] == [(s.st_ino, s.st_mtime_ns) for s in after]
    assert "state.db: already restored, skipping" in capsys.readouterr().out


def test_differing_database_requires_consent(tmp_path, monkeypatch, capsys):
    home = tmp_path / "restored"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(backup, "_revive_gateway_after_import", lambda root: None)
    archive = _archive(tmp_path)
    assert _run(archive) is None
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("INSERT INTO sample VALUES ('keep-me')")
        conn.commit()
    assert _run(archive) == 1
    assert "differs from the archive; not overwritten" in capsys.readouterr().out
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT count(*) FROM sample").fetchone()[0] == 2
    assert _run(archive, force=True) is None
    assert "replaced (differed from archive)" in capsys.readouterr().out
