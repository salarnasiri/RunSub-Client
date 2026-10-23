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

Client and website both load definition from that yaml once git-connect exists. Schema parse, fixtures, and the full git-connect loader are follow-up work (not implemented in this stub).

## Further reading

Product contract (schema sketch, prompt rules, what stays out of yaml) lives with the RunSub project docs as `runsub-yaml-contract.md`.
