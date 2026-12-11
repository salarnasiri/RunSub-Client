# Project config: `runsub.yaml` — agent guide (v1)

**Status:** public copy of the RunSub v1 `runsub.yaml` specification (long form). The normative short form is maintained with the RunSub product docs; if they ever disagree, the product contract wins and this file is fixed.
**Audience:** coding agents (and humans) that author, validate, review, or migrate `runsub.yaml` + `runsub.d/` in an application repository.
**Examples in this repo:** [`runsub.example.yaml`](../runsub.example.yaml) and [`runsub.d/`](../runsub.d/) (a fictional site; installers and loaders ignore `*.example.yaml`).
**Verified against:** this repository's loader (`runsub_client/project_config.py`, `runsub_client/yaml_profile.py`, `runsub_client/manifest.py`, `runsub_client/manifest_apply.py`), the Node reference loader and conformance corpus in [`tests/fixtures/runsub-yaml/`](../tests/fixtures/runsub-yaml/), and the RunSub website's git-connect fetcher and loader. Every example below was run through all three.

Keywords **MUST**, **MUST NOT**, **SHOULD**, **MAY** are used as in RFC 2119.

---

## 0. TL;DR for agents

1. Create exactly one file, `runsub.yaml`, at the **repository root**. Optional prompts go in `runsub.d/*.md` (flat, no subfolders).
2. First line of content: `version: 1`. Allowed top-level keys: `version`, `project`, `agents`, `workflows`, `services`.
3. Inline a prompt only if it is **≤ 10 lines**; otherwise put it in `runsub.d/<name>.md` and set `prompt_file: runsub.d/<name>.md`. Every prompt body is **≤ 2000 characters**.
4. Schedules live **inside** a workflow (`workflows[].schedule`). There is no top-level `schedules:` key.
5. `services[]` are **ids only** (`id`, optional `role`, `description`). Never put `image`, `command`, `env`, `volumes`, `ports`, or anything executable in yaml.
6. Never put secrets, tokens, passwords, keys, hostnames-as-credentials, or UUIDs in yaml or `runsub.d/`.
7. Use only plain block YAML: no anchors, aliases, tags, merge keys, `{}`/`[]` flow collections, multiple documents, duplicate keys, or tab indentation.
8. If a job already runs somewhere else (in-container cron, host crontab, CI schedule), declare it with `enabled: false` or not at all. Never create a second live schedule for the same job.
9. Before opening a PR, run `runsub-client manifest check --repo .` (exit 0) and the checklist in §15.

---

## 1. Purpose and the two connect steps

`runsub.yaml` is the **git-connected project definition**: it tells RunSub what a project is (name, agents, workflows and schedules, declared services, prompt text). It is read from the target application repository, not from the RunSub client installer tree.

RunSub has two independent connect steps. Neither depends on the other being done first.

| Step | What the owner does | What it provides | Lives in |
|------|---------------------|------------------|----------|
| **Git connect** (definition) | Writes `runsub.yaml` (+ `runsub.d/`) and connects the repo on the RunSub website | Project name, agents, prompts, workflows, schedules, service **ids** | The git repository |
| **Server connect** (environment) | Creates an environment on the website, saves its scoped environment token privately, installs the client on a host | Enrollment, credentials, reachability, live health, image digests, mounts, env | The host and the website's credential store |

| Connected | Result |
|-----------|--------|
| Git only | Definition-only: the website shows the definition; nothing runs. |
| Server only | Incomplete: the host runs, but without a yaml definition. |
| Both | Full: the client applies the yaml locally and reports `manifestSha`; the website can compare it with repo HEAD. |

Agents **MUST NOT** put anything from the server-connect column into yaml.

---

## 2. File locations

| Path | Required | Rules |
|------|----------|-------|
| `runsub.yaml` | Yes, once the repo is connected | Exactly this name at the repo root. Not `runsub.yml`, not `.runsub.yaml`, not in a subfolder. UTF-8. ≤ 64 KiB (65536 bytes). |
| `runsub.d/` | No | Directory at the repo root. Holds prompt `.md` files only. ≤ 50 files total. |
| `runsub.d/<name>.md` | No | Referenced from yaml as `prompt_file: runsub.d/<name>.md`. |
| `runsub.example.yaml` | No | Ignored by every loader. Use it only for documentation examples. |

Rules:

- Loaders read **only** `runsub.yaml`. Any other filename is refused with `E_PATH`; `*.example.yaml` is never loaded.
- `runsub.yaml` and every `runsub.d/` file **MUST** be regular files, not symlinks. The website refuses any symlink (`E_PATH_ALLOWLIST`); the client refuses symlinked prompts (`E_PROMPT_PATH`) and a `runsub.yaml` that resolves outside the repo or to another filename (`E_PATH`).
- `runsub.d/` **MUST** itself be a real directory, not a symlink.
- `runsub.d/` **SHOULD** be flat. The contract and the client accept nested paths such as `runsub.d/team/brief.md`, but the website fetcher only lists the top level of `runsub.d/`, so nested prompts fail on the website with `E_PROMPT_PATH` ("Missing prompt file").
- Prompt filenames **SHOULD** match `^[A-Za-z0-9][A-Za-z0-9._-]*\.md$` (lowercase `.md`; first character alphanumeric). The website rejects other shapes.
- A `runsub.d/README.md` is allowed. It counts toward the 50-file cap and is fetched by the website but ignored unless referenced.
- Non-`.md` files in `runsub.d/` count toward the cap but are never used, and so do subfolders: the client counts every file under `runsub.d/` recursively, and the website counts every top-level entry, folders included. Do not put them there.

---

## 3. Prompt rule (inline vs `runsub.d/`)

| Situation | MUST do |
|-----------|---------|
| Prompt body is **≤ 10 lines** | MAY be inline with `prompt: \|` (or a quoted one-line string). |
| Prompt body is **> 10 lines** | SHOULD move to `runsub.d/<name>.md` and use `prompt_file:`. Loaders emit a `note` finding ("inline prompt is longer than 10 lines; prefer runsub.d/"). Agents authoring new config MUST follow this. |
| Prompt has Markdown structure (headings, lists, sections) | SHOULD use `runsub.d/` even if short. |
| Any prompt | Resolved body MUST be ≤ **2000 characters** (`E_PROMPT_SIZE`, no truncation) and MUST be non-empty after trimming whitespace (`E_PROMPT_PATH`). |

How lines are counted: the body is split on LF; a final trailing newline does not start a new line. A `prompt: |` block with 10 text lines is fine; 11 lines produces the note (fixture `valid/19-ten-line-inline-prompt`).

How characters are counted: Python counts Unicode code points, the Node and website loaders count UTF-16 code units. An emoji or other non-BMP character counts as 1 in Python and 2 in JS. **Portable rule:** keep each prompt ≤ 2000 UTF-16 units; in practice, stay under ~1900 characters and avoid emoji.

Each agent MUST set **exactly one** of `prompt` or `prompt_file`. Both or neither → `E_PROMPT_PATH`.

`prompt_file` path rules (all → `E_PROMPT_PATH`):

