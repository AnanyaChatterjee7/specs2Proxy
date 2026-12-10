"""Kong OSS profile: jwt + spec2proxy-claims config, JWKS sync, 403 smoke checks, upstream
stand-in, and the deployer's issuer key sync. The real-gateway proof is infra/kong-local/e2e.sh."""
import json
import stat
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import jsonschema
import pytest
import yaml

from spec2proxy.auth.jwks_sync import build_issuer_keys, jwk_to_pem, usable_keys
from spec2proxy.auth.mock_entra import MockEntraIssuer, MockEntraSettings
from spec2proxy.config import load_config
from spec2proxy.contract.contract_tests import _to_jsonschema, live_contract
from spec2proxy.deploy import mock_upstream
from spec2proxy.deploy.deployer import DeckDeployer
from spec2proxy.gateway.deck_gen import generate_deck
from spec2proxy.gateway.policy_gates import check_policies
from spec2proxy.spec.manifest import build_manifest

ROOT = Path(__file__).resolve().parents[1]
OSS = ROOT / "config" / "spec2proxy.kong-oss-local.yaml"


@pytest.fixture
def oss():
    return load_config(OSS)


@pytest.fixture(scope="module")
def issuer():
    s = MockEntraSettings(tenant_id="00000000-0000-0000-0000-000000000000", api_app_id_uri="api://prupass-apis",
                          api_client_id="11111111-1111-1111-1111-111111111111")
    return MockEntraIssuer(s)


def fake_fetch(issuer, extra_keys=()):
    def fetch(url):
        if url.endswith("openid-configuration"):
            return issuer.discovery("http://localhost:8765")
        return {"keys": issuer.jwks()["keys"] + list(extra_keys)}
    return fetch


def test_profile_extends_base_config(oss):
    assert oss.kong["auth_plugin"] == "jwt" and oss.kong["mode"] == "oss"
    assert oss.batch["parallelism"] == 10                       # inherited
    assert oss.env("stage").kong_addr == "http://127.0.0.1:8201"
    assert oss.raw_env("stage")["negative_test_client_secret"]


def test_oss_deck_uses_jwt_by_kid_plus_claims_plugin(oss, orders_spec):
    m = build_manifest(orders_spec, oss)
    deck = generate_deck(m, oss)
    assert check_policies(deck, m, oss) == []
    for route in deck["services"][0]["routes"]:
        names = [p["name"] for p in route["plugins"]]
        assert names == ["jwt", "spec2proxy-claims"]
        jwt, claims = route["plugins"]
        assert jwt["config"]["key_claim_name"] == "kid"
        assert jwt["config"]["uri_param_names"] == []
        assert claims["config"]["allowed_issuers"][0].startswith("${{ env ")
        assert claims["config"]["required_roles"] in (["orders.read"], ["orders.write"])


def test_oss_policy_gates_catch_tampering(oss, orders_spec):
    m = build_manifest(orders_spec, oss)
    deck = generate_deck(m, oss)
    r0, r1 = deck["services"][0]["routes"][:2]
    r0["plugins"][1]["config"]["required_roles"] = []
    r0["plugins"][0]["config"]["key_claim_name"] = "iss"
    r1["plugins"] = [r1["plugins"][0]]  # claims plugin dropped
    errors = check_policies(deck, m, oss)
    assert any("scopes" in e for e in errors)
    assert any("by kid" in e for e in errors)
    assert any("spec2proxy-claims missing" in e or "missing required plugins" in e for e in errors)


def test_jwks_sync_writes_one_rs256_secret_per_kid(oss, issuer):
    enc_key = dict(issuer.jwks()["keys"][0], kid="enc-key", use="enc")
    res = build_issuer_keys(oss, "stage", fetch=fake_fetch(issuer, [enc_key, {"kty": "EC", "kid": "ec"}]))
    assert res.kids == [issuer.kid]
    consumer = res.deck["consumers"][0]
    assert consumer["username"] == "prupass-entra-mock"
    assert res.deck["_info"]["select_tags"] == ["spec2proxy-issuer:entra-mock"]
    secret = consumer["jwt_secrets"][0]
    assert secret["algorithm"] == "RS256" and secret["key"] == issuer.kid
    assert secret["rsa_public_key"].startswith("-----BEGIN PUBLIC KEY-----")
    assert secret["rsa_public_key"] == jwk_to_pem(issuer.jwks()["keys"][0])


