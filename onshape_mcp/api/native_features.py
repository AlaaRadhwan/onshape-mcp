"""Guarded creation and editing of native Onshape Part Studio features.

This is deliberately not a REST passthrough: the only requests it can make are
reads of one Part Studio and add / update / delete of a feature in it. Feature
types, structure and parameter ids are checked before anything is sent, the
write policy (api/guard.py) must allow the element, and every feature in the
studio is re-checked afterwards.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Awaitable, Callable, Iterable, Optional

from .client import OnshapeClient
from .guard import PolicyError

ALLOWED_FEATURE_TYPES = frozenset(
    {
        "assignVariable",
        "booleanBodies",
        "chamfer",
        "circularPattern",
        "cPlane",
        "draft",
        "extrude",
        "fillet",
        "loft",
        "mateConnector",
        "mirror",
        "newSketch",
        "revolve",
        "splitPart",
    }
)
_FEATURE_BT_TYPES = frozenset({"BTMFeature-134", "BTMSketch-151"})
_SKETCH_ENTITY_TYPES = frozenset(
    {"BTMSketchCurveSegment-155", "BTMSketchCurve-4", "BTMSketchPoint-158"}
)
# Wire types that pull in other elements, files or custom code.
_FORBIDDEN_BT = re.compile(r"Reference|Import|Derived|Foreign|Blob|Insertable|Configur", re.I)
# Only these query strings may be introduced by a caller. Anything else must
# already be present in the feature being edited (as Onshape generated it).
_ID_ARG = r'(?:id \+ )?"[A-Za-z0-9_.]+"'
_SAFE_QUERY = re.compile(
    r"^\s*query\s*=\s*(?:"
    rf'qCreatedBy\(makeId\("[A-Za-z0-9_]+"\)(?:\s*,\s*EntityType\.(?:FACE|EDGE|VERTEX|BODY))?\)'
    rf"|qSketchRegion\({_ID_ARG}(?:\s*,\s*(?:true|false))?\)"
    r");?\s*$"
)
_MAX_BYTES = 200_000
_BAD_STATUS = ("ERROR", "WARNING", "UNKNOWN")


class ValidationError(ValueError):
    """The feature definition was refused before being sent."""


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _query_strings(node: Any) -> set[str]:
    return {d["queryString"] for d in _walk(node) if d.get("queryString")}


def index_specs(specs_response: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """featureType -> parameterId -> parameter spec, for standard (non-custom) features."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for spec in specs_response.get("featureSpecs") or []:
        if spec.get("namespace"):
            continue
        params = {
            p["parameterId"]: p
            for p in _walk(spec.get("parameters") or [])
            if isinstance(p.get("parameterId"), str) and "Spec" in str(p.get("btType", ""))
        }
        out[spec.get("featureType", "")] = params
    return out


def _enum_options(spec: dict[str, Any]) -> list[str]:
    options = spec.get("options") or []
    return [o for o in options if isinstance(o, str)]