- relative to the repo root and starting with `runsub.d/`;
- no leading `/`, no `\`, no `..` segment;
- ends in `.md`;
- the file exists, is not a symlink, resolves inside `runsub.d/`, and is non-empty.

Prompt content rules:

- Prompts are operator-authored Markdown instructions for allowlisted agent kinds. They are **not** shell scripts and are never executed.
- Prompts MUST NOT contain tokens, passwords, private keys, webhook secrets, hostnames used as credentials, internal URLs, or personal data. The website also scans string values for secret shapes (§8).
- Prompt bodies are included in the normalized manifest and stored by the website after git connect. Treat them as visible to anyone with access to the project.

---

## 4. What agents, workflows, schedules, and services mean

| Concept | Yaml location | What it is in RunSub | What it is NOT |
|---------|---------------|----------------------|----------------|
| **Agent** | `agents[]` | A named, reusable unit of work of one allowlisted **kind**, plus its prompt. It runs as a short-lived, sandboxed container on the client host with no network, no cloud tokens, no Docker socket, and a read-only project mount when needed. | Not a long-running process, not a chat bot with tools, not a shell command, not something that can write to the repo or call external APIs. |
| **Workflow** | `workflows[]` | An ordered list of 1–20 **steps**; each step names one agent. Steps run sequentially as one job. The client stores it as local workflow `repo/<id>`. | Not a DAG, no conditionals, no parameters, no per-step options. |
| **Schedule** | `workflows[].schedule` | When a workflow is queued automatically: a five-field cron (with timezone, missed-run and overlap policy) or a fixed interval. At most one per workflow. | Not a top-level list. A workflow without a schedule is valid and only runs when triggered manually. |
| **Service** | `services[]` | A **declaration** that a long-lived process with this id exists on the host. Used for UI labels, health/status grouping, and a cross-check against the host's `services.json`. | Not a definition. Declaring a service does not start it; removing it does not stop it. Images, commands, env, volumes, ports, healthchecks and resources are only in host `services.json`. |

### Agent kinds (v1)

| `kind` | Client operation | Prompt use | Notes |
|--------|------------------|------------|-------|
| `maintenance` | `repository_audit`: built-in offline scan of Python and JSON syntax over the read-only project mount | **Display-only.** The prompt is shown on the website but never sent to the job. | Every maintenance agent emits the warning finding "maintenance agent prompt is display-only in v1". This is expected. A prompt is still required (exactly one of `prompt`/`prompt_file`). |
| `content` | `content_brief`: the resolved prompt is sent as the job **topic** (≤ 2000 chars) to the content agent container | **Used.** The prompt is the job input. | The built-in content agent produces a structured brief/outline. It has no network. |

Any other `kind` → `E_ID`. There is no `deploy`, `shell`, `script`, `llm`, or custom kind in v1.

### How the pieces connect

```text
agents[]  ──referenced by──►  workflows[].steps[].agent
workflows[] ──optional──────► workflows[].schedule   (one per workflow)
services[]  ──cross-checked──► host services.json  "name"   (never executed from yaml)
```

To run the same agents at two cadences, declare **two workflows** with different ids and schedules.

---

## 5. Full field schema (v1)

Notation: "opt" = optional. Unknown keys inside any known map produce a `warning` finding and are ignored (forward compatible) — except forbidden execution/secret keys (§7, §8), which are errors anywhere.

### 5.1 Top level

| Key | Type | Required | Caps / rules | Error |
|-----|------|----------|--------------|-------|
| `version` | integer | **yes** | Must be the integer `1`. `"1"` (string) and `1.0` are rejected. | `E_VERSION` ("upgrade client/website") |
| `project` | map | opt | §5.2 | |
| `agents` | list of maps | opt | ≤ 50 entries | `E_CAP` |
| `workflows` | list of maps | opt | ≤ 20 entries | `E_CAP` |
| `services` | list of maps | opt | ≤ 100 entries | `E_CAP` |
| *anything else* | — | — | Ignored with a warning ("unknown top-level key ignored"). Do not rely on this; add no custom keys. | warning |

An empty key (`agents:` with nothing under it) is treated as an empty list.

### 5.2 `project`

| Key | Type | Required | Rule | Error |
|-----|------|----------|------|-------|
| `name` | string | opt (recommended) | 1–120 characters. Display label, not identity. | `E_ID` |
| `slug` | string | opt | `^[a-z0-9][a-z0-9-]{0,62}$`. Label only, not identity; the loader adds a `note` saying so. | `E_ID` |
| `description` | string | opt | Contract/client: ≤ 4000 chars. **Portable: ≤ 500 chars** (website limit). | `E_ID` |

Identity is the website's project UUID (set at git connect) and the installer's `--project-id`. Yaml **MUST NOT** contain UUIDs, project ids, or tokens.

### 5.3 `agents[]`

| Key | Type | Required | Rule | Error |
|-----|------|----------|------|-------|
| `id` | string | **yes** | `^[a-zA-Z0-9_-]{1,60}$`; unique among agents | `E_ID`, `E_DUP_ID` |
| `kind` | enum | **yes** | `maintenance` \| `content` | `E_ID` |
| `prompt` | string | one of | Non-empty, ≤ 2000 chars; inline only if ≤ 10 lines | `E_PROMPT_PATH`, `E_PROMPT_SIZE` |
| `prompt_file` | string | one of | `runsub.d/<name>.md`, rules in §3 | `E_PROMPT_PATH`, `E_PROMPT_SIZE` |

### 5.4 `workflows[]`

| Key | Type | Required | Rule | Error |
|-----|------|----------|------|-------|
| `id` | string | **yes** | `^[a-zA-Z0-9_-]{1,60}$`; unique among workflows; must not start with `cloud/` or `repo/` (the regex already forbids `/`) | `E_ID`, `E_DUP_ID` |
| `steps` | list | **yes** | 1–20 entries | `E_CAP` |
| `steps[].agent` | string | **yes** | Must equal an `agents[].id` in the same file. A step is `{agent: <id>}` and nothing else; extra step keys are ignored with a warning. | `E_REF` |
| `schedule` | map | opt | §5.5 | `E_SCHEDULE` |

Workflow ids and agent ids are separate namespaces; a workflow MAY share an id with an agent.

### 5.5 `workflows[].schedule`

Exactly one of `cron` or `interval_seconds` (both or neither → `E_SCHEDULE`).

| Key | Type | Default | Rule | Error |
|-----|------|---------|------|-------|
| `cron` | string | — | Five fields: minute (0–59) hour (0–23) day-of-month (1–31) month (1–12) day-of-week (0–7, 0 and 7 = Sunday). Each field: `*`, a number, `a-b`, a list `a,b`, and `/step`. Quote it. | `E_SCHEDULE` (see §11 note) |
| `interval_seconds` | integer | — | 60 … 31536000. Plain digits only (`3_600` is a string → error). **Not portable yet:** the website loader requires `cron`. | `E_SCHEDULE` |
| `timezone` | string | `UTC` | IANA zone name (e.g. `Europe/London`) or `UTC`. Cron only. | `E_SCHEDULE` (see §11 note) |
| `missed` | enum | `once` | `skip` \| `once` \| `catch-up`. Cron only. Never write `all`. | `E_SCHEDULE` |
| `concurrency` | enum | `forbid` | `forbid` \| `allow`. Cron only. | `E_SCHEDULE` |
| `enabled` | boolean | `true` | `true` or `false` only. `yes`/`no`/`on`/`off` are strings → error. | `E_SCHEDULE` |

Cron grammar not supported: names (`MON`, `JAN`), macros (`@daily`, `@hourly`), seconds or year fields, `?`, `L`, `W`, `#`. When both day-of-month and day-of-week are restricted, a tick matches if **either** matches (classic cron).

