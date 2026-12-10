import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _check(sm, path):
    names = set(sm["States"])
    assert sm["StartAt"] in names, path
    for n, s in sm["States"].items():
        targets = [s.get("Next"), s.get("Default")] + [c["Next"] for c in s.get("Catch", [])] \
            + [c["Next"] for c in s.get("Choices", [])]
        for t in filter(None, targets):
            assert t in names, (path, n, t)
        assert s.get("End") or s.get("Next") or s["Type"] in ("Choice", "Fail", "Succeed"), (path, n)
        for b in s.get("Branches", []):
            _check(b, f"{path}/{n}")
        if "ItemProcessor" in s:
            _check(s["ItemProcessor"], f"{path}/{n}")


def test_state_machines_are_well_formed():
    for name in ("api", "batch"):
        _check(json.loads((ROOT / "infra/stepfunctions" / f"{name}.asl.json").read_text()), name)


def test_batch_map_runs_ten_and_tolerates_failures():
    sm = json.loads((ROOT / "infra/stepfunctions/batch.asl.json").read_text())
    run = sm["States"]["RunApis"]
    assert run["MaxConcurrency"] == 10 and run["ToleratedFailurePercentage"] == 100
    assert sm["States"]["WaitForApproval"]["Catch"][0]["Next"] == "WaitForBackupApproval"
