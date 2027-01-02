"""Opt-in, flushed import progress with legacy service diagnostics on stderr."""

import sys
from contextlib import redirect_stdout


class ImportOutput:
    """Keep the default prose; progress mode emits only records and diagnostics."""

    def __init__(self, progress_only=False):
        self.progress_only = progress_only
        self.consent = True  # Direct helper callers retain their existing restore contract.
        self.unchanged = 0

    def already_restored(self, rel):
        self.unchanged += 1
        self.verbose(f"  {rel}: already restored, skipping")
        self.phase("restore", "unchanged", unchanged=self.unchanged)

    def replaced_database(self, rel):
        self.verbose(f"  {rel}: replaced (differed from archive)")
        self.phase("database", "replaced", reason="differed-from-archive")

    def verbose(self, *args):
        if not self.progress_only:
            print(*args)

    def error(self, message):
        if self.progress_only:
            # Archive names and OS errors can contain newlines/control characters.
            safe = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in message)
            print(safe if safe.startswith("Error:") else f"Error: {safe}", flush=True)
        else:
            print(message)

    def member_error(self, message):
        if self.progress_only:
            self.error(message)

    def phase(self, phase, status, **counts):
        if self.progress_only:
            fields = " ".join(f"{key}={value}" for key, value in counts.items())
            print(f"progress phase={phase} status={status}" + (f" {fields}" if fields else ""), flush=True)

    def track(self, members, phase):
        for index, member in enumerate(members, 1):
            yield member
            self.phase(phase, "progress", completed=index, total=len(members))

    def prompt(self):
        self.phase("confirm", "waiting", answer="y/N", action="overwrite-existing-files")
        return "" if self.progress_only else "Continue? [y/N] "

    def finalize(self, callback, argument):
        # The service-manager helpers own their diagnostics. Keep them intact on
        # stderr rather than mixing their prose into the tail-able stdout stream.
        if self.progress_only:
            with redirect_stdout(sys.stderr):
                return callback(argument)
        else:
            return callback(argument)


def print_import_summary(output, restored, elapsed, restored_external, errors, skipped_runtime, db_shrunk):
    """Retain the existing summary verbatim outside progress-only mode."""
    from hermes_cli.backup import _snapshot_recovery_hint, display_hermes_home

    say = output.verbose
    say()
    say(f"Import {'incomplete' if errors else 'complete'}: {restored} files restored in {elapsed:.1f}s; "
        f"{output.unchanged} unchanged (already restored)")
    say(f"  Target: {display_hermes_home()}")
    if restored_external:
        say(f"\n  Restored {restored_external} memory-provider file(s) to "
            f"their original location(s) outside {display_hermes_home()}.")
    if errors:
        say(f"\n  Warnings ({len(errors)} files skipped):")
        for error in errors[:10]:
            say(error)
        if len(errors) > 10:
            say(f"  ... and {len(errors) - 10} more")
    if db_shrunk:
        output.error("\n  ⚠ Session data replaced by older backup contents:")
        for rel, before, after in db_shrunk:
            output.error(f"    {rel}: {before[0]} session(s) / {before[1]} message(s)"
                         f" -> {after[0]} / {after[1]}")
        output.error("    Anything recorded after the backup was taken is not in it. "
                     f"{_snapshot_recovery_hint()}")
    if skipped_runtime:
        say(f"\n  Preserved {len(skipped_runtime)} runtime state "
            "file(s) (kept this machine's, not the backup's):")
        for rel in sorted(skipped_runtime)[:10]:
            say(f"    {rel}")
        if len(skipped_runtime) > 10:
            say(f"    ... and {len(skipped_runtime) - 10} more")
