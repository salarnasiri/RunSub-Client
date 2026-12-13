#!/usr/bin/env bash
# Offline lab acceptance for runsub.yaml schedules (local fixture, no cloud).
# Safe to run on any dev host - no Docker, no cloud token, no git push.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LAB="${TMPDIR:-/tmp}/runsub-yaml-lab-$$"
cleanup() { rm -rf "$LAB"; }
trap cleanup EXIT

mkdir -p "$LAB"
cp "$ROOT/runsub.example.yaml" "$LAB/runsub.yaml"
cp -r "$ROOT/runsub.d" "$LAB/"

echo "== fixture conformance (Node) =="
node "$ROOT/tests/fixtures/runsub-yaml/conformance.mjs"

echo "== manifest check (example -> runsub.yaml) =="
PYTHONPATH="$ROOT" python3 -m runsub_client.daemon manifest check --repo "$LAB"

echo "== apply + cron tick + override disable (SQLite lab) =="
PYTHONPATH="$ROOT" python3 - <<PY
import json
from pathlib import Path
from runsub_client import manifest_apply, project_config
from runsub_client.state import State

lab = Path("$LAB")
P = "22222222-2222-4222-8222-222222222222"
state = State(lab / "state.sqlite", P)

config = project_config.load_project_config(lab)
manifest_apply.apply_repo_manifest(state, config, now=0)
with state.db() as db:
    crons = [dict(r) for r in db.execute(
        "SELECT id, expression, enabled FROM cron_schedules WHERE id LIKE 'repo/%' ORDER BY id"
    ).fetchall()]
print("cron rows from example yaml:", json.dumps(crons, indent=2))

(lab / "runsub.yaml").write_text(
    """version: 1
agents:
  - id: repo-audit
    kind: maintenance
    prompt: Lab acceptance tick.
workflows:
  - id: lab-every-minute
    steps:
      - agent: repo-audit
    schedule:
      cron: "* * * * *"
      timezone: UTC
      missed: once
services:
  - id: web
""",
    encoding="utf-8",
)
config2 = project_config.load_project_config(lab)
manifest_apply.apply_repo_manifest(state, config2, now=0)
state.tick(now=60)
with state.db() as db:
    jobs = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
assert jobs == 1, "expected one queued job after cron tick"

state.apply_plan({
    "revision": 1,
    "plan": {
        "manifestSha": config2["manifestSha"],
        "overrides": {"schedules": [{"id": "lab-every-minute", "enabled": False}], "services": []},
    },
})
state.tick(now=120)
with state.db() as db:
    jobs2 = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    disabled = db.execute(
        "SELECT enabled FROM cron_schedules WHERE id='repo/lab-every-minute'"
    ).fetchone()[0]
assert disabled == 0 and jobs2 == 1, "override should disable schedule without new jobs"

print("OK: repo/* cron applied, tick enqueued job, override disabled schedule")
print("manifest report:", json.dumps(manifest_apply.report_payload(state), indent=2))
PY

echo "== profile hygiene (example yaml) =="
grep -niE '^\s*-?\s*(image|command|entrypoint|env|environment|env_files?|volumes?|ports?|docker_socket|cap_add|token|secret[a-z_]*|password[a-z_]*)\s*:' \
  "$ROOT/runsub.example.yaml" && exit 1 || true

echo "Yaml lab acceptance finished successfully."