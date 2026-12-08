"""WhatsApp gets only outcomes and owner decisions from the kanban notifier."""
from types import SimpleNamespace

import pytest

from gateway.kanban_watchers_notifier import _QUIET_PLATFORMS, owner_relevant_event


def _ev(kind, payload=None):
    return SimpleNamespace(kind=kind, payload=payload)


def test_whatsapp_is_quiet_platform():
    assert "whatsapp" in _QUIET_PLATFORMS
    assert "telegram" not in _QUIET_PLATFORMS


@pytest.mark.parametrize("ev", [
    _ev("completed"),
    _ev("blocked", {"kind": "needs_input"}),
    _ev("block_loop_detected", {"kind": "needs_input"}),
])
def test_owner_relevant_events_pass(ev):
    assert owner_relevant_event(ev)


@pytest.mark.parametrize("ev", [
    _ev("review_requested"), _ev("changes_requested"), _ev("gave_up"),
    _ev("crashed"), _ev("timed_out"), _ev("status", {"status": "blocked"}),
    _ev("unblocked"), _ev("archived"),
    _ev("blocked", {"kind": "worker_error"}), _ev("blocked", None),
    _ev("block_loop_detected"),
])
def test_noise_events_dropped(ev):
    assert not owner_relevant_event(ev)
