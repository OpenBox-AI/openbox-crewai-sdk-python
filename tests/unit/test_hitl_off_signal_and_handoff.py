"""Verdicts the CrewAI layer itself enforces.

- REQUIRE_APPROVAL with HITL off (``hitl_enabled=False`` or a crew in
  ``exclude_crews_hitl``): nothing waits for the approval, so the task or
  operation does not run, whatever ``on_fallback`` says.
- The prompt signal (SignalReceived): BLOCK/HALT stop the run. It carries its
  own ``activity_id``, so REQUIRE_APPROVAL waits on it like a task does.
- Handoff: BLOCK/HALT stop the delegated task. A Handoff carries no
  ``activity_id``, which Core's approval poll needs, so REQUIRE_APPROVAL
  blocks. An outage follows ``on_api_error`` and a refusal blocks.
- An evaluation that reaches no governed session follows ``on_api_error``
  and logs at ERROR.
"""

from __future__ import annotations

import base64
import logging
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from openbox_core.contracts.results import Verdict
from openbox_core.errors import GovernanceAPIError
from openbox_core.errors import GovernanceBlockedError as CoreBlockedError

from openbox import GovernanceBlockedError, GovernanceHaltError
from openbox._context import multi_agent_session_id_var

from .conftest import ALLOW, CREW_NAME, bind, make_agent, make_task

STOPS = [
    pytest.param({"verdict": "block", "reason": "not here"}, GovernanceBlockedError, id="block"),
    pytest.param({"verdict": "halt", "reason": "session over"}, GovernanceHaltError, id="halt"),
]


@pytest.fixture
def ran(task_body) -> list[str]:
    calls: list[str] = []
    task_body(lambda agent, task: calls.append(task.description) or "done")
    return calls


# ── REQUIRE_APPROVAL with HITL off ───────────────────────────────────────

HITL_OFF = [
    pytest.param({"hitl_enabled": False}, id="hitl-disabled"),
    pytest.param({"exclude_crews_hitl": {CREW_NAME}}, id="crew-excluded"),
]


@pytest.mark.parametrize("options", HITL_OFF)
def test_require_approval_with_hitl_off_blocks_the_task(core, make_engine, ran, options) -> None:
    agent = make_agent()
    bind(make_engine(**options), agent)
    core.queue = [ALLOW, ALLOW, {"verdict": "require_approval", "reason": "over $10k"}]

    with pytest.raises(GovernanceBlockedError, match="HITL is disabled.*over \\$10k"):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert core.approval_requests == []


async def test_async_require_approval_with_hitl_off_blocks_the_task(
    core, make_engine, ran
) -> None:
    agent = make_agent()
    bind(make_engine(hitl_enabled=False), agent)
    core.queue = [ALLOW, ALLOW, {"verdict": "require_approval"}]

    with pytest.raises(GovernanceBlockedError, match="HITL is disabled"):
        await agent.aexecute_task(make_task(agent))
    assert ran == []


@pytest.mark.parametrize("options", HITL_OFF)
def test_require_approval_with_hitl_off_blocks_the_operation(
    core, make_engine, task_body, server, options
) -> None:
    agent = make_agent()
    task_body(lambda a, t: requests.get(server.url, timeout=5).text)
    bind(make_engine(**options), agent)
    core.queue = [ALLOW, ALLOW, ALLOW, {"verdict": "require_approval"}]

    with pytest.raises(GovernanceBlockedError, match="HITL is disabled"):
        agent.execute_task(make_task(agent))
    assert server.hits == 0
    assert core.approval_requests == []


# ── The prompt signal ────────────────────────────────────────────────────


@pytest.mark.parametrize(("verdict", "error"), STOPS)
def test_prompt_signal_stop_verdict_stops_the_run(core, make_engine, ran, verdict, error) -> None:
    agent = make_agent()
    bind(make_engine(), agent)
    core.queue = [ALLOW, verdict]

    with pytest.raises(error, match=verdict["reason"]):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert core.events("ActivityStarted") == []
    assert agent._halted is (verdict["verdict"] == "halt")


def test_prompt_signal_approval_is_polled_on_its_own_activity_id(core, make_engine, ran) -> None:
    agent = make_agent()
    bind(make_engine(), agent)
    core.queue = [ALLOW, {"verdict": "require_approval"}, {"action": "require_approval"}]
    core.queue += [{"action": "allow"}]

    agent.execute_task(make_task(agent))
    assert ran == ["Find information"]
    signal = core.events("SignalReceived")[0]
    poll = {k: signal[k] for k in ("workflow_id", "run_id", "activity_id")}
    assert core.approval_requests == [poll, poll]


