import threading
import time

import pytest

from conftest import make_spec
from spec2proxy.deploy.deployer import DryRunDeployer, DryRunSmoke
from spec2proxy.models import ApiStatus, BatchStatus, Step
from spec2proxy.orchestrator.batch import BatchTooLarge
from spec2proxy.provider.agent import DryRunAgent
from spec2proxy.provider.quality import GateResult


def items(tmp_path, n, prefix="api", owner="owner@example.com"):
    return [{"spec": make_spec(tmp_path, f"{prefix}{i:03d}", owner)} for i in range(n)]


def statuses(runner, batch_id):
    return {r.api_id: r.status for r in runner.svc.store.list_apis(batch_id)}


def test_batch_limit_and_split(tmp_path, runner_factory):
    runner = runner_factory()
    with pytest.raises(BatchTooLarge):
        runner.create_batch(items(tmp_path, 51))
    batches = runner.create_batches(items(tmp_path, 120, prefix="x"))
    assert [len(b.api_ids) for b in batches] == [50, 50, 20]


class SlowAgent(DryRunAgent):
    def run(self, api_id, brief, attempt):
        time.sleep(0.05)
        return super().run(api_id, brief, attempt)


def test_whole_batch_in_parallel_and_all_ready(tmp_path, runner_factory):
    runner = runner_factory(agent=SlowAgent(tmp_path / "agent"))
    batch = runner.create_batch(items(tmp_path, 25))
    batch = runner.run(batch.batch_id)
    assert runner.max_observed_parallel == 25
    assert set(statuses(runner, batch.batch_id).values()) == {ApiStatus.READY_FOR_APPROVAL}
    assert batch.status == BatchStatus.AWAITING_APPROVAL
    assert len(batch.approvals) == 1 and len(batch.approvals[0]["api_ids"]) == 25  # one approval per batch


def test_failed_api_does_not_block_batch_and_retries_from_failed_step(tmp_path, runner_factory, config):
    deployer = DryRunDeployer(config, fail_envs={("api003", "qa")})
    runner = runner_factory(deployer=deployer)
    batch = runner.create_batch(items(tmp_path, 6))
    runner.run(batch.batch_id)

    st = statuses(runner, batch.batch_id)
    assert st["api003"] == ApiStatus.FAILED
    assert sum(s == ApiStatus.READY_FOR_APPROVAL for s in st.values()) == 5
    failed = runner.svc.store.get_api(batch.batch_id, "api003")
    assert failed.failed_step == Step.DEPLOY_QA.value
    assert failed.is_done(Step.DEPLOY_DEV)

    deployer.fail_envs.clear()   # environment fixed
    batch = runner.retry(batch.batch_id, "api003")
    r = runner.svc.store.get_api(batch.batch_id, "api003")
    assert r.status == ApiStatus.READY_FOR_APPROVAL
    assert r.attempts[Step.SPEC_CHECKS.value] == 1          # not re-run
    assert r.attempts[Step.DEPLOY_DEV.value] == 1           # not re-run
    assert r.attempts[Step.DEPLOY_QA.value] == 2            # resumed here
    # follow-up approval covers only the retried API
    assert [a["api_ids"] for a in batch.approvals] == [
        [f"api{i:03d}" for i in range(6) if i != 3], ["api003"]]


class FlakyGates:
    def __init__(self, fail_times):
        self.fail_times = dict(fail_times)
        self.lock = threading.Lock()

    def run(self, api_id, pr):
        with self.lock:
            left = self.fail_times.get(api_id, 0)
            if left:
                self.fail_times[api_id] = left - 1
                return [GateResult("build-and-unit-tests", False, "OrderServiceTest > cancel FAILED")]
        return [GateResult("build-and-unit-tests", True, "ok")]


def test_claude_fix_retries_max_two(tmp_path, runner_factory):
    gates = FlakyGates({"api000": 2, "api001": 3})
    runner = runner_factory(gates=gates)
    batch = runner.create_batch(items(tmp_path, 3))
    runner.run(batch.batch_id)

    fixed = runner.svc.store.get_api(batch.batch_id, "api000")
    assert fixed.status == ApiStatus.READY_FOR_APPROVAL
    assert fixed.outputs[Step.PROVIDER_TRACK.value]["fix_attempts"] == 2

    broken = runner.svc.store.get_api(batch.batch_id, "api001")
    assert broken.status == ApiStatus.FAILED
    assert broken.failed_step == Step.PROVIDER_TRACK.value
    assert broken.is_done(Step.GATEWAY_TRACK)               # parallel track still completed
    events = [e["event"] for e in runner.svc.store.audit_log(batch.batch_id) if e["api_id"] == "api001"]
    assert events.count("claude_fix_requested") == 2

    gates.fail_times.clear()
    runner.retry(batch.batch_id, "api001")
    r = runner.svc.store.get_api(batch.batch_id, "api001")
    assert r.status == ApiStatus.READY_FOR_APPROVAL
    assert r.attempts[Step.GATEWAY_TRACK.value] == 1         # gateway track not redone


