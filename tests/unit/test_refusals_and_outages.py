"""Refusals, outages, malformed replies and approvals, through the CrewAI paths.

openbox-sdk-python 1.5.0 decides these; the tests pin that each still holds
on a CrewAI task, its hooked operations and its approval wait:

- a refusal (402/403, or ``refusal: true``) blocks whatever ``on_api_error``
  says and is never retried;
- an outage is retried within ``api_timeout`` (the first attempt keeps all of
  it), then ``on_api_error`` applies and a fail-open logs at ERROR;
- every attempt carries one ``X-Request-ID`` (= ``Idempotency-Key``), so Core
  meters the evaluation once;
- a 2xx without an exact verdict blocks in every mode;
- a credential failure blocks;
- an approval ends only on an exact ``allow``; anything else is still pending,
  and past the approval's expiry it blocks;
- an async operation never blocks the event loop while it is governed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable
from typing import Any

import httpx
import pytest
import requests
from openbox_core.errors import ApprovalExpiredError, GovernanceAPIError, OpenBoxError
from openbox_core.errors import GovernanceBlockedError as CoreBlockedError

from .conftest import ALLOW, bind, make_agent, make_task


def ok(body: Any = ALLOW) -> httpx.Response:
    return httpx.Response(200, json=body)


@pytest.fixture
def ran(task_body) -> list[str]:
    """Task executions that actually happened."""
    calls: list[str] = []
    task_body(lambda agent, task: calls.append(task.description) or "done")
    return calls


def _agent(make_engine, **options):
    agent = make_agent()
    bind(make_engine(**options), agent)
    return agent


def _started_requests(core) -> list[httpx.Request]:
    return [
        r
        for r in core.requests
        if r.url.path.endswith("/governance/evaluate")
        and json.loads(r.content).get("event_type") == "ActivityStarted"
    ]


def _errors(caplog, text: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.ERROR and text in r.getMessage()]


# ── Refusals ─────────────────────────────────────────────────────────────

REFUSALS = [
    pytest.param(
        402,
        {"error": "evaluation cap reached", "refusal_reason": "EVALUATION_CAP_REACHED"},
        id="402",
    ),
    pytest.param(503, {"refusal": True, "refusal_reason": "ORG_SUSPENDED"}, id="flag-on-503"),
    pytest.param(200, {"verdict": "allow", "refusal": True}, id="flag-on-200"),
]


@pytest.mark.parametrize(("status", "body"), REFUSALS)
def test_refusal_blocks_the_task_under_fail_open_and_is_not_retried(
    core, make_engine, ran, fast_retries, status, body
) -> None:
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [ok(), ok(), httpx.Response(status, json=body)]

    with pytest.raises(CoreBlockedError):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert len(_started_requests(core)) == 1


def test_refused_operation_does_not_run(core, make_engine, task_body, server) -> None:
    agent = make_agent()
    task_body(lambda a, t: requests.get(server.url, timeout=5).text)
    bind(make_engine(governance_policy="fail_open"), agent)
    core.replies = [ok(), ok(), ok(), httpx.Response(402, json={"refusal": True})]

    with pytest.raises(CoreBlockedError):
        agent.execute_task(make_task(agent))
    assert server.hits == 0


def test_refused_approval_poll_blocks_without_polling_again(core, make_engine, ran) -> None:
    agent = _agent(make_engine)
    core.queue = [ALLOW, ALLOW, {"verdict": "require_approval"}]
    core.approval_replies = [httpx.Response(403, json={"error": "key revoked"})]

    with pytest.raises(CoreBlockedError):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert len(core.approval_requests) == 1


# ── Outages ──────────────────────────────────────────────────────────────


def test_outage_is_retried_and_the_retry_verdict_is_enforced(
    core, make_engine, ran, fast_retries
) -> None:
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [
        ok(),
        ok(),
        httpx.Response(503),
        httpx.ConnectError("connection refused"),
        ok({"verdict": "block", "reason": "over budget"}),
    ]

    with pytest.raises(CoreBlockedError, match="over budget"):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert len(_started_requests(core)) == 3


@pytest.mark.parametrize("policy", ["fail_open", "fail_closed"])
def test_outage_past_the_retries_follows_on_api_error_and_logs_error(
    core, make_engine, ran, fast_retries, caplog, policy
) -> None:
    agent = _agent(make_engine, governance_policy=policy)
    core.replies = [
        ok(),
        ok(),
        httpx.Response(503),
        httpx.Response(502),
        httpx.ConnectError("connection refused"),
    ]

    with caplog.at_level(logging.ERROR):
        if policy == "fail_closed":
            with pytest.raises(GovernanceAPIError):
                agent.execute_task(make_task(agent))
            assert ran == []
        else:
            agent.execute_task(make_task(agent))
            assert ran == ["Find information"]
    assert len(_started_requests(core)) == 3
    assert _errors(caplog, "governance unavailable")


def test_first_attempt_keeps_the_full_timeout(core, make_engine, ran, fast_retries) -> None:
    agent = _agent(make_engine, governance_timeout=7.0)
    core.replies = [ok(), ok(), httpx.Response(503), ok()]

    agent.execute_task(make_task(agent))
    first, retry = (r.extensions["timeout"] for r in _started_requests(core))
    assert set(first.values()) == {7.0}
    assert all(0 < value < 7.0 for value in retry.values())


def test_retries_share_one_request_id(core, make_engine, ran, fast_retries) -> None:
    """Core meters an evaluation by X-Request-ID: a retry must not be billed again."""
    agent = _agent(make_engine)
    core.replies = [ok(), ok(), httpx.Response(503), httpx.Response(503), ok()]

    agent.execute_task(make_task(agent))
    started = _started_requests(core)
    assert len(started) == 3
    ids = {(r.headers["idempotency-key"], r.headers["x-request-id"]) for r in started}
    assert len(ids) == 1
    ((idempotency_key, request_id),) = ids
    assert request_id == idempotency_key
    # Each event is its own evaluation.
    evaluated = [r for r in core.requests if r.url.path.endswith("/governance/evaluate")]
    assert len({r.headers["x-request-id"] for r in evaluated}) == len(evaluated) - 2


def test_operation_outage_under_fail_open_runs_and_logs_error(
    core, make_engine, task_body, server, fast_retries, caplog
) -> None:
    agent = make_agent()
    task_body(lambda a, t: requests.get(server.url, timeout=5).text)
    bind(make_engine(governance_policy="fail_open"), agent)
    core.replies = [ok(), ok(), ok()] + [httpx.Response(503)] * 3

    with caplog.at_level(logging.ERROR):
        agent.execute_task(make_task(agent))
    assert server.hits == 1
    assert _errors(caplog, "action allowed without policy evaluation")


# ── Malformed replies ────────────────────────────────────────────────────

MALFORMED = [
    pytest.param(b"{}", id="no-verdict"),
    pytest.param(b'{"verdict": null}', id="null"),
    pytest.param(b'{"verdict": "Allow"}', id="mixed-case"),
    pytest.param(b'{"verdict": " allow "}', id="padded"),
    pytest.param(b'{"verdict": "monitor"}', id="unknown"),
    pytest.param(b'{"verdict": "continue"}', id="alias-in-verdict"),
    pytest.param(b'{"verdict": null, "action": "allow"}', id="null-verdict-with-action"),
    pytest.param(b'["allow"]', id="not-an-object"),
    pytest.param(b"allow", id="not-json"),
]


@pytest.mark.parametrize("body", MALFORMED)
def test_malformed_2xx_blocks_the_task_under_fail_open(
    core, make_engine, ran, caplog, body
) -> None:
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [ok(), ok(), httpx.Response(200, content=body)]

    with caplog.at_level(logging.ERROR), pytest.raises(CoreBlockedError, match="malformed"):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert _errors(caplog, "contract violation")


def test_undecodable_2xx_blocks_the_task(core, make_engine, ran) -> None:
    """A gzip header over a body that is not gzip (a broken proxy)."""
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [
        ok(),
        ok(),
        httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=httpx.ByteStream(b'{"verdict":"allow"}'),
        ),
    ]

    with pytest.raises(CoreBlockedError, match="malformed"):
        agent.execute_task(make_task(agent))
    assert ran == []


def test_malformed_reply_blocks_the_operation(core, make_engine, task_body, server) -> None:
    agent = make_agent()
    task_body(lambda a, t: requests.get(server.url, timeout=5).text)
    bind(make_engine(governance_policy="fail_open"), agent)
    core.replies = [ok(), ok(), ok(), ok({})]

    with pytest.raises(CoreBlockedError, match="malformed"):
        agent.execute_task(make_task(agent))
    assert server.hits == 0


# ── Credential failures ──────────────────────────────────────────────────


def _break_signing(monkeypatch, *, breaks: Any) -> None:
    """Make building a signed request fail for the payloads ``breaks`` picks."""
    import openbox_core.client as core_client
    from openbox_core.identity import prepare_signed_request as original

    def prepare(method: str, path: str, payload: Any, **kwargs: Any) -> Any:
        if isinstance(payload, dict) and breaks(payload):
            raise RuntimeError("key store unavailable")
        return original(method, path, payload, **kwargs)

    monkeypatch.setattr(core_client, "prepare_signed_request", prepare)


def test_credential_failure_on_a_retry_blocks_under_fail_open(
    core, make_engine, ran, fast_retries, monkeypatch
) -> None:
    attempts: list[int] = []

    def second_task_start(payload: dict) -> bool:
        if payload.get("event_type") != "ActivityStarted":
            return False
        attempts.append(1)
        return len(attempts) > 1

    _break_signing(monkeypatch, breaks=second_task_start)
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [ok(), ok(), httpx.Response(503)]

    with pytest.raises(OpenBoxError, match="credentials"):
        agent.execute_task(make_task(agent))
    assert ran == []


def test_operation_that_cannot_be_signed_does_not_run(
    core, make_engine, task_body, server, monkeypatch
) -> None:
    agent = make_agent()
    task_body(lambda a, t: requests.get(server.url, timeout=5).text)
    bind(make_engine(governance_policy="fail_open"), agent)
    _break_signing(monkeypatch, breaks=lambda payload: bool(payload.get("hook_trigger")))

    with pytest.raises(RuntimeError, match="key store unavailable"):
        agent.execute_task(make_task(agent))
    assert server.hits == 0


# ── Approval decisions ───────────────────────────────────────────────────

NON_DECISIONS = [
    pytest.param({"action": "Allow"}, id="mixed-case"),
    pytest.param({"action": " allow "}, id="padded"),
    pytest.param({"action": "ALLOW"}, id="upper-case"),
    pytest.param({"id": "a-1"}, id="missing"),
    pytest.param({"action": None}, id="null"),
    pytest.param({"action": "monitor"}, id="unknown"),
    pytest.param({"action": "rejected"}, id="not-a-verdict"),
]


@pytest.mark.parametrize("reply", NON_DECISIONS)
def test_approval_wait_continues_past_a_non_decision(core, make_engine, ran, reply) -> None:
    agent = _agent(make_engine)
    core.queue = [ALLOW, ALLOW, {"verdict": "require_approval"}, reply, {"action": "allow"}]

    agent.execute_task(make_task(agent))
    assert ran == ["Find information"]
    assert len(core.approval_requests) == 2


@pytest.mark.parametrize(
    ("reply", "approved"),
    [
        pytest.param({"action": "monitor"}, False, id="non-decision-blocks"),
        pytest.param({"action": "allow"}, True, id="exact-allow-approves"),
    ],
)
def test_approval_past_its_expiry(core, make_engine, ran, reply, approved) -> None:
    agent = _agent(make_engine)
    expired = {**reply, "approval_expiration_time": "2000-01-01T00:00:00Z"}
    core.queue = [ALLOW, ALLOW, {"verdict": "require_approval"}, expired]

    if approved:
        agent.execute_task(make_task(agent))
        assert ran == ["Find information"]
    else:
        with pytest.raises(ApprovalExpiredError):
            agent.execute_task(make_task(agent))
        assert ran == []


# ── The event loop ───────────────────────────────────────────────────────


async def _loop_ticks(work: Awaitable[Any]) -> tuple[int, float]:
    """Run ``work``; return how often a 10 ms ticker ran meanwhile, and the time."""
    ticks = 0
    done = False

    async def ticker() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    started = time.monotonic()
    try:
        await work
    finally:
        elapsed = time.monotonic() - started
        done = True
        await tick_task
    return ticks, elapsed


@pytest.fixture
def async_get(monkeypatch, server) -> None:
    """The task body is one request through httpx.AsyncClient."""
    from crewai import Agent

    async def aexecute_task(self: Any, task: Any, context: Any = None, tools: Any = None) -> str:
        async with httpx.AsyncClient() as client:
            return (await client.get(server.url)).text

    monkeypatch.setattr(Agent, "aexecute_task", aexecute_task)


async def test_async_operation_outage_retries_off_the_event_loop(
    core, make_engine, server, async_get
) -> None:
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [ok(), ok(), ok()] + [httpx.ConnectError("connection refused")] * 3

    ticks, elapsed = await _loop_ticks(agent.aexecute_task(make_task(agent)))
    assert server.hits == 1
    assert elapsed >= 0.5  # 0.2 s + 0.4 s of retry backoff
    assert ticks >= 20, f"event loop stalled: {ticks} ticks in {elapsed:.2f}s"


async def test_async_operation_approval_wait_is_off_the_event_loop(
    core, make_engine, server, async_get
) -> None:
    agent = _agent(make_engine, hitl_poll_interval=0.1)
    core.queue = [ALLOW, ALLOW, ALLOW, {"verdict": "require_approval"}]
    core.queue += [{"action": "require_approval"}] * 2 + [{"action": "allow"}]

    ticks, elapsed = await _loop_ticks(agent.aexecute_task(make_task(agent)))
    assert server.hits == 1
    assert len(core.approval_requests) == 3
    assert ticks >= 10, f"event loop stalled: {ticks} ticks in {elapsed:.2f}s"
