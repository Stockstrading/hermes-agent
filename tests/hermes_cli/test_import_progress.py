"""Tail-friendly import output is opt-in and does not change restore decisions."""
import argparse
import sqlite3
import sys
import zipfile

import pytest

from hermes_cli import backup
from hermes_cli.subcommands.import_cmd import build_import_cmd_parser


@pytest.fixture
def import_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(backup, "_revive_gateway_after_import", lambda root: None)
    archive = tmp_path / "backup.zip"
    return home, archive


def run_import(archive, *, progress_only=True, force=True):
    return backup.run_import(argparse.Namespace(
        zipfile=str(archive), force=force, progress_only=progress_only,
    ))


def test_parser_progress_only_is_explicit_opt_in():
    parser = argparse.ArgumentParser()
    build_import_cmd_parser(parser.add_subparsers(), cmd_import=backup.run_import)
    assert parser.parse_args(["import", "backup.zip"]).progress_only is False
    assert parser.parse_args(["import", "backup.zip", "--progress-only"]).progress_only is True


def test_progress_reports_phases_database_and_skips_on_rerun(import_env, tmp_path, capsys):
    home, archive = import_env
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE example(value TEXT)")
        db.execute("INSERT INTO example VALUES ('restored')")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "# imported\n")
        zf.write(source, "state.db")
        zf.writestr("gateway_state.json", "{}")
        zf.writestr("state.db-wal", "not a database")
        zf.writestr("installs/facts.json", "{}")
    for restored, unchanged in ((2, 0), (0, 2)):
        assert run_import(archive) is None
        out = capsys.readouterr().out
        lines = out.splitlines()
        assert all(line.startswith("progress ") for line in lines)
        assert "phase=archive status=started" in out
        assert "phase=check" in out
        assert "phase=database status=started" in out
        assert "phase=restore status=skipped" in out
        assert "phase=finalize status=complete" in out
        assert f"restored={restored} skipped=3 errors=0 unchanged={unchanged}" in out
        assert "\r" not in out and "\x1b" not in out
        assert (home / "config.yaml").read_text() == "# imported\n"
        assert not (home / "gateway_state.json").exists()
        assert not (home / "state.db-wal").exists()
        assert not (home / "installs/facts.json").exists()
        with sqlite3.connect(home / "state.db") as db:
            assert db.execute("SELECT value FROM example").fetchall() == [("restored",)]


def test_default_output_stays_verbose(import_env, capsys):
    _, archive = import_env
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "# imported\n")
    assert run_import(archive, progress_only=False) is None
    out = capsys.readouterr().out
    assert "Backup contains 1 files\nTarget: " in out
    assert "Checking archive integrity ..." in out
    assert "Done. Your Hermes configuration has been restored." in out
    assert "progress " not in out


def test_progress_keeps_overwrite_confirmation(import_env, monkeypatch, capsys):
    home, archive = import_env
    (home / "config.yaml").write_text("# original\n")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "# replacement\n")
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert run_import(archive, force=False) is None
    out = capsys.readouterr().out
    assert "phase=confirm status=waiting answer=y/N action=overwrite-existing-files" in out
    assert "Error: Aborted." in out
    assert "Continue?" not in out
    assert (home / "config.yaml").read_text() == "# original\n"


def test_progress_surfaces_every_failed_member(import_env, monkeypatch, capsys):
    _, archive = import_env
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "# imported\n")
        for i in range(12):
            zf.writestr(f"file-{i}.txt", "text")
    original = backup._extract_member_atomically

    def extract(zf, member, target, mode):
        if member.startswith("file-"):
            raise OSError("cannot restore fixture")
        return original(zf, member, target, mode)

    monkeypatch.setattr(backup, "_extract_member_atomically", extract)
    assert run_import(archive) == 1
    out = capsys.readouterr().out
    assert out.count("Error:") == 12
    assert "phase=finalize status=incomplete" in out
    assert all(line.startswith(("progress ", "Error:")) for line in out.splitlines())


def test_progress_missing_archive_still_errors(import_env, capsys):
    _, archive = import_env
    with pytest.raises(SystemExit) as exc:
        run_import(archive)
    assert exc.value.code == 1
    assert "Error: File not found:" in capsys.readouterr().out


def test_progress_corrupt_archive_preserves_target(import_env, monkeypatch, capsys):
    home, archive = import_env
    (home / "config.yaml").write_text("# original\n")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "# replacement\n")
    original = zipfile.ZipFile.open

    def read_member(zf, member, *args, **kwargs):
        if member == "config.yaml":
            raise zipfile.BadZipFile("bad CRC\nwith detail")
        return original(zf, member, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", read_member)
    assert run_import(archive) == 1
    out = capsys.readouterr().out
    assert "Error: config.yaml: bad CRC\\nwith detail" in out
    assert "phase=check status=failed errors=1" in out
    assert "phase=restore" not in out
    assert (home / "config.yaml").read_text() == "# original\n"


def test_progress_flushes_each_record_and_preserves_service_diagnostics(monkeypatch, capsys):
    from hermes_cli.backup_import_output import ImportOutput

    output = ImportOutput(True)
    stdout = sys.stdout
    flushed = []
    monkeypatch.setattr(stdout, "flush", lambda: flushed.append(True))
    output.phase("archive", "started")
    assert flushed
    flushed.clear()
    output.error("failure")
    assert flushed

    def finalize(root):
        print("service notice")
        print("service failure", file=sys.stderr)
        return "result"

    assert output.finalize(finalize, None) == "result"
    captured = capsys.readouterr()
    assert captured.out == "progress phase=archive status=started\nError: failure\n"
    assert "service notice" in captured.err and "service failure" in captured.err
