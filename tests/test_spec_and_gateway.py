import copy

import yaml

from conftest import SAMPLES
from spec2proxy.contract.contract_tests import live_contract, static_contract
from spec2proxy.gateway.deck_gen import env_values, generate_deck, kong_path
from spec2proxy.gateway.policy_gates import check_policies
from spec2proxy.provider.codegen import generate
from spec2proxy.spec.checks import check_breaking, check_coe, check_prupass, has_errors, run_all_checks
from spec2proxy.spec.manifest import build_manifest


def load(name, folder="specs"):
    return yaml.safe_load((SAMPLES / folder / name).read_text())


def rules_of(findings, severity="error"):
    return {f.rule for f in findings if f.severity == severity}


def test_good_spec_passes(config, orders_spec):
    findings = run_all_checks(orders_spec, config, load("orders.yaml", "baselines"))
    assert not has_errors(findings), findings


def test_bad_spec_reports_coe_and_prupass(config):
    findings = run_all_checks(load("payments.yaml"), config)
    assert {"COE-001", "COE-002", "COE-003", "COE-004", "COE-005", "PRU-002", "PRU-004"} <= rules_of(findings)


def test_route_without_scopes_rejected(config, orders_spec):
    spec = copy.deepcopy(orders_spec)
    spec["paths"]["/orders"]["post"]["security"] = [{"prupass": []}]
    assert "PRU-003" in rules_of(check_prupass(spec, config))


def test_public_route_needs_explicit_extension(config, orders_spec):
    spec = copy.deepcopy(orders_spec)
    spec["paths"]["/orders"]["get"]["security"] = []
    assert "PRU-002" in rules_of(check_prupass(spec, config))
    spec["paths"]["/orders"]["get"]["x-prupass-public-approved"] = True
    assert not has_errors(check_prupass(spec, config))


def test_breaking_change_needs_new_major_version():
    old, new = load("accounts.yaml", "baselines"), load("accounts.yaml")
    findings = check_breaking(old, new)
    assert {"BRK-000", "BRK-004", "BRK-007"} <= rules_of(findings)
    bumped = copy.deepcopy(new)
    bumped["info"]["version"] = "2.0.0"
    bumped["servers"][0]["url"] = bumped["servers"][0]["url"].replace("/v1", "/v2")
    assert not has_errors(check_breaking(old, bumped))


def test_removed_operation_is_breaking(orders_spec):
    new = copy.deepcopy(orders_spec)
    del new["paths"]["/orders/{orderId}/cancellation"]
    assert "BRK-001" in rules_of(check_breaking(orders_spec, new))


def test_non_breaking_addition_is_allowed(orders_spec):
    assert not has_errors(check_breaking(load("orders.yaml", "baselines"), orders_spec))


def test_coe_duplicate_operation_id(orders_spec):
    spec = copy.deepcopy(orders_spec)
    spec["paths"]["/orders"]["post"]["operationId"] = "listOrders"
    assert "COE-010" in rules_of(check_coe(spec))


def test_manifest_lists_changes_and_scopes(config, orders_spec):
    m = build_manifest(orders_spec, config, load("orders.yaml", "baselines"))
    assert m["api_id"] == "orders"
    assert m["added"] == ["POST /orders/{orderId}/cancellation"]
    ops = {o["key"]: o for o in m["operations"]}
    assert ops["POST /orders"]["scopes"] == ["orders.write"]
    assert ops["GET /orders"]["scopes"] == ["orders.read"]
    assert m["provider_change_needed"] and m["gateway_change_needed"]


def test_kong_path_regex():
    assert kong_path("/v1/orders/{orderId}") == "~/v1/orders/(?<orderId>[^/]+)$"
    assert kong_path("/v1/orders") == "~/v1/orders$"


def test_generated_deck_passes_policy_gates(config, orders_spec):
    m = build_manifest(orders_spec, config)
    deck = generate_deck(m, config)
    assert check_policies(deck, m, config) == []
    svc = deck["services"][0]
    assert svc["url"].startswith("${{ env ")
    assert all(r["plugins"][0]["name"] == "openid-connect" for r in svc["routes"])


def test_policy_gates_catch_tampering(config, orders_spec):
    m = build_manifest(orders_spec, config)
    deck = generate_deck(m, config)
    route = deck["services"][0]["routes"][0]
    route["plugins"][0]["config"]["scopes_required"] = []
    route["plugins"].append({"name": "key-auth", "config": {}})
    deck["services"][0]["routes"].append({**route, "name": "extra", "paths": ["~/admin$"], "plugins": []})
    errors = check_policies(deck, m, config)
    assert any("scopes" in e for e in errors)
    assert any("forbidden plugin key-auth" in e for e in errors)
    assert any("not in the approved spec" in e for e in errors)


def test_env_values_differ_per_environment(config, orders_spec):
    m = build_manifest(orders_spec, config)
    dev, prod = env_values(m, config, "dev"), env_values(m, config, "prod")
    assert dev["DECK_ORDERS_UPSTREAM_URL"] != prod["DECK_ORDERS_UPSTREAM_URL"]
    assert dev["DECK_ORDERS_PRUPASS_SCOPES_CLAIM"] == "scope"      # ForgeRock
    assert prod["DECK_ORDERS_PRUPASS_SCOPES_CLAIM"] == "roles"     # Entra app-only token
    tenant = config.prupass["issuers"]["entra"]["tenant_id"]
    assert prod["DECK_ORDERS_PRUPASS_ISS"] == f"https://login.microsoftonline.com/{tenant}/v2.0"
    assert prod["DECK_ORDERS_PRUPASS_ISSUER"].endswith("/v2.0/.well-known/openid-configuration")
    assert prod["DECK_ORDERS_PRUPASS_AUDIENCE"] == config.prupass["issuers"]["entra"]["api_client_id"]


def test_static_contract(config, orders_spec, tmp_path):
    m = build_manifest(orders_spec, config)
    deck = generate_deck(m, config)
    gen = generate(orders_spec, m, "com.example.api", tmp_path)
    assert static_contract(m, deck, gen) == []
    deck["services"][0]["routes"].pop()
    assert static_contract(m, deck, gen)
    assert "public interface OrdersApi" in gen["interface"]


def test_live_contract_checks_401_and_schema(orders_spec):
    good_order = b'{"id": "3fa85f64-5717-4562-b3fc-2c963f66afa6", "status": "PLACED", "items": []}'

    def http(method, url, headers, body):
        if "Authorization" not in headers:
            return 401, b""
        if url.endswith("/orders"):
            return 200, b'{"items": []}'
        return 200, good_order

    assert live_contract(orders_spec, "https://gw", "t", http) == []

    def leaky(method, url, headers, body):
        if url.endswith("/orders"):
            return 200, b'{"items": [{"status": "UNKNOWN"}]}'
        return 200, good_order

    errors = live_contract(orders_spec, "https://gw", "t", leaky)
    assert any("PruPass not enforced" in e for e in errors)
    assert any("does not match spec" in e for e in errors)
