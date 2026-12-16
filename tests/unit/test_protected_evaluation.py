"""A protected adapter invocation requires an authenticated, explicit decision."""

import hashlib
import json

import httpx
import pytest

from openbox.core.client import GovernanceClient
from openbox.core.config import GovernanceConfig
from openbox.core.errors import GovernanceAPIError
from openbox.core.types import ApprovalResponse, Verdict


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"action": "allow"},
        {"verdict": "unknown"},
        {"verdict": "allow", "action": "block"},
        {"verdict": "allow", "fallback_used": True},
        {"verdict": "constrain", "constraints": ["unsupported"]},
        {"verdict": "require_approval", "approval_expiration_time": "2000-01-01T00:00:00Z"},
    ],
)
async def test_unverified_reply_stops(monkeypatch, reply):
    async def send(self, request):
        return httpx.Response(200, json=reply, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    client = GovernanceClient("https://local.test", GovernanceConfig())
    try:
        with pytest.raises(GovernanceAPIError):
            await client.aevaluate({"event_type": "ActivityStarted"}, "obx_test_fixture")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_one_operation_across_refusal(monkeypatch):
    seen = []

    async def send(self, request):
        seen.append((request.headers["Idempotency-Key"], request.content))
        if len(seen) == 1:
            return httpx.Response(
                503, headers={"Retry-After": "0"}, json={"retryable": True}, request=request
            )
        return httpx.Response(200, json={"verdict": "allow"}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    client = GovernanceClient("https://local.test", GovernanceConfig())
    try:
        result = await client.aevaluate({"event_type": "ActivityStarted"}, "obx_test_fixture")
        assert result.verdict.value == "allow"
        assert len(seen) == 2 and seen[0] == seen[1]
        key, body = seen[0]
        assert (
            json.loads(body)["idempotency_key_sha256"] == hashlib.sha256(key.encode()).hexdigest()
        )
    finally:
        await client.aclose()


def test_poll_requires_live_expiry_for_grants_and_stops_on_terminal_block():
    assert (
        ApprovalResponse.from_dict(
            {"action": "allow", "approval_expiration_time": "2099-01-01T00:00:00Z"}
        ).verdict
        is Verdict.ALLOW
    )
    for expiry in (None, "invalid", "2001-01-01T00:00:00Z"):
        with pytest.raises(GovernanceAPIError):
            ApprovalResponse.from_dict({"action": "allow", "approval_expiration_time": expiry})
    for reason in ("grant_expired", "grant_exhausted"):
        status = ApprovalResponse.from_dict({"action": "block", "reason_code": reason})
        assert status.verdict is Verdict.BLOCK
