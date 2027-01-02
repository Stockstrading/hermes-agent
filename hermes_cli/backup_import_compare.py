"""Bounded, read-only equality checks for idempotent archive imports.

Database checks belong inside the caller's exclusive maintenance reservation.
Physical SQLite bytes are not equality: backup() changes headers and WAL may
contain committed data absent from the main file.
"""
import hashlib
import sqlite3
import struct
from contextlib import ExitStack, closing
from pathlib import Path

from hermes_cli.archive_safe import normalize_archive_parts
from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_state_holders import read_only_db_uri


def member_matches(zf, member, target):
    """Stream ordinary files only. Read failures must remain import errors."""
    if target.stat().st_size != zf.getinfo(member).file_size:
        return False
    with target.open("rb") as dst, zf.open(member) as src:
        while chunk := src.read(1024 * 1024):
            if dst.read(len(chunk)) != chunk:
                return False
        return not dst.read(1)


def needs_confirmation(zf, members, prefix, root):
    """Read-only pre-pass; publish rechecks every file under maintenance."""
    from hermes_cli.backup import _EXTERNAL_PREFIX, _import_member_rel

    for member in members:
        rel, skipped = _import_member_rel(member, prefix)
        base = Path.home().resolve() if member.startswith(_EXTERNAL_PREFIX) else root.resolve()
        try:
            target = base.joinpath(*normalize_archive_parts(rel))
            if not target.resolve().is_relative_to(base) or skipped or target.suffix == ".db":
                continue
            if target.exists() and not member_matches(zf, member, target):
                return True
        except (OSError, ValueError):
            # Publish reports the actual member error; never obtain consent by
            # interpreting an unreadable file as identical.
            continue
    return False


def confirm_import(zf, members, prefix, root, force, output):
    """Return overwrite consent, or None for the existing explicit-abort path."""
    if force or not needs_confirmation(zf, members, prefix, root):
        return force
    output.verbose("\nWarning: Target files differ from the archive.")
    output.verbose("Importing will overwrite existing files with backup contents.\n")
    try:
        answer = input(output.prompt()).strip().lower()
    except (EOFError, KeyboardInterrupt):
        output.error("\nAborted.")
        raise SystemExit(1) from None
    if answer not in {"y", "yes"}:
        output.error("Aborted.")
        return None
    return True


def ordinary_unchanged(zf, member, target, consent):
    if not target.exists():
        return False
    if member_matches(zf, member, target):
        return True
    if not consent:
        raise OSError("changed during import; not overwritten; re-run with --force")
    return False


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _schema(conn):
    return conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_stat*' AND tbl_name NOT GLOB 'sqlite_stat*' "
        "AND name != 'runtime_epoch' AND tbl_name != 'runtime_epoch' ORDER BY type,name"
    ).fetchall()


def _tables(conn):
    # table_list identifies WITHOUT ROWID and virtual tables without parsing SQL.
    rows = conn.execute("PRAGMA table_list").fetchall()
    if not rows:
        raise ValueError("SQLite table inventory unavailable")
    return sorted((row[1].decode(), bool(row[4])) for row in rows
                  if row[0] == b"main" and row[2] in {b"table", b"shadow"}
                  and row[1] not in {b"runtime_epoch", b"sqlite_schema"}
                  and not row[1].startswith(b"sqlite_stat"))


def _table_query(conn, name, without_rowid):
    columns = conn.execute(f"PRAGMA table_xinfo({_quote(name)})").fetchall()
    names = [row[1].decode() for row in columns if row[6] != 1]
    quoted = [_quote(name) for name in names]
    if without_rowid:
        order = [_quote(row[1].decode()) for row in sorted(columns, key=lambda row: row[5]) if row[5]]
    else:
        aliases = [alias for alias in ("rowid", "_rowid_", "oid")
                   if alias not in {name.lower() for name in names}]
        if not aliases:
            raise ValueError("no unshadowed rowid for deterministic comparison")
        order = [aliases[0]]
        quoted.insert(0, aliases[0])
    fields = ",".join(f"typeof({col}),{col}" for col in quoted)
    return f"SELECT {fields} FROM {_quote(name)} ORDER BY {','.join(order)}"


