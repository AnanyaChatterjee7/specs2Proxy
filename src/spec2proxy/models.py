"""State records for APIs and batches. Persisted by the state store."""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Step(str, Enum):
    """Pipeline steps, in order. GATEWAY_TRACK and PROVIDER_TRACK run in parallel."""

    SPEC_CHECKS = "spec_checks"
    CHANGE_MANIFEST = "change_manifest"
    GATEWAY_TRACK = "gateway_track"
    PROVIDER_TRACK = "provider_track"
    CONTRACT_TESTS = "contract_tests"
    DEPLOY_DEV = "deploy_dev"
    DEPLOY_QA = "deploy_qa"
    DEPLOY_STAGE = "deploy_stage"
    EVIDENCE_PACK = "evidence_pack"
    # Batch-level from here: the API subscription approval (Associate Director / Director),
    # then one prod approval per batch, then per-API release.
    SUBSCRIPTION_APPROVAL = "subscription_approval"
    PROD_APPROVAL = "prod_approval"
    PROD_RELEASE = "prod_release"


PRE_APPROVAL_STEPS: list[Step] = [
    Step.SPEC_CHECKS,
    Step.CHANGE_MANIFEST,
    Step.GATEWAY_TRACK,
    Step.PROVIDER_TRACK,
    Step.CONTRACT_TESTS,
    Step.DEPLOY_DEV,
    Step.DEPLOY_QA,
    Step.DEPLOY_STAGE,
    Step.EVIDENCE_PACK,
]
PARALLEL_TRACKS = (Step.GATEWAY_TRACK, Step.PROVIDER_TRACK)


class ApiStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SPEC_REJECTED = "spec_rejected"       # went back to the spec author with Claude's explanation
    FAILED = "failed"                     # a step failed after retries; retry resumes from that step
    READY_FOR_APPROVAL = "ready_for_approval"
    APPROVED = "approved"
    RELEASING = "releasing"
    LIVE = "live"
    ROLLED_BACK = "rolled_back"
    REJECTED = "rejected"                 # approver said no


class BatchStatus(str, Enum):
    RUNNING = "running"
    AWAITING_SUBSCRIPTION_APPROVAL = "awaiting_subscription_approval"
    AWAITING_APPROVAL = "awaiting_approval"
    RELEASING = "releasing"
    DONE = "done"


def now() -> float:
    return time.time()


@dataclass
class ApiRun:
    api_id: str
    batch_id: str
    spec_path: str
    baseline_spec_path: str | None = None
    status: ApiStatus = ApiStatus.PENDING
    completed_steps: list[str] = field(default_factory=list)
    failed_step: str | None = None
    error: str | None = None
    attempts: dict[str, int] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    updated_at: float = field(default_factory=now)

    def is_done(self, step: Step) -> bool:
        return step.value in self.completed_steps

    def mark_done(self, step: Step, output: Any = None) -> None:
        if step.value not in self.completed_steps:
            self.completed_steps.append(step.value)
        if output is not None:
            self.outputs[step.value] = output
        if self.failed_step == step.value:
            self.failed_step = None
            self.error = None
        self.updated_at = now()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ApiRun":
        d = dict(d)
        d["status"] = ApiStatus(d["status"])
        return cls(**d)


@dataclass
class Approval:
    approver: str
    backup_approver: str
    requested_at: float
    deadline: float
    escalated: bool = False
    decided_by: str | None = None
    decision: str | None = None            # "approved" | "rejected"
    decided_at: float | None = None
    api_ids: list[str] = field(default_factory=list)
    task_token: str | None = None          # Step Functions waitForTaskToken
    gate: str = "prod"                     # "subscription" (AD / Director) or "prod" (API Owner)
    level: str | None = None               # subscription gate: the approver's level

    @property
    def current_assignee(self) -> str:
        return self.backup_approver if self.escalated else self.approver


@dataclass
class Batch:
    batch_id: str
    api_ids: list[str]
    status: BatchStatus = BatchStatus.RUNNING
    created_at: float = field(default_factory=now)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    evidence_path: str | None = None

    @staticmethod
    def new_id() -> str:
        return "b-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Batch":
        d = dict(d)
        d["status"] = BatchStatus(d["status"])
        return cls(**d)


class StepError(Exception):
    """A step failed. `fixable` means Claude may attempt a fix and the step is retried."""

    def __init__(self, message: str, *, fixable: bool = False, details: Any = None):
        super().__init__(message)
        self.fixable = fixable
        self.details = details


class SpecRejected(StepError):
    """Spec checks failed: goes back to the author, not retried automatically."""
