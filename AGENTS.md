# Agent instructions (RunSub Client)

## Writing or reviewing `runsub.yaml`

Follow [`docs/runsub-yaml.md`](docs/runsub-yaml.md). It is the full v1 specification: schema, YAML profile, prompt rules, git-connect allowlist, apply behaviour, worked examples, a validation checklist, error codes, and a machine-readable summary. Run its checklist (§15) before opening a PR that adds or changes a `runsub.yaml`.

Short version:

- `runsub.yaml` at the repo root; long prompts (> 10 lines) in flat `runsub.d/*.md`; every prompt ≤ 2000 characters.
- `services[]` are ids only. Never put images, commands, env, volumes, ports, or secrets in yaml; those stay in host `services.json`.
- Do not enable a schedule for a job that already runs elsewhere; use `enabled: false`.
- Validate: `PYTHONPATH=. python3 -m runsub_client.daemon manifest check --repo /path/to/app-repo`.

`runsub.example.yaml` and `runsub.d/` here are fictional examples. Keep them generic: no real project names, hostnames, or inventories.

## Changing the loader

- `runsub_client/project_config.py` + `yaml_profile.py` (Python) and `tests/fixtures/runsub-yaml/loader.mjs` (Node) must stay in lockstep and produce identical `manifestSha` for every fixture.
- The fixture corpus in `tests/fixtures/runsub-yaml/` is shared with the website loader. Change it only in a dedicated fixtures PR.
- No runtime dependencies (`pyproject.toml` `dependencies = []`; CI asserts PyYAML is absent).
- If a rule changes, update `docs/runsub-yaml.md` in the same PR.

Tests:

```sh
PYTHONPATH=. python3 -B -m unittest discover -s tests -v
node tests/fixtures/runsub-yaml/conformance.mjs
```

## Public repository

This repository is public. Do not commit secrets, private project names, hostnames, private IPs, personal emails, or operator inventories, in files, commit messages, or PR text.
