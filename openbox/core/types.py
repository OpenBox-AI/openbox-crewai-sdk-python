"""Verdict enum, governance response types, and agent context."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from openbox.core.aip_signing import AgentIdentity
from openbox.utils import parse_iso8601_utc

from .errors import GovernanceAPIError


def _decision(data: dict[str, Any], *, poll: bool = False) -> Verdict:
    field, other = ("action", "verdict") if poll else ("verdict", "action")
    try:
        verdict = Verdict(data.get(field))
        if data.get(other, verdict.value) != verdict.value:
            raise ValueError
        if verdict in (Verdict.BLOCK, Verdict.HALT):
            return verdict
        if (
            verdict is Verdict.CONSTRAIN
            or data.get("constraints") not in (None, [])
            or "patch" in data
        ):
            raise ValueError
        if data.get("expired", False) is not False or data.get("fallback_used", False) is not False:
            raise ValueError
        for name in ("guardrails_result", "guardrails"):
            guard = data.get(name)
            if guard is not None and guard.get("validation_passed") is not True:
                raise ValueError
        if poll or verdict is Verdict.REQUIRE_APPROVAL:
            expiry = parse_iso8601_utc(data["approval_expiration_time"])
            if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
                raise ValueError
        return verdict
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        raise GovernanceAPIError("Unverified governance decision") from exc


_VERDICT_PRIORITY: dict[str, int] = {
    "allow": 1,
    "constrain": 2,
    "require_approval": 3,
    "block": 4,
    "halt": 5,
}


class Verdict(enum.Enum):
    """ALLOW (1) < CONSTRAIN (2) < REQUIRE_APPROVAL (3) < BLOCK (4) < HALT (5)"""

    ALLOW = "allow"
    CONSTRAIN = "constrain"
    REQUIRE_APPROVAL = "require_approval"
    BLOCK = "block"
    HALT = "halt"

    @property
    def priority(self) -> int:
        return _VERDICT_PRIORITY[self.value]

    def should_stop(self) -> bool:
        return self in (Verdict.BLOCK, Verdict.HALT)

    def requires_approval(self) -> bool:
        return self is Verdict.REQUIRE_APPROVAL

    @classmethod
    def from_string(cls, value: str) -> Verdict:
        return cls(value)

    @classmethod
    def highest_priority(cls, *verdicts: Verdict) -> Verdict:
        if not verdicts:
            return cls.ALLOW
        return max(verdicts, key=lambda v: v.priority)


@dataclass
class GuardrailsResult:
    redacted_input: Any = None
    input_type: str | None = None
    validation_passed: bool = True
    reasons: list[dict[str, str]] = field(default_factory=list)

    def get_reason_strings(self) -> list[str]:
        return [r.get("reason", "") for r in self.reasons if r.get("reason")]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GuardrailsResult:
        return cls(
            redacted_input=data.get("redacted_input"),
            input_type=data.get("input_type"),
            validation_passed=data.get("validation_passed", True),
            reasons=data.get("reasons", []),
        )


@dataclass
class GovernanceResponse:
    verdict: Verdict
    reason: str | None = None
    policy_id: str | None = None
    risk_score: float | None = None
    governance_event_id: str | None = None
    guardrails_result: GuardrailsResult | None = None
    approval_id: str | None = None
    fallback_used: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GovernanceResponse:
        verdict = _decision(data)
        guardrails_data = data.get("guardrails_result")
        guardrails_result = GuardrailsResult.from_dict(guardrails_data) if guardrails_data else None

        return cls(
            verdict=verdict,
            reason=data.get("reason"),
            policy_id=data.get("policy_id"),
            risk_score=data.get("risk_score"),
            governance_event_id=data.get("governance_event_id"),
            guardrails_result=guardrails_result,
            approval_id=data.get("approval_id"),
            fallback_used=data.get("fallback_used", False),
        )


@dataclass
class ApprovalResponse:
    verdict: Verdict
    reason: str | None = None
    approval_id: str | None = None
    approval_expiration_time: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalResponse:
        return cls(
            verdict=_decision(data, poll=True),
            reason=data.get("reason"),
            approval_id=data.get("id"),
            approval_expiration_time=data.get("approval_expiration_time"),
        )


@dataclass
class AgentContext:
    role: str
    session_id: str
    run_id: str
    api_key: str
    crew_name: str
    crew_execution_id: str
    multi_agent_session_id: str | None = None
    identity: AgentIdentity | None = None
    workload_private_key: str | None = field(default=None, repr=False)
