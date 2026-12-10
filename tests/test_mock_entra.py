"""Mock Entra issuer: discovery, JWKS, client-credentials tokens, and the config switch."""
import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

pytest.importorskip("cryptography")

from spec2proxy.auth.issuers import resolve_issuer  # noqa: E402
from spec2proxy.auth.mock_entra import MockEntraIssuer, MockEntraSettings, serve, verify  # noqa: E402
from spec2proxy.auth.token_helper import TokenHelper, jwt_claims  # noqa: E402
from spec2proxy.gateway.deck_gen import env_values  # noqa: E402
from spec2proxy.spec.manifest import build_manifest  # noqa: E402

CLIENTS = {
    "spec2proxy-test-client": {"client_secret": "mock-secret", "roles": ["orders.read", "orders.write"]},
    "readonly-client": {"client_secret": "ro-secret", "roles": ["orders.read"]},
}


class Secrets:
    def __init__(self, client_id="spec2proxy-test-client", secret="mock-secret"):
        self.value = json.dumps({"client_id": client_id, "client_secret": secret})

    def get(self, secret_id):
        return self.value


@pytest.fixture(scope="module")
def issuer_and_url(tmp_path_factory):
    from pathlib import Path

    from spec2proxy.config import load_config

    cfg = load_config(Path(__file__).resolve().parents[1] / "config" / "spec2proxy.yaml")
    block = cfg.prupass["issuers"]["entra-mock"]
    issuer = MockEntraIssuer(MockEntraSettings.from_issuer_config(block, CLIENTS),
                             key_file=tmp_path_factory.mktemp("k") / "key.pem")
    server = serve(issuer, "127.0.0.1", 0, background=True)
    yield issuer, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def mock_config(config, issuer_and_url):
    """The repo config with entra-mock pointed at the running test server."""
    config.raw["prupass"]["issuers"]["entra-mock"]["authority"] = issuer_and_url[1]
    return config


