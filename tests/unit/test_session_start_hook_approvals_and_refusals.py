"""The session-start verdict, hook approvals that do not approve, and refusals.

- WorkflowStarted: BLOCK/HALT stop the agent before any task runs, and the
  run is closed with a best-effort WorkflowFailed. REQUIRE_APPROVAL waits on
  the event's own activity_id and resumes once when approved; a rejection,
  an expiry or HITL off stops it the same way.
- A hooked operation whose approval does not approve is stopped as a BLOCK
  verdict would stop it: the stop is recorded, so a tool that swallows the
  error cannot let the task go on.
- A 402 or ``refusal: true`` is an ``openbox.GovernanceBlockedError`` on
  tasks, approval polls and hooks alike, carrying Core's refusal fields.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest
import requests
from crewai import Crew, Process
from openbox_core.errors import ApprovalExpiredError
from openbox_core.errors import GovernanceRefusedError as CoreRefusedError

from openbox import (
    GovernanceAPIError,
    GovernanceBlockedError,
    GovernanceHaltError,
    OpenBoxAuthError,
)

from .conftest import ALLOW, CREW_NAME, bind, make_agent, make_task

APPROVAL = {"verdict": "require_approval", "reason": "new tenant"}


def ok(body: Any = ALLOW) -> httpx.Response:
    return httpx.Response(200, json=body)


@pytest.fixture
def ran(task_body) -> list[str]:
    calls: list[str] = []
    task_body(lambda agent, task: calls.append(task.description) or "done")
    return calls


def _evaluates(core) -> list[str]:
    return [r.url.path for r in core.requests if r.url.path.endswith("/governance/evaluate")]


def _agent(make_engine, **options: Any):
    agent = make_agent()
    bind(make_engine(**options), agent)
    return agent


def _assert_stopped_before_any_task(
    core, agent, ran, error_type: str, *, closed: bool = True
) -> None:
    assert ran == []
    assert core.events("SignalReceived") == []
    assert core.events("ActivityStarted") == []
    assert agent._session_id is None and not agent._session_started
    if not closed:
        assert core.events("WorkflowFailed") == []
        return
    (close,) = core.events("WorkflowFailed")
    assert close["error"]["type"] == error_type
    assert close["error"]["message"]
    assert close["activity_id"] == f"{close['run_id']}-wf"


# ── WorkflowStarted ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("verdict", "error"),
    [
        pytest.param(
            {"verdict": "block", "reason": "agent paused"}, GovernanceBlockedError, id="block"
        ),
        pytest.param(
            {"verdict": "halt", "reason": "agent retired"}, GovernanceHaltError, id="halt"
        ),
    ],
)
def test_session_start_stop_verdict_stops_before_any_task(
    core, make_engine, ran, verdict, error
) -> None:
    agent = _agent(make_engine)
    core.queue = [verdict]

    with pytest.raises(error, match=verdict["reason"]):
        agent.execute_task(make_task(agent))
    # A HALT has already terminated the run on Core: no close is sent, as
    # close_session skips it after a HALT. A BLOCK leaves it open: it is closed.
    halted = error is GovernanceHaltError
    _assert_stopped_before_any_task(core, agent, ran, error.__name__, closed=not halted)
    assert agent._halted is halted


async def test_async_session_start_block_stops_before_any_task(core, make_engine, ran) -> None:
    agent = _agent(make_engine)
    core.queue = [{"verdict": "block", "reason": "agent paused"}]

    with pytest.raises(GovernanceBlockedError, match="agent paused"):
        await agent.aexecute_task(make_task(agent))
    _assert_stopped_before_any_task(core, agent, ran, "GovernanceBlockedError")


def test_session_start_block_stops_the_crew(core, make_engine, ran) -> None:
    researcher, writer = make_agent(), make_agent("Writer", "OPENBOX_WRITER")
    crew = Crew(
        name=CREW_NAME,
        agents=[researcher, writer],
        tasks=[make_task(researcher), make_task(writer)],
        process=Process.sequential,
    )
    core.queue = [{"verdict": "block", "reason": "agent paused"}]

    with pytest.raises(GovernanceBlockedError, match="agent paused"):
        make_engine().govern(crew).kickoff()
    assert ran == []
    assert len(core.events("WorkflowStarted")) == 1  # the writer never started
    assert len(core.events("WorkflowFailed")) == 1  # closed once, not again at cleanup


def test_failed_close_never_hides_the_session_start_stop(core, make_engine, ran) -> None:
    agent = _agent(make_engine)
    core.replies = [
        httpx.Response(200, json={"verdict": "block", "reason": "agent paused"}),
        httpx.Response(402, json={"refusal_reason": "EVALUATION_CAP_REACHED"}),
    ]

    with pytest.raises(GovernanceBlockedError, match="agent paused"):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert agent._session_id is None


def test_session_start_refusal_sends_no_close(core, make_engine, ran) -> None:
    """Core refuses before it starts the governance workflow (the billing
    pre-flight returns 402 first), so no run was opened and a close would
    only be refused again."""
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [httpx.Response(402, json={"refusal_reason": "EVALUATION_CAP_REACHED"})]

    with pytest.raises(CoreRefusedError):
        agent.execute_task(make_task(agent))
    _assert_stopped_before_any_task(core, agent, ran, "", closed=False)
    assert len(_evaluates(core)) == 1


def test_fail_closed_outage_at_session_start_spends_one_retry_budget(
    core, make_engine, ran, fast_retries
) -> None:
    """Core never answered, so there is no run to close, and a close would
    spend a second full retry budget against the same Core before the caller
    sees the stop."""
    agent = _agent(make_engine, governance_policy="fail_closed")
    core.replies = [httpx.Response(503)] * 6

    with pytest.raises(GovernanceAPIError):
        agent.execute_task(make_task(agent))
    attempts = len(_evaluates(core))
    _assert_stopped_before_any_task(core, agent, ran, "", closed=False)
    assert attempts == 3, f"{attempts} evaluate attempts for one stop"


def test_failed_close_of_a_stopped_session_is_not_logged_as_fail_open(
    core, make_engine, ran, fast_retries, caplog
) -> None:
    """The close is telemetry: no action depends on it. When Core cannot take
    it, that is a WARNING, never the "action allowed without policy
    evaluation" alarm."""
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [ok({"verdict": "block", "reason": "agent paused"})] + [httpx.Response(500)] * 3

    with caplog.at_level(logging.WARNING), pytest.raises(GovernanceBlockedError):
        agent.execute_task(make_task(agent))
    assert ran == []
    alarms = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert alarms == [], [r.getMessage() for r in alarms]
    assert any(
        r.levelno == logging.WARNING and "telemetry not delivered" in r.getMessage()
        for r in caplog.records
    )


