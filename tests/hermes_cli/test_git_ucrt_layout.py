"""Git for Windows 2.56's ucrt64 layout must retain the trampoline probe gate."""
from pathlib import Path

import pytest

from hermes_cli import update_cmd_git as git


@pytest.mark.parametrize('probe', [False, True, None])
def test_ucrt_candidate_is_used_only_after_a_successful_probe(tmp_path, monkeypatch, probe):
    real = tmp_path / 'Git/ucrt64/libexec/git-core/git.exe'
    real.parent.mkdir(parents=True)
    real.touch()
    monkeypatch.setattr(git, 'Path', lambda base: tmp_path / ('x86' if '(x86)' in base else '.'))
    monkeypatch.setattr(git, '_portable_git_candidates', lambda: [])
    calls = []

    def check(argv):
        calls.append(argv)
        return probe

    monkeypatch.setattr(git, '_probe_fork_bomb', check)
    assert git._locate_real_git() == (real if probe is False else None)
    assert calls == [[str(real)]]


def test_portable_ucrt_candidate_keeps_shared_root_first(tmp_path, monkeypatch):
    import hermes_constants

    shared, profile = tmp_path / 'shared', tmp_path / 'profile'
    monkeypatch.setattr(hermes_constants, 'get_default_hermes_root', lambda: shared)
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: profile)
    candidates = git._portable_git_candidates()
    suffix = Path('git/ucrt64/libexec/git-core/git.exe')
    assert shared / suffix in candidates
    assert profile / suffix in candidates
    assert max(i for i, path in enumerate(candidates) if path.is_relative_to(shared)) < min(
        i for i, path in enumerate(candidates) if path.is_relative_to(profile))