def validate_feature(
    feature: Any,
    specs: Optional[dict[str, dict[str, dict[str, Any]]]],
    original: Optional[dict[str, Any]] = None,
) -> None:
    """Raise ValidationError unless ``feature`` is an acceptable native feature."""
    if not isinstance(feature, dict):
        raise ValidationError("feature must be an object")
    if len(json.dumps(feature)) > _MAX_BYTES:
        raise ValidationError("feature definition is too large")
    bt = feature.get("btType")
    ftype = feature.get("featureType")
    if bt not in _FEATURE_BT_TYPES:
        raise ValidationError(f"btType {bt!r} is not allowed")
    if ftype not in ALLOWED_FEATURE_TYPES:
        raise ValidationError(f"featureType {ftype!r} is not allowed")
    if (bt == "BTMSketch-151") != (ftype == "newSketch"):
        raise ValidationError("sketches must be BTMSketch-151 with featureType newSketch")
    if not str(feature.get("name") or "").strip():
        raise ValidationError("feature needs a name")
    if original is not None and original.get("featureType") != ftype:
        raise ValidationError("an update cannot change the feature type")
    allowed_keys = {
        "btType", "featureType", "featureId", "name", "namespace", "nodeId", "parameters",
        "suppressed", "subFeatures", "returnAfterSubfeatures", "suppressionState",
        "parameterLibraries", "entities", "constraints",
    }
    extra = set(feature) - allowed_keys
    if extra:
        raise ValidationError(f"unexpected feature keys: {sorted(extra)}")
    if feature.get("subFeatures"):
        raise ValidationError("sub-features are not allowed")
    for node in _walk(feature):
        if node.get("namespace"):
            raise ValidationError("namespaced (custom, imported or derived) content is not allowed")
        node_bt = str(node.get("btType", ""))
        if _FORBIDDEN_BT.search(node_bt):
            raise ValidationError(f"btType {node_bt!r} is not allowed")
    existing = _query_strings(original) if original else set()
    for text in _query_strings(feature) - existing:
        if not _SAFE_QUERY.match(text):
            raise ValidationError(f"query string is not on the allowed list: {text[:120]!r}")
    for entity in feature.get("entities") or []:
        if entity.get("btType") not in _SKETCH_ENTITY_TYPES:
            raise ValidationError(f"sketch entity {entity.get('btType')!r} is not allowed")
    for constraint in feature.get("constraints") or []:
        if constraint.get("btType") != "BTMSketchConstraint-2":
            raise ValidationError("sketch constraints must be BTMSketchConstraint-2")
    if specs is None or bt == "BTMSketch-151":
        return
    spec = specs.get(ftype)
    if spec is None:
        raise ValidationError(f"Onshape publishes no standard specification for {ftype!r}")
    seen = set()
    for parameter in feature.get("parameters") or []:
        pid = parameter.get("parameterId")
        if pid not in spec:
            raise ValidationError(f"{ftype} has no parameter {pid!r}; known: {sorted(spec)}")
        if pid in seen:
            raise ValidationError(f"duplicate parameter {pid!r}")
        seen.add(pid)
        options = _enum_options(spec[pid])
        if parameter.get("btType") == "BTMParameterEnum-145" and options:
            if parameter.get("value") not in options:
                raise ValidationError(f"{pid}={parameter.get('value')!r}; allowed: {options}")


def _base(document: str, workspace: str, element: str) -> str:
    return f"/api/v9/partstudios/d/{document}/w/{workspace}/e/{element}"


async def get_features(client: OnshapeClient, d: str, w: str, e: str) -> dict[str, Any]:
    return await client.get(_base(d, w, e) + "/features")


async def get_feature_specs(client: OnshapeClient, d: str, w: str, e: str) -> dict[str, Any]:
    """Published feature specifications; large and stable, so fetched once per element."""
    cache: dict[tuple[str, str, str], dict[str, Any]] = client.__dict__.setdefault("_spec_cache", {})
    if (d, w, e) not in cache:
        cache[(d, w, e)] = await client.get(_base(d, w, e) + "/featurespecs")
    return cache[(d, w, e)]


def statuses(features_doc: dict[str, Any]) -> dict[str, str]:
    states = features_doc.get("featureStates") or {}
    return {
        f["featureId"]: (states.get(f["featureId"]) or {}).get("featureStatus", "UNKNOWN")
        for f in features_doc.get("features") or []
    }


def unhealthy(features_doc: dict[str, Any]) -> list[dict[str, str]]:
    status = statuses(features_doc)
    return [
        {"featureId": f["featureId"], "name": f.get("name", ""), "status": status[f["featureId"]]}
        for f in features_doc.get("features") or []
        if status[f["featureId"]] in _BAD_STATUS and not f.get("suppressed")
    ]


