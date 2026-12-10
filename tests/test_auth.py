import base64
import json

from spec2proxy.auth.issuers import resolve_issuer
from spec2proxy.auth.token_helper import TokenHelper


class FakeSecrets:
    def get(self, secret_id):
        return json.dumps({"client_id": "test-client", "client_secret": "s3cret"})


def fake_jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


def test_entra_client_credentials_request(config):
    url, form = TokenHelper(config, FakeSecrets()).token_request("stage", ["orders.read", "orders.write"])
    tenant = config.prupass["issuers"]["entra"]["tenant_id"]
    assert url == f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    assert form["grant_type"] == "client_credentials"
    assert form["scope"] == "api://prupass-apis/.default"


def test_forgerock_request_uses_route_scopes(config):
    url, form = TokenHelper(config, FakeSecrets()).token_request("dev", ["orders.read"])
    assert "forgerock.dev" in url and form["scope"] == "orders.read"


def test_entra_v1_issuer(config):
    config.raw["environments"][2]["issuer_settings"] = {"token_version": 1}
    iss = resolve_issuer(config, "stage")
    assert iss.issuer.startswith("https://sts.windows.net/")
    assert iss.audience == "api://prupass-apis"


def test_entra_token_claims_check(config):
    helper = TokenHelper(config, FakeSecrets())
    iss = resolve_issuer(config, "prod")
    good = fake_jwt({"iss": iss.issuer, "aud": iss.audience, "roles": ["orders.read", "orders.write"]})
    assert helper.check_token("prod", good, ["orders.read"]) == []
    bad = fake_jwt({"iss": iss.issuer, "aud": iss.audience, "roles": ["orders.read"]})
    assert any("orders.write" in p for p in helper.check_token("prod", bad, ["orders.write"]))
