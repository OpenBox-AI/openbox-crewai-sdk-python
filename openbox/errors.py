"""Exception hierarchy — ``openbox_core`` errors plus CrewAI-specific subclasses.

``GovernanceHaltError`` and ``GovernanceBlockedError`` subclass the core types,
so ``except openbox_core.errors.GovernanceBlockedError`` also catches errors
raised by this SDK.
"""

from __future__ import annotations

from typing import NoReturn

from openbox_core.contracts.results import EvaluationResult, Verdict
from openbox_core.errors import (
    ApprovalExpiredError,
    ApprovalRejectedError,
    ApprovalTimeoutError,
    ContractError,
    GovernanceAPIError,
    GuardrailsValidationError,
    OpenBoxAuthError,
    OpenBoxConfigError,
    OpenBoxError,
    OpenBoxInsecureURLError,
    OpenBoxNetworkError,
    OpenBoxSigningError,
)
from openbox_core.errors import GovernanceBlockedError as _CoreGovernanceBlockedError
from openbox_core.errors import GovernanceHaltError as _CoreGovernanceHaltError
from openbox_core.errors import GovernanceRefusedError as _CoreGovernanceRefusedError

__all__ = [
    "ApprovalExpiredError",
    "ApprovalRejectedError",
    "ApprovalTimeoutError",
    "ContractError",
    "GovernanceAPIError",
    "GovernanceApprovalExpiredError",
    "GovernanceBlockedError",
    "GovernanceHaltError",
    "GovernanceRefusedError",
    "GuardrailsValidationError",
    "OpenBoxAuthError",
    "OpenBoxConfigError",
    "OpenBoxError",
    "OpenBoxInsecureURLError",
    "OpenBoxNetworkError",
    "OpenBoxSigningError",
    "GOVERNANCE_ERRORS",
    "raise_for_stop",
]

# Kept for code written against 1.x.
GovernanceApprovalExpiredError = ApprovalExpiredError


class GovernanceHaltError(_CoreGovernanceHaltError):
    """HALT verdict: the agent stops and refuses further tasks this kickoff."""

    def __init__(
        self,
        message: str,
        *,
        verdict: str | None = None,
        reason: str | None = None,
        policy_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.verdict = verdict
        self.reason = reason
        self.policy_id = policy_id


class GovernanceBlockedError(_CoreGovernanceBlockedError):
    """BLOCK verdict: the task or operation does not run."""

    def __init__(
        self,
        message: str,
        *,
        verdict: str | None = None,
        reason: str | None = None,
        policy_id: str | None = None,
        hook_type: str | None = None,
    ) -> None:
        super().__init__(verdict or Verdict.BLOCK, reason or message)
        self.args = (message,)
        self.policy_id = policy_id
        self.hook_type = hook_type


class GovernanceRefusedError(GovernanceBlockedError, _CoreGovernanceRefusedError):
    """Core refused to evaluate the request (``402``, or ``refusal: true``).

    A :class:`GovernanceBlockedError` on tasks, approval polls and operations
    alike, and also ``openbox_core``'s ``GovernanceRefusedError``. Carries
    Core's ``status_code``, ``refusal_reason`` and ``upgrade_url``. A
    ``401``/``403`` keeps the base's auth classes (``OpenBoxAuthError``) on
    tasks and operations alike.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        refusal_reason: str | None = None,
        upgrade_url: str | None = None,
    ) -> None:
        # The core initializer sets the refusal fields, verdict and reason;
        # GovernanceBlockedError's would hand it a verdict as the message.
        _CoreGovernanceRefusedError.__init__(
            self,
            message,
            status_code=status_code,
            refusal_reason=refusal_reason,
            upgrade_url=upgrade_url,
        )
        self.policy_id = None
        self.hook_type = None

    @classmethod
    def from_core(cls, refusal: _CoreGovernanceRefusedError) -> GovernanceRefusedError:
        return cls(
            refusal.reason,
            status_code=refusal.status_code,
            refusal_reason=refusal.refusal_reason,
            upgrade_url=refusal.upgrade_url,
        )


# Errors CrewAI must neither retry nor swallow.
GOVERNANCE_ERRORS: tuple[type[BaseException], ...] = (
    _CoreGovernanceHaltError,
    _CoreGovernanceBlockedError,
    GovernanceAPIError,
    GuardrailsValidationError,
    ApprovalExpiredError,
    ApprovalRejectedError,
    ApprovalTimeoutError,
    OpenBoxAuthError,
    ContractError,
)


def raise_for_stop(
    result: EvaluationResult,
    *,
    subject: str,
    hook_type: str | None = None,
) -> NoReturn:
    """Raise the native error for a BLOCK/HALT result."""
    raw = result.raw or {}
    if raw.get("refusal") is True:
        # A refusal the base turned into a BLOCK result (operations do).
        auth_refusal = _CoreGovernanceRefusedError.from_result(result)
        if auth_refusal is not None and raw.get("status_code") in (401, 403):
            # The base's auth refusal, rebuilt as it was raised: also an
            # OpenBoxAuthError (OpenBoxSigningError with Core's reason code),
            # the same class a task's 401/403 raises.
            raise auth_refusal
        raise GovernanceRefusedError(
            result.reason or "OpenBox Core refused the request",
            status_code=raw.get("status_code"),
            refusal_reason=raw.get("refusal_reason"),
            upgrade_url=raw.get("upgrade_url"),
        )
    halted = result.verdict is Verdict.HALT
    message = f"{subject} {'halted' if halted else 'blocked'} by governance"
    if result.reason:
        message = f"{message}: {result.reason}"
    if halted:
        raise GovernanceHaltError(
            message,
            verdict=result.verdict.value,
            reason=result.reason,
            policy_id=result.policy_id,
        )
    raise GovernanceBlockedError(
        message,
        verdict=Verdict.BLOCK.value,
        reason=result.reason,
        policy_id=result.policy_id,
        hook_type=hook_type,
    )