def regressions(before: dict[str, Any], after: dict[str, Any], target: str) -> list[dict[str, str]]:
    """Features that are unhealthy now and were not before, plus lost features."""
    old = statuses(before)
    found = [
        item for item in unhealthy(after)
        if item["featureId"] == target or old.get(item["featureId"]) not in _BAD_STATUS
    ]
    new = statuses(after)
    found += [{"featureId": fid, "name": "", "status": "MISSING"} for fid in old if fid not in new]
    return found


def external_refs(feature: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """constraint id -> external deterministic ids, for loss detection."""
    out = {}
    for constraint in feature.get("constraints") or []:
        ids: list[str] = []
        for parameter in constraint.get("parameters") or []:
            if str(parameter.get("parameterId", "")).startswith("external"):
                for query in parameter.get("queries") or []:
                    ids.extend(query.get("deterministicIds") or [])
        if ids:
            out[constraint.get("entityId", "")] = tuple(ids)
    return out


def _find(features_doc: dict[str, Any], feature_id: str) -> Optional[dict[str, Any]]:
    return next(
        (f for f in features_doc.get("features") or [] if f.get("featureId") == feature_id), None
    )


def _wrap(feature: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    body = {"btType": "BTFeatureDefinitionCall-1406", "feature": feature}
    for key in ("serializationVersion", "sourceMicroversion", "libraryVersion"):
        if doc.get(key) is not None:
            body[key] = doc[key]
    return body


async def restore_feature(
    client: OnshapeClient, d: str, w: str, e: str, original: dict[str, Any]
) -> bool:
    """Re-post a saved feature definition; True when it is healthy again."""
    current = await get_features(client, d, w, e)
    path = f"{_base(d, w, e)}/features/featureid/{original['featureId']}"
    await client.post(path, data=_wrap(original, current))
    after = await get_features(client, d, w, e)
    return statuses(after).get(original["featureId"]) not in _BAD_STATUS


async def apply_native_feature(
    client: OnshapeClient,
    document_id: str,
    workspace_id: str,
    element_id: str,
    feature: dict[str, Any],
    *,
    feature_id: Optional[str] = None,
    dry_run: bool = False,
    keep_on_failure: bool = False,
) -> dict[str, Any]:
    """Validate, create or update one native feature, verify the studio, roll back on failure."""
    if client.policy is None:
        raise PolicyError("this tool requires a write policy (ONSHAPE_MCP_POLICY)")
    d, w, e = document_id, workspace_id, element_id
    client.policy.check_writable(d, w, e)
    hit = client.policy.mentions_protected(feature)
    if hit:
        raise PolicyError(f"write refused: feature mentions protected element {hit}")

    if not feature_id:
        # Refuse what is wrong on its face before spending any request.
        validate_feature(feature, None)

    before = await get_features(client, d, w, e)
    original = None
    if feature_id:
        original = _find(before, feature_id)
        if original is None:
            raise ValidationError(f"feature {feature_id!r} is not in element {e}")
    specs = None
    if feature.get("btType") != "BTMSketch-151":
        specs = index_specs(await get_feature_specs(client, d, w, e))
    definition = copy.deepcopy(feature)
    if feature_id:
        definition["featureId"] = feature_id
    else:
        definition.pop("featureId", None)
    validate_feature(definition, specs, original)
    if dry_run:
        return {"ok": True, "dry_run": True, "message": "definition passed validation"}

    path = _base(d, w, e) + "/features"
    if feature_id:
        path += f"/featureid/{feature_id}"
    response = await client.post(path, data=_wrap(definition, before))
    new_id = (response.get("feature") or {}).get("featureId") or feature_id or ""
    try:
        return await _check_applied(
            client, (d, w, e), definition, before, original, new_id, keep_on_failure
        )
    except Exception as exc:  # noqa: BLE001 - the change was sent; never imply otherwise
        reported = ((response.get("featureState") or {}).get("featureStatus")) or "UNKNOWN"
        return unverified(new_id, reported, original, exc)


async def _check_applied(
    client: OnshapeClient,
    ids: tuple[str, str, str],
    definition: dict[str, Any],
    before: dict[str, Any],
    original: Optional[dict[str, Any]],
    new_id: str,
    keep_on_failure: bool,
) -> dict[str, Any]:
    d, w, e = ids
    after = await get_features(client, d, w, e)
    broken = regressions(before, after, new_id)
    lost = []
    if original is not None:
        old_refs, new_refs = external_refs(original), external_refs(_find(after, new_id) or {})
        kept = {c.get("entityId") for c in definition.get("constraints") or []}
        lost = [cid for cid, ids in old_refs.items() if cid in kept and new_refs.get(cid) != ids]
    result: dict[str, Any] = {
        "ok": not broken and not lost,
        "feature_id": new_id,
        "status": statuses(after).get(new_id, "UNKNOWN"),
        "regressions": broken,
        "lost_external_references": lost,
        "unhealthy_features": unhealthy(after),
        "feature_count": len(after.get("features") or []),
    }
    if result["ok"] or keep_on_failure:
        return result
    result["notices"] = await _feature_notice(client, d, w, e, new_id)
    if original is not None:
        result["rolled_back"] = await restore_feature(client, d, w, e, original)
    elif new_id:
        await client.delete(f"{_base(d, w, e)}/features/featureid/{new_id}")
        result["rolled_back"] = _find(await get_features(client, d, w, e), new_id) is None
    return result


def unverified(
    feature_id: str,
    reported_status: str,
    original: Optional[dict[str, Any]],
    exc: BaseException,
) -> dict[str, Any]:
    """Result for a change that was sent but whose effect could not be checked."""
    return {
        "ok": False,
        "applied": True,
        "verified": False,
        "feature_id": feature_id,
        "status_reported_by_post": reported_status,
        "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        "next_step": (
            "The change was sent to Onshape and was not rolled back. Do not repeat it. "
            "When reads succeed, run verify_part_studio; restore with original_feature "
            "or Onshape version history if needed."
        ),
        "original_feature": original,
    }


async def verified_edit(
    client: OnshapeClient,
    d: str,
    w: str,
    e: str,
    feature_id: str,
    operation: Callable[[], Awaitable[Any]],
    removed_ids: Iterable[str] = (),
) -> tuple[Any, Optional[dict[str, Any]]]:
    """Run an existing edit, then check the whole studio and roll back damage.

    Without a policy this is a plain pass-through (upstream behaviour). Returns
    (operation result, report or None).
    """
    if client.policy is None:
        return await operation(), None
    client.policy.check_writable(d, w, e)
    before = await get_features(client, d, w, e)
    original = _find(before, feature_id)
    if original is None:
        raise ValidationError(f"feature {feature_id!r} is not in element {e}")
    original = copy.deepcopy(original)
    result = await operation()
    try:
        return result, await _check_edit(client, (d, w, e), feature_id, before, original, removed_ids)
    except Exception as exc:  # noqa: BLE001 - the edit was sent; report it as unverified
        return result, unverified(feature_id, "UNKNOWN", original, exc)


async def _check_edit(
    client: OnshapeClient,
    ids: tuple[str, str, str],
    feature_id: str,
    before: dict[str, Any],
    original: dict[str, Any],
    removed_ids: Iterable[str],
) -> dict[str, Any]:
    d, w, e = ids
    after = await get_features(client, d, w, e)
    broken = regressions(before, after, feature_id)
    removed = set(removed_ids)
    old_refs, new_refs = external_refs(original), external_refs(_find(after, feature_id) or {})
    lost = [
        cid for cid, ids in old_refs.items()
        if cid not in removed
        and not removed.intersection(_local_refs(original, cid))
        and new_refs.get(cid) != ids
    ]
    report: dict[str, Any] = {
        "ok": not broken and not lost,
        "regressions": broken,
        "lost_external_references": lost,
        "unhealthy_features": unhealthy(after),
    }
    if not report["ok"]:
        report["rolled_back"] = await restore_feature(client, d, w, e, original)
    return report


def _local_refs(feature: dict[str, Any], constraint_id: str) -> set[str]:
    """Entity ids a constraint refers to inside its own sketch."""
    for constraint in feature.get("constraints") or []:
        if constraint.get("entityId") == constraint_id:
            return {
                str(p.get("value", "")).split(".", 1)[0]
                for p in constraint.get("parameters") or []
                if str(p.get("parameterId", "")).startswith("local")
            }
    return set()


async def _feature_notice(client: OnshapeClient, d: str, w: str, e: str, fid: str) -> Any:
    """Onshape's own reason for a failed feature, when it can be read."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", fid or ""):
        return None
    script = (
        "function(context is Context, queries) { var s = getFeatureStatus(context, "
        f'makeId("{fid}")); return toString(s.statusEnum) ~ " " ~ toString(s.statusType); }}'
    )
    try:
        reply = await client.post(_base(d, w, e) + "/featurescript", data={"script": script})
        return (reply.get("result") or {}).get("value")
    except Exception:  # noqa: BLE001 - diagnostics only
        return None


async def verify_part_studio(client: OnshapeClient, d: str, w: str, e: str) -> dict[str, Any]:
    """Whole-studio regeneration check plus measured body count, envelope and volume."""
    doc = await get_features(client, d, w, e)
    script = (
        "function(context is Context, queries) { var solids = qAllModifiableSolidBodies(); "
        'var n = size(evaluateQuery(context, solids)); if (n == 0) { return "solids=0"; } '
        'var bb = evBox3d(context, {"topology": solids, "tight": true}); '
        'var mm = function(p) { return toString(roundToPrecision(p[0] / millimeter, 4)) ~ "," ~ '
        'toString(roundToPrecision(p[1] / millimeter, 4)) ~ "," ~ toString(roundToPrecision(p[2] / millimeter, 4)); }; '
        'return "solids=" ~ n ~ " min_mm=" ~ mm(bb.minCorner) ~ " max_mm=" ~ mm(bb.maxCorner) ~ " volume_mm3=" ~ '
        'toString(roundToPrecision(evVolume(context, {"entities": solids}) / millimeter ^ 3, 3)); }'
    )
    reply = await client.post(_base(d, w, e) + "/featurescript", data={"script": script})
    bad = unhealthy(doc)
    return {
        "ok": not bad,
        "api_requests_this_session": getattr(client, "request_count", None),
        "features": [
            {"featureId": f["featureId"], "name": f.get("name"), "type": f.get("featureType"),
             "status": statuses(doc)[f["featureId"]]}
            for f in doc.get("features") or []
        ],
        "unhealthy_features": bad,
        "geometry": (reply.get("result") or {}).get("value"),
        "microversion": doc.get("sourceMicroversion"),
    }


async def get_sketch_status(
    client: OnshapeClient, d: str, w: str, e: str, sketch_id: Optional[str] = None
) -> dict[str, Any]:
    """Definition status from the sketches endpoint, when Onshape returns one."""
    params: dict[str, Any] = {"includeGeometry": "true"}
    if sketch_id:
        params["sketchId"] = sketch_id
    reply = await client.get(_base(d, w, e) + "/sketches", params=params)
    sketches = []
    for sketch in reply.get("sketches") or []:
        found = {k: v for k, v in sketch.items() if re.search(r"status|defined|solve", k, re.I)}
        sketches.append(
            {
                "featureId": sketch.get("featureId") or sketch.get("sketchId"),
                "name": sketch.get("name") or sketch.get("sketch"),
                "status": found or "unavailable",
                "keys": sorted(sketch),
            }
        )
    return {"sketches": sketches, "response_keys": sorted(reply)}
