"""Regression tests for the write guard, native feature tool and related fixes.

All identifiers are fictitious.
"""

import json
import math

import httpx
import pytest

from onshape_mcp.api import native_features as nf
from onshape_mcp.api.client import OnshapeClient, OnshapeCredentials
from onshape_mcp.api.entities import _classify_edge, _parse_edge_lengths
from onshape_mcp.api.external_refs import resolve_external_refs
from onshape_mcp.api.geometry_diff import _edge_length_m
from onshape_mcp.api.guard import POLICY_ENV, PolicyError, WritePolicy
from onshape_mcp.api.sketch_inspect import _summarize_entity
from onshape_mcp.api.variables import VariableManager
from onshape_mcp.builders.sketch import serialize_entity_spec
from onshape_mcp.builders.sketch_constraints import serialize, validate_entity_refs

D, W = "d" * 24, "a" * 24
OK_E, REF_E, OTHER_E = "e" * 24, "f" * 24, "c" * 24
BASE = f"/api/v9/partstudios/d/{D}/w/{W}"


def policy() -> WritePolicy:
    return WritePolicy.from_mapping(
        {
            "writable": [{"document": D, "workspace": W, "elements": [OK_E, REF_E]}],
            "create_in": [{"document": D, "workspace": W}],
            "protected": [REF_E],
        }
    )


def extrude(name="x", **extra):
    return {"btType": "BTMFeature-134", "featureType": "extrude", "name": name,
            "parameters": [], **extra}


class TestGuard:
    def test_writes_only_to_listed_elements(self):
        policy().check_request("POST", f"{BASE}/e/{OK_E}/features", {})
        policy().check_request("DELETE", f"{BASE}/e/{OK_E}/features/featureid/F1")
        with pytest.raises(PolicyError):
            policy().check_request("POST", f"{BASE}/e/{OTHER_E}/features", {})

    def test_protected_wins_over_writable(self):
        with pytest.raises(PolicyError, match="protected"):
            policy().check_request("POST", f"{BASE}/e/{REF_E}/features", {})

    def test_protected_id_in_body_is_refused(self):
        body = {"instance": {"elementId": REF_E}}
        with pytest.raises(PolicyError, match="protected"):
            policy().check_request("POST", f"{BASE}/e/{OK_E}/features", body)

    def test_evaluation_is_read_only_even_on_protected(self):
        policy().check_request("POST", f"{BASE}/e/{REF_E}/featurescript", {"script": "x"})

    @pytest.mark.parametrize(
        "method,path",
        [
            ("DELETE", f"/api/v6/documents/{D}"),
            ("POST", "/api/v10/documents"),
            ("DELETE", f"/api/v9/elements/d/{D}/w/{W}/e/{OK_E}"),
            ("POST", f"{BASE}/e/{OK_E}/translations"),
            ("POST", f"/api/v9/featurestudios/d/{D}/w/{W}/e/{OK_E}"),
        ],
    )
    def test_other_operations_refused(self, method, path):
        with pytest.raises(PolicyError):
            policy().check_request(method, path, {})

    def test_created_elements_become_writable(self):
        p = policy()
        p.check_request("POST", BASE, {"name": "n"})
        p.record_created(BASE, {"id": OTHER_E})
        p.check_request("POST", f"{BASE}/e/{OTHER_E}/features", {})

    def test_unreadable_policy_denies_all(self, monkeypatch, tmp_path):
        monkeypatch.setenv(POLICY_ENV, str(tmp_path / "missing.json"))
        p = WritePolicy.from_environment()
        with pytest.raises(PolicyError, match="invalid policy"):
            p.check_request("POST", f"{BASE}/e/{OK_E}/features", {})

    @pytest.mark.asyncio
    async def test_client_refuses_before_sending(self, monkeypatch, tmp_path):
        path = tmp_path / "policy.json"
        path.write_text(json.dumps({"protected": [REF_E]}), encoding="utf-8")
        monkeypatch.setenv(POLICY_ENV, str(path))
        sent = []
        client = OnshapeClient(OnshapeCredentials(access_key="k", secret_key="s"))
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={}))
        )
        with pytest.raises(PolicyError):
            await client.post(f"{BASE}/e/{REF_E}/features", data={})
        with pytest.raises(PolicyError):
            await client.delete(f"/api/v6/documents/{D}")
        assert sent == []


