# RunSub Client

Run workflows on a client-owned Linux instance, whether or not Runsub is reachable.
Each installation belongs to exactly one Runsub project. Repeat installation with
a different project UUID and directory for another project. Source, paths, credentials,
agent output, and artifacts stay on the instance.

## What runs

- **engine:** dedicated rootless Docker-in-Docker daemon for this project.
- **worker:** local SQLite scheduler and workflow executor, with no Internet network.
- **sync:** outbound HTTPS connection to Runsub, with no Docker engine or repository access.
- **agents:** short-lived containers inside the project's engine. Each receives only
  its approved operation and a read-only project mount when needed. No network,
  cloud tokens, Docker socket, host write mounts, or sibling project volumes.

For a fully local installation, add `--standalone`; the installer then needs no
Runsub token or connection and omits the sync container.

The worker and sync processes share a project-local SQLite volume. Only sync receives
the environment credential, as a file secret. Each project has distinct networks,
volumes, engine, state, artifact storage, and credentials. The runtime (engine,
worker, sync) publishes no host ports. Optional long-lived services may bind
loopback only (`127.0.0.1:host:container`); they never publish on all interfaces.

## Install

Use a client-owned Linux VM with Docker Engine, Compose v2, Python 3.11+, sufficient
UID mappings for rootless Docker, and read access to the project repository for UID
65532 inside agents. Installation uses the local Docker CLI and builds containers;
it does not install Docker or change system security settings (the AppArmor
profile below is loaded by you, not by the installer).

1. Create a project and client environment on the Runsub website. Save its scoped
   environment token privately. It is not a Runsub account password.
2. **On the client instance**, clone this repository and review a specific commit or
   release (`git clone https://github.com/salarnasiri/RunSub-Client.git && cd RunSub-Client`).
3. If the host sets `kernel.apparmor_restrict_unprivileged_userns=1` (the default
   since Ubuntu 23.10; check with `cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns`),
   load the engine's AppArmor profile once, as root, from the checkout directory:

   ```sh
   sudo install -m 0644 apparmor/runsub-engine /etc/apparmor.d/runsub-engine
   sudo apparmor_parser -r /etc/apparmor.d/runsub-engine
   ```

   This is the installer's only host-level prerequisite. The profile grants the
   privileged engine nothing beyond "unconfined"; it only gives it a name that is
   allowed to create user namespaces. Without it, the host blocks rootless
   Docker-in-Docker (`rootlesskit: fork/exec /proc/self/exe: operation not
   permitted`) and the engine restarts forever. Do not set that sysctl to 0 instead:
   it weakens every process on the host. Keep
   `kernel.apparmor_restrict_unprivileged_unconfined=1` so unprivileged processes
   cannot switch into the profile. The installer checks for the profile when the host
   needs it and stops before changing anything if it is missing. Hosts without the
   restriction (for example Debian 12, Ubuntu 22.04) skip this step.
4. Select approved digest-pinned Python, Docker CLI, and `docker:dind-rootless` images.
   Python must be compatible with the Docker CLI binary (for example, Linux Alpine
   variants together). Bootstrap images are pulled/built only by the installer.
5. Run the installer from the checkout directory:

```sh
./install.sh \
  --project-id YOUR_RUNSUB_PROJECT_UUID \
  --repository /srv/your-project \
  --directory /srv/runsub/your-project \
  --python-image 'python:3.12-alpine@sha256:APPROVED_DIGEST' \
  --docker-cli-image 'docker:cli@sha256:APPROVED_DIGEST' \
  --engine-image 'docker:dind-rootless@sha256:APPROVED_DIGEST'
```

The digest placeholders must be replaced with the actual approved 64-character
SHA-256 values. The script prompts for the environment token without echoing it.
It does not take credentials on its command line or download and execute a remote
shell script. It creates a private installation directory. Re-running with the same project ID
and directory restarts the existing stack without replacing its configuration, except
that an engine missing the AppArmor profile (on hosts that need it) is given it first.
`--uninstall` stops that project stack and preserves its data volumes. The agent image is copied into the isolated engine and runs by its
immutable local image ID with `--pull=never`.

