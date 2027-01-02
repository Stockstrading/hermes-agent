"""Real CLI/SQLite import contracts for idempotency and tail-friendly output.

All child processes receive a disposable HOME, HERMES_HOME and runtime directory.
A separate sandbox default install prevents service-manager revival without mocking
any restore, comparison, ownership or CLI dispatch code.
"""
import os
from argparse import Namespace
import sqlite3
import subprocess
import sys
import tracemalloc
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from hermes_cli import backup
from hermes_cli.backup_import_compare import databases_match
from gateway.runtime_ownership import ProfileOwnership


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    user = tmp_path / "user"
    default = user / ".hermes"
    default.mkdir(parents=True)
    (default / "config.yaml").write_text("# sandbox installation\n")
    home = user / "restored"
    home.mkdir()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TZ", "SYSTEMROOT") if key in os.environ}
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
               HERMES_RUNTIME_DIR=str(runtime), PYTHONPATH=str(ROOT),
               OTEL_SDK_DISABLED="true", TESTING="true")
    for key in ("HOME", "USERPROFILE", "HERMES_HOME", "HERMES_RUNTIME_DIR"):
        monkeypatch.setenv(key, env[key])
    monkeypatch.setattr(Path, "home", lambda: user)
    return home, env


def make_db(path, value="archive", epoch=None):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE sample(value TEXT)")
        conn.execute("INSERT INTO sample VALUES (?)", (value,))
        if epoch is not None:
            conn.execute("CREATE TABLE runtime_epoch(singleton INTEGER PRIMARY KEY, epoch INTEGER, instance_id TEXT)")
            conn.execute("INSERT INTO runtime_epoch VALUES (1, ?, 'fixture')", (epoch,))
        conn.commit()
    return path


def archive_db(tmp_path, *, epoch=None, extras=None, payload=None):
    source = make_db(tmp_path / "source.db", epoch=epoch)
    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        if payload is None:
            zf.write(source, "state.db")
        else:
            zf.writestr("state.db", payload)
        for name, content in (extras or {}).items():
            if name.endswith(".db"):
                zf.write(source, name)
            else:
                zf.writestr(name, content)
    return archive


def cli(archive, sandbox, *flags):
    _, env = sandbox
    return subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "import", str(archive), *flags],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=45, check=False,
    )


def rows(path, sql="SELECT value FROM sample"):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def fingerprint(path):
    stat = path.stat()
    return path.read_bytes(), stat.st_ino, stat.st_mtime_ns


@pytest.mark.parametrize("progress", [False, True], ids=["default", "progress-only"])
def test_closed_stdin_rerun_preserves_both_databases_and_reports_unchanged(tmp_path, sandbox, progress):
    home, _ = sandbox
    archive = archive_db(tmp_path, extras={
        "config.yaml": "# portable\n", ".env": "# empty fixture\n",
        "auth.json": "{}", "profiles/p/state.db": None,
        "gateway_state.json": "{}",
    })
    flags = ("--progress-only",) if progress else ()
    first = cli(archive, sandbox, *flags)
    assert first.returncode == 0, first.stdout + first.stderr
    targets = [home / "state.db", home / "profiles/p/state.db"]
    before = [fingerprint(path) for path in targets]
    second = cli(archive, sandbox, *flags)
    assert second.returncode == 0, second.stdout + second.stderr
    assert [fingerprint(path) for path in targets] == before
    assert [rows(path) for path in targets] == [[("archive",)], [("archive",)]]
    if progress:
        lines = second.stdout.splitlines()
        assert lines and all(line.startswith("progress ") for line in lines)
        assert "progress phase=restore status=unchanged unchanged=5" in lines
        assert lines[-1] == "progress phase=finalize status=complete restored=0 skipped=1 errors=0 unchanged=5"
        assert "\r" not in second.stdout and "\x1b" not in second.stdout
    else:
        assert "state.db: already restored, skipping" in second.stdout
        assert "profiles/p/state.db: already restored, skipping" in second.stdout
        assert "Backup contains 6 files\nTarget: " in first.stdout
        assert "Checking archive integrity ..." in first.stdout
        assert "Done. Your Hermes configuration has been restored." in first.stdout
        assert "progress " not in first.stdout + second.stdout