class TestValidation:
    @pytest.mark.parametrize("kind", ["importForeign", "importDerived", "myCustom", "transform"])
    def test_prohibited_feature_types(self, kind):
        with pytest.raises(nf.ValidationError):
            nf.validate_feature({**extrude(), "featureType": kind}, None)

    def test_namespace_refused(self):
        with pytest.raises(nf.ValidationError, match="namespaced"):
            nf.validate_feature(extrude(namespace="e123::m456"), None)

    def test_reference_parameter_refused(self):
        bad = extrude()
        bad["parameters"] = [{"btType": "BTMParameterReferencePartStudio-3302", "parameterId": "p"}]
        with pytest.raises(nf.ValidationError, match="not allowed"):
            nf.validate_feature(bad, None)

    def test_arbitrary_query_string_refused_but_existing_kept(self):
        odd = extrude()
        odd["parameters"] = [{"btType": "BTMParameterQueryList-148", "parameterId": "entities",
                              "queries": [{"queryString": "query=qEverything();"}]}]
        with pytest.raises(nf.ValidationError, match="allowed list"):
            nf.validate_feature(odd, None)
        nf.validate_feature(odd, None, original=odd)

    def test_safe_region_query(self):
        good = extrude()
        good["parameters"] = [{"btType": "BTMParameterQueryList-148", "parameterId": "entities",
                               "queries": [{"queryString": 'query = qSketchRegion(id + "F1", true);'}]}]
        nf.validate_feature(good, None)

    def test_parameters_checked_against_specs(self):
        specs = {"extrude": {"operationType": {"options": ["NEW"]}}}
        bad = extrude()
        bad["parameters"] = [{"btType": "BTMParameterEnum-145", "parameterId": "operationType",
                              "value": "EXPLODE"}]
        with pytest.raises(nf.ValidationError, match="allowed"):
            nf.validate_feature(bad, specs)
        bad["parameters"] = [{"btType": "BTMParameterBoolean-144", "parameterId": "nope"}]
        with pytest.raises(nf.ValidationError, match="no parameter"):
            nf.validate_feature(bad, specs)


class FakeStudio:
    """Minimal in-memory Part Studio behind the client interface."""

    def __init__(self, fail=(), break_reads_after_write=False):
        self.policy = policy()
        self.features = [{"featureId": "A", "name": "base", "featureType": "extrude"}]
        self.states = {"A": "OK"}
        self.fail = set(fail)
        self.break_reads = break_reads_after_write
        self.wrote = False
        self.deleted = []

    async def get(self, path, params=None):
        if self.break_reads and self.wrote:
            raise RuntimeError("HTTP 429")
        if path.endswith("featurespecs"):
            return {"featureSpecs": [{"featureType": "extrude", "parameters": []}]}
        return {"features": [dict(f) for f in self.features],
                "featureStates": {k: {"featureStatus": v} for k, v in self.states.items()}}

    async def post(self, path, data=None, params=None):
        if path.endswith("featurescript"):
            return {"result": {"value": "FEATURE_FAILED"}}
        self.wrote = True
        feature = dict(data["feature"])
        feature.setdefault("featureId", "N")
        self.features = [f for f in self.features if f["featureId"] != feature["featureId"]]
        self.features.append(feature)
        self.states[feature["featureId"]] = "ERROR" if feature["name"] in self.fail else "OK"
        return {"feature": feature, "featureState": {"featureStatus": "OK"}}

    async def delete(self, path, params=None):
        fid = path.rsplit("/", 1)[1]
        self.deleted.append(fid)
        self.features = [f for f in self.features if f["featureId"] != fid]
        self.states.pop(fid, None)
        return {}