def test_halt_at_session_start_is_not_closed_or_logged_as_fail_open(
    core, make_engine, ran, fast_retries, caplog
) -> None:
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [ok({"verdict": "halt", "reason": "agent retired"})] + [httpx.Response(500)] * 3

    with caplog.at_level(logging.ERROR), pytest.raises(GovernanceHaltError):
        agent.execute_task(make_task(agent))
    assert len(_evaluates(core)) == 1
    assert not [r for r in caplog.records if "without policy evaluation" in r.getMessage()]


async def test_cancelled_session_start_approval_wait_closes_the_run(
    core, make_engine, ran
) -> None:
    agent = _agent(make_engine)
    core.queue = [APPROVAL] + [{"action": "require_approval"}] * 500
    task = asyncio.ensure_future(agent.aexecute_task(make_task(agent)))
    while not core.approval_requests:
        await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert ran == [] and agent._session_id is None
    (close,) = core.events("WorkflowFailed")
    assert close["error"]["type"] == "CancelledError"
    assert close["activity_id"] == f"{close['run_id']}-wf"


@pytest.mark.parametrize("where", ["session-start", "task", "operation"])
def test_allow_arriving_with_expired_is_approved(
    core, make_engine, task_body, server, where
) -> None:
    """A human allow that arrives with the expiry flag was decided before the
    approval expired, so it stands (PROD-1246)."""
    calls: list[str] = []
    task_body(lambda a, t: calls.append(requests.get(server.url, timeout=5).text) or "done")
    agent = _agent(make_engine)
    approved = {"action": "allow", "expired": True}
    approval_at = {"session-start": 0, "task": 2, "operation": 3}[where]
    queue: list[Any] = [ALLOW] * 6
    queue[approval_at] = APPROVAL
    queue.insert(approval_at + 1, approved)
    core.queue = queue

    agent.execute_task(make_task(agent))
    assert len(calls) == 1 and server.hits == 1
    assert len(core.approval_requests) == 1


