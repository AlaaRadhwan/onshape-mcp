"""Resolve symbolic external sketch references to ids read from the target Part Studio.

``ext:origin`` and ``ext:plane:Top|Front|Right`` are looked up per element;
``ext:<deterministicId>`` (model geometry) is passed through for Onshape to
validate when the sketch solves.
"""

from __future__ import annotations

from typing import Any

from .client import OnshapeClient

PREFIX = "ext:"
_SCRIPT = (
    "function(context is Context, queries) { "
    'var one = function(q) { return transientQueriesToStrings(evaluateQuery(context, q))[0]; }; '
    'return "origin=" ~ one(qCreatedBy(makeId("Origin"), EntityType.VERTEX)) '
    '~ ";plane:Top=" ~ one(qCreatedBy(makeId("Top"), EntityType.FACE)) '
    '~ ";plane:Front=" ~ one(qCreatedBy(makeId("Front"), EntityType.FACE)) '
    '~ ";plane:Right=" ~ one(qCreatedBy(makeId("Right"), EntityType.FACE)); }'
)
_NAMES = ("origin", "plane:Top", "plane:Front", "plane:Right")


def _refs(constraint: dict[str, Any]) -> list[str]:
    if constraint.get("entity"):
        return [constraint["entity"]]
    return list(constraint.get("entities") or [])


async def resolve_external_refs(
    client: OnshapeClient,
    document_id: str,
    workspace_id: str,
    element_id: str,
    constraints: list[Any],
) -> list[Any]:
    """Return a copy of ``constraints`` with symbolic ext: references resolved."""
    wanted = {
        ref[len(PREFIX):]
        for c in constraints if isinstance(c, dict)
        for ref in _refs(c) if isinstance(ref, str) and ref.startswith(PREFIX)
    }
    if not wanted & set(_NAMES):
        return constraints
    reply = await client.post(
        f"/api/v9/partstudios/d/{document_id}/w/{workspace_id}/e/{element_id}/featurescript",
        data={"script": _SCRIPT},
    )
    text = (reply.get("result") or {}).get("value")
    if not isinstance(text, str):
        raise ValueError("could not read Origin and plane ids from the Part Studio")
    table = dict(item.split("=", 1) for item in text.split(";"))

    def swap(ref: str) -> str:
        key = ref[len(PREFIX):] if ref.startswith(PREFIX) else None
        return PREFIX + table[key] if key in table else ref

    out = []
    for constraint in constraints:
        if isinstance(constraint, dict):
            constraint = dict(constraint)
            if constraint.get("entity"):
                constraint["entity"] = swap(constraint["entity"])
            if constraint.get("entities"):
                constraint["entities"] = [swap(r) for r in constraint["entities"]]
        out.append(constraint)
    return out