@pytest.mark.asyncio
class TestApply:
    async def test_good_create(self):
        out = await nf.apply_native_feature(FakeStudio(), D, W, OK_E, extrude("good"))
        assert out["ok"] and out["feature_id"] == "N"

    async def test_failed_create_is_deleted(self):
        studio = FakeStudio(fail={"bad"})
        out = await nf.apply_native_feature(studio, D, W, OK_E, extrude("bad"))
        assert not out["ok"] and out["rolled_back"] and studio.deleted == ["N"]

    async def test_failed_update_restores_original(self):
        studio = FakeStudio(fail={"bad"})
        out = await nf.apply_native_feature(studio, D, W, OK_E, extrude("bad"), feature_id="A")
        assert out["rolled_back"] and studio.features[-1]["name"] == "base"

    async def test_read_failure_after_write_is_reported_as_applied(self):
        studio = FakeStudio(break_reads_after_write=True)
        out = await nf.apply_native_feature(studio, D, W, OK_E, extrude("x"), feature_id="A")
        assert out["applied"] and not out["verified"] and out["original_feature"]["name"] == "base"

    async def test_protected_element_refused_without_requests(self):
        studio = FakeStudio()
        with pytest.raises(PolicyError):
            await nf.apply_native_feature(studio, D, W, REF_E, extrude())
        assert not studio.wrote

    async def test_prohibited_create_sends_nothing(self):
        class Silent(FakeStudio):
            async def get(self, path, params=None):
                raise AssertionError("no request expected")

        with pytest.raises(nf.ValidationError):
            await nf.apply_native_feature(
                Silent(), D, W, OK_E, {**extrude(), "featureType": "importDerived"}
            )

    async def test_requires_policy(self):
        studio = FakeStudio()
        studio.policy = None
        with pytest.raises(PolicyError):
            await nf.apply_native_feature(studio, D, W, OK_E, extrude())

    async def test_verified_edit_rolls_back_lost_external_reference(self):
        studio = FakeStudio()
        ext = {"entityId": "org", "parameters": [
            {"parameterId": "externalFirst", "queries": [{"deterministicIds": ["IB"]}]}]}
        studio.features = [{"featureId": "A", "name": "s", "constraints": [ext]}]

        async def drops_reference():
            studio.features[0]["constraints"] = [{"entityId": "org", "parameters": []}]

        _, report = await nf.verified_edit(studio, D, W, OK_E, "A", drops_reference)
        assert not report["ok"] and report["lost_external_references"] == ["org"]
        assert studio.features[-1]["constraints"] == [ext]


class TestExternalReferences:
    def test_serialized_like_the_ui(self):
        out = serialize("COINCIDENT", entities=["ext:IB", "line.end"])
        first, second = out["parameters"]
        assert first["parameterId"] == "externalFirst"
        assert first["queries"][0]["deterministicIds"] == ["IB"]
        assert second == {**second, "parameterId": "localSecond", "value": "line.end"}

    def test_validator_accepts_external_rejects_unknown_local(self):
        validate_entity_refs(["ext:IB", "a.start"], {"a"})
        with pytest.raises(ValueError):
            validate_entity_refs(["b.start"], {"a"})

    def test_unresolved_symbol_rejected(self):
        with pytest.raises(ValueError, match="unresolved"):
            serialize("COINCIDENT", entities=["ext:plane:Top", "a"])

    @pytest.mark.asyncio
    async def test_symbols_resolved_from_studio(self):
        class Client:
            async def post(self, path, data=None):
                return {"result": {"value": "origin=IB;plane:Top=JDC;plane:Front=JCC;plane:Right=JEC"}}

        out = await resolve_external_refs(
            Client(), D, W, OK_E, [{"type": "COINCIDENT", "entities": ["ext:origin", "ext:JHK"]}]
        )
        assert out[0]["entities"] == ["ext:IB", "ext:JHK"]


class TestMeasurementFixes:
    ARC = {"id": "e", "curve": {"type": "CIRCLE", "radius": 0.003},
           "geometry": {"startPoint": {"x": 0.003, "y": 0, "z": 0},
                        "endPoint": {"x": 0, "y": 0.003, "z": 0}}}

    def test_curved_edge_never_reports_chord_as_length(self):
        edge = _classify_edge(self.ARC)
        assert edge["length"] is None
        assert edge["chord"] == pytest.approx(0.003 * math.sqrt(2))
        assert _edge_length_m(self.ARC) is None

    def test_edge_length_parser(self):
        assert _parse_edge_lengths({"result": {"value": "a:0.5;b:1.25;junk;"}}) == {"a": 0.5, "b": 1.25}

    def test_sketch_point_recognised(self):
        point = serialize_entity_spec({"type": "point", "id": "p", "at": [0, 0]})
        assert _summarize_entity(point)["kind"] == "point"

    @pytest.mark.asyncio
    async def test_variables_keep_order(self):
        posted = []

        class Client:
            async def get(self, path):
                return [{"variables": [{"name": "w", "expression": "1 mm", "type": "LENGTH"}]}]

            async def post(self, path, data=None):
                posted.append(data)
                return {}

        await VariableManager(Client()).set_variables(
            D, W, OK_E, [{"name": "h", "expression": "#w * 2"}, {"name": "w", "expression": "3 mm"}]
        )
        assert [(v["name"], v["expression"]) for v in posted[0]] == [("w", "3 mm"), ("h", "#w * 2")]
