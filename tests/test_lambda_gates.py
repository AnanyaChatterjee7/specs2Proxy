"""The Step Functions path through both gates, with the Lambda handlers and fake task tokens."""
from conftest import make_spec
from spec2proxy.handlers import lambda_handlers as lh

DIRECTOR = "director-api-platform@example.com"


def test_gates_resume_the_state_machine_in_order(tmp_path, runner_factory, monkeypatch):
    runner = runner_factory()
    sent = []
    monkeypatch.setattr(lh, "_runner", runner)
    monkeypatch.setattr(lh, "_send_success", lambda token, out: sent.append((token, out)))
    monkeypatch.setattr(lh, "_notify", lambda *a: None)

    batch = runner.create_batch([{"spec": make_spec(tmp_path, "zeta")}])
    for r in runner.svc.store.list_apis(batch.batch_id):     # run the APIs to STAGE without opening a gate
        runner.pipeline.run_to_approval(r)
    bid = batch.batch_id

    lh.request_approval({"batch_id": bid, "taskToken": "t-sub", "gate": "subscription"})
    assert sent == []                                         # waiting for the Director
    out = lh.decide({"batch_id": bid, "approver": DIRECTOR, "approve": True})
    assert out["gate"] == "subscription"
    assert sent[-1] == ("t-sub", {"batch_id": bid, "gate": "subscription", "approved": ["zeta"]})

    lh.request_approval({"batch_id": bid, "taskToken": "t-prod", "gate": "prod"})
    lh.decide({"batch_id": bid, "approver": "owner@example.com", "approve": True})
    assert sent[-1] == ("t-prod", {"batch_id": bid, "gate": "prod", "approved": ["zeta"]})


def test_switched_off_gate_answers_at_once(tmp_path, runner_factory, config, monkeypatch):
    config.raw["approval"]["subscription"]["enabled"] = False
    runner = runner_factory()
    sent = []
    monkeypatch.setattr(lh, "_runner", runner)
    monkeypatch.setattr(lh, "_send_success", lambda token, out: sent.append((token, out)))
    batch = runner.create_batch([{"spec": make_spec(tmp_path, "zeta")}])
    for r in runner.svc.store.list_apis(batch.batch_id):
        runner.pipeline.run_to_approval(r)
    lh.request_approval({"batch_id": batch.batch_id, "taskToken": "t", "gate": "subscription"})
    assert sent[0][1]["approved"] == ["zeta"] and sent[0][1]["nothing_to_approve"]