def test_prompt_signal_rejected_approval_stops_the_run(core, make_engine, ran) -> None:
    agent = make_agent()
    bind(make_engine(), agent)
    core.queue = [ALLOW, {"verdict": "require_approval"}, {"action": "block", "reason": "no"}]

    with pytest.raises(GovernanceBlockedError, match="Approval rejected"):
        agent.execute_task(make_task(agent))
    assert ran == []
    assert core.events("ActivityStarted") == []


# ── Handoff ──────────────────────────────────────────────────────────────

# The writer's WorkflowStarted and prompt signal come before its Handoff.
BEFORE_HANDOFF = 5


def _seed() -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
    )

    raw = Ed25519PrivateKey.generate().private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
    )
    return base64.b64encode(raw).decode()


@pytest.fixture
def delegation(core, make_engine, task_body, monkeypatch):
    """Researcher delegates one task to Writer; both are DID agents."""
    monkeypatch.setenv("OPENBOX_RESEARCHER_DID", "did:aip:6ba7b810-9dad-51d1-80b4-00c04fd430c8")
    monkeypatch.setenv("OPENBOX_RESEARCHER_PRIVATE_KEY", _seed())
    monkeypatch.setenv("OPENBOX_WRITER_DID", "did:aip:6ba7b811-9dad-51d1-80b4-00c04fd430c8")
    monkeypatch.setenv("OPENBOX_WRITER_PRIVATE_KEY", _seed())
    researcher = make_agent()
    writer = make_agent("Writer", "OPENBOX_WRITER")
    ran: list[str] = []

    def body(agent: Any, task: Any) -> str:
        ran.append(agent.role)
        if agent is researcher:
            return writer.execute_task(make_task(writer, "Delegated"))
        return "written"

    task_body(body)

    def run(**options: Any) -> list[str]:
        bind(make_engine(**options), researcher, writer)
        session = multi_agent_session_id_var.set("mas-1")
        try:
            researcher.execute_task(make_task(researcher))
        finally:
            multi_agent_session_id_var.reset(session)
        return ran

    return SimpleNamespace(run=run, ran=ran)


def _handoff_reply(core, reply: dict) -> None:
    core.queue = [ALLOW] * BEFORE_HANDOFF + [reply]


@pytest.mark.parametrize(("verdict", "error"), STOPS)
def test_handoff_stop_verdict_stops_the_delegated_task(core, delegation, verdict, error) -> None:
    _handoff_reply(core, verdict)

    with pytest.raises(error, match=verdict["reason"]):
        delegation.run()
    assert delegation.ran == ["Researcher"]
    assert len(core.events("Handoff")) == 1
    assert len(core.events("ActivityStarted")) == 1  # the writer's task never started


def test_handoff_require_approval_blocks_without_polling(core, delegation) -> None:
    _handoff_reply(core, {"verdict": "require_approval", "reason": "needs a human"})

    with pytest.raises(GovernanceBlockedError, match="activity_id"):
        delegation.run()
    assert delegation.ran == ["Researcher"]
    assert core.approval_requests == []


def test_handoff_refusal_blocks_under_fail_open(core, delegation) -> None:
    core.status_overrides = [200] * BEFORE_HANDOFF + [402]

    with pytest.raises(CoreBlockedError):
        delegation.run(governance_policy="fail_open")
    assert delegation.ran == ["Researcher"]


@pytest.mark.parametrize("policy", ["fail_open", "fail_closed"])
def test_handoff_outage_follows_on_api_error(
    core, delegation, fast_retries, caplog, policy
) -> None:
    core.status_overrides = [200] * BEFORE_HANDOFF + [503] * 3

    with caplog.at_level(logging.ERROR):
        if policy == "fail_closed":
            with pytest.raises(GovernanceAPIError):
                delegation.run(governance_policy=policy)
            assert delegation.ran == ["Researcher"]
        else:
            delegation.run(governance_policy=policy)
            assert delegation.ran == ["Researcher", "Writer"]
    assert any(r.levelno == logging.ERROR for r in caplog.records)


# ── Unrouted evaluations ─────────────────────────────────────────────────


@pytest.mark.parametrize("policy", ["fail_open", "fail_closed"])
def test_unrouted_evaluation_follows_on_api_error_at_error(
    make_engine, caplog, policy
) -> None:
    engine = make_engine(governance_policy=policy)
    payload = {"event_type": "ActivityStarted", "workflow_id": "closed-session"}

    with caplog.at_level(logging.WARNING, logger="openbox"):
        if policy == "fail_closed":
            with pytest.raises(GovernanceAPIError):
                engine._router.evaluate(payload)
        else:
            result = engine._router.evaluate(payload)
            assert result.verdict is Verdict.ALLOW and result.fallback_used
    records = [r for r in caplog.records if "closed-session" in r.getMessage()]
    assert records and all(r.levelno == logging.ERROR for r in records)
