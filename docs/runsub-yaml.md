# Project config: `runsub.yaml`

RunSub learns an application project from the **target git repository** root:

- **`runsub.yaml`** — project metadata, agents, workflows/schedules, services, short prompts, and references to longer prompts
- **`runsub.d/`** (optional) — markdown prompts when a prompt would be longer than ~10 lines

**This repository** ships public-safe examples only:

| Path | Role |
|------|------|
| [`runsub.example.yaml`](../runsub.example.yaml) | Example config (installers ignore `*.example.yaml`) |
| [`runsub.d/`](../runsub.d/) | Sample long prompts for that fictional site |

Copy the pattern into **your** app repo as `runsub.yaml` + `runsub.d/`. Use neutral service names in public docs; never commit secrets or server credentials to yaml.

## Connect steps (product UX)

1. Write `runsub.yaml` / `runsub.d/` and **connect the git repo** in RunSub.
2. Separately **connect a server/environment** on the RunSub website and install this client.

Client and website both load definition from that yaml once git-connect exists.

The client library loads and validates `runsub.yaml` via `runsub_client.project_config`
(zero-dependency YAML profile). Conformance fixtures live under
`tests/fixtures/runsub-yaml/` (Python + Node).

Read-only CLI (Y2):

```bash
runsub-client manifest check --repo /path/to/checkout [--services /path/to/services.json]
runsub-client manifest show --repo /path/to/checkout [--prompts]
```

`check` exits non-zero with a stable `E_*` code on invalid yaml. `show` omits prompt
bodies unless `--prompts` is passed. Service id mismatches vs host `services.json` are
reported as `declared_not_defined` / `defined_not_declared` (images/commands stay in
`services.json` only).

Apply (Y3): the worker and sync loops load local `runsub.yaml` and write workflows /
schedules under the `repo/*` SQLite namespace (beside `cloud/*` and CLI ids). Invalid yaml
keeps the last-good applied rows and reports `manifest_invalid`. Sync posts
`manifestSha` + counts to `POST /api/runner/manifest`.

## Further reading

Product contract (frozen v1 schema, prompt rules, caps, error codes) lives with the
RunSub project docs as `runsub-yaml-contract.md`. Rollout phases: `runsub-yaml-phases.md`.