Policy meanings:

| Value | Meaning |
|-------|---------|
| `missed: skip` | Ticks missed while the worker was down are dropped. |
| `missed: once` | Missed ticks are coalesced into a single run. |
| `missed: catch-up` | Each missed tick is queued, bounded to the last 24 hours and 100 occurrences. The normalized manifest stores it as client value `all`. |
| `concurrency: forbid` | A tick is not queued while a job for the same workflow is still queued or running. |
| `concurrency: allow` | Overlapping ticks are queued; the worker still executes jobs one at a time. |

With `interval_seconds`, the cron-only keys are **silently ignored** by the client (no warning). MUST NOT set `timezone`, `missed`, or `concurrency` on an interval schedule.

### 5.6 `services[]`

| Key | Type | Required | Rule | Error |
|-----|------|----------|------|-------|
| `id` | string | **yes** | `^[a-z0-9][a-z0-9_.-]{0,62}$`; unique. MUST equal the `name` of the matching entry in host `services.json`. | `E_ID`, `E_DUP_ID` |
| `role` | string | opt | Free-text UI hint, 1–64 chars (**portable: ≤ 60**). Suggested values: `http`, `queue`, `ingest`, `database`, `cache`, `scheduler`, `worker`. | `E_ID` |
| `description` | string | opt | ≤ 500 chars | `E_ID` |

Nothing else. See §7.

### 5.7 Global caps

| Cap | Value | Error |
|-----|-------|-------|
| `runsub.yaml` size | 64 KiB (65536 bytes) | `E_CAP` (website: `E_YAML_SIZE`) |
| Files under `runsub.d/` | 50 | `E_CAP` (website: `E_PROMPT_PATH`) |
| Agents / workflows / services | 50 / 20 / 100 | `E_CAP` |
| Steps per workflow | 1–20 | `E_CAP` |
| Prompt body | 2000 chars | `E_PROMPT_SIZE` |
| Inline prompt hint | 10 lines | `note` finding |

---

## 6. Copy-paste skeleton

Delete what you do not need. Keep the key order shown (it is not semantically required, but reviewers expect it).

```yaml
version: 1

project:
  name: My Project                  # 1-120 chars
  slug: my-project                  # optional label, ^[a-z0-9][a-z0-9-]{0,62}$
  description: >-
    One or two sentences about what this project is.

agents:
  - id: repo-audit                  # ^[a-zA-Z0-9_-]{1,60}$
    kind: maintenance               # prompt is display-only for maintenance
    prompt: |
      Short instruction, at most ten lines.

  - id: weekly-brief
    kind: content                   # prompt is sent as the job topic
    prompt_file: runsub.d/weekly-brief.md

workflows:
  - id: nightly-audit
    steps:
      - agent: repo-audit
    schedule:
      cron: "0 3 * * *"             # five numeric fields, always quoted
      timezone: Europe/London       # default UTC
      missed: once                  # skip | once | catch-up
      concurrency: forbid           # forbid | allow
      enabled: true                 # true | false

  - id: weekly-brief
    steps:
      - agent: weekly-brief
    schedule:
      cron: "0 9 * * 1"
      timezone: Europe/London
      missed: skip

services:
  - id: web                         # must equal host services.json "name"
    role: http
    description: Public web process
```

---

## 7. Services are ids only

The host's `services.json` (passed to the installer with `--services`) is the **only** place that defines how a service runs: image digest, command, env files and inline env, volumes and binds, networks, ports, healthchecks, resource caps, capabilities, `depends_on`. Yaml never changes what executes; a git push can only change names, prompts, and cadence.

**MUST NOT** appear anywhere in `runsub.yaml` (any depth, any case — `Image` is rejected the same as `image`):

| Key | Error |
|-----|-------|
| `image`, `command`, `entrypoint` | `E_EXEC_FIELD` |
| `env`, `environment`, `env_files` | `E_EXEC_FIELD` |
| `volumes`, `ports` | `E_EXEC_FIELD` |
| `docker_socket`, `cap_add` | `E_EXEC_FIELD` |
| `token` | `E_EXEC_FIELD` (client; fixture `invalid/21-token-key`) / `E_SECRET` (website) |

Error message: "execution fields belong in host services.json".

Also do not add these even though v1 loaders only warn today (they are execution-shaped and will be rejected by future loaders): `env_file`, `volume`, `port`, `build`, `healthcheck`, `depends_on`, `networks`, `network`, `restart`, `user`, `privileged`, `devices`, `mounts`, `workdir`, `digest`, `pull`, `replicas`, `resources`, `cpus`, `memory`. The website already rejects `env_file`, `volume`, and `port` with `E_EXEC_FIELD`.

Service alignment, reported by `manifest check --services` and by the client after apply:

| Status | Meaning | Action |
|--------|---------|--------|
| `aligned` | Id is in yaml and in `services.json` | none |
| `declared_not_defined` | In yaml, missing from `services.json` | Fix the id spelling, or add the service on the host (not in yaml). Expected when checking without `--services`. |
| `defined_not_declared` | In `services.json`, missing from yaml | Add `- id: <name>` to yaml if it should appear in RunSub. |

Mismatches are warnings, not errors; supervision always runs from `services.json`.

---

## 8. Secrets

Secrets **never** go in `runsub.yaml` or `runsub.d/`: no API keys, tokens, passwords, private keys, webhook secrets, enrollment/environment credentials, SSH details, cloud account keys, raw `.env` values, connection strings with credentials, or secret file contents. Names of env files and secret mounts belong in host `services.json`, not in yaml.

Key denylist (case-insensitive, any depth):

| Pattern | Client | Website |
|---------|--------|---------|
| `token` | `E_EXEC_FIELD` | `E_SECRET` |
| `secret*` (e.g. `secret`, `secrets_file`, `secret_key`) | `E_SECRET` | `E_SECRET` |
| `password*` | `E_SECRET` | `E_SECRET` |
| `passwd`, `api_key`/`api-key`/`apikey`, `private_key`, `access_key`, `client_secret`, `webhook_secret`, `ssh_key`, `enrollment` | warning only (unknown key) | `E_SECRET` |

**Portable rule:** treat the website column as the denylist. Also avoid any key containing `key`, `credential`, `auth`, or `cert`; the client denylist is being widened.

