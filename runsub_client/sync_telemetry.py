"""Skip unchanged runner telemetry POSTs (fingerprint last-sent payload).

Stable ticks still run plan/claim every SYNC_INTERVAL_SECONDS; only services,
schedules, deploy, jobs, and manifest are elided when the allowlisted body matches
the last successful POST. Failed POSTs do not update the fingerprint so the
next tick retries.
"""
from __future__ import annotations

import json

# Keep claim/plan latency tight; fingerprint skip is the primary D1 cut.
# Raising this further is a follow-up only if sync remains hot after deploy.
SYNC_INTERVAL_SECONDS = 15

TELEMETRY_ACTIONS = frozenset({'services', 'schedules', 'deploy', 'manifest', 'jobs'})


def payload_fingerprint(payload) -> str:
    """Canonical JSON fingerprint (sorted keys, compact separators)."""
    return json.dumps(payload, sort_keys=True, separators=(',', ':'))


class SyncTelemetry:
    """In-process last-sent fingerprints for sync-loop telemetry actions."""

    def __init__(self):
        self._last = {}

    def post(self, control, action, payload) -> bool:
        """POST when changed; return True if a request was sent."""
        if action not in TELEMETRY_ACTIONS:
            raise ValueError('Unsupported telemetry action')
        fingerprint = payload_fingerprint(payload)
        if self._last.get(action) == fingerprint:
            return False
        control.post(action, payload)
        self._last[action] = fingerprint
        return True