## Project definition (`runsub.yaml`)

Application repos declare RunSub config at the **repository root**:

- `runsub.yaml` - metadata, agents, workflows/schedules, services, short prompts
- `runsub.d/` - optional longer prompt `.md` files referenced from yaml

This client repo includes **examples only** (not loaded by `install.sh`):

- [`runsub.example.yaml`](runsub.example.yaml) - fictional site (`web` / `worker` / `crawler`)
- [`runsub.d/`](runsub.d/) - sample long prompt(s)
- [`docs/runsub-yaml.md`](docs/runsub-yaml.md) - full v1 specification and agent guide: schema, YAML profile, prompt rules, git-connect allowlist, apply behaviour, worked examples, validation checklist, error codes, and a machine-readable summary

Owners write those files in their app repo, connect git in RunSub, and separately connect a server/environment on the website. Secrets and host credentials never belong in yaml. Coding agents that write or review `runsub.yaml` should follow [`docs/runsub-yaml.md`](docs/runsub-yaml.md) and run its validation checklist before opening a PR.

`runsub.yaml` is the source of truth after git connect - not Compose discovery. Services
in yaml are **names/roles** only; image digests, mounts, and env values stay host-local
(for example `services.json`). The client library loads and validates the contract shape
via `runsub_client.project_config` (zero-dependency RunSub YAML profile) and refuses
to load anything other than `runsub.yaml`. Conformance fixtures live under
`tests/fixtures/runsub-yaml/` (Python + Node). Read-only CLI:
`runsub-client manifest check|show --repo PATH` (optional `--services` cross-check;
`--prompts` to print bodies). The worker applies agents/schedules under the local
`repo/*` SQLite namespace and keeps last-good on invalid yaml; sync, which has no
repository mount, reports the resulting `manifestSha`.
Optional offline Compose helpers (PyYAML, not a runtime dependency): thin
`compose_import` digest/gap notes, and full `compose-parity` /
`init --from-compose --full` which translate volumes, ports, healthchecks, and
env file paths into a `services.json` candidate. Gap reports list missing fields
and env **names** only - never secret values - and never emit docker.sock /
deploy-socket services (Phase 3). Bind sources outside the project root require an
operator `--bind-map` JSON object (host path → path under the install root) for
things like SSH key directories, Docker config files, or nested checkouts; unmapped
outside binds are blockers and are never emitted as escaping host paths.

## Website control

Use **Servers → Manage automation** to configure an agent and recurring interval.
The client downloads a versioned plan; schedules execute locally after that plan has
arrived. Website pause changes take effect once synchronized. Create individual tasks
from the normal task interface. Only a scoped environment token can claim its jobs or
resume its outstanding execution. Other projects and accounts cannot use this identity.

The control protocol also supports sequential workflows of up to 20 allowlisted steps
and 20 workflows/schedules per environment. The baseline agents are a repository
Python/JSON syntax audit and an offline content planning template. They are not LLM
agents; no model provider or automatic software installation is configured. Adding a
new adapter/image requires local review; a remote plan cannot select images, commands,
paths, mounts, secrets, or networking.

## Standalone management

A Runsub connection is optional for locally configured workflows and schedules.
For an installation at `/srv/runsub/your-project`, create `audit.json` locally:

```json
{"steps":[{"kind":"maintenance"}]}
```

```sh
docker compose -f /srv/runsub/your-project/compose.json run --rm -T worker workflow audit - < audit.json
docker compose -f /srv/runsub/your-project/compose.json run --rm worker schedule daily audit --every 86400
docker compose -f /srv/runsub/your-project/compose.json run --rm worker run audit
docker compose -f /srv/runsub/your-project/compose.json run --rm worker status
docker compose -f /srv/runsub/your-project/compose.json run --rm worker pause daily
```

Cloud-managed identifiers use the reserved `cloud/` prefix. Local workflows are
independent; applying a cloud plan does not remove local schedules. A paused cloud
schedule remains paused locally until a newer plan changes it.

## Failure semantics

- A network outage stops synchronization only. Local schedules and queued/active
  work continue. New cloud commands cannot arrive until connectivity returns.
