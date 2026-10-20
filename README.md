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
volumes, engine, state, artifact storage, and credentials. Nothing publishes a port.

## Install

Use a client-owned Linux VM with Docker Engine, Compose v2, Python 3.11+, sufficient
UID mappings for rootless Docker, and read access to the project repository for UID
65532 inside agents. Installation uses the local Docker CLI and builds containers;
it does not install Docker or change system security settings.

1. Create a project and client environment on the Runsub website. Save its scoped
   environment token privately. It is not a Runsub account password.
2. Clone this repository and review a specific commit or release.
3. Select approved digest-pinned Python, Docker CLI, and `docker:dind-rootless` images.
   Python must be compatible with the Docker CLI binary (for example, Linux Alpine
   variants together). Bootstrap images are pulled/built only by the installer.
4. Run the script **on the client instance**:

```sh
git clone https://github.com/salarnasiri/RunSub-Client.git
cd RunSub-Client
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
shell script. It creates a new private installation directory and refuses to overwrite
an existing one. The agent image is copied into the isolated engine and runs by its
immutable local image ID with `--pull=never`.

## Website control

Use **Connections → Manage automation** to configure an agent and recurring interval.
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

Tests cover offline scheduling/restarts, project isolation, command allowlisting,
cloud outage/reconnect deduplication, durable outcomes, and schedule revisions.
A live Docker installation test must also be performed on a client-owned Linux VM
before onboarding; unit tests do not certify rootless Docker host prerequisites.

References: [Docker rootless tips](https://docs.docker.com/engine/security/rootless/tips/),
[internal Compose networks](https://docs.docker.com/reference/compose-file/networks/),
[Compose secrets](https://docs.docker.com/compose/how-tos/use-secrets/).