def get_json(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


def post_form(url, form, headers=None):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_config_switch_points_stage_at_mock(mock_config, issuer_and_url):
    iss = resolve_issuer(mock_config, "stage")
    real = resolve_issuer(mock_config, "prod")
    assert iss.mock and not real.mock
    # Same expected claims as real Entra; only the host serving discovery/token differs.
    assert iss.issuer == real.issuer and iss.audience == real.audience and iss.scopes_claim == real.scopes_claim
    assert iss.discovery.startswith(issuer_and_url[1]) and real.discovery.startswith("https://login.microsoftonline.com/")
    assert iss.token_url.startswith(issuer_and_url[1])


def test_switching_to_real_entra_is_config_only(mock_config):
    mock_config.raw["environments"][2]["issuer"] = "entra"
    mock_config.environments[2].issuer = "entra"
    iss = resolve_issuer(mock_config, "stage")
    assert not iss.mock and iss.token_url.startswith("https://login.microsoftonline.com/")


def test_mock_issuer_refused_in_prod(mock_config):
    mock_config.environments[3].issuer = "entra-mock"
    with pytest.raises(ValueError, match="may not use a mock"):
        resolve_issuer(mock_config, "prod")


def test_discovery_and_jwks(mock_config, issuer_and_url):
    issuer, _ = issuer_and_url
    iss = resolve_issuer(mock_config, "stage")
    doc = get_json(iss.discovery)
    assert doc["issuer"] == iss.issuer                    # real Entra form
    assert doc["token_endpoint"] == iss.token_url
    jwks = get_json(doc["jwks_uri"])
    assert jwks["keys"][0]["kid"] == issuer.kid and jwks["keys"][0]["kty"] == "RSA"
    assert "d" not in jwks["keys"][0]                     # never publish the private part


def test_token_helper_gets_entra_shaped_token(mock_config):
    helper = TokenHelper(mock_config, Secrets())
    token = helper.get("stage", ["orders.read", "orders.write"])
    iss = resolve_issuer(mock_config, "stage")
    claims = verify(token, get_json(get_json(iss.discovery)["jwks_uri"]))   # real RS256 check
    tenant = mock_config.prupass["issuers"]["entra-mock"]["tenant_id"]
    assert claims["iss"] == f"https://login.microsoftonline.com/{tenant}/v2.0"
    assert claims["aud"] == mock_config.prupass["issuers"]["entra-mock"]["api_client_id"]
    assert claims["tid"] == tenant and claims["azp"] == "spec2proxy-test-client" and claims["ver"] == "2.0"
    assert claims["roles"] == ["orders.read", "orders.write"] and claims["sub"] == claims["oid"]
    assert claims["nbf"] <= time.time() < claims["exp"]
    assert helper.check_token("stage", token, ["orders.read", "orders.write"]) == []
    assert helper.get("stage", ["orders.write", "orders.read"]) == token    # cached


def test_missing_role_is_reported(mock_config):
    helper = TokenHelper(mock_config, Secrets("readonly-client", "ro-secret"))
    token = helper.get("stage", ["orders.write"])
    problems = helper.check_token("stage", token, ["orders.write"])
    assert any("orders.write" in p and "roles" in p for p in problems)


def test_tampered_or_foreign_tokens_fail_signature(issuer_and_url, tmp_path):
    issuer, url = issuer_and_url
    jwks = get_json(f"{url}/{issuer.settings.tenant_id}/discovery/v2.0/keys")
    token = issuer.mint("spec2proxy-test-client", ["orders.read"])
    h, p, s = token.split(".")
    forged = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    forged["roles"] = ["orders.read", "orders.admin"]
    p2 = base64.urlsafe_b64encode(json.dumps(forged).encode()).decode().rstrip("=")
    with pytest.raises(Exception):
        verify(f"{h}.{p2}.{s}", jwks)
    other = MockEntraIssuer(issuer.settings)               # different key pair, different kid
    with pytest.raises(ValueError):
        verify(other.mint("spec2proxy-test-client", ["orders.read"]), jwks)


def test_token_endpoint_errors_match_entra(mock_config):
    url = resolve_issuer(mock_config, "stage").token_url
    scope = "api://prupass-apis/.default"
    ok = {"grant_type": "client_credentials", "client_id": "spec2proxy-test-client",
          "client_secret": "mock-secret", "scope": scope}
    status, body = post_form(url, dict(ok, client_secret="wrong"))
    assert status == 401 and body["error"] == "invalid_client" and "AADSTS7000215" in body["error_description"]
    status, body = post_form(url, dict(ok, client_id="nobody"))
    assert status == 400 and body["error"] == "unauthorized_client"
    status, body = post_form(url, dict(ok, scope="orders.read"))
    assert status == 400 and body["error"] == "invalid_scope"
    status, body = post_form(url, dict(ok, grant_type="password"))
    assert status == 400 and body["error"] == "unsupported_grant_type"
    basic = base64.b64encode(b"spec2proxy-test-client:mock-secret").decode()
    status, body = post_form(url, {"grant_type": "client_credentials", "scope": scope},
                             {"Authorization": f"Basic {basic}"})
    assert status == 200 and body["token_type"] == "Bearer" and body["expires_in"] > 0


def test_v1_tokens(issuer_and_url):
    issuer, _ = issuer_and_url
    s = issuer.settings
    v1 = MockEntraIssuer(MockEntraSettings(s.tenant_id, s.api_app_id_uri, s.api_client_id, token_version=1,
                                           clients=s.clients))
    claims = jwt_claims(v1.mint("spec2proxy-test-client", ["orders.read"]))
    assert claims["iss"] == f"https://sts.windows.net/{s.tenant_id}/"
    assert claims["aud"] == "api://prupass-apis" and claims["appid"] == "spec2proxy-test-client"


def test_key_persists_across_restarts(issuer_and_url, tmp_path):
    issuer, _ = issuer_and_url
    key = tmp_path / "key.pem"
    a = MockEntraIssuer(issuer.settings, key_file=key)
    b = MockEntraIssuer(issuer.settings, key_file=key)
    assert a.kid == b.kid
    verify(a.mint("spec2proxy-test-client", []), b.jwks())


def test_kong_env_values_use_mock_discovery(mock_config, orders_spec, issuer_and_url):
    m = build_manifest(orders_spec, mock_config)
    stage = env_values(m, mock_config, "stage")
    prefix = "DECK_ORDERS"
    assert stage[f"{prefix}_PRUPASS_ISSUER"] == resolve_issuer(mock_config, "stage").discovery
    assert stage[f"{prefix}_PRUPASS_ISSUER"].startswith(issuer_and_url[1])
    assert stage[f"{prefix}_PRUPASS_ISS"].startswith("https://login.microsoftonline.com/")
    assert stage[f"{prefix}_PRUPASS_SCOPES_CLAIM"] == "roles"


def test_cli_mint(capsys):
    from spec2proxy.cli import main

    assert main(["mock-entra", "--mint", "spec2proxy-test-client", "--key-file", ""]) == 0
    claims = jwt_claims(capsys.readouterr().out.strip())
    assert "orders.write" in claims["roles"] and claims["azp"] == "spec2proxy-test-client"
