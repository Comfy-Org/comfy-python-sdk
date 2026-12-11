# Cross-SDK conformance suite

The Python SDK is the reference implementation for every Comfy SDK. This
folder records what it does, as language-neutral JSON, so that the Swift,
TypeScript and any later SDKs can prove they behave the same way.

**Do not edit `index.json`, `cases/` or `workflows/` by hand.** They are
written by [`scripts/gen_conformance.py`](../scripts/gen_conformance.py) from
the SDK's actual behavior. `features.json` and this README are hand-written.

## How it stays in sync

1. A change to the Python SDK that alters behavior is followed by
   `python scripts/gen_conformance.py`. `tests/test_conformance.py` fails CI
   until the suite is regenerated, so the suite can't fall behind the code.
2. Each other SDK vendors this folder one way, as it does the API specs,
   and runs every case in its own test suite. A regenerated suite fails those
   SDKs until they implement the change.
3. Each SDK keeps a `conformance/coverage.json` listing every feature id in
   `features.json` as `implemented`, `planned`, or `not_applicable` with a
   reason. An id missing from that file is a failure, so a new feature
   can't be skipped silently.

## Files

| Path | What it holds |
|---|---|
| `index.json` | Suite version and the number of cases per suite |
| `features.json` | Every SDK feature, with the suite that proves it, if any |
| `workflows/` | The workflow files the cases read, copied verbatim |
| `models/` | Router model schemas (as `client.models.schema()` returns them) the model cases read |
| `cases/interface.json` | Workflow file to interface |
| `cases/bind.json` | Setting values by name, presets, materializing the graph |
| `cases/provenance.json` | Graph to SHA-256 digest |
| `cases/model.json` | Router model schema to interface, setting values, request body |

`conformance_version` changes only when a case file's shape changes. New
cases don't change it.

## Case shapes

Every case has an `id`, the `feature` it proves, its input, and `expect`.
Where an operation can fail, `expect` is either `{"ok": <value>}` or
`{"error": {"code": ..., "path": ...}}`. `code` is the SDK error code
(`invalid_interface`, `unknown_input`, `invalid_input_value`); `path`, when
present, names the manifest field at fault.

### interface

`comfy_interface` is the only manifest format. A host's own details travel
under `hints.<host>` (`hints.unreal`, `hints.blender`) and are returned
unchanged; a host never gets a top-level manifest key of its own. The
`host_format_*` cases check that other keys, such as `comfy_unreal` or
`manifest`, are ignored and the interface is detected instead.

Input: `workflow` (a path under `workflows/`) or `document` (inline JSON).
Load it as a workflow file. `expect` is `{"origin", "manifest"}`, where
`manifest` is the resolved interface written as a `comfy_interface` version 1
manifest (Python: `WorkflowInterface.to_manifest()`), or an error.

### bind

Input: `workflow` plus one of:

- `set: {"name", "value"}`: set one input. `ok` holds the value the input
  then reports, after coercion.
- `preset`: apply a preset. `ok` holds every value set.
- `values` with no `set`: set them all, then materialize with no file
  upload. `expect` is `{"graph", "inputs"}`: the graph with values written in,
  and the value used for each input. Every seed and file input is fixed in
  `values`, so the result is deterministic.

### model

Input: `schema` (a path under `models/`), plus one of:

- nothing else: `expect` is `{"origin", "manifest"}`, the interface read
  from the schema (origin `model_schema`). Router details are under
  `hints.router`; schema rules an interface field can't hold travel as input
  hints: `excluded` (values a `not: {enum}` rules out), and `choices` with
  `pattern` (a named choice or a free-form string, from `anyOf`).
- `set: {"name", "value"}`: as in bind, with those hints enforced.
- `values`: set them all and build the request body. `expect` is
  `{"body", "inputs"}`: the native body to send to Router and the value used
  for each input. Seeds are fixed in `values`.

### provenance

Input: `workflow` (hash its graph) or `graph` (inline). `expect.sha256` is
the digest. Edge cases also give `canonical_json`, the exact UTF-8 string
that was hashed: keys sorted, no spaces, non-ASCII characters written as is.

## Comparing values

Compare JSON values structurally. Numbers compare by numeric value
(`2` equals `2.0`), with one exception: `canonical_json` is compared as an
exact string, because the digest depends on every character.

Some values are large: seeds go up to `2^63`. A runner whose JSON numbers are
IEEE doubles (JavaScript) must parse those cases with a big-integer-safe
parser rather than skip them.

## Regenerating

```bash
uv run --extra dev python scripts/gen_conformance.py          # rewrite
uv run --extra dev python scripts/gen_conformance.py --check  # verify only
```
