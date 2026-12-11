# Operator-approved local jobs

A local workflow may contain `{"kind":"job","job":"weekly-worker"}`.
Only the local `workflow` CLI accepts this step. Remote plans, claimed tasks,
repository YAML and website overrides cannot define, select or parameterise it.
YAML may list `services[].id` for display and alignment; that does not grant
execution permission. The v1 YAML schema and both loaders remain unchanged.

## Host approval

The operator adds a service with `profile: job` to the host `services.json`.
The existing service validation applies: digest-pinned image, project networks,
project-scoped mounts and volumes, explicit egress approval, local env files,
resource limits, dropped capabilities and no Docker socket. Job-only fields are:

| Field | Rule |
| --- | --- |
| `name` | The allowlisted job id |
| `command` | Required fixed nonempty argv |
| `timeout` | Required integer seconds, 1 to 86400 |
| `lock_file` | Required absolute path to an existing regular file |
| `lock_mode` | `runner` (default) or `script` |
| `restart` | `no` only |
| `owned` | Must be false; jobs never enter service reconciliation or deploy |

Jobs publish no ports. Env files must be regular, non-symlink files with mode
0600 inside the project root. RunSub control credential names and Docker routing
environment names are refused. Ambient process variables are never interpolated
into workload values. The Docker client receives only its local routing settings
and the approved workload environment. No shell constructs commands from job
ids, workflow definitions, prompts or website data. Images are never pulled by
this executor. The operator must make the image, project networks and named
volumes available on the project engine before enabling a schedule.

Example host declaration, with fictional values:

```json
{
  "project_root": "/srv/example",
  "services": [{
    "name": "weekly-worker",
    "profile": "job",
    "image": "registry.example/worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "network": "internal",
    "command": ["/app/worker-once", "example"],
    "timeout": 3600,
    "lock_file": "/srv/example/state/worker-example.lock",
    "lock_mode": "script",
    "restart": "no",
    "env_files": ["worker.env"],
    "cpus": 1,
    "memory": "512m",
    "pids_limit": 128,
    "volumes": [{"type": "bind", "src": "/srv/example/state", "dst": "/state"}]
  }]
}
```

Host paths must be visible to the local controller and resolve to the same
operator-approved storage exposed to the project engine. This feature does not
alter an installation or grant a controller additional host access.

## Scheduling and locks

Using the existing local CLI with its `--config` option:

```sh
runsub-client --config client.json jobs
runsub-client --config client.json workflow weekly weekly.json
runsub-client --config client.json cron weekly weekly '0 3 * * 1' --timezone Asia/Tehran --missed skip --concurrency forbid
```

`weekly.json` contains `{"steps":[{"kind":"job","job":"weekly-worker"}]}`.
The worker dispatches this locally; it never builds a remote task envelope for it.
Do not enable it while another scheduler still owns the same work.

An exclusive per-workflow flock protects all starts, including manual runs.
Duplicate manual enqueues are refused; interval ticks coalesce while a job is
pending. Cron job workflows require `concurrency: forbid`. Tehran Monday 03:00
matches Sunday 23:30 UTC. `missed: skip` starts only within the matching minute,
once per cursor window. Usage-limit retries retain that occurrence rather than
creating another weekly run, wait 10 minutes, and expire 24 hours after the
original occurrence was queued. Expired retries are skipped without starting.

The shared operator lock is opened nonblocking, without creation or truncation. A missing,
symlinked or non-regular lock refuses execution. The operator must keep its inode
stable; never delete or replace a lock used by a running worker.

The lock and container lifecycle runs in a guardian container on the separate
project engine. It uses Python from the installed digest-pinned reference-agent
image and the engine's Docker CLI, with no image pulls or installation changes.
The guardian binds the existing shared lock read-only and holds a per-workflow
flock in the project-scoped `runsub-<project>-job-locks` engine volume. It starts
the workload only after acquiring the locks, waits for it and confirms removal
before releasing them. Worker exit, process group signals and worker container
PID namespace teardown cannot kill this lock owner. The controller's separate
executor process retains the durable audit and result handling when it survives.

The guardian is trusted controller infrastructure: it has engine network access
and receives only locally validated workload arguments and environment through
a private file copied over stdin. It removes that file before launching work.
It receives no control token or controller state mount. Workloads retain their
existing restricted mounts, networks and capabilities. Guardian containers have
no restart policy; their completed containers are removed by the controller.
On worker restart, recovery waits for existing guardians to confirm workload
removal before removing them or recovering interrupted audit records.

In `runner` mode RunSub holds this lock until container cleanup, excluding host
scripts that flock the same file. The job command must not acquire it again.
In `script` mode RunSub checks the shared lock, then releases it immediately before
starting the container; the approved script must take `flock -n` on the same inode
for its entire run and return 10 if busy. This supports existing scripts that
open their own lock descriptor, which cannot inherit a host descriptor through
Docker. A race with an external caller can launch a contender, but the script's
own flock prevents duplicate work. The per-workflow RunSub lock stays held.
Use the finite worker script, not an infinite weekly polling wrapper.

| Exit | Meaning | Scheduler action |
| --- | --- | --- |
| 0 | passed | Checkpoint step, continue |
| 10 | skipped, lock held | End this step without failure |
| 11 | retry, usage limit | Keep step pending and retry within the window |
| Other | failed | Stop workflow |
| Timeout | timeout, 137 | Force-remove container and stop workflow |

The timeout bounds Docker wait. Docker start and cleanup each have a separate
30 second bound. Cleanup is attempted even after an ambiguous start response.
Cleanup failure records failure and blocks further starts of that workflow
until removal is confirmed. Failed or ambiguous removal is retried while the
engine guardian retains the workflow lock and, in runner mode, the shared script lock.
Other work waits for cleanup. Containers carry the existing job workload label
so worker startup can clean up interrupted containers before marking runs
interrupted. A restart does not replay interrupted work automatically.

## Audit and reporting

Every invocation appends JSON to `<state_db>.jobs.jsonl` (0600). Events include
`started`, `skipped-lock`, `skipped-window`, `refused-not-allowlisted`,
`refused-configuration`, `finished` and `recovered`. Restart recovery records a failed
terminal result with the saved identity after interrupted containers are removed.
Records include job, workflow, originating schedule when present, run id,
start/end times, duration, exit code and mapped
outcome. They contain no output, prompts, env values or commands. Output remains
in the local container and is never read by the executor.

SQLite keeps the latest numeric result for each run. Sync constructs a new,
bounded payload containing only `status`, `durationMs` and `exitCode` per result
and attempts `POST /api/runner/jobs`. The connector validates every field before
sending. No audit identity, path, image, command, log or secret is included.
The website must implement that optional endpoint to persist or display these
results. Older servers can reject it without affecting scheduling or the other
telemetry endpoints. This client change does not implement or deploy the website
receiver. It deliberately does not attach local jobs to a remote execution lease.

## Rollout and rollback

No live project or schedule is enabled by this change. Operators must separately
review their job, storage access, shared script lock, credentials and finite
runtime before a cutover. Revert this commit to remove the executor. Existing
YAML schedules retain their agent/display behaviour. Pause any operator-created
local job schedules before rolling back; an older client rejects the job step.
