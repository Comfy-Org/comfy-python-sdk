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
cases don't change it. Version 2 gave every case the same `expect` shape;
version 1 wrote some successes bare.

## Case shapes

Every case has an `id`, the `feature` it proves, its input, and `expect`.
`expect` is always one of two shapes: `{"ok": <value>}` for a success, or
`{"error": {"code": ..., "path": ...}}` for a failure. `code` is the SDK
error code (`invalid_interface`, `unknown_input`, `invalid_input_value`);
`path`, when present, names the manifest field at fault. The sections below
describe the `ok` value.

### interface

`comfy_interface` is the only manifest format. A host's own details travel
under `hints.<host>` (`hints.unreal`, `hints.blender`) and are returned
unchanged; a host never gets a top-level manifest key of its own. The
`host_format_*` cases check that other keys, such as `comfy_unreal` or
`manifest`, are ignored and the interface is detected instead.

Input: `workflow` (a path under `workflows/`) or `document` (inline JSON).
Load it as a workflow file: a wrapper's `comfy_interface` wins over its
`linearData`, and a bare graph is detected. `ok` is `{"origin", "manifest"}`,
where `manifest` is the resolved interface written as a `comfy_interface`
version 1 manifest (Python: `WorkflowInterface.to_manifest()`). The
`to_manifest_*` cases feed such a written manifest back in and expect it
unchanged.

From `linearData`, a picked widget whose graph value is a link (another
node's output) is a connection, not an input, and is skipped. A picked
output that names no node in the graph is skipped too. App Mode only offers
output nodes, so any other picked output is kept.

### bind

Input: `workflow` plus one of:

- `set: {"name", "value"}`: set one input. `ok` holds the value the input
  then reports, after coercion.
- `preset`: apply a preset. `ok` holds every value set.
- `values` with no `set`: set them all, then materialize with no file
  upload. `ok` is `{"graph", "inputs"}`: the graph with values written in,
  and the value used for each input. Every seed and file input is fixed in
  `values`, so the result is deterministic. Materializing must leave the
  bound graph as it was: a runner snapshots it first and checks it is
  unchanged afterwards.

The value an input runs with is, in order: the value set by name; an edit
made with the bound workflow's `set_input(node, widget, value)`; the
manifest's `default`; the value saved in the graph. Only `set_input` on the
bound workflow counts as an edit: changing the wrapped graph directly is not
recorded, so the manifest `default` still wins over it. A `Seed` input that
is neither set by name nor edited skips both `default` and the saved value
and is drawn at random on every materialize, as is a negative seed; a seed
linked to another node keeps its link. The `manifest_default_over_graph`
cases check the third over the fourth.

### model

Input: `schema` (a path under `models/`), plus one of:

- nothing else: `ok` is `{"origin", "manifest"}`, the interface read
  from the schema (origin `model_schema`). Router details are under
  `hints.router`, including `required_objects`, which every body carries
  (empty if no child is set). Schema rules an interface field can't hold
  travel as input hints: `excluded` (values a `not: {enum}` rules out),
  `choices` with `pattern` (a named choice or a free-form string, from
  `anyOf`), and `max_length`. A model input has no graph node, so its
  `node_id` is `""`; a model manifest describes a model, and isn't loaded
  back as a workflow manifest.
- `set: {"name", "value"}`: as in bind, with those hints enforced.
- `values`: set them all and build the request body. `ok` is
  `{"body", "inputs"}`: the native body to send to Router and the value used
  for each input. Seeds are fixed in `values`.

### provenance

Input: `workflow` (hash its graph) or `graph` (inline). `ok.sha256` is
the digest. Edge cases also give `canonical_json`, the exact UTF-8 string
that was hashed: keys sorted, no spaces, non-ASCII characters written as is.

#### Canonical JSON, exactly

The digest is SHA-256 of the canonical JSON's UTF-8 bytes. A runner must
produce the same bytes as Python's
`json.dumps(graph, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`:

- **Keys:** sorted by Unicode code point (`"B"` before `"a"`), at every level.
- **Strings:** `"` and `\` are escaped, as are `\n`, `\r`, `\t`, `\b` and `\f`.
  Any other character below U+0020 is written `\u00XX`, lowercase hex.
  Everything else, `/` and non-ASCII included, is written as is.
- **Integers vs floats:** a number written in the source without `.`, `e` or
  `E` is an integer, and stays one at any size (`9223372036854775807`
  exactly). Anything else is a float, even when whole: `8.0` stays `8.0`,
  never `8`. A runner must keep this distinction from parsing to writing.
- **Floats:** the shortest digit string that reads back as the same IEEE
  double. With `d` those digits and `e` the exponent in scientific notation
  (`1.5e+16` has `d = 15`, `e = 16`):
  - for `-4 <= e < 16`, written in positional notation with at least one
    digit after the point: `0.1`, `8.0`, `0.0001`, `1000000000000000.0`;
  - otherwise, written as `d[0]`, then `.` and the remaining digits when
    there are any, then `e`, the sign and at least two exponent digits:
    `1e-05`, `1e-07`, `1e+16`, `1.5e+16`, `1e+21`.
  - `-0.0` keeps its sign, and `0.0` is written `0.0`.
- **Literals:** `true`, `false` and `null`.

The `edge_numbers`, `edge_text` and `edge_order` cases cover each rule.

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