def test_spec_rejected_then_fixed(tmp_path, runner_factory):
    runner = runner_factory()
    good = items(tmp_path, 1)
    bad = tmp_path / "specs" / "broken.yaml"
    bad.write_text((tmp_path / "specs" / "api000.yaml").read_text()
                   .replace("x-api-id: api000", "x-api-id: broken").replace("operationId: listOrders", "operationId: ListOrders"))
    batch = runner.create_batch(good + [{"spec": str(bad)}])
    runner.run(batch.batch_id)
    r = runner.svc.store.get_api(batch.batch_id, "broken")
    assert r.status == ApiStatus.SPEC_REJECTED
    assert "COE-003" in r.outputs[Step.SPEC_CHECKS.value]["explanation"]

    bad.write_text(bad.read_text().replace("operationId: ListOrders", "operationId: listOrders"))
    runner.retry(batch.batch_id, "broken")
    assert runner.svc.store.get_api(batch.batch_id, "broken").status == ApiStatus.READY_FOR_APPROVAL


def test_approval_timeout_goes_to_backup(tmp_path, runner_factory):
    now = [1_000_000.0]
    runner = runner_factory(clock=lambda: now[0])
    batch = runner.create_batch(items(tmp_path, 2))
    runner.run(batch.batch_id)

    with pytest.raises(PermissionError):
        runner.decide(batch.batch_id, "commerce-lead@example.com", True)   # backup too early
    now[0] += 25 * 3600                                                          # past the 24h deadline
    batch = runner.decide(batch.batch_id, "commerce-lead@example.com", True, "owner on leave")
    assert batch.status == BatchStatus.DONE
    assert set(statuses(runner, batch.batch_id).values()) == {ApiStatus.LIVE}
    events = [e["event"] for e in runner.svc.store.audit_log(batch.batch_id)]
    assert "approval_escalated" in events and "prod_approved" in events


def test_prod_rollback_when_smoke_fails(tmp_path, runner_factory):
    smoke = DryRunSmoke()
    runner = runner_factory(smoke=smoke)
    batch = runner.create_batch(items(tmp_path, 2))
    runner.run(batch.batch_id)
    smoke.failing.add(("api001", "prod"))
    runner.decide(batch.batch_id, "owner@example.com", True)
    st = statuses(runner, batch.batch_id)
    assert st == {"api000": ApiStatus.LIVE, "api001": ApiStatus.ROLLED_BACK}
    assert runner.svc.flags.values == {"api000": 100, "api001": 0}


def test_reject_stops_prod(tmp_path, runner_factory):
    runner = runner_factory()
    batch = runner.create_batch(items(tmp_path, 2))
    runner.run(batch.batch_id)
    runner.decide(batch.batch_id, "owner@example.com", False, "not this week")
    assert set(statuses(runner, batch.batch_id).values()) == {ApiStatus.REJECTED}
    assert runner.svc.flags.values == {}


def test_status_reports_where_each_api_was_deployed(tmp_path, runner_factory):
    runner = runner_factory()
    batch = runner.run(runner.create_batch(items(tmp_path, 1)).batch_id)
    api = runner.status(batch.batch_id)["apis"][0]
    assert set(api["gateways"]) == {"dev", "qa", "stage"}
    dev = api["gateways"]["dev"]
    assert dev["endpoints"] and dev["kong_services"] and "smoke_tests_passed" in dev


def test_gateway_summary_marks_the_aws_kong_sandbox_as_throwaway():
    from spec2proxy.config import load_config
    from spec2proxy.deploy.deployer import gateway_summary
    from spec2proxy.spec.loader import load_spec
    from spec2proxy.spec.manifest import build_manifest

    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    cfg = load_config(root / "config/spec2proxy.aws-kong.yaml")
    m = build_manifest(load_spec(root / "samples/specs/orders.yaml"), cfg)
    g = gateway_summary(cfg, m, "stage")
    assert g["gateway_url"] == "https://localhost:8643" and g["reachable_after_run"] is False
    assert "https://localhost:8643/orders/v1/orders" in {e["url"] for e in g["endpoints"]}
    assert g["kong_services"][0]["name"] == "orders"


def test_smoke_waits_while_kong_attaches_auth_plugins(monkeypatch):
    """Right after a sync Kong may serve a route before its auth plugins (200 instead of 401)."""
    from spec2proxy.config import load_config
    from spec2proxy.contract import contract_tests
    from spec2proxy.deploy import deployer
    from spec2proxy.spec.loader import load_spec
    from spec2proxy.spec.manifest import build_manifest

    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    cfg = load_config(root / "config/spec2proxy.aws-kong.yaml")
    m = {**build_manifest(load_spec(root / "samples/specs/orders.yaml"), cfg),
         "spec_path": str(root / "samples/specs/orders.yaml")}
    answers = [["GET /orders: call without token returned 200, expected 401 (PruPass not enforced)"],
               ["GET /orders: token without ['orders.read'] returned 200, expected 403 (scopes not enforced)"], []]
    monkeypatch.setattr(contract_tests, "live_contract", lambda *a, **k: answers.pop(0))
    monkeypatch.setattr(deployer.time, "sleep", lambda s: None)
    monkeypatch.setattr(contract_tests, "http_client", lambda ca=None: None)

    class Tokens:
        def get(self, env, scopes): return "t"

    assert deployer.GatewaySmoke(cfg, Tokens(), "https://x").smoke(m, "qa") == []
    assert answers == []