def test_jwks_sync_refuses_empty_key_set(oss, issuer):
    def fetch(url):
        return issuer.discovery("http://x") if url.endswith("configuration") else {"keys": []}
    with pytest.raises(ValueError, match="refusing"):
        build_issuer_keys(oss, "stage", fetch=fetch)
    assert usable_keys({"keys": [{"kty": "RSA", "n": "x", "e": "AQAB"}]}) == []  # no kid


def _fake_gateway(required="orders.read"):
    """Answers like Kong with jwt + spec2proxy-claims: 401 / 403 / 200."""
    def http(method, url, headers, body):
        auth = headers.get("Authorization", "")
        if not auth:
            return 401, b'{"message":"Unauthorized"}'
        if auth == "Bearer norole":
            return 403, b'{"code":"FORBIDDEN","message":"no"}'
        if "/orders/" in url.split("/v1", 1)[1]:
            return 200, json.dumps({"id": "3fa85f64-5717-4562-b3fc-2c963f66afa6", "status": "PLACED", "items": []}).encode()
        return 200, json.dumps({"items": []}).encode()
    return http


def test_live_contract_checks_403_for_tokens_without_roles(orders_spec):
    ok = live_contract(orders_spec, "https://gw", "good", http=_fake_gateway(), forbidden_token="norole")
    assert [e for e in ok if "403" in e] == []

    def no_role_check(method, url, headers, body):
        return (200, b"{}") if headers.get("Authorization") == "Bearer norole" else _fake_gateway()(method, url, headers, body)
    bad = live_contract(orders_spec, "https://gw", "good", http=no_role_check, forbidden_token="norole")
    assert any("expected 403" in e for e in bad)


def test_mock_upstream_serves_spec_valid_bodies(orders_spec):
    routes = mock_upstream.load_routes([ROOT / "samples" / "specs" / "orders.yaml"])
    server = mock_upstream.serve(routes, port=0, background=True)
    try:
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/orders/orders/v1/orders/3fa85f64-5717-4562-b3fc-2c963f66afa6"
        with urllib.request.urlopen(url) as r:
            body = json.loads(r.read())
        schema = orders_spec["components"]["schemas"]["Order"]
        jsonschema.validate(body, _to_jsonschema(orders_spec, schema))
        req = urllib.request.Request(url + "/cancellation", method="POST")
        with urllib.request.urlopen(req) as r:
            assert r.status == 202
    finally:
        server.shutdown()


def test_deployer_syncs_issuer_keys_once_for_parallel_deploys(tmp_path, oss, issuer, orders_spec, monkeypatch):
    log = tmp_path / "deck.log"
    deck = tmp_path / "deck"
    deck.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
    deck.chmod(deck.stat().st_mode | stat.S_IEXEC)
    oss.raw["kong"]["deck_bin"] = str(deck)
    d = DeckDeployer(oss, tmp_path, fetch=fake_fetch(issuer))
    m = build_manifest(orders_spec, oss)
    deck_file = tmp_path / "orders.yaml"
    deck_file.write_text(yaml.safe_dump(generate_deck(m, oss)))
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: d.deploy(m, str(deck_file), "stage"), range(4)))
    calls = log.read_text().splitlines()
    key_syncs = [c for c in calls if "spec2proxy-issuer:entra-mock" in c and c.startswith("gateway sync")]
    api_syncs = [c for c in calls if "spec2proxy-api:orders" in c and c.startswith("gateway sync")]
    assert len(key_syncs) == 1 and len(api_syncs) == 4
    assert all("--kong-addr http://127.0.0.1:8201" in c for c in calls if c.startswith("gateway "))
    assert results[0]["issuer_kids"] == [issuer.kid]
