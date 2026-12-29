"""Optional per-worker CPU cap for the restart-safe kanban worker scope."""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# e.g. "100%" = one core. Anything else would make systemd-run reject every spawn.
_CPU_QUOTA_RE = re.compile(r"^[1-9]\d{0,5}%$")


def worker_scope_properties() -> list[str]:
    """Extra systemd properties from ``kanban.worker_cpu_quota`` (default OFF).

    Unset / ``None`` / ``""`` adds nothing. An invalid value logs a warning and is
    ignored, so a config typo can never fail every worker spawn.
    """
    try:
        from hermes_cli.config import load_config_readonly
        kanban = (load_config_readonly() or {}).get("kanban") or {}
        quota = kanban.get("worker_cpu_quota")
    except Exception as exc:  # health: allow BLE001 -- config read must never fail a worker spawn; logged, cap stays off
        logger.warning("kanban.worker_cpu_quota unreadable, CPU cap off: %s", exc, exc_info=True)
        return []
    if quota is None or quota == "":
        return []
    if not isinstance(quota, str) or not _CPU_QUOTA_RE.match(quota.strip()):
        logger.warning("Ignoring invalid kanban.worker_cpu_quota=%r (expected e.g. '100%%')", quota)
        return []
    return [f"CPUQuota={quota.strip()}"]


def scope_kwargs() -> dict:
    """kwargs for ``restart_safe_gateway_child_argv``; empty when the cap is off."""
    extra = worker_scope_properties()
    return {"extra_properties": extra} if extra else {}