def test_session_start_approval_resumes_once(core, make_engine, ran) -> None:
    agent = _agent(make_engine)
    core.queue = [APPROVAL, {"action": "require_approval"}, {"action": "allow"}]

    agent.execute_task(make_task(agent))
    assert ran == ["Find information"]
    (started,) = core.events("WorkflowStarted")
    poll = {k: started[k] for k in ("workflow_id", "run_id", "activity_id")}
    assert poll["activity_id"] == f"{started['run_id']}-wf"
    assert core.approval_requests == [poll, poll]
    assert len(core.events("SignalReceived")) == 1


@pytest.mark.parametrize(
    ("options", "reply", "error", "match"),
    [
        pytest.param(
            {},
            {"action": "block", "reason": "no"},
            GovernanceBlockedError,
            "rejected",
            id="rejected",
        ),
        pytest.param({}, {"expired": True}, ApprovalExpiredError, "", id="expired"),
        pytest.param(
            {"hitl_enabled": False}, None, GovernanceBlockedError, "HITL is disabled", id="hitl-off"
        ),
    ],
)
def test_session_start_approval_that_does_not_approve_stops(
    core, make_engine, ran, options, reply, error, match
) -> None:
    agent = _agent(make_engine, **options)
    core.queue = [APPROVAL] + ([reply] if reply else [])

    with pytest.raises(error, match=match):
        agent.execute_task(make_task(agent))
    _assert_stopped_before_any_task(core, agent, ran, error.__name__)


# ── Hook approvals that do not approve ───────────────────────────────────


@pytest.fixture
def swallowing_tool(task_body, server) -> list[str]:
    """A task body that, like a CrewAI tool wrapper, swallows the request's error."""
    caught: list[str] = []

    def body(agent: Any, task: Any) -> str:
        try:
            requests.get(server.url, timeout=5)
        except Exception as exc:
            caught.append(type(exc).__name__)
            return f"tool error: {exc}"
        return "ok"

    task_body(body)
    return caught


@pytest.mark.parametrize(
    ("options", "poll", "error", "match"),
    [
        pytest.param(
            {},
            {"action": "block", "reason": "no"},
            GovernanceBlockedError,
            "rejected",
            id="rejected",
        ),
        pytest.param(
            {},
            {"action": "halt", "reason": "stop all"},
            GovernanceHaltError,
            "stop all",
            id="halted",
        ),
        pytest.param({}, {"expired": True}, GovernanceBlockedError, "expired", id="expired"),
        pytest.param(
            {"hitl_enabled": False}, None, GovernanceBlockedError, "HITL is disabled", id="hitl-off"
        ),
    ],
)
def test_swallowed_hook_approval_stop_still_stops_the_task(
    core, make_engine, server, swallowing_tool, options, poll, error, match
) -> None:
    agent = _agent(make_engine, **options)
    core.queue = [ALLOW, ALLOW, ALLOW, {"verdict": "require_approval"}] + ([poll] if poll else [])

    with pytest.raises(error, match=match):
        agent.execute_task(make_task(agent))
    assert swallowing_tool  # the tool did swallow it
    assert server.hits == 0
    assert agent._halted is (error is GovernanceHaltError)


