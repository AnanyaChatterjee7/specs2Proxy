"""Batch runs: up to 50 APIs per batch, all in parallel (batch.parallelism), one prod approval per batch.

- A failed API never blocks the batch: each API runs in isolation and failures are
  recorded, not raised.
- `retry` resumes failed APIs from their failed step. APIs that become ready after a
  retry get a follow-up approval request covering just them.
- Approval: one request per batch (per API Owner, if a batch mixes owners). If the owner
  has not answered by the deadline, the request escalates to the backup approver.
- Prod release per approved API: flag 5% -> 100%, auto-rollback on smoke failure.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

from ..deploy.deployer import gateway_summary
from ..deploy.release import progressive_release
from ..evidence.pack import write_batch_evidence
from ..models import ApiRun, ApiStatus, Approval, Batch, BatchStatus, Step
from ..spec.loader import api_id_of, load_spec
from .pipeline import ApiPipeline, Services

_DEPLOY_STEPS = (Step.DEPLOY_DEV, Step.DEPLOY_QA, Step.DEPLOY_STAGE, Step.PROD_RELEASE)


def _gateways(r: ApiRun) -> dict[str, Any]:
    """Per environment the API reached: gateway URL, endpoint URLs and Kong names."""
    out = {}
    for step in _DEPLOY_STEPS:
        g = (r.outputs.get(step.value) or {}).get("gateway")
        if g:
            out[g["env"]] = g
    return out


class BatchTooLarge(ValueError):
    pass


class BatchRunner:
    def __init__(self, svc: Services, clock: Callable[[], float] = time.time):
        self.svc = svc
        self.cfg = svc.config
        self.pipeline = ApiPipeline(svc)
        self.max_apis = int(self.cfg.batch.get("max_apis_per_batch", 50))
        self.parallelism = int(self.cfg.batch.get("parallelism", 50))
        self.clock = clock
        # observability for tests/dashboards
        self._active = 0
        self.max_observed_parallel = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ create
    def create_batches(self, items: list[dict[str, str]]) -> list[Batch]:
        """items: [{"spec": path, "baseline": optional path}]. Splits into batches of max_apis."""
        chunks = [items[i:i + self.max_apis] for i in range(0, len(items), self.max_apis)]
        return [self.create_batch(c) for c in chunks]

    def create_batch(self, items: list[dict[str, str]]) -> Batch:
        if len(items) > self.max_apis:
            raise BatchTooLarge(f"{len(items)} APIs exceeds the batch limit of {self.max_apis}")
        batch = Batch(batch_id=Batch.new_id(), api_ids=[])
        seen: set[str] = set()
        for it in items:
            try:
                api_id = api_id_of(load_spec(it["spec"]), fallback=Path(it["spec"]).stem)
            except Exception:  # unreadable spec still gets a record so it shows up as rejected
                api_id = Path(it["spec"]).stem
            if api_id in seen:
                raise ValueError(f"API {api_id} appears twice in the batch")
            seen.add(api_id)
            batch.api_ids.append(api_id)
            self.svc.store.put_api(ApiRun(api_id=api_id, batch_id=batch.batch_id, spec_path=str(it["spec"]),
                                          baseline_spec_path=it.get("baseline")))
        self.svc.store.put_batch(batch)
        self.svc.store.audit(batch.batch_id, None, "batch_created", {"apis": batch.api_ids})
        return batch

    # ------------------------------------------------------------------ run
    def _run_one(self, run: ApiRun) -> ApiRun:
        with self._lock:
            self._active += 1
            self.max_observed_parallel = max(self.max_observed_parallel, self._active)
        try:
            return self.pipeline.run_to_approval(run)
        except Exception as e:  # last-resort isolation: one API can never break the batch
            run.status, run.error = ApiStatus.FAILED, f"unexpected: {e}"
            self.svc.store.put_api(run)
            return run
        finally:
            with self._lock:
                self._active -= 1

    def run(self, batch_id: str, api_ids: list[str] | None = None) -> Batch:
        """Runs (or resumes) APIs to the approval gate, then requests the batch approval."""
        batch = self.svc.store.get_batch(batch_id)
        batch.status = BatchStatus.RUNNING
        self.svc.store.put_batch(batch)
        runs = [r for r in self.svc.store.list_apis(batch_id)
                if (api_ids is None or r.api_id in api_ids)
                and r.status in (ApiStatus.PENDING, ApiStatus.FAILED, ApiStatus.SPEC_REJECTED, ApiStatus.RUNNING)]
        with ThreadPoolExecutor(max_workers=self.parallelism) as pool:
            list(pool.map(self._run_one, runs))
        return self._request_approval(batch_id)

    def retry(self, batch_id: str, api_id: str | None = None, spec_path: str | None = None) -> Batch:
        """Resume failed APIs from their failed step. For a rejected spec, pass the fixed spec
        (or fix the file in place); spec checks then run again from the start of that API."""
        targets = []
        for r in self.svc.store.list_apis(batch_id):
            if api_id and r.api_id != api_id:
                continue
            if r.status not in (ApiStatus.FAILED, ApiStatus.SPEC_REJECTED):
                continue
            if spec_path:
                r.spec_path = spec_path
            if r.status == ApiStatus.SPEC_REJECTED or spec_path:
                r.completed_steps = []  # a new spec invalidates everything downstream
            self.svc.store.put_api(r)
            self.svc.store.audit(batch_id, r.api_id, "retry_requested", {"from_step": r.failed_step})
            targets.append(r.api_id)
        if not targets:
            return self.svc.store.get_batch(batch_id)
        return self.run(batch_id, targets)

    # ------------------------------------------------------------------ approval
    # The batch passes two human gates after STAGE: the API subscription approval (an
    # Associate Director or Director, approval.subscription in the config) and then the prod
    # approval (each API Owner). Only one gate is open at a time.
    def _sub_cfg(self) -> dict[str, Any]:
        sub = self.cfg.approval.get("subscription") or {}
        return sub if sub.get("enabled") else {}

    def _subscription_approver(self, api_id: str) -> tuple[str, str, str]:
        """(approver, level, backup) for one API: the first listed approver whose apis match."""
        sub = self._sub_cfg()
        for a in sub.get("approvers", []):
            if api_id in a.get("apis", []) or "*" in a.get("apis", []):
                return a["email"], a.get("level", ""), sub.get("backup_approver", "")
        raise ValueError(f"approval.subscription.approvers lists nobody for API {api_id}")

    def check_subscription_approver(self, email: str) -> str:
        """The approver's level; raises PermissionError unless listed at an allowed level."""
        sub = self._sub_cfg()
        allowed = sub.get("allowed_levels", ["Associate Director", "Director"])
        for a in sub.get("approvers", []):
            if a["email"].lower() == email.lower():
                if a.get("level") not in allowed:
                    raise PermissionError(f"{email} is {a.get('level')!r}; the subscription approval needs one of {allowed}")
                return a["level"]
        raise PermissionError(f"{email} is not a listed subscription approver (approval.subscription.approvers)")

    def open_gate(self, batch_id: str) -> str | None:
        batch = self.svc.store.get_batch(batch_id)
        gates = {a.get("gate", "prod") for a in batch.approvals if a.get("decision") is None}
        return "subscription" if "subscription" in gates else ("prod" if gates else None)

    def subscribed_unapproved(self, batch_id: str) -> list[str]:
        """APIs past the subscription approval that wait for (or are in) the prod approval."""
        return [r.api_id for r in self.svc.store.list_apis(batch_id)
                if r.status == ApiStatus.READY_FOR_APPROVAL
                and (not self._sub_cfg() or r.is_done(Step.SUBSCRIPTION_APPROVAL))]

    def _request_approval(self, batch_id: str, gate: str | None = None) -> Batch:
        """Opens the next gate for the batch's ready APIs. gate=None: subscription first (when
        enabled and not yet decided), else prod. Returns the batch; its open approvals say who
        must decide."""
        batch = self.svc.store.get_batch(batch_id)
        runs = self.svc.store.list_apis(batch_id)
        if gate is None:
            gate = "subscription" if self._sub_cfg() and any(
                r.status == ApiStatus.READY_FOR_APPROVAL and not r.is_done(Step.SUBSCRIPTION_APPROVAL)
                for r in runs) else "prod"
        if gate == "subscription" and not self._sub_cfg():
            return batch                                      # gate switched off: nothing to ask
        covered = {a for ap in batch.approvals if ap.get("gate", "prod") == gate
                   and ap.get("decision") in (None, "approved") for a in ap["api_ids"]}
        if gate == "subscription":
            ready = [r for r in runs if r.status == ApiStatus.READY_FOR_APPROVAL
                     and not r.is_done(Step.SUBSCRIPTION_APPROVAL) and r.api_id not in covered]
        else:
            done = set(self.subscribed_unapproved(batch_id))
            ready = [r for r in runs if r.api_id in done and r.api_id not in covered]

        evidence_path, _ = write_batch_evidence(batch, runs, self.svc.store.audit_log(batch_id),
                                                self.svc.claude.evidence_summary, self.svc.work_dir / "evidence")
        batch.evidence_path = evidence_path

        groups: dict[tuple[str, str, str | None], list[str]] = defaultdict(list)
        for r in ready:
            if gate == "subscription":
                approver, level, backup = self._subscription_approver(r.api_id)
                groups[(approver, backup, level)].append(r.api_id)
            else:
                m = r.outputs[Step.CHANGE_MANIFEST.value]
                owner = m.get("api_owner") or "unknown-owner"
                backup = m.get("backup_approver") or self.cfg.approval.get("default_backup_approver", "")
                groups[(owner, backup, None)].append(r.api_id)

        hours = (self._sub_cfg().get("timeout_hours") if gate == "subscription" else None) \
            or self.cfg.approval.get("timeout_hours", 24)
        timeout = float(hours) * 3600
        for (approver, backup, level), ids in groups.items():
            now = self.clock()
            ap = Approval(approver=approver, backup_approver=backup, requested_at=now, deadline=now + timeout,
                          api_ids=ids, gate=gate, level=level)
            batch.approvals.append(asdict(ap))
            self.svc.store.audit(batch_id, None, f"{gate}_approval_requested" if gate != "prod" else "approval_requested",
                                 {"approver": approver, "level": level, "backup": backup, "apis": ids,
                                  "evidence": evidence_path})

        batch.status = self._status_for(batch)
        self.svc.store.put_batch(batch)
        return batch

    @staticmethod
    def _status_for(batch: Batch) -> BatchStatus:
        gates = {a.get("gate", "prod") for a in batch.approvals if a.get("decision") is None}
        if "subscription" in gates:
            return BatchStatus.AWAITING_SUBSCRIPTION_APPROVAL
        return BatchStatus.AWAITING_APPROVAL if gates else BatchStatus.DONE

    def escalate_expired(self, batch_id: str) -> list[dict[str, Any]]:
        """Moves overdue approvals to the backup approver. Run on a schedule (or by Step Functions)."""
        batch = self.svc.store.get_batch(batch_id)
        escalated = []
        for ap in batch.approvals:
            if ap.get("decision") is None and not ap.get("escalated") and self.clock() > ap["deadline"]:
                ap["escalated"] = True
                escalated.append(ap)
                self.svc.store.audit(batch_id, None, "approval_escalated",
                                     {"from": ap["approver"], "to": ap["backup_approver"], "apis": ap["api_ids"]})
        if escalated:
            self.svc.store.put_batch(batch)
        return escalated

    def decide(self, batch_id: str, approver: str, approve: bool, comment: str = "",
               release: bool = True) -> Batch:
        """Records the API Owner's (or backup's) decision, then releases approved APIs to prod.
        With release=False (Step Functions), the state machine runs the release itself."""
        self.escalate_expired(batch_id)
        batch = self.svc.store.get_batch(batch_id)
        gate = self.open_gate(batch_id)
        open_aps = [a for a in batch.approvals if a.get("decision") is None and a.get("gate", "prod") == gate]
        mine = [a for a in open_aps
                if approver == a["approver"] or (a.get("escalated") and approver == a["backup_approver"])]
        if not mine:
            allowed = sorted({a["approver"] for a in open_aps} |
                             {a["backup_approver"] for a in open_aps if a.get("escalated")})
            raise PermissionError(f"{approver} cannot decide on batch {batch_id}; allowed now: {allowed}")

        if gate == "subscription":
            return self._decide_subscription(batch, mine, approver, approve, comment, release)

        to_release: list[str] = []
        for ap in mine:
            ap["decision"] = "approved" if approve else "rejected"
            ap["decided_by"], ap["decided_at"] = approver, self.clock()
            self.svc.store.audit(batch_id, None, f"prod_{ap['decision']}",
                                 {"by": approver, "apis": ap["api_ids"], "comment": comment})
            for api_id in ap["api_ids"]:
                r = self.svc.store.get_api(batch_id, api_id)
                r.status = ApiStatus.APPROVED if approve else ApiStatus.REJECTED
                if approve:
                    r.mark_done(Step.PROD_APPROVAL, {"by": approver, "comment": comment})
                    to_release.append(api_id)
                self.svc.store.put_api(r)
        self.svc.store.put_batch(batch)
        if to_release and release:
            self.release(batch_id, to_release)
        return self._finish(batch_id)

    def _decide_subscription(self, batch: Batch, mine: list[dict[str, Any]], approver: str, approve: bool,
                             comment: str, release: bool) -> Batch:
        level = self.check_subscription_approver(approver)
        for ap in mine:
            ap["decision"] = "approved" if approve else "rejected"
            ap["decided_by"], ap["decided_at"] = approver, self.clock()
            self.svc.store.audit(batch.batch_id, None, f"subscription_{ap['decision']}",
                                 {"by": approver, "level": level, "apis": ap["api_ids"], "comment": comment})
            for api_id in ap["api_ids"]:
                r = self.svc.store.get_api(batch.batch_id, api_id)
                if approve:
                    r.mark_done(Step.SUBSCRIPTION_APPROVAL, {"by": approver, "level": level, "comment": comment})
                else:
                    r.status, r.failed_step = ApiStatus.REJECTED, Step.SUBSCRIPTION_APPROVAL.value
                    r.error = f"subscription not approved by {approver} ({level}): {comment}".strip(": ")
                self.svc.store.put_api(r)
        batch.status = self._status_for(batch)
        self.svc.store.put_batch(batch)
        # Locally (release=True) the prod gate opens straight away; under Step Functions the
        # state machine opens it in its next state.
        if release and self.open_gate(batch.batch_id) is None:
            return self._request_approval(batch.batch_id, "prod")
        return batch

    def approved_unreleased(self, batch_id: str) -> list[str]:
        return [r.api_id for r in self.svc.store.list_apis(batch_id) if r.status == ApiStatus.APPROVED]

    def request_approval(self, batch_id: str, gate: str | None = None) -> Batch:
        return self._request_approval(batch_id, gate)

    def release_one(self, batch_id: str, api_id: str) -> ApiRun:
        self._release_one(batch_id, api_id)
        return self.svc.store.get_api(batch_id, api_id)

    # ------------------------------------------------------------------ release
    def _release_one(self, batch_id: str, api_id: str) -> None:
        r = self.svc.store.get_api(batch_id, api_id)
        manifest = r.outputs[Step.CHANGE_MANIFEST.value]
        r.status = ApiStatus.RELEASING
        self.svc.store.put_api(r)
        try:
            self.svc.deployer.deploy(manifest, self.pipeline._deck_file(r), "prod")
            result = progressive_release(
                api_id, manifest, self.svc.flags,
                smoke=lambda: self.svc.smoke.smoke(manifest, "prod"),
                steps=[int(p) for p in self.cfg.release.get("steps_percent", [5, 25, 50, 100])],
                soak_seconds=(self.svc.release_soak_seconds if self.svc.release_soak_seconds is not None
                              else float(self.cfg.release.get("soak_seconds", 0))))
        except Exception as e:  # noqa: BLE001
            self.svc.flags.set_percent(api_id, 0)
            result = {"status": "rolled_back", "error": str(e), "log": ["deploy failed; flag held at 0%"]}
        if result["status"] == "live":   # the summary says the smoke tests passed: only then
            result["gateway"] = gateway_summary(self.cfg, manifest, "prod")
            r.status = ApiStatus.LIVE
            r.mark_done(Step.PROD_RELEASE, result)
        else:
            r.status, r.failed_step, r.error = ApiStatus.ROLLED_BACK, Step.PROD_RELEASE.value, str(result.get("failures") or result.get("error"))
            r.outputs[Step.PROD_RELEASE.value] = result
        self.svc.store.put_api(r)
        self.svc.store.audit(batch_id, api_id, f"prod_{r.status.value}", {"log": result.get("log")})

    def release(self, batch_id: str, api_ids: list[str]) -> None:
        batch = self.svc.store.get_batch(batch_id)
        batch.status = BatchStatus.RELEASING
        self.svc.store.put_batch(batch)
        with ThreadPoolExecutor(max_workers=self.parallelism) as pool:
            list(pool.map(lambda a: self._release_one(batch_id, a), api_ids))

    def _finish(self, batch_id: str) -> Batch:
        batch = self.svc.store.get_batch(batch_id)
        batch.status = self._status_for(batch)
        self.svc.store.put_batch(batch)
        return batch

    # ------------------------------------------------------------------ reporting
    def status(self, batch_id: str) -> dict[str, Any]:
        batch = self.svc.store.get_batch(batch_id)
        runs = self.svc.store.list_apis(batch_id)
        return {
            "batch_id": batch_id,
            "status": batch.status.value,
            "evidence": batch.evidence_path,
            "approvals": [{**{k: a[k] for k in ("approver", "backup_approver", "escalated", "decision", "api_ids")},
                           "gate": a.get("gate", "prod"), "level": a.get("level"), "decided_by": a.get("decided_by")}
                          for a in batch.approvals],
            "apis": [{"api_id": r.api_id, "status": r.status.value, "failed_step": r.failed_step,
                      "owner": (r.outputs.get(Step.CHANGE_MANIFEST.value) or {}).get("api_owner"),
                      "subscription_approval": r.outputs.get(Step.SUBSCRIPTION_APPROVAL.value),
                      "error": (r.error or "")[:200] or None, "gateways": _gateways(r)} for r in runs],
        }
