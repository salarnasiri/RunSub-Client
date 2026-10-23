# runsub.yaml conformance fixtures (Y1)

Shared corpus for Python and JS loaders. Freeze before Y2/Y4 fork; change only via a fixtures PR.

| Tree | Contents |
|------|----------|
| `valid/*/runsub.yaml` (+ optional `runsub.d/`) | Must load |
| `valid/*/expected.json` | Normalized manifest + `manifestSha` |
| `invalid/*/runsub.yaml` | Must fail |
| `invalid/*/error.txt` | Stable `E_*` code |

`manifestSha = sha256(canonical JSON of normalized manifest)` with sorted keys and compact separators.

Run:

```sh
PYTHONPATH=. python3 -B -m unittest tests.test_runsub_yaml_fixtures -v
node tests/fixtures/runsub-yaml/conformance.mjs
```