- Reconnection resumes the same cloud execution identity with a new lease and reports
  its saved numeric outcome. It does not execute that job again or consume another
  execution attempt. Locally scheduled run history remains local.
- Claim/complete response loss is handled with task-ID deduplication and lease resume.
  A lost claim response before local acceptance may delay delivery until lease expiry.
- SQLite transactions prevent duplicate schedule ticks. Missed intervals coalesce into
  one run after downtime rather than a catch-up storm. Workflows execute sequentially,
  stop on failure, and checkpoint completed steps.
- A process crash marks an in-flight run interrupted rather than automatically replaying
  potentially side-effecting work. Inspect local artifacts before creating a replacement.
  Exactly-once side effects across process/power failure are not promised.
- A local administrator must manage disk retention and backups for SQLite and artifacts.
  Run one worker per project. Scaling today is horizontal across isolated project stacks;
  one project's long job cannot occupy another project's worker.

## Trust boundary

Rootless Docker-in-Docker still requires a privileged outer engine container on the
supported Docker setup. This is not VM-grade isolation against a compromised kernel
or hostile instance administrator. Put unrelated customers on separate client-owned
VMs/instances. No project's engine socket or TCP port is published to the host; the
engine lives on a project-private internal network and exposes only that project's
read-only repository. Sync uses a separate egress network.

Do not mount the host Docker socket into agents or the sync container. Do not put
real tokens in this repository. The installer never runs automatically on the Runsub
operator's machine. Removing the sync container leaves standalone execution available;
revoking a cloud token cannot remotely stop offline work. Stop the local stack when
immediate shutdown is required.

## Tests

```sh
PYTHONPATH=. python3 -B -m unittest discover -s tests -v
```

The default suite is offline and mocked: no live Docker-in-Docker is required.
Coverage includes cron missed-run policies, env-file parsing, digest/loopback/socket
service constraints, HMAC-signed desired-state plans, installer preflight/idempotency,
supervisor health/rollback, SQLite edge cases, and the original isolation/scheduling cases.
A live Docker installation test must also be performed on a client-owned Linux VM
before onboarding; unit tests do not certify rootless Docker host prerequisites.