def test_backup_api_header_changes_do_not_prevent_rerun_skip(tmp_path, sandbox):
    home, _ = sandbox
    archive = archive_db(tmp_path)
    target = make_db(home / "state.db", "older")
    first = cli(archive, sandbox, "--force")
    assert first.returncode == 0, first.stdout + first.stderr
    assert target.read_bytes() != (tmp_path / "source.db").read_bytes()
    before = fingerprint(target)
    second = cli(archive, sandbox)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "state.db: already restored, skipping" in second.stdout
    assert fingerprint(target) == before


def test_wal_only_change_is_refused_without_consent_and_replaced_with_force(tmp_path, sandbox):
    home, _ = sandbox
    archive = archive_db(tmp_path)
    assert cli(archive, sandbox).returncode == 0
    target = home / "state.db"
    with closing(sqlite3.connect(target)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # Archive this exact checkpointed main image, so byte-only equality
        # cannot reject merely because switching journal mode changed headers.
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(target, "state.db")
        before = target.read_bytes()
        writer.execute("INSERT INTO sample VALUES ('keep-wal')")
        writer.commit()
        assert target.read_bytes() == before
        refused = cli(archive, sandbox, "--progress-only")
        assert refused.returncode == 1, refused.stdout + refused.stderr
        assert "differs from the archive; not overwritten" in refused.stdout
        assert rows(target) == [("archive",), ("keep-wal",)]
        replaced = cli(archive, sandbox, "--force")
        assert replaced.returncode == 0, replaced.stdout + replaced.stderr
        assert "state.db: replaced (differed from archive)" in replaced.stdout
        assert rows(target) == [("archive",)]


@pytest.mark.parametrize("source_epoch,target_epoch,force,expected,skipped", [
    (3, 7, False, 7, True), (7, 3, True, 7, False),
])
def test_epoch_floor_controls_skip_and_is_never_lowered(
    tmp_path, sandbox, source_epoch, target_epoch, force, expected, skipped,
):
    home, _ = sandbox
    archive = archive_db(tmp_path, epoch=source_epoch)
    target = make_db(home / "state.db", epoch=target_epoch)
    before = fingerprint(target)
    result = cli(archive, sandbox, *(('--force',) if force else ()))
    assert result.returncode == 0, result.stdout + result.stderr
    assert rows(target, "SELECT epoch FROM runtime_epoch") == [(expected,)]
    assert ("state.db: already restored, skipping" in result.stdout) is skipped
    if skipped:
        assert fingerprint(target) == before
    else:
        assert "state.db: replaced (differed from archive)" in result.stdout


@pytest.mark.parametrize("payload", [b"not SQLite", b"SQLite format 3\x00" + bytes(100)])
def test_corrupt_archived_database_fails_and_preserves_destination(tmp_path, sandbox, payload):
    home, _ = sandbox
    archive = archive_db(tmp_path, payload=payload)
    target = make_db(home / "state.db", "keep")
    before = fingerprint(target)
    result = cli(archive, sandbox, "--force", "--progress-only")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "failed its integrity check" in result.stdout
    assert "status=incomplete restored=0 skipped=0 errors=1 unchanged=0" in result.stdout
    assert fingerprint(target) == before


@pytest.mark.parametrize("damage", ["corrupt", "unreadable-epoch"])
def test_unreadable_destination_never_skips_even_with_force(tmp_path, sandbox, damage):
    home, _ = sandbox
    archive = archive_db(tmp_path, epoch=3)
    target = home / "state.db"
    if damage == "corrupt":
        target.write_bytes(b"broken destination")
    else:
        make_db(target, epoch=3)
        with closing(sqlite3.connect(target)) as conn:
            conn.execute("UPDATE runtime_epoch SET epoch='unreadable'")
            conn.commit()
    before = fingerprint(target)
    result = cli(archive, sandbox, "--force")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "live-safe restore refused or failed" in result.stdout
    assert "already restored, skipping" not in result.stdout
    assert fingerprint(target) == before


def test_differing_database_without_config_is_not_silently_overwritten(tmp_path, sandbox):
    home, _ = sandbox
    archive = archive_db(tmp_path)
    target = make_db(home / "state.db", "keep")
    before = fingerprint(target)
    result = cli(archive, sandbox)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "differs from the archive; not overwritten; re-run with --force" in result.stdout
    assert fingerprint(target) == before


def test_ordinary_file_changed_after_prepass_is_kept_without_consent(tmp_path, sandbox, monkeypatch, capsys):
    home, _ = sandbox
    archive = archive_db(tmp_path, extras={"notes.txt": "original"})
    target = home / "notes.txt"
    target.write_text("original")
    # Real filesystem event at the maintenance boundary; compare/publish run unmocked.
    original = backup._import_members

    def concurrent_change(*args, **kwargs):
        target.write_text("concurrent update")
        return original(*args, **kwargs)

    monkeypatch.setattr(backup, "_import_members", concurrent_change)
    assert backup.run_import(Namespace(zipfile=str(archive), force=False, progress_only=True)) == 1
    assert target.read_text() == "concurrent update"
    assert "changed during import; not overwritten" in capsys.readouterr().out


def test_identical_archive_cannot_bypass_another_process_maintenance(tmp_path, sandbox):
    home, _ = sandbox
    archive = archive_db(tmp_path)
    assert cli(archive, sandbox).returncode == 0
    target = home / "state.db"
    before = fingerprint(target)
    owner = ProfileOwnership()
    owner.reserve([home], purpose="maintenance")
    try:
        result = cli(archive, sandbox, "--progress-only")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Import refused; no files restored" in result.stdout
        assert "status=unchanged" not in result.stdout
        assert fingerprint(target) == before
    finally:
        owner.close()


def test_invalid_utf8_text_is_equal_without_decoding(tmp_path):
    source = make_db(tmp_path / "source.db")
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("INSERT INTO sample VALUES (CAST(x'80ff' AS TEXT))")
        conn.commit()
        with closing(sqlite3.connect(tmp_path / "target.db")) as target:
            conn.backup(target)
    assert databases_match(source, tmp_path / "target.db") is True


def test_large_small_row_database_comparison_has_bounded_python_memory(tmp_path):
    source = make_db(tmp_path / "source.db")
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("CREATE TABLE bulk(value BLOB)")
        conn.executemany("INSERT INTO bulk VALUES (?)", ((bytes(1024),) for _ in range(200_000)))
        conn.commit()
        with closing(sqlite3.connect(tmp_path / "target.db")) as target:
            conn.backup(target)
    assert source.stat().st_size >= 200 * 1024 * 1024
    tracemalloc.start()
    try:
        assert databases_match(source, tmp_path / "target.db") is True
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 32 * 1024 * 1024


@pytest.mark.platforms("posix")
def test_unwritable_home_exits_nonzero_and_preserves_files(tmp_path, sandbox, capsys):
    home, _ = sandbox
    archive = archive_db(tmp_path)
    target = make_db(home / "state.db", "keep")
    before = fingerprint(target)
    # Existing maintenance metadata remains usable; only publication is denied.
    (home / "gateway.lock").touch(mode=0o600)
    home.chmod(0o500)
    try:
        if os.access(home, os.W_OK):
            pytest.skip("runner bypasses POSIX mode bits; requires unprivileged host")
        # Exercise the handler after startup: main's initialization intentionally
        # tightens its owned home permissions to 0700 before dispatching commands.
        assert backup.run_import(Namespace(
            zipfile=str(archive), force=True, progress_only=True,
        )) == 1
        assert "Error:" in capsys.readouterr().out
        assert fingerprint(target) == before
    finally:
        home.chmod(0o700)


def test_malformed_zip_exits_nonzero_with_only_progress_and_errors(tmp_path, sandbox):
    home, _ = sandbox
    archive = tmp_path / "corrupt.zip"
    archive.write_bytes(b"not a zip")
    target = make_db(home / "state.db", "keep")
    before = fingerprint(target)
    result = cli(archive, sandbox, "--progress-only")
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == "progress phase=archive status=started"
    assert result.stdout.splitlines()[1].startswith("Error: Not a valid zip file:")
    assert len(result.stdout.splitlines()) == 2
    assert fingerprint(target) == before