async def test_async_swallowed_hook_approval_stop_still_stops_the_task(
    core, make_engine, server, monkeypatch
) -> None:
    from crewai import Agent

    async def aexecute_task(self: Any, task: Any, context: Any = None, tools: Any = None) -> str:
        try:
            async with httpx.AsyncClient() as client:
                await client.get(server.url)
        except Exception as exc:
            return f"tool error: {exc}"
        return "ok"

    monkeypatch.setattr(Agent, "aexecute_task", aexecute_task)
    agent = _agent(make_engine)
    core.queue = [ALLOW, ALLOW, ALLOW, {"verdict": "require_approval"}, {"action": "block"}]

    with pytest.raises(GovernanceBlockedError, match="rejected"):
        await agent.aexecute_task(make_task(agent))
    assert server.hits == 0


# ── Refusals as openbox.GovernanceBlockedError ───────────────────────────

CAP_REACHED = {
    "message": "evaluation cap reached",
    "refusal_reason": "EVALUATION_CAP_REACHED",
    "upgrade_url": "https://platform.openbox.ai/billing",
}


def _assert_refusal_fields(error: BaseException, status: int) -> None:
    from openbox import GovernanceRefusedError

    assert isinstance(error, GovernanceRefusedError)
    assert isinstance(error, CoreRefusedError)
    assert error.status_code == status
    assert error.refusal_reason == "EVALUATION_CAP_REACHED"
    assert error.upgrade_url == CAP_REACHED["upgrade_url"]
    assert "evaluation cap reached" in str(error)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        pytest.param(402, CAP_REACHED, id="402"),
        pytest.param(503, {**CAP_REACHED, "refusal": True}, id="refusal-flag"),
    ],
)
def test_task_refusal_is_a_governance_blocked_error(core, make_engine, ran, status, body) -> None:
    agent = _agent(make_engine, governance_policy="fail_open")
    core.replies = [ok(), ok(), httpx.Response(status, json=body)]

    with pytest.raises(GovernanceBlockedError) as caught:
        agent.execute_task(make_task(agent))
    assert ran == []
    _assert_refusal_fields(caught.value, status)


def test_approval_poll_refusal_is_a_governance_blocked_error(core, make_engine, ran) -> None:
    agent = _agent(make_engine)
    core.queue = [ALLOW, ALLOW, APPROVAL]
    core.approval_replies = [httpx.Response(402, json=CAP_REACHED)]

    with pytest.raises(GovernanceBlockedError) as caught:
        agent.execute_task(make_task(agent))
    assert ran == []
    _assert_refusal_fields(caught.value, 402)


@pytest.mark.parametrize("status", [401, 403])
def test_operation_401_403_raise_openbox_auth_error_as_on_a_task(
    core, make_engine, task_body, server, status
) -> None:
    """A 401/403 on a hooked operation is the same OpenBoxAuthError a task
    raises, still a refusal carrying Core's status."""
    agent = make_agent()
    task_body(lambda a, t: requests.get(server.url, timeout=5).text)
    bind(make_engine(governance_policy="fail_open"), agent)
    core.replies = [ok(), ok(), ok(), httpx.Response(status, json={"error": "bad key"})]

    with pytest.raises(OpenBoxAuthError) as caught:
        agent.execute_task(make_task(agent))
    assert server.hits == 0
    assert isinstance(caught.value, CoreRefusedError)
    assert caught.value.status_code == status


def test_hook_refusal_keeps_cores_refusal_fields(core, make_engine, task_body, server) -> None:
    agent = make_agent()
    task_body(lambda a, t: requests.get(server.url, timeout=5).text)
    bind(make_engine(), agent)
    core.replies = [ok(), ok(), ok(), httpx.Response(402, json=CAP_REACHED)]

    with pytest.raises(GovernanceBlockedError) as caught:
        agent.execute_task(make_task(agent))
    assert server.hits == 0
    _assert_refusal_fields(caught.value, 402)