Value canaries (website): a string value containing a private-key header (`-----BEGIN … PRIVATE KEY-----`, including inside inline prompts), or a value that is entirely a token (`ghp_`, `gho_`, `github_pat_`, `sk-`, `xoxb-`/`xoxa-`/`xoxp-`/`xoxr-`/`xoxs-` followed by 20+ token characters) → `E_SECRET`. A token embedded mid-sentence is **not** detected by any loader today; the absence of an error is not evidence that a file is clean. Run checklist step 7 (§15).

Do not write fake-looking secrets "as examples" either; the conformance corpus has exactly one deliberate canary and no others.

---

## 9. YAML profile (strict subset)

Both loaders use a zero-dependency parser for a strict subset of YAML. Anything outside it is rejected or, worse, parsed differently from what you expect. Write the most boring YAML possible.

### 9.1 Allowed

| Construct | Example | Notes |
|-----------|---------|-------|
| Block mappings | `key: value` | Two-space indentation recommended. Spaces only. |
| Block sequences | `- id: web` | Sequence items may start a mapping on the dash line. |
| Plain scalars | `name: My Site` | See gotchas below. |
| Double-quoted scalars | `cron: "0 3 * * *"` | Escapes: `\n \r \t \b \f \\ \" \'`, `\xHH`, `\uHHHH`, `\UHHHHHHHH`. Invalid escapes → `E_YAML_PARSE`. |
| Single-quoted scalars | `name: 'It''s fine'` | `''` is a literal `'`. |
| Literal block `\|`, `\|-`, `\|+` | `prompt: \|` | Keeps newlines. Default clip chomping keeps one final newline. |
| Folded block `>`, `>-`, `>+` | `description: >-` | Joins lines with spaces; blank lines become newlines. |
| Comments | `# note` | Full-line or after a value, preceded by whitespace. |
| Integers | `version: 1`, `interval_seconds: 3600` | `-?[0-9]+` only. |
| Booleans | `true`, `false` (also `True`/`TRUE`/`False`/`FALSE`) | Use lowercase. |
| Null | `null`, `~`, or an empty value | |
| One leading `---` | first line only | Optional document start marker. |
| UTF-8 BOM, CRLF line endings | | Tolerated; LF without BOM preferred. |

### 9.2 Rejected

| Construct | Example | Error |
|-----------|---------|-------|
| Anchors / aliases | `a: &x 1`, `b: *x` | `E_YAML_ANCHOR` |
| Tags | `a: !!str 1`, `!Ref` | `E_YAML_TAG` |
| Merge keys | `<<: *base` | `E_YAML_MERGE` |
| Duplicate keys in one map | two `name:` keys | `E_YAML_DUP_KEY` (website: `E_DUP_ID`) |
| Flow mappings | `project: {name: X}` | `E_YAML_FLOW` |
| Flow sequences | `services: [web]`, `- [a, b]` | `E_YAML_FLOW` |
| Multiple documents | a second `---`, or `...` | `E_YAML_MULTI_DOC` |
| Tab indentation | `\tname: X` | Website: `E_YAML`. Client: **silently mis-parsed** (no error). Never use tabs. |
| Root that is not a mapping | a bare list or scalar | `E_YAML_PARSE` |

### 9.3 Gotchas (valid YAML, surprising result)

| You write | Loader sees | Fix |
|-----------|-------------|-----|
| `name: Site #1 rocks` | `Site` (` #` starts a comment) | Quote: `name: "Site #1 rocks"` |
| `role: [beta]` / `role: {x}` | `E_YAML_FLOW` | Quote: `role: "[beta]"` |
| `name: *bold*` / `name: &co` / `name: !important` | anchor/tag error | Quote the value. |
| `enabled: yes` | string `"yes"` → `E_SCHEDULE` | `enabled: false` / `true` |
| `version: "1"` or `version: 1.0` | string → `E_VERSION` | `version: 1` |
| `interval_seconds: 3_600` | string → `E_SCHEDULE` | `interval_seconds: 3600` |
| `cron: */5 * * * *` (unquoted) | `E_YAML_ANCHOR` (`*` opens an alias) | Always quote cron strings: `cron: "*/5 * * * *"` |
| `name: Salt & Pepper` (plain, ` &` or ` *` mid-value) | Client: fine. Website: `E_YAML_ANCHOR` (false positive) | Quote: `name: "Salt & Pepper"`. Block scalars (`\|`, `>`) are not affected. |
| `"name": X` (quoted key) | key is `"name"` with quotes → unknown-key warning, `name` missing | Never quote keys. |
| `description: Note: details` | Works (`Note: details`) | Quote if in doubt. |
| `prompt: |` with content indented less than the key | block ends early / parse error | Indent block content deeper than its key. |

Ids, enums, and cron strings: write ids plain (`id: web`), quote cron (`cron: "0 3 * * *"`), write enums plain (`missed: once`).

---

## 10. Git connect: which files the website reads

After git connect, the website's fetcher reads **only**:

| Path | How |
|------|-----|
| `runsub.yaml` | GitHub Contents API, repo root, default-branch HEAD (v1) |
| `runsub.d` (directory listing) | top level only |
| `runsub.d/<name>.md` | each listed regular file matching `^runsub\.d/[A-Za-z0-9][A-Za-z0-9._/-]*\.md$` |

Everything else in the repository is never listed or read: no source, no `services.json`, no `.env`, no Compose files, no other docs. The allowlist is enforced on every request URL (`E_PATH_ALLOWLIST`). Consequences for authors:

- Anything RunSub needs from git MUST be in `runsub.yaml` or `runsub.d/*.md`. A `prompt_file` pointing elsewhere can never work.
- Nested `runsub.d/sub/x.md` files are not fetched (top-level listing only).
- Symlinked `runsub.yaml` or prompts are refused (the returned path must equal the requested path).
- Private repositories need the RunSub GitHub App installed with read-only contents access to that repo.
- Website-only fetch errors: `E_MISSING_YAML` (no `runsub.yaml` at root), `E_YAML_SIZE` (> 64 KiB), `E_PATH_ALLOWLIST`, `E_GITHUB` (API failure).

The website never sends yaml or prompts to runners. The client always reads yaml from its own checkout.

---

## 11. How the client applies yaml

The client **worker** reads `runsub.yaml` from the project checkout mounted read-only at `/project` inside the stack (or `--repo PATH` for the CLI) and applies it to the local SQLite state. The **sync** process has no repository mount; it only reports the applied result from the shared state. The client never pulls git; the owner controls the checkout, so the host applies whatever is checked out.

