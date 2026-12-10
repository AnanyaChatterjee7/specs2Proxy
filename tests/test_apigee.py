"""Apigee -> OAS: bundle parsing, draft generation, trace schemas, existing-spec drift, CLI."""
import copy
import io
import zipfile
from pathlib import Path

import pytest
import yaml

from spec2proxy.apigee.bundle import parse_bundle, parse_condition
from spec2proxy.apigee.importer import apply_enrichment, import_proxy, write_outputs
from spec2proxy.apigee.mgmt import LocalApigee
from spec2proxy.apigee.to_oas import build_draft, derive_operation_id, to_template
from spec2proxy.apigee.traces import infer_schema, load_samples
from spec2proxy.claude.client import OfflineClaude
from spec2proxy.gateway.deck_gen import generate_deck
from spec2proxy.spec.checks import has_errors
from spec2proxy.spec.manifest import build_manifest

ROOT = Path(__file__).resolve().parents[1]
APIGEE = ROOT / "samples" / "apigee"
BUNDLE_DIR = APIGEE / "payments-v1"


def zip_bundle(folder: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in folder.rglob("*.xml"):
            z.write(f, f.relative_to(folder).as_posix())
    return buf.getvalue()


@pytest.fixture
def samples():
    return load_samples(APIGEE / "payments-v1.traces.json")


def ops(spec):
    return {f"{m.upper()} {p}": o for p, item in spec["paths"].items() for m, o in item.items()}


# ---------------------------------------------------------------- bundle parsing

def test_zip_and_folder_parse_the_same():
    a, b = parse_bundle(BUNDLE_DIR), parse_bundle(zip_bundle(BUNDLE_DIR))
    assert a.name == b.name == "payments-v1" and a.revision == "7"
    assert [f.name for f in a.proxies[0].flows] == [f.name for f in b.proxies[0].flows]
    assert a.proxies[0].base_path == "/payments/v1"
    assert a.targets["payments-backend"].url == "https://payments.internal.example.com/api"
    assert a.policies["OAuth-VerifyRead"].settings["scopes"] == ["payments.read"]
    assert a.policies["JWT-VerifyRefund"].settings["scopes"] == ["payments.write", "payments.refund"]
    assert a.policies["Quota-PerClient"].settings["count"] == 1000
    assert not a.policies["RC-PaymentsList"].enabled


@pytest.mark.parametrize("cond,expected", [
    ('(proxy.pathsuffix MatchesPath "/orders/*") and (request.verb = "GET")', ("GET", "/orders/*", "MatchesPath", None)),
    ('request.verb = "DELETE" and proxy.pathsuffix = "/orders"', ("DELETE", "/orders", "equals", None)),
    ('(proxy.pathsuffix ~/ "/a/*/b") and (request.verb == "put")', ("PUT", "/a/*/b", "MatchesPath", None)),
])
def test_conditions(cond, expected):
    assert parse_condition(cond) == expected


def test_conditions_that_need_a_person():
    assert "OR" in parse_condition('(proxy.pathsuffix MatchesPath "/a") or (request.verb = "GET")')[3]
    assert "JavaRegex" in parse_condition('(proxy.pathsuffix JavaRegex "/x/[0-9]+") and (request.verb = "GET")')[3]
    assert "request.verb" in parse_condition('proxy.pathsuffix MatchesPath "/x"')[3]


def test_rejects_entity_declarations(tmp_path):
    bad = tmp_path / "apiproxy"
    (bad / "proxies").mkdir(parents=True)
    (bad / "x.xml").write_text('<?xml version="1.0"?><!DOCTYPE a [<!ENTITY e "x">]><APIProxy name="x"/>')
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_bundle(tmp_path)


# ---------------------------------------------------------------- naming

@pytest.mark.parametrize("pattern,match,expected", [
    ("/orders/*", "MatchesPath", "/orders/{orderId}"),
    ("/categories/*/items/*", "MatchesPath", "/categories/{categoryId}/items/{itemId}"),
    ("/addresses/*", "MatchesPath", "/addresses/{addressId}"),
    ("/orders/", "equals", "/orders"),
])
def test_templates(pattern, match, expected):
    assert to_template(pattern, match)[0] == expected


def test_double_wildcard_is_flagged():
    assert to_template("/files/**", "MatchesPath")[2]


@pytest.mark.parametrize("method,path,oid", [
    ("GET", "/orders", "listOrders"), ("GET", "/orders/{orderId}", "getOrder"),
    ("POST", "/orders", "createOrder"), ("DELETE", "/orders/{orderId}", "deleteOrder"),
    ("PATCH", "/orders/{orderId}", "updateOrder"),
    ("POST", "/orders/{orderId}/cancellation", "createOrderCancellation"),
])
def test_operation_ids(method, path, oid):
    assert derive_operation_id(method, path) == oid


# ---------------------------------------------------------------- traces

def test_schema_inference():
    s = infer_schema([{"id": "6f1c2a7e-3b9d-4c1e-9a55-0d2f4b8e1a10", "n": 1, "at": "2026-01-01T00:00:00Z", "opt": True},
                      {"id": "0b7e9d2c-55aa-4f3e-8c11-9e2d7a6b4c33", "n": 2, "at": "2026-01-02T00:00:00Z"}])
    assert s["required"] == ["at", "id", "n"]
    assert s["properties"]["id"]["format"] == "uuid" and s["properties"]["at"]["format"] == "date-time"
    assert s["properties"]["n"]["type"] == "integer" and s["properties"]["opt"]["type"] == "boolean"
    assert infer_schema(["A", "B", "A", "B"])["enum"] == ["A", "B"]


# ---------------------------------------------------------------- draft

def test_draft_from_bundle(config, samples):
    draft = build_draft(parse_bundle(BUNDLE_DIR), samples)
    spec, o = draft.spec, ops(draft.spec)
    assert spec["servers"][0]["url"] == "https://api.example.com/payments/v1"
    assert spec["info"]["x-api-id"] == "payments" and spec["info"]["version"] == "1.0.0"
    assert set(o) == {"GET /payments", "POST /payments", "GET /payments/{paymentId}",
                      "POST /payments/{paymentId}/refunds", "GET /health"}
    # flow names become operationIds when usable; generic ones are derived and flagged
    assert o["GET /payments/{paymentId}"]["operationId"] == "getPayment"
    assert o["POST /payments/{paymentId}/refunds"]["operationId"] == "createPaymentRefund"
    # security and scopes from OAuthV2 / VerifyJWT
    assert o["GET /payments"]["security"] == [{"prupass": ["payments.read"]}]
    assert o["POST /payments/{paymentId}/refunds"]["security"] == [{"prupass": ["payments.write", "payments.refund"]}]
    # unauthenticated route is protected by default and flagged
    assert o["GET /health"]["security"] == [{"prupass": ["payments.access"]}]
    assert any(g.location == "GET /health" and g.field == "security" for g in draft.guesses)
    # flows that cannot be converted are listed, not dropped silently
    assert {u["flow"] for u in draft.unmapped_flows} == {"AdminReports", "LegacyLookup"}
    # backends kept for the gateway track
    assert spec["x-apigee"]["targets"][0]["url"] == "https://payments.internal.example.com/api"


def test_schemas_from_traces(samples):
    spec = build_draft(parse_bundle(BUNDLE_DIR), samples).spec
    o, schemas = ops(spec), spec["components"]["schemas"]
    get = o["GET /payments/{paymentId}"]
    assert get["parameters"][0]["schema"]["format"] == "uuid"
    resp = schemas["GetPaymentResponse"]
    assert set(resp["required"]) == {"id", "amount", "currency", "status", "createdAt"}   # card only in one sample
    assert schemas["CreatePaymentRequest"]["properties"]["customerEmail"]["format"] == "email"
    assert "201" in o["POST /payments"]["responses"]
    assert {p["name"] for p in o["GET /payments"]["parameters"]} == {"status", "limit"}
    # no trace for refunds: placeholder schema, flagged
    assert schemas["CreatePaymentRefundRequest"] == {"type": "object"}


def test_policy_notes_map_to_kong(samples):
    o = ops(build_draft(parse_bundle(BUNDLE_DIR), samples).spec)
    notes = {n["name"]: n for n in o["POST /payments"]["x-apigee-policies"]}
    assert notes["SA-SpikeArrest"]["kong"] == {"plugin": "rate-limiting", "config": {"second": 30, "policy": "local"}}
    assert notes["Quota-PerClient"]["kong"]["config"]["minute"] == 1000
    assert notes["AM-AddCorrelationId"]["kong"]["plugin"] == "response-transformer"
    assert notes["AM-SetBackendAuth"]["kong"]["config"]["remove"]["headers"] == ["Authorization"]
    get = {n["name"]: n for n in o["GET /payments/{paymentId}"]["x-apigee-policies"]}
    assert get["JS-MaskCardNumber"]["kong"] is None and "custom code" in get["JS-MaskCardNumber"]["note"]
    lst = {n["name"]: n for n in o["GET /payments"]["x-apigee-policies"]}
    assert lst["RC-PaymentsList"]["kong"] is None       # disabled in Apigee


def test_draft_passes_checks_once_owner_is_set_and_feeds_the_pipeline(config, samples, tmp_path):
    src = LocalApigee(APIGEE)
    from spec2proxy.apigee.importer import draft_options

    res = import_proxy("payments-v1", src, config, OfflineClaude(), samples,
                       options=draft_options(config, api_owner="payments-owner@example.com"))
    assert res.source == "apigee-bundle" and not has_errors(res.findings), [f.to_dict() for f in res.findings]
    # Without an owner the COE-002 check stops it, as intended.
    res2 = import_proxy("payments-v1", src, config, None, samples)
    assert any(f.rule == "COE-002" for f in res2.findings)
    # The draft goes straight into the existing manifest and decK steps.
    deck = generate_deck(build_manifest(res.spec, config), config)
    assert deck["services"][0]["routes"]
    spec_path, report_path = write_outputs(res, tmp_path)
    text = spec_path.read_text()
    assert "&id" not in text and yaml.safe_load(text)["info"]["x-api-id"] == "payments"
    report = report_path.read_text()
    assert "What was guessed" in report and "AdminReports" in report and "rate-limiting" in report


def test_existing_spec_is_used_and_checked_for_drift(config, tmp_path):
    folder = tmp_path / "apigee"
    folder.mkdir()
    (folder / "payments-v1.zip").write_bytes(zip_bundle(BUNDLE_DIR))
    spec = build_draft(parse_bundle(BUNDLE_DIR)).spec
    spec = copy.deepcopy(spec)
    del spec["paths"]["/health"]                                      # proxy serves it, spec lacks it
    spec["paths"]["/payments/{id}/capture"] = {"post": {"operationId": "capturePayment"}}   # spec only
    for k in ("x-apigee", "x-spec2proxy-draft"):
        spec.pop(k)
    (folder / "payments-v1.spec.yaml").write_text(yaml.safe_dump(spec))
    res = import_proxy("payments-v1", LocalApigee(folder), config)
    assert res.source == "local:payments-v1.spec.yaml" and not res.guesses
    kinds = {(d["kind"], d["detail"].split(" is ")[0]) for d in res.drift}
    assert ("missing_in_spec", "GET /health") in kinds
    assert ("missing_in_proxy", "POST /payments/{}/capture") in kinds
    # --ignore-existing reverse-engineers anyway
    assert import_proxy("payments-v1", LocalApigee(folder), config, prefer_existing=False).source == "apigee-bundle"


def test_claude_can_only_change_text(samples):
    spec = build_draft(parse_bundle(BUNDLE_DIR), samples).spec
    before = copy.deepcopy(spec)
    guesses, notes = apply_enrichment(spec, {
        "operations": {"GET /payments/{paymentId}": {"summary": "Get one payment", "operationId": "hacked",
                                                     "security": []},
                       "GET /nope": {"summary": "ignored"}},
        "scopes": {"payments.read": "Read payments", "unknown.scope": "ignored"},
        "schemas": {"GetPaymentResponse": "A payment"},
        "notes": ["GET /health looks public"],
    })
    o = ops(spec)
    assert o["GET /payments/{paymentId}"]["summary"] == "Get one payment"
    assert o["GET /payments/{paymentId}"]["operationId"] == "getPayment"
    assert o["GET /payments/{paymentId}"]["security"] == ops(before)["GET /payments/{paymentId}"]["security"]
    scopes = spec["components"]["securitySchemes"]["prupass"]["flows"]["clientCredentials"]["scopes"]
    assert scopes["payments.read"] == "Read payments" and "unknown.scope" not in scopes
    assert set(spec["paths"]) == set(before["paths"])
    assert all(g.source == "claude" for g in guesses) and len(guesses) == 3 and notes == ["GET /health looks public"]


def test_cli_import(tmp_path, capsys):
    from spec2proxy.cli import main

    rc = main(["apigee", "import", "payments-v1", "--bundle", str(BUNDLE_DIR),
               "--traces", str(APIGEE / "payments-v1.traces.json"), "--owner", "o@example.com",
               "--out", str(tmp_path), "--no-claude"])
    assert rc == 0
    assert (tmp_path / "payments.yaml").exists() and (tmp_path / "payments.review.md").exists()
    assert "spec checks: 0 error(s)" in capsys.readouterr().out