References: [Docker rootless tips](https://docs.docker.com/engine/security/rootless/tips/),
[internal Compose networks](https://docs.docker.com/reference/compose-file/networks/),
[Compose secrets](https://docs.docker.com/compose/how-tos/use-secrets/).


## Long-lived services and local deployment

Use `--services /path/to/services.json` during installation to add the separate local
service supervisor. Definitions are reviewed locally and contain a `services` array.
Each service uses an approved image digest, project network (`internal` or `egress`),
local env-file references, named volumes or explicitly approved project-root binds,
resource caps, healthchecks and optional `depends_on` service names. `env_files` are
loaded in order; inline `env` supports `${NAME}`, `${NAME:-default}`, `${NAME:?required}`
and `$$`. Env values are passed in the Docker client's environment, never argv.
Provider and repository credentials remain entirely local.

Services default to non-root, read-only roots, CPU/memory/swap/PID caps and dropped
capabilities. Local declarations may approve specific capabilities or writable roots.
Project bind mounts may not escape the declared repository root, even through symlinks.
Use `--writable-project` only when local services require project-root writes. Network
`egress` also requires `allow_egress: true` in the local definition. The private engine
then receives its own egress network. Images must already exist or local configuration
must explicitly enable `allow_image_pull` for digest-checked pulls.

The supervisor creates only project-labelled networks/volumes, adds service DNS aliases,
starts dependencies before dependants, waits for health, and persists local stops in
SQLite. Updates gracefully stop a service and restore its last healthy image definition
when startup fails. Rotation of locally referenced secret files is not rolled back.
No project workload may mount a Docker socket, including deploy-profile services.

Project-scoped deploy pulls digest-pinned images and recreates **owned side
agents only** (`owned: true` in `services.json`). Reserved app runtime names
`web`, `db`, and `nginx` are always refused - labels and request `names` cannot
grant ownership. Deploy walks enabled owned services in `depends_on` order,
health-gates each step, and rolls already-switched services back to
`service_good` on failure. Status is
`idle` / `busy` / `failed` with an exclusive lock (concurrent callers get busy;
a crash clears a stale busy). Agents never see the engine socket and cannot
cross projects.

Break-glass CLI (no network):

```sh
docker compose -f /srv/runsub/your-project/compose.json run --rm services service status
docker compose -f /srv/runsub/your-project/compose.json run --rm services service stop web
docker compose -f /srv/runsub/your-project/compose.json run --rm services service start web
docker compose -f /srv/runsub/your-project/compose.json run --rm services service logs web
docker compose -f /srv/runsub/your-project/compose.json run --rm services service deploy crawler
docker compose -f /srv/runsub/your-project/compose.json run --rm services deploy status
docker compose -f /srv/runsub/your-project/compose.json run --rm services deploy run --pull
docker compose -f /srv/runsub/your-project/compose.json run --rm services deploy run --skip helper --names crawler,worker
```

### Loopback deploy API

An optional HTTP listener wraps the same project deploy primitive for host/edge
callers (for example a CI webhook on the instance). It binds **`127.0.0.1` only**,
requires `RUNSUB_DEPLOY_API_SECRET` (fail-closed if unset or weak), and never
mounts a Docker socket into workloads. **Do not** put the secret, listen port, or
route into agent/job env or mounts - agents stay network-none and must not reach
this API.

| Method | Path | Result |
|--------|------|--------|
| `POST` | `/v1/deploy` | **202** accepted (async) or **409** busy; header `x-deploy-secret` |
| `GET` | `/v1/deploy/status` | Local `idle` / `busy` / `failed` JSON; same secret header |

Optional JSON body on `POST`: `names` (string list), `skip` (string list), `pull`
(boolean). No project inventory or credentials belong in the body. The secret must
be at least 16 characters with mixed non-digit alphabet (placeholders and short
values are refused at listen time).

The API binds **process** `127.0.0.1` only. Host or edge callers on the instance
must share that loopback namespace with the serve process. Do **not** publish
`-p 127.0.0.1:9473:9473` into a bridge-network container: Docker forwards to the
container eth0 address, not container loopback, so host `curl` never reaches the
listener. Do **not** use `docker compose run --network …` - Compose v2 rejects
that flag. On Linux, set `network_mode: host` on a compose **service definition**
(merge file) so process `127.0.0.1` is the host loopback.

```sh
export RUNSUB_DEPLOY_API_SECRET='replace-with-a-long-random-secret'
# optional: RUNSUB_DEPLOY_API_PORT=9473
install=/srv/runsub/your-project

# Controller image already used by the install `services` service:
img=$(docker compose -f "$install/compose.json" config --format json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["services"]["image"])')

# Merge file Compose accepts (network_mode on the service - not `run --network`).
# Share the engine network namespace so deploy-api can set DOCKER_HOST=tcp://127.0.0.1:2375
# without publishing the DinD API (2375) on the host. Publish only the HTTP deploy port on loopback.
cat > "$install/compose.deploy-api.json" <<EOF
{
  "services": {
    "engine": {
      "ports": ["127.0.0.1:9473:9473"]
    },
    "deploy-api": {
      "image": "$img",
      "network_mode": "service:engine",
      "command": ["deploy", "serve"],
      "environment": {
        "RUNSUB_DEPLOY_API_SECRET": "\${RUNSUB_DEPLOY_API_SECRET}",
        "DOCKER_HOST": "tcp://127.0.0.1:2375"
      },
      "volumes": [
        "./client.json:/config/client.json:ro",
        "./services.json:/config/services.json:ro",
        "state:/state"
      ]
    }
  }
}
EOF
# Also append the same host→/project bind the `services` service uses (from compose.json).

docker compose -f "$install/compose.json" -f "$install/compose.deploy-api.json" up -d engine deploy-api

curl -sS -X POST http://127.0.0.1:9473/v1/deploy \
  -H "x-deploy-secret: $RUNSUB_DEPLOY_API_SECRET" \
  -H 'Content-Type: application/json' \
  -d '{"pull":true}'
```

Host-OS alternative (no Compose): when config and state paths already match the
daemon, run `python3 -m runsub_client.daemon --config /path/to/client.json deploy serve`
so the listener is on host `127.0.0.1` directly.

### Observing an existing Compose stack (wrap)

When long-lived workloads already run under host Docker Compose (not inside the
project DinD engine), Phase 0 **wrap** mode reports their health without starting,
stopping, or removing those containers.

Add a top-level `wrap` object to the install `services.json`:

```json
{
  "wrap": {
    "compose_project": "myapp",
    "docker_host": "unix:///run/host-docker.sock"
  },
  "services": [
    {"name": "web", "profile": "service", "image": "…@sha256:…", "network": "internal", "enabled": false}
  ]
}
```

| Field | Meaning |
|-------|---------|
| `compose_project` | Match containers labelled `com.docker.compose.project=<value>`; service id comes from `com.docker.compose.service` |
| `name_prefix` | Alternative to `compose_project`: map declared `name` → container `{prefix}{name}` (or Compose `{prefix}{name}-N`) |
| `docker_host` | Optional Docker host used **only** for observe (`docker ps` / `inspect`). Mutate path keeps process `DOCKER_HOST` (DinD) |
| `mutate` | Default `false`: reconcile writes `service_status` only and refuses create/stop/rm of wrap containers |

You may set `RUNSUB_OBSERVE_DOCKER_HOST` on the **services** supervisor container instead of
`wrap.docker_host` (same URI rules: `unix://`, `tcp://`, …). Keep the supervisor’s
`DOCKER_HOST=tcp://engine:2375` so create/stop/deploy still target DinD only.

Do **not** set `docker_socket: true` or `allow_docker_socket` on workloads - those remain
hard failures. If the observe URI is a host socket, bind it into the services container
at a non-default path (for example `/run/host-docker.sock:ro`) and point
`RUNSUB_OBSERVE_DOCKER_HOST` / `wrap.docker_host` there. A Docker socket always grants
full API access; safety comes from wrap’s status-only reconcile (`mutate: false`) and
from never pointing mutate `DOCKER_HOST` at the host engine.

Keep declared services `enabled: false` while wrapping a live host stack so the
supervisor does not create DinD twins.

Service status reports contain only names and enum status/health. Cloud start/stop
requests change only local service overrides; the cloud cannot upload commands, images,
paths or secrets. Desired-state snapshots are authenticated with an environment-bound
HMAC derived from the scoped credential and applied by monotonically increasing revision.
A dropped connection never stops services. During worker restart, only labelled one-shot
job containers are cleaned up; long-lived services are left to their supervisor.

For timezone-aware local schedules:

```sh
docker compose -f /srv/runsub/your-project/compose.json run --rm worker cron weekly audit '0 5 * * 1' --timezone Europe/London --missed once --concurrency forbid
```

The approved Python base must include the IANA timezone database for non-UTC zones.
Cron supports numeric five-field expressions, ranges, lists and steps. Missed ticks can
skip, coalesce once, or queue catch-up runs; catch-up is bounded to the last 24 hours
and 100 occurrences per pass. `allow` queues overlapping occurrences; the current
project worker still executes them sequentially. Replace/cancel concurrency is not
implemented and is not silently emulated.

This initial release does not yet provide one-time enrollment-token exchange, signed
bootstrap releases, a generic service/config editor on the website, Compose parity
import, or automatic multi-architecture
image publishing. The installer uses the client-approved native architecture images.
Existing application schedulers/queues remain inside their own containers. A live
staging acceptance test is required before moving an existing workload; its deployment
scripts and application behavior must not be changed automatically by this runtime.

The executor still accepts a legacy `hosted_content` environment type for older plan
compatibility. It is deprecated: new installations use `client` only. There is no
hosted agent pool in this runtime.

## Operator-approved one-shot jobs

Local workflows can start a named `job` profile declared in host `services.json`,
with fixed argv, digest, mounts, private env files, shared lock and bounded runtime.
Remote plans and repository YAML cannot select or parameterise these steps.
See [the local job design and CLI guide](docs/local-jobs.md) for approval fields,
exit-code mapping, weekly retry windows, audit and the optional metadata receiver.
No existing installation or live schedule is enabled automatically.