| Behaviour | Detail |
|-----------|--------|
| **Trigger** | On worker start and whenever a fingerprint of `runsub.yaml` + `runsub.d/**/*.md` + host `services.json` changes. An unchanged fingerprint does nothing. No restart needed. |
| **Namespace** | Yaml workflow `nightly-audit` becomes local workflow **`repo/nightly-audit`**; its schedule row uses the same id. `repo/*` never overwrites `cloud/*` (website plan) or CLI-created ids, which keep working side by side. |
| **Steps** | `content` agent → step `{kind: content, topic: <resolved prompt>}`; `maintenance` agent → `{kind: maintenance}` (no topic). |
| **Schedules** | `cron` → cron schedule (timezone, missed, concurrency); `interval_seconds` → interval schedule. `enabled: false` writes the row disabled. A workflow without `schedule` disables any previous schedule for that id. |
| **Removed from yaml** | Workflow definition rows and job history are kept; its schedule is **disabled**, never deleted. |
| **Yaml deleted** | All `repo/*` schedules disabled; status `absent`. |
| **Invalid yaml** | The **last-good** applied rows keep running unchanged; status `manifest_invalid` with `errorCode`. Fix and push; the next fingerprint change re-applies. |
| **Services** | Only cross-checked (§7). Supervision is unchanged. |
| **Report** | Sync reads the applied status from SQLite and posts `POST /api/runner/manifest` with `{manifestSha, version, workflows, schedules, services, status, warnings[], errorCode?}` — hex, integers, enums, and ≤ 20 short warnings only. No prompt text, no paths. |
| **Offline** | Works the same with `--standalone` or with the website unreachable. Losing git connect or revoking a token never stops local schedules. |

Manual run of an unscheduled workflow on the host: `docker compose -f <install-dir>/compose.json run --rm worker run repo/<workflow-id>`.

### Normalized manifest and `manifestSha`

The loader produces a normalized manifest with exactly these keys: `agents`, `findings`, `project`, `services`, `version`, `workflows`.

- Prompt bodies are resolved (each agent has `prompt`; agents loaded from a file also keep `prompt_file`).
- `missed: catch-up` is stored as `all`; defaults are filled in for cron schedules (`timezone: UTC`, `missed: once`, `concurrency: forbid`, `enabled: true`); interval schedules store only `enabled` and `interval_seconds`; a workflow without a schedule has `schedule: null`; absent `project` is `null`.
- `findings` (warnings and notes) are part of the manifest.

`manifestSha = sha256( UTF-8( JSON with sorted keys, separators "," and ":", non-ASCII unescaped ) )` of that manifest. Python and the Node reference loader produce identical hashes for every corpus case. Changing any prompt text, schedule field, id, or finding changes `manifestSha`. It is the drift key: the website compares the repo-HEAD hash with each environment's reported hash (`in_sync`, `client_behind_or_ahead`, `client_invalid`, `not_reported`; Y5b).

Y1 corpus parity is enforced in CI on both runtimes. Drift labels on the project Servers card compare repository `manifestSha` with each environment's reported hash.

### Status values

| Where | Values |
|-------|--------|
| Client apply status | `applied`, `manifest_invalid`, `absent` |
| Service alignment | `aligned`, `declared_not_defined`, `defined_not_declared` |
| Drift (website, Y5b) | `in_sync`, `client_behind_or_ahead`, `client_invalid`, `not_reported` |

### Known loader gap (v1 client)

An invalid cron expression (e.g. `0 25 * * *`, `MON`, `@daily`) or an unknown timezone is reported by the client as **`E_PATH`** rather than `E_SCHEDULE`, in both `manifest check` and apply status. The website accepts any non-empty timezone string. Treat any `E_PATH` from a file that exists as "check cron and timezone first".

---

## 12. Dual-fire warning

Yaml schedules **execute** once the client applies them. If the same job already runs somewhere else — a cron inside an application container, a host crontab, a CI schedule, a queue scheduler, another RunSub workflow — enabling it in yaml makes it run **twice**.

Rules:

- MUST NOT add an enabled `schedule` for any job that already runs on a schedule elsewhere.
- To make such a job visible in RunSub, declare the workflow with `schedule.enabled: false` (preferred: documents the cadence) or with no `schedule` at all.
- Enabling it is a separate, explicit cutover step: run both sides in a dual-run window with one side disabled, verify parity, then flip. That change MUST be its own reviewed PR that also disables the other side, and MUST NOT be bundled with an initial yaml PR.
- Once website overrides land (Y5b), an operator can enable a disabled yaml schedule from the website. That is still an operator decision; agents MUST NOT request or perform it.
- Agents of kind `maintenance` and `content` do not replace application jobs. Do not model application cron jobs as RunSub agents to "move" them.

---

## 13. Worked examples

All four examples pass the client (Python), the Node reference loader, and the website loader with identical client `manifestSha` in Python and Node.

### 13.1 Minimal

```yaml
version: 1

project:
  name: Example App
```

Result: no agents, workflows, or services; `manifestSha` `31d445b8…`. Valid on its own; useful as the first git-connect commit.

### 13.2 Agents with inline and file prompts

`runsub.yaml`:

```yaml
version: 1

project:
  name: Example Docs Site
  slug: example-docs
  description: Documentation site with a nightly audit and a weekly content brief.

agents:
  # Inline: body is at most ~10 lines.
  - id: repo-audit
    kind: maintenance
    prompt: |
      Scan the repository for Python and JSON syntax errors.
      Report file paths only. Do not modify files.

  # Long prompt: lives in runsub.d/ and is referenced by path.
  - id: weekly-brief
    kind: content
    prompt_file: runsub.d/weekly-brief.md

workflows:
  - id: nightly-audit
    steps:
      - agent: repo-audit
    schedule:
      cron: "0 3 * * *"
      timezone: Europe/London
      missed: once

  - id: weekly-brief
    steps:
      - agent: weekly-brief
    schedule:
      cron: "0 9 * * 1"
      timezone: Europe/London
      missed: skip
      concurrency: forbid

  # No schedule: defined but only runs when triggered on demand.
  - id: audit-then-brief
    steps:
      - agent: repo-audit
      - agent: weekly-brief
```

`runsub.d/weekly-brief.md`:

```markdown
# Weekly content brief

Draft an outline for this week's documentation update.

## Audience

Developers who already use the product and want to know what changed.

## Structure

1. One-paragraph summary of the change.
2. Who is affected and what they need to do.
3. A short worked example.
4. Known limitations.
5. Links to related pages.

## Rules

- Plain language; short sentences.
- Do not invent features, prices, dates, or customer names.
- Do not include credentials, hostnames, or internal URLs.
- Keep the outline under 300 words.
```

Expected findings: `note` (slug is a label only) and `warning` (maintenance prompt is display-only). The client creates `repo/nightly-audit`, `repo/weekly-brief`, `repo/audit-then-brief`; two cron schedules.

### 13.3 Website with services

`runsub.yaml`:

```yaml
version: 1

project:
  name: Example Shop
  slug: example-shop
  description: >-
    Public storefront with a background queue worker and a periodic
    catalogue fetcher.

agents:
  - id: catalogue-copy
    kind: content
    prompt_file: runsub.d/catalogue-copy.md

workflows:
  - id: weekly-catalogue-copy
    steps:
      - agent: catalogue-copy
    schedule:
      cron: "30 6 * * 2"
      timezone: UTC
      missed: catch-up

# Ids only. Images, commands, env, volumes and ports live in host services.json.
services:
  - id: web
    role: http
    description: Public storefront process
  - id: worker
    role: queue
    description: Background job runner
  - id: fetcher
    role: ingest
    description: Periodic catalogue fetch
  - id: db
    role: database
```

`runsub.d/catalogue-copy.md`:

