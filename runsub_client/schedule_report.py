"""Allowlisted schedule enum telemetry for the control plane.

Posts id / enabled / lastTickAt / nextTickAt only - no Admin history, paths,
expressions, or secrets. Prefers RunSub-local `repo/*` then `cloud/*` rows.
When interval and cron rows share a public id (type transition keeps the old
disabled row), prefer the enabled row; on a tie prefer cron over interval.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .manifest_apply import REPO_PREFIX

CLOUD_PREFIX = 'cloud/'
SCHEDULE_REPORT_LIMIT = 32
# Within one namespace: interval=0, cron=1 - cron wins equal enablement after type change.
KIND_INTERVAL = 0
KIND_CRON = 1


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


def _should_replace(existing, priority, enabled, kind):
    """True if the candidate beats the row already chosen for this public id."""
    if existing['_priority'] < priority:
        return False
    if existing['_priority'] > priority:
        return True
    # Same namespace (repo/* or cloud/*): live enablement beats a retained disabled peer.
    if existing['enabled'] != enabled:
        return enabled
    # Type transition (interval↔cron) keeps both rows; prefer cron when equally enabled.
    return kind > existing['_kind']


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
            if public_id is None:
                continue
            enabled = bool(row['enabled'])
            if public_id in chosen and not _should_replace(
                chosen[public_id], priority, enabled, KIND_INTERVAL
            ):
                continue
            chosen[public_id] = {
                'id': public_id,
                'enabled': enabled,
                'lastTickAt': _iso(last_by_workflow.get(row['workflow_id'])),
                'nextTickAt': _iso(row['next_at']),
                '_priority': priority,
                '_kind': KIND_INTERVAL,
            }
        for row in db.execute(
            'SELECT id, workflow_id, expression, timezone, enabled FROM cron_schedules ORDER BY id'
        ):
            public_id, priority = _public_id(row['id'])
            if public_id is None:
                continue
            enabled = bool(row['enabled'])
            if public_id in chosen and not _should_replace(
                chosen[public_id], priority, enabled, KIND_CRON
            ):
                continue
            next_at = None
            try:
                next_at = _next_cron(row['expression'], row['timezone'], now)
            except ValueError:
                next_at = None
            chosen[public_id] = {
                'id': public_id,
                'enabled': enabled,
                'lastTickAt': _iso(last_by_workflow.get(row['workflow_id'])),
                'nextTickAt': _iso(next_at),
                '_priority': priority,
                '_kind': KIND_CRON,
            }
    rows = sorted(chosen.values(), key=lambda item: item['id'])[:limit]
    for item in rows:
        item.pop('_priority', None)
        item.pop('_kind', None)
    return {'schedules': rows}