def _feed(digest, value):
    if value is None:
        payload, tag = b"", b"N"
    elif isinstance(value, int):
        payload, tag = struct.pack(">q", value), b"I"
    elif isinstance(value, float):
        payload, tag = struct.pack(">d", value), b"R"
    else:
        payload, tag = value, b"B"
    digest.update(tag + struct.pack(">Q", len(payload)))
    digest.update(payload)


def _logical_hash(conn, schema, tables):
    digest = hashlib.sha256()
    for pragma in ("user_version", "application_id"):
        _feed(digest, conn.execute(f"PRAGMA {pragma}").fetchone()[0])
    for row in schema:
        for value in row:
            _feed(digest, value)
    for name, without_rowid in tables:
        _feed(digest, name.encode())
        for row in conn.execute(_table_query(conn, name, without_rowid)):
            _feed(digest, len(row))
            for value in row:
                _feed(digest, value)
    return digest.digest()


def _epoch(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_epoch'").fetchone():
        return 0
    row = conn.execute("SELECT epoch FROM runtime_epoch WHERE singleton=1").fetchone()
    return int(row[0]) if row else 0


def databases_match(source, target):
    """Never skip on unknown; close tracked connections before the restore path."""
    from hermes_cli.backup import verify_sqlite_integrity

    try:
        if not all(verify_sqlite_integrity(p)["valid"] for p in (source, target)):
            return False
        with ExitStack() as stack:
            conns = [stack.enter_context(closing(connect_tracked(
                read_only_db_uri(p), uri=True, tracking_path=p, timeout=5,
            ))) for p in (source, target)]
            for conn in conns:
                conn.text_factory = bytes
                conn.execute("BEGIN")
            src, dst = conns
            schema = _schema(src)
            tables = _tables(src)
            if schema != _schema(dst) or tables != _tables(dst) or _epoch(dst) < _epoch(src):
                return False
            for name, _ in tables:
                sql = f"SELECT count(*) FROM {_quote(name)}"
                if src.execute(sql).fetchone() != dst.execute(sql).fetchone():
                    return False
            return _logical_hash(src, schema, tables) == _logical_hash(dst, schema, tables)
    except (OSError, sqlite3.Error, ValueError, TypeError, UnicodeError, OverflowError):
        return False


def import_external_member(zf, member, home_dir, new_file_mode, errors, output, extract):
    """External artifacts use the same comparison and consent as home members."""
    from hermes_cli.backup import _EXTERNAL_PREFIX, _SECRET_FILE_NAMES, _ZIP_MEMBER_READ_ERRORS

    target = home_dir / member[len(_EXTERNAL_PREFIX):]
    try:
        target.resolve().relative_to(home_dir)
    except ValueError:
        errors.append(f"  {member}: path traversal blocked")
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        unchanged = ordinary_unchanged(zf, member, target, output.consent)
        if not unchanged:
            extract(zf, member, target, new_file_mode)
        if target.suffix in {".json", ".env", ".conf"} or target.name in _SECRET_FILE_NAMES:
            target.chmod(0o600)
        if unchanged:
            output.already_restored(member)
        return not unchanged
    except (OSError, *_ZIP_MEMBER_READ_ERRORS) as exc:
        errors.append(f"  {member}: {exc}")
        return False


def publish_home_member(zf, member, target, *, mode, output, db_shrunk, rel):
    """Return whether a member was written, after rechecking inside maintenance."""
    from hermes_cli import backup

    if target.suffix == ".db":
        output.phase("database", "started")
        before = backup._count_session_rows(target)
        status = backup._import_db_member(zf, member, target, mode, consent=output.consent)
        output.phase("database", "complete")
        if status == "unchanged":
            output.already_restored(rel)
            return False
        if status == "replaced":
            output.replaced_database(rel)
        after = backup._count_session_rows(target)
        if before and after and after[1] < before[1]:
            db_shrunk.append((rel, before, after))
    elif ordinary_unchanged(zf, member, target, output.consent):
        if target.name in backup._SECRET_FILE_NAMES:
            target.chmod(0o600)
        output.already_restored(rel)
        return False
    else:
        backup._extract_member_atomically(zf, member, target, mode)
    if target.name in backup._SECRET_FILE_NAMES:
        target.chmod(0o600)
    return True