```markdown
# Catalogue copy refresh

Propose refreshed one-sentence descriptions for the five oldest catalogue
entries. Keep each under 25 words, factual, and free of pricing claims.
Return a list of entry titles with the proposed sentence for each.
```

The host's `services.json` (not in git, not shown in full) must contain services whose `name` values are exactly `web`, `worker`, `fetcher`, `db`. Then `manifest check --services services.json` reports all four `aligned`. The normalized manifest stores `missed: all` for this schedule.

### 13.4 Schedule declared but disabled (dual-fire safe)

```yaml
version: 1

project:
  name: Example Worker App

agents:
  - id: nightly-report
    kind: content
    prompt: |
      Summarise yesterday's background job outcomes as a short list.
      Counts and job names only; no payloads, emails, or identifiers.

workflows:
  # This job already runs from a cron inside the application container.
  # Declared for visibility only; do not enable until the dual-run cutover.
  - id: nightly-report
    steps:
      - agent: nightly-report
    schedule:
      cron: "15 2 * * *"
      timezone: Europe/London
      missed: skip
      enabled: false

services:
  - id: app
    role: http
  - id: jobs
    role: queue
```

The client writes `repo/nightly-report` with its cron row **disabled**. Nothing fires. The website shows the cadence.

---

## 14. Migrating existing configuration

| From | To | Rule |
|------|----|------|
| Docker Compose `services:` | `services[]` ids | Copy each Compose service **name** as `id` (lowercase; must match `^[a-z0-9][a-z0-9_.-]{0,62}$`). Copy nothing else. Images, env, volumes, ports go to host `services.json` via the installer, not yaml. Offline drafts (PyYAML, never writes without `--out`/`--emit`): thin `runsub-client init --from-compose PATH [--out DIR] [--digests digests.json]`; full parity `runsub-client init --from-compose PATH --full [--out DIR] [--bind-map binds.json]` or `runsub-client compose-parity --compose PATH [--emit services.json] [--env-file …] [--digests …] [--bind-map binds.json]`. Gap reports never include env values; docker.sock services are blockers (not emitted). Bind sources outside the project root need `--bind-map` (host path → project-relative path) or become blockers — never emitted as escaping host paths. |
| In-container cron / host crontab | `workflows[]` + `schedule` | Only if the job is a RunSub agent kind. Otherwise leave it where it is. If declared, use `enabled: false` (§12). |
| Client CLI `workflow` / `cron` | yaml workflows | Optional. CLI ids keep working; yaml ids live under `repo/*`. Avoid declaring the same job in both. |
| Website plan editor (`cloud/*` ids) | yaml workflows | Yaml projects move to override-only plans (Y5b). Do not define the same job in both. |
| Long prompts in code or docs | `runsub.d/<name>.md` | Copy text, strip secrets and internal URLs, keep ≤ 2000 chars. |
| `runsub.yml`, `.runsub.yaml`, nested config | `runsub.yaml` at root | Rename/move. Only the root `runsub.yaml` is read. |
| `missed: all` (client CLI value) | `missed: catch-up` | `all` is rejected in yaml. |
| `version: 2`, future keys | stay on `version: 1` | Unsupported versions fail with `E_VERSION`; unknown keys only warn and are dropped. |

---

## 15. Validation checklist (run before opening a PR)

Run from the target repository root. All MUST pass.

1. **Location:** `test -f runsub.yaml` at the repo root; no `runsub.yml`; `runsub.d/` (if present) is a real directory with ≤ 50 files, all flat `.md`.
2. **Client loader:** exit status 0 from

   ```bash
   runsub-client manifest check --repo .                       # installed client
   # or, from a RunSub-Client checkout:
   PYTHONPATH=/path/to/runsub-client python3 -m runsub_client.daemon manifest check --repo .
   ```

   Add `--services /path/to/services.json` when a host file is available; every service SHOULD be `aligned`.
3. **Node parity (optional, recommended):**

   ```bash
   node --input-type=module -e "import('/path/to/runsub-client/tests/fixtures/runsub-yaml/loader.mjs').then(async m => console.log((await m.loadProjectConfig('.')).manifestSha))"
   ```

   The hash MUST equal the `manifestSha` printed by step 2.
4. **Findings reviewed:** the only acceptable findings are the slug note, the maintenance display-only warning, and service alignment warnings you understand. No "unknown … key ignored" warnings.
5. **Profile hygiene:**

   ```bash
   grep -nP '\t' runsub.yaml runsub.d/*.md                     # MUST print nothing
   grep -nE '(:|-)\s+[&*!]|<<:|:\s*[\[{]|^(---|\.\.\.)\s*$' runsub.yaml   # review every hit (a single leading --- is fine)
   grep -nE ':\s+[^"'"'"'|>#][^#]*\s[&*]' runsub.yaml             # plain values with " &" or " *": quote them
   ```

6. **No execution or secret keys:**

   ```bash
   grep -niE '^\s*-?\s*(image|command|entrypoint|env|environment|env_files?|volumes?|ports?|docker_socket|cap_add|token|secret[a-z_]*|password[a-z_]*|passwd|api[_-]?key|private[_-]?key|access[_-]?key|client[_-]?secret|webhook[_-]?secret|ssh[_-]?key|enrollment|credentials?)\s*:' runsub.yaml   # MUST print nothing
   ```

7. **No secret values or private data:**

   ```bash
   grep -nE 'BEGIN [A-Z ]*PRIVATE KEY|ghp_|gho_|github_pat_|(^|[^A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}|xox[abprs]-' runsub.yaml runsub.d/*.md   # MUST print nothing
   grep -nEi '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}|([0-9]{1,3}\.){3}[0-9]{1,3}' runsub.yaml runsub.d/*.md   # MUST print nothing (UUIDs, emails, IPs)
   ```

   Also read every prompt for hostnames, internal URLs, and personal data.
8. **Portable profile (§16):** every schedule uses `cron`; prompt files are flat; descriptions ≤ 500; roles ≤ 60; no emoji in prompts near the cap.
9. **Dual-fire:** for every enabled schedule, confirm the job does not already run elsewhere (search the repo for cron/scheduler definitions of the same work). If unsure, set `enabled: false`.
10. **References:** every `steps[].agent` exists; every `prompt_file` exists; service ids equal host `services.json` names.
11. **PR text:** state the `manifestSha`, counts (agents/workflows/schedules/services), which schedules are enabled, and confirm steps 1–9. Public repositories: no private project names in files, titles, bodies, or commit messages.

### 15.1 YA offline lab (non-Subora, no enroll)

Before Y7, acceptance needs a **non-Subora** fixture and proof that yaml schedules reach local SQLite under `repo/*`. On a developer machine (no Pi enroll, no cloud token):

```bash
./scripts/ya-lab-acceptance.sh
```

That script runs Y1 conformance, `manifest check` on a copy of `runsub.example.yaml`, applies schedules into a temp SQLite DB, fires a `* * * * *` cron once via `State.tick`, and applies a Y5b **override** that disables the schedule. Full end-to-end (git connect → enrolled host → drift UI) still requires an owner-chosen enroll target (**RS-24**) and a connected fixture repository on `runsub.co.uk`; do not use Subora production for this gate.

