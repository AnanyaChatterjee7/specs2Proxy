"""Prod release behind a flag: 5% -> 25% -> 50% -> 100%, auto-rollback if smoke tests fail.

The flag decides what share of prod traffic goes to Kong instead of Apigee for this API.
The flag provider is a placeholder until the traffic-split mechanism is chosen
(weighted DNS / edge, a CDN rule, or a feature-flag service).
"""
from __future__ import annotations

import time
from typing import Any, Callable, Protocol


class FlagProvider(Protocol):
    def set_percent(self, api_id: str, percent: int) -> None: ...


class InMemoryFlags:
    def __init__(self):
        self.values: dict[str, int] = {}
        self.history: list[tuple[str, int]] = []

    def set_percent(self, api_id, percent):
        self.values[api_id] = percent
        self.history.append((api_id, percent))


def progressive_release(api_id: str, manifest: dict[str, Any], flags: FlagProvider,
                        smoke: Callable[[], list[str]], steps: list[int], soak_seconds: float = 0,
                        sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    log = []
    for pct in steps:
        flags.set_percent(api_id, pct)
        log.append(f"flag -> {pct}%")
        if soak_seconds:
            sleep(soak_seconds)
        failures = smoke()
        if failures:
            flags.set_percent(api_id, 0)
            log.append(f"smoke failed at {pct}%: {failures[:3]}; rolled back to 0% (Apigee)")
            return {"status": "rolled_back", "failed_at_percent": pct, "failures": failures, "log": log}
    return {"status": "live", "log": log}
