"""Allowlisted deploy status enum telemetry for the control plane.

Posts status (idle/busy/failed) + statusAt only - never detail, logs, paths,
or secrets. Reads local SQLite `deploy_state` written by project deploy.
"""
from __future__ import annotations

from datetime import datetime, timezone

DEPLOY_STATUSES = frozenset({'idle', 'busy', 'failed'})


def _iso(epoch):
    if epoch is None:
        return None
    value = datetime.fromtimestamp(float(epoch), timezone.utc)
    return value.strftime('%Y-%m-%dT%H:%M:%S.') + f'{int(value.microsecond / 1000):03d}Z'


def deploy_report(state):
    """Build `{status, statusAt}` or None when no local deploy_state row exists."""
    with state.db() as db:
        row = db.execute('SELECT status, updated_at FROM deploy_state WHERE id=1').fetchone()
    if not row:
        return None
    status = row[0]
    if status not in DEPLOY_STATUSES:
        return None
    return {'status': status, 'statusAt': _iso(row[1])}