---

## 16. Portable profile (strictest common rules)

The contract is the source of truth, but today the client and website loaders differ in a few places. Author to the intersection so the same file passes everywhere:

| Rule | Contract / client | Website today | Portable rule |
|------|-------------------|---------------|---------------|
| Schedule type | `cron` or `interval_seconds` | `cron` required | Use `cron` only |
| `project.description` | ≤ 4000 | ≤ 500, non-empty | ≤ 500, non-empty |
| `project.name` / `slug` | name 1–120 | ≤ 500, non-empty | name 1–120 |
| `services[].role` | 1–64 | 1–60 | ≤ 60 |
| Prompt files | nested allowed | top-level listing only; filename regex | Flat `runsub.d/<alnum-start>.md` |
| Secret keys | `token`, `secret*`, `password*` | wider list (§8) | Website list |
| Secret values | not scanned | canaries | No secret-shaped strings anywhere |
| Tabs | silently mis-parsed | `E_YAML` | Never |
| ` &` / ` *` inside a plain value | accepted | `E_YAML_ANCHOR` | Quote such values |
| Prompt length unit | code points | UTF-16 units | ≤ 2000 UTF-16 units |
| Timezone | must exist in IANA db | any non-empty string | Valid IANA name or `UTC` |
| Error codes | specific (`E_ID`, `E_REF`, `E_SCHEDULE`, `E_CAP`) | mostly generic `E_YAML` | Match on the message as well as the code |

---

## 17. Error code reference

| Code | Source | Raised when | Typical fix |
|------|--------|-------------|-------------|
| `E_VERSION` | both | `version` missing or not integer `1` | `version: 1` |
| `E_YAML_ANCHOR` | both | `&x` / `*x` at the start of a node | Remove anchors; quote values starting with `*`/`&` |
| `E_YAML_TAG` | client | value or key starts with `!` | Remove tags; quote values starting with `!` |
| `E_YAML_MERGE` | client | `<<` key | Write keys out explicitly |
| `E_YAML_DUP_KEY` | client | same key twice in one map (website: `E_DUP_ID`) | Remove the duplicate |
| `E_YAML_FLOW` | client | `{…}` or `[…]` (website: `E_YAML`) | Block style; quote literal brackets |
| `E_YAML_MULTI_DOC` | client | second `---` or `...` | One document |
| `E_YAML_PARSE` | client | bad indentation, bad escape, non-mapping root/item | Fix structure |
| `E_YAML` | website | generic shape/profile error | Read the message |
| `E_DUP_ID` | both | duplicate agent/workflow/service id | Rename |
| `E_ID` | client | id/slug/role/description/name invalid; unknown agent `kind` | Match the regex/cap in §5 |
| `E_REF` | client | `steps[].agent` not defined | Define the agent or fix the id |
| `E_SCHEDULE` | client | both/neither of cron/interval; interval out of range; bad `missed`/`concurrency`/`enabled`; `missed: all` | §5.5 |
| `E_CAP` | client | list/size caps, 0 or > 20 steps, > 50 `runsub.d` files, > 64 KiB | Split or trim |
| `E_PROMPT_PATH` | both | prompt/prompt_file both or neither; empty; bad path; missing; symlink; not `.md` | §3 |
| `E_PROMPT_SIZE` | both | resolved prompt > 2000 chars | Shorten (no truncation) |
| `E_EXEC_FIELD` | both | execution-shaped key anywhere (client also `token`) | Remove; define in host `services.json` |
| `E_SECRET` | both | secret-shaped key; website also secret-shaped value | Remove; store on host |
| `E_PATH` | client | no `runsub.yaml`; wrong filename; path escapes root; **also invalid cron/timezone** (gap, §11) | Fix location, then cron/timezone |
| `E_MISSING_YAML` | website | no `runsub.yaml` at repo root | Add it at the root |
| `E_YAML_SIZE` | website | > 64 KiB | Move prompts to `runsub.d/` |
| `E_PATH_ALLOWLIST` | website | non-allowlisted path or symlinked file | Regular files under the allowlist only |
| `E_GITHUB` | website | GitHub API error | Check App install / repo access |

Findings severities: `blocker` (reserved, none in v1), `warning`, `note`. Warnings never fail `manifest check`.

---

## 18. Common mistakes

| Mistake | What happens | Correct form |
|---------|--------------|--------------|
| Top-level `schedules:` list | Ignored with a warning; nothing scheduled | `workflows[].schedule` |
| `image:` / `command:` / `env:` under a service | `E_EXEC_FIELD` | `services: - id: web` only; runtime in host `services.json` |
| `ports: ["8080:80"]` | `E_EXEC_FIELD` | Omit |
| `token:` / `api_key:` / `password:` anywhere | `E_EXEC_FIELD` / `E_SECRET` | Store on the host |
| `missed: all` | `E_SCHEDULE` | `missed: catch-up` |
| `cron: "@daily"` or `"0 9 * * MON"` | Rejected (`E_PATH` today) | `"0 0 * * *"`, `"0 9 * * 1"` |
| Six-field cron with seconds | Rejected | Five fields |
| `interval_seconds` on a git-connected project | Website rejects | `cron` |
| `interval_seconds: 30` | `E_SCHEDULE` | ≥ 60 |
| Both `cron` and `interval_seconds` | `E_SCHEDULE` | One |
| `enabled: no` | `E_SCHEDULE` | `enabled: false` |
| `version: "1"` | `E_VERSION` | `version: 1` |
| `kind: deploy` / `kind: llm` | `E_ID` | `maintenance` or `content` |
| Both `prompt` and `prompt_file` | `E_PROMPT_PATH` | One |
| `prompt_file: prompts/x.md` or `./runsub.d/x.md` or `../x.md` | `E_PROMPT_PATH` | `runsub.d/x.md` |
| `prompt_file: runsub.d/team/x.md` | Website: missing file | `runsub.d/team-x.md` |
| 40-line inline prompt | Note finding; review rejection | `runsub.d/*.md` |
| Prompt > 2000 chars | `E_PROMPT_SIZE` | Shorten; split into two agents/steps if needed |
| Expecting a maintenance prompt to change behaviour | Prompt ignored (display-only) | Use `kind: content` if the text must reach the job |
| Service id `Web` or `my service` | `E_ID` | `web`, `my-service` |
| Service id differs from `services.json` name | `declared_not_defined` + `defined_not_declared` | Same string in both |
| Workflow step referencing a workflow or service | `E_REF` | Steps reference agents only |
| `steps: [{agent: a}]` | `E_YAML_FLOW` | Block list |
| Step with extra keys (`topic:`, `timeout:`) | Ignored with a warning | `- agent: <id>` only |
| `project.id` / UUID in yaml | Unknown key warning; violates identity rule | Never; identity is set at connect |
| Enabling a schedule that already runs in a container | Job runs twice | `enabled: false` until dual-run cutover |
| Naming the file `runsub.yml` or putting it in `config/` | Not loaded (`E_PATH` / `E_MISSING_YAML`) | Root `runsub.yaml` |
| Tabs for indentation | Silent mis-parse (client) / `E_YAML` (website) | Spaces |
| Unquoted ` #` in a value | Value truncated | Quote it |
| Copying `runsub.example.yaml` without renaming | Never loaded | Rename to `runsub.yaml` and edit |

