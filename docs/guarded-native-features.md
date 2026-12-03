# Guarded native features

Additions on top of upstream: a write policy, external sketch references, one guarded
native-feature tool, whole-studio verification with rollback, sketch definition status,
and measurement fixes.

## Install (Windows or Linux)

```
git clone https://github.com/<owner>/onshape-mcp.git <install-dir>
cd <install-dir>
git checkout <accepted commit SHA>
uv sync --frozen
```

Use a separate directory per accepted commit; roll back by pointing the MCP client at the
previous directory. Supply credentials through the supported environment variables from a
local launcher; never commit them.

## Write policy

Set `ONSHAPE_MCP_POLICY` to a local JSON file:

```json
{
  "writable":  [{"document": "<id>", "workspace": "<id>", "elements": ["<id>"]}],
  "create_in": [{"document": "<id>", "workspace": "<id>"}],
  "protected": ["<element id>"]
}
```

With a policy set, every POST and DELETE the server sends must pass it. Protected ids may
not appear anywhere in a mutating request. Document creation and deletion, element
deletion, exports and custom FeatureScript are refused. FeatureScript evaluation (read
only) stays available. An unreadable policy denies all writes. This limits mistakes and
tool misuse; it is not a boundary against anyone who can edit the file or holds the keys.

## Tools

| Tool | Purpose |
|---|---|
| `apply_native_feature` | Create or update one allow-listed native feature; validated against `featurespecs`; whole studio re-checked; rolled back on failure |
| `get_feature_specs` | Parameter ids, types, enum names for a feature type |
| `verify_part_studio` | All feature states, solid count, bounding box, volume, request count |
| `get_sketch_status` | `sketchSolveStatus` from the sketches endpoint |

`create_sketch` / `edit_sketch` accept `ext:origin`, `ext:plane:Top|Front|Right` and
`ext:<deterministicId>` references. `edit_sketch` and `update_feature` verify the studio
and restore the original feature if anything breaks or an external reference is lost.

If a read fails after a write was sent, the result says `applied: true, verified: false`
and includes the original feature. Do not repeat the write; verify first.

## API traffic

Each guarded change costs several requests (feature list before and after, the write, and
diagnostics on failure). Onshape throttles with HTTP 429 and enforces annual allocations.
Batch work, avoid retry loops, and verify once per logical step.

## Item shapes that matter

Array parameters (loft profiles, variable-fillet vertices) are `BTMParameterArray-2025`
holding `BTMArrayParameterItem-1843`. Variable-fillet items must include every
sub-parameter: `vertex`, `vertexRadius`, `vertexOtherRadius`, `variableRho`,
`variableMagnitude`, `vertexFlipAsymmetric`.
