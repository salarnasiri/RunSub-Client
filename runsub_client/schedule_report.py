"""Allowlisted schedule enum telemetry for the control plane.

Posts id / enabled / lastTickAt / nextTickAt only — no Admin history, paths,
expressions, or secrets. Prefers RunSub-local `repo/*` then `cloud/*` rows.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .manifest_apply import REPO_PREFIX

CLOUD_PREFIX = 'cloud/'
SCHEDULE_REPORT_LIMIT = 32


def _iso(epoch):
    if epoch is None:
        return None
    value = datetime.fromtimestamp(float(epoch), timezone.utc)
    return value.strftime('%Y-%m-%dT%H:%M:%S.') + f'{int(value.microsecond / 1000):03d}Z'


def _public_id(schedule_id: str):
    if schedule_id.startswith(REPO_PREFIX):
        return schedule_id[len(REPO_PREFIX):], 0
    if schedule_id.startswith(CLOUD_PREFIX):
        return schedule_id[len(CLOUD_PREFIX):], 1
    return None, None


def _next_cron(expression, zone, after):
    from .cron import Cron
    cron = Cron(expression, zone)
    start = int(after // 60) * 60 + 60
    # Bound forward scan to one week (same order as local tick catch-up).
    for minute in range(start, start + 7 * 86400, 60):
        if cron.matches(minute):
            return float(minute)
    return None


def schedule_report(state, limit=SCHEDULE_REPORT_LIMIT, now=None):
    """Build `{schedules:[…]}` from local SQLite; empty list when none apply."""
    import time
    now = time.time() if now is None else now
    if type(limit) is not int or not 1 <= limit <= SCHEDULE_REPORT_LIMIT:
        limit = SCHEDULE_REPORT_LIMIT
    chosen = {}
    with state.db() as db:
        last_by_workflow = {
            row[0]: row[1]
            for row in db.execute('SELECT workflow_id, MAX(created_at) FROM jobs GROUP BY workflow_id')
        }
        for row in db.execute(
            'SELECT id, workflow_id, next_at, enabled FROM schedules ORDER BY id'
        ):
            public_id, priority = _public_id(row['id'])
            if public_id is None or (public_id in chosen and chosen[public_id]['_priority'] <= priority):
                continue
            chosen[public_id] = {
                'id': public_id,
                'enabled': bool(row['enabled']),
                'lastTickAt': _iso(last_by_workflow.get(row['workflow_id'])),
                'nextTickAt': _iso(row['next_at']),
                '_priority': priority,
            }
        for row in db.execute(
            'SELECT id, workflow_id, expression, timezone, enabled FROM cron_schedules ORDER BY id'
        ):
            public_id, priority = _public_id(row['id'])
            if public_id is None or (public_id in chosen and chosen[public_id]['_priority'] <= priority):
                continue
            next_at = None
            try:
                next_at = _next_cron(row['expression'], row['timezone'], now)
            except ValueError:
                next_at = None
            chosen[public_id] = {
                'id': public_id,
                'enabled': bool(row['enabled']),
                'lastTickAt': _iso(last_by_workflow.get(row['workflow_id'])),
                'nextTickAt': _iso(next_at),
                '_priority': priority,
            }
    rows = sorted(chosen.values(), key=lambda item: item['id'])[:limit]
    for item in rows:
        item.pop('_priority', None)
    return {'schedules': rows}
