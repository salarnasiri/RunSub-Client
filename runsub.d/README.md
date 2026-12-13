# `runsub.d/` examples

Sample long-form agent prompts for the fictional project in
`../runsub.example.yaml`.

| File | Purpose |
|------|---------|
| `weekly-content.md` | Example `prompt_file` for the `weekly-content` agent |

In a real application repository, rename/copy `runsub.example.yaml` → `runsub.yaml`
and keep prompts here (or add more `.md` files) referenced from that yaml. Keep the
folder flat, use `.md` files only, and keep each prompt ≤ 2000 characters; see
[`../docs/runsub-yaml.md`](../docs/runsub-yaml.md) §2-§3 for the full rules.

The RunSub installer does **not** treat this directory as live client config.
Git-connect / yaml loading is a separate product step.