---


## 19. Machine-readable summary

```json
{
  "schema": "runsub-yaml-contract-v1",
  "file": {
    "path": "runsub.yaml",
    "location": "repository root",
    "encoding": "utf-8",
    "maxBytes": 65536,
    "rejectNames": ["runsub.yml", "*.example.yaml"],
    "regularFileOnly": true
  },
  "promptDir": {
    "path": "runsub.d/",
    "maxFiles": 50,
    "fileRegexPortable": "^runsub\\.d/[A-Za-z0-9][A-Za-z0-9._-]*\\.md$",
    "nested": "contract-allowed; not fetched by website; avoid",
    "symlinks": "rejected"
  },
  "prompt": {
    "maxChars": 2000,
    "portableUnit": "utf16",
    "inlineMaxLines": 10,
    "exactlyOneOf": ["prompt", "prompt_file"],
    "nonEmpty": true,
    "truncation": "never"
  },
  "topLevel": {
    "required": ["version"],
    "allowed": ["version", "project", "agents", "workflows", "services"],
    "unknownKeys": "warning"
  },
  "version": {"type": "integer", "const": 1, "error": "E_VERSION"},
  "project": {
    "name": {"type": "string", "minLength": 1, "maxLength": 120},
    "slug": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,62}$", "identity": false},
    "description": {"type": "string", "maxLength": 4000, "portableMaxLength": 500}
  },
  "agents": {
    "maxItems": 50,
    "item": {
      "id": {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,60}$", "unique": true, "required": true},
      "kind": {"enum": ["maintenance", "content"], "required": true},
      "prompt": {"type": "string"},
      "prompt_file": {"type": "string", "prefix": "runsub.d/", "suffix": ".md"}
    },
    "kindSemantics": {
      "maintenance": {"operation": "repository_audit", "promptUse": "display-only", "finding": "warning"},
      "content": {"operation": "content_brief", "promptUse": "job topic"}
    }
  },
  "workflows": {
    "maxItems": 20,
    "item": {
      "id": {"type": "string", "pattern": "^[a-zA-Z0-9_-]{1,60}$", "unique": true, "required": true, "reservedPrefixes": ["cloud/", "repo/"]},
      "steps": {"type": "array", "minItems": 1, "maxItems": 20, "item": {"agent": {"ref": "agents[].id", "required": true}}},
      "schedule": {
        "optional": true,
        "exactlyOneOf": ["cron", "interval_seconds"],
        "cron": {"type": "string", "fields": 5, "syntax": ["*", "N", "A-B", "A,B", "*/S", "A-B/S"], "ranges": [[0, 59], [0, 23], [1, 31], [1, 12], [0, 7]], "names": false, "macros": false},
        "interval_seconds": {"type": "integer", "minimum": 60, "maximum": 31536000, "portable": false},
        "timezone": {"type": "string", "default": "UTC", "format": "IANA", "cronOnly": true},
        "missed": {"enum": ["skip", "once", "catch-up"], "default": "once", "normalized": {"catch-up": "all"}, "cronOnly": true},
        "concurrency": {"enum": ["forbid", "allow"], "default": "forbid", "cronOnly": true},
        "enabled": {"type": "boolean", "default": true}
      }
    }
  },
  "services": {
    "maxItems": 100,
    "item": {
      "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_.-]{0,62}$", "unique": true, "required": true, "mustEqual": "host services.json name"},
      "role": {"type": "string", "minLength": 1, "maxLength": 64, "portableMaxLength": 60},
      "description": {"type": "string", "maxLength": 500}
    },
    "executionFieldsAllowed": false
  },
  "forbiddenKeysAnyDepthCaseInsensitive": {
    "E_EXEC_FIELD": ["image", "command", "entrypoint", "env", "environment", "env_files", "volumes", "ports", "docker_socket", "cap_add", "token"],
    "E_SECRET": ["secret*", "password*"],
    "portableAlsoForbidden": ["passwd", "api_key", "api-key", "apikey", "private_key", "access_key", "client_secret", "webhook_secret", "ssh_key", "enrollment", "env_file", "volume", "port"]
  },
  "secretValueCanaries": {
    "website": ["-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY----- (substring)", "^(ghp_|gho_|github_pat_|sk-|xox[baprs]-)[A-Za-z0-9_-]{20,}$ (whole value)"],
    "client": "none",
    "authorRule": "no secret-shaped substrings anywhere, including prompts"
  },
  "yamlProfile": {
    "allowed": ["block maps", "block sequences", "plain scalars", "double-quoted", "single-quoted", "| |- |+", "> >- >+", "comments", "integers -?[0-9]+", "true/false", "null/~", "single leading ---", "BOM", "CRLF"],
    "rejected": {
      "anchors/aliases": "E_YAML_ANCHOR",
      "tags": "E_YAML_TAG",
      "merge keys": "E_YAML_MERGE",
      "duplicate keys": "E_YAML_DUP_KEY",
      "flow maps/sequences": "E_YAML_FLOW",
      "multi-document": "E_YAML_MULTI_DOC",
      "tabs": "never use (client silent mis-parse; website E_YAML)"
    },
    "quoteWhen": ["value starts with * & ! [ {", "value contains ' #'", "plain value contains ' &' or ' *' (website)", "every cron string"]
  },
  "gitConnectAllowlist": ["runsub.yaml", "runsub.d (top-level listing)", "runsub.d/*.md"],
  "clientApply": {
    "workflowIdPrefix": "repo/",
    "invalid": "keep last-good; status manifest_invalid",
    "removedWorkflow": "schedule disabled, rows kept",
    "absentYaml": "all repo/* schedules disabled; status absent",
    "report": "POST /api/runner/manifest {manifestSha, version, workflows, schedules, services, status, warnings, errorCode?}",
    "statuses": ["applied", "manifest_invalid", "absent"],
    "serviceAlignment": ["aligned", "declared_not_defined", "defined_not_declared"]
  },
  "manifestSha": {
    "algorithm": "sha256",
    "input": "canonical JSON of {agents, findings, project, services, version, workflows}",
    "canonical": "sorted keys, separators [\",\", \":\"], non-ASCII unescaped, UTF-8"
  },
  "dualFire": "never enable a schedule for a job that already runs elsewhere; use enabled: false",
  "validate": "runsub-client manifest check --repo . [--services services.json]  # exit 0"
}
```

## 20. Host-only one-shot jobs

The local CLI can configure operator-approved `job` workflow steps as described
in [Operator-approved local jobs](local-jobs.md). This does not extend v1 YAML:
`steps[]` still references agents only. YAML may list a job's service id under
`services[]` for display and alignment, but cannot select its execution or pass
commands, images, mounts, env files, timeouts or lock settings. Those remain in
host `services.json`. Remote plans and website overrides cannot define a job
workflow. Existing schedules remain display-only for external workers until an
operator separately creates and enables a local job schedule.
