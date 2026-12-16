"""Governance HTTP client for the OpenBox Core API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from openbox._version import __version__
from openbox.core.aip_signing import AgentIdentity, build_signed_identity_headers
from openbox.core.config import GovernanceConfig
from openbox.core.constants import APPROVAL_PATH, AUTH_VALIDATE_PATH, EVALUATE_PATH
from openbox.core.errors import (
    GovernanceAPIError,
    GovernanceApprovalExpiredError,
    OpenBoxAuthError,
    OpenBoxNetworkError,
    OpenBoxSigningError,
)
from openbox.core.trace_logger import AgentTraceLogger
from openbox.core.types import ApprovalResponse, GovernanceResponse, Verdict
from openbox.core.workload_auth import WorkloadAuth
from openbox.core.workload_identity import WORKLOAD_TOKEN_HEADER, extract_reason_code
from openbox.utils import parse_iso8601_utc, suppress_governance_http, validate_url

logger = logging.getLogger("openbox")


class GovernanceClient:
    """HTTP client for the OpenBox Core governance API."""

    def __init__(self, api_url: str, config: GovernanceConfig) -> None:
        self._api_url = validate_url(api_url)
        if config.on_api_error != "fail_closed":
            raise GovernanceAPIError("Protected calls require fail_closed")
        self._config = config
        self._http = httpx.Client(timeout=config.api_timeout)
        self._async_http = httpx.AsyncClient(timeout=config.api_timeout)
        self._debug = config.debug_log
        self._traces: dict[str, AgentTraceLogger] = {}
        self._workload_auth: dict[tuple[str, AgentIdentity | None, bytes], WorkloadAuth] = {}
        self._workload_lock = threading.Lock()

    def _get_workload_auth(
        self, api_key: str, identity: AgentIdentity | None, private_key: str | None
    ) -> WorkloadAuth | None:
        if private_key is None:
            return None
        normalized = private_key.strip()
        cache_key = (api_key, identity, hashlib.sha256(normalized.encode()).digest())
        with self._workload_lock:
            auth = self._workload_auth.get(cache_key)
            if auth is None:
                auth = WorkloadAuth(normalized)
                self._workload_auth[cache_key] = auth
            return auth

    def _prepare_request(
        self,
        api_key: str,
        method: str,
        pathname: str,
        body: str,
        identity: AgentIdentity | None,
        workload_private_key: str | None,
    ) -> tuple[str, dict[str, str]]:
        auth = self._get_workload_auth(api_key, identity, workload_private_key)
        token = (
            auth.token(self._http, self._api_url, self.build_auth_headers(api_key))
            if auth
            else None
        )
        return self._request_headers(api_key, method, pathname, body, identity, token)

    async def _aprepare_request(
        self,
        api_key: str,
        method: str,
        pathname: str,
        body: str,
        identity: AgentIdentity | None,
        workload_private_key: str | None,
    ) -> tuple[str, dict[str, str]]:
        auth = self._get_workload_auth(api_key, identity, workload_private_key)
        token = (
            await auth.atoken(self._http, self._api_url, self.build_auth_headers(api_key))
            if auth
            else None
        )
        return self._request_headers(api_key, method, pathname, body, identity, token)

    def _request_headers(
        self,
        api_key: str,
        method: str,
        pathname: str,
        body: str,
        identity: AgentIdentity | None,
        token: str | None,
    ) -> tuple[str, dict[str, str]]:
        if token is not None:
            headers = self.build_auth_headers(api_key)
            headers[WORKLOAD_TOKEN_HEADER] = token
            pathname = pathname.replace("/api/v1/", "/api/v3/", 1)
        else:
            headers = self.build_request_headers(
                api_key=api_key, method=method, pathname=pathname, body=body, identity=identity
            )
        return self._api_url + pathname, headers

    @staticmethod
    def _raise_auth_error(response: httpx.Response, headers: dict[str, str]) -> None:
        if response.status_code not in (401, 403):
            return
        if WORKLOAD_TOKEN_HEADER in headers or "X-OpenBox-Agent-DID" in headers:
            reason = extract_reason_code(response.content)
            if reason:
                raise OpenBoxSigningError("OpenBox identity proof was rejected.", reason)
        raise OpenBoxAuthError(
            f"Invalid API key or identity (HTTP {response.status_code}). "
            "Check your credentials at dashboard.openbox.ai"
        )

    def _get_trace(self, api_key: str) -> AgentTraceLogger | None:
        if not self._debug:
            return None
        suffix = api_key[-8:]
        if suffix not in self._traces:
            self._traces[suffix] = AgentTraceLogger(suffix, self._api_url)
        return self._traces[suffix]

    def validate_api_key(
        self,
        api_key: str,
        identity: AgentIdentity | None = None,
        *,
        workload_private_key: str | None = None,
    ) -> None:
        url, headers = self._prepare_request(
            api_key,
            "GET",
            AUTH_VALIDATE_PATH,
            "",
            identity,
            workload_private_key,
        )

        try:
            with suppress_governance_http():
                response = self._http.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise OpenBoxNetworkError(
                f"Cannot reach OpenBox Core at {self._api_url}: {exc}"
            ) from exc

        if response.status_code == 200:
            return
        self._raise_auth_error(response, headers)
        raise OpenBoxNetworkError(
            f"Cannot reach OpenBox Core at {self._api_url}: HTTP {response.status_code}"
        )

    def evaluate(
        self,
        payload: dict[str, Any],
        api_key: str,
        identity: AgentIdentity | None = None,
        *,
        idempotency_key: str | None = None,
        workload_private_key: str | None = None,
    ) -> GovernanceResponse:
        key = idempotency_key if idempotency_key is not None else str(uuid.uuid4())
        if (
            not key
            or len(key) > 200
            or not key.isascii()
            or not key.isprintable()
            or " " in key
            or "," in key
            or "idempotency_key_sha256" in payload
        ):
            raise GovernanceAPIError("Invalid operation key")
        deadline = time.monotonic() + min(30, self._config.api_timeout)
        body = json.dumps(
            {**payload, "idempotency_key_sha256": hashlib.sha256(key.encode()).hexdigest()},
            allow_nan=False,
        )
        for attempt in range(3):
            url, headers = self._prepare_request(
                api_key, "POST", EVALUATE_PATH, body, identity, workload_private_key
            )
            headers["Idempotency-Key"] = key
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                with suppress_governance_http():
                    response = self._http.post(url, content=body, headers=headers, timeout=left)
                self._raise_auth_error(response, headers)
                if time.monotonic() >= deadline:
                    break
                if response.status_code == 200:
                    data = response.json()
                    result = GovernanceResponse.from_dict(data)
                    trace = self._get_trace(api_key)
                    if trace:
                        trace.log(httpx.URL(url).path, payload, data)
                    return result
                if response.status_code in (429, 503) and attempt < 2:
                    retry = response.headers.get("Retry-After", "")
                    if retry.isdecimal() and response.json().get("retryable") is True:
                        delay = int(retry) + random.uniform(0, 0.05)
                        if time.monotonic() + delay < deadline:
                            time.sleep(delay)
                            continue
                raise GovernanceAPIError(f"Governance refused (HTTP {response.status_code})")
            except (httpx.HTTPError, TypeError, ValueError, AttributeError) as exc:
                raise GovernanceAPIError("Unverified evaluation") from exc
        raise GovernanceAPIError("Governance deadline exceeded")

    def poll_approval(
        self,
        workflow_id: str,
        run_id: str,
        activity_id: str,
        api_key: str,
        identity: AgentIdentity | None = None,
        *,
        workload_private_key: str | None = None,
    ) -> ApprovalResponse:
        """Single approval poll using the active authentication route."""
        payload = {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "activity_id": activity_id,
        }
        body = json.dumps(payload)
        url, headers = self._prepare_request(
            api_key,
            "POST",
            APPROVAL_PATH,
            body,
            identity,
            workload_private_key,
        )

        try:
            with suppress_governance_http():
                response = self._http.post(url, content=body, headers=headers)
            self._raise_auth_error(response, headers)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("Approval poll failed at %s: %s", url, exc)
            raise GovernanceAPIError(f"Approval poll failed: {exc}") from exc

        if response.status_code != 200:
            raise GovernanceAPIError("Approval response was not successful")
        data = response.json()
        trace = self._get_trace(api_key)
        if trace:
            trace.log(httpx.URL(url).path, payload, data)
        return ApprovalResponse.from_dict(data)

    def wait_for_approval(
        self,
        workflow_id: str,
        run_id: str,
        activity_id: str,
        api_key: str,
        identity: AgentIdentity | None = None,
        *,
        workload_private_key: str | None = None,
    ) -> GovernanceResponse:
        """Blocking HITL poll loop. Polls until the human decides or the window expires."""
        while True:
            approval = self.poll_approval(
                workflow_id,
                run_id,
                activity_id,
                api_key,
                identity,
                workload_private_key=workload_private_key,
            )

            if approval.verdict == Verdict.ALLOW:
                return GovernanceResponse(
                    verdict=Verdict.ALLOW,
                    reason=approval.reason,
                    approval_id=approval.approval_id,
                )

            if approval.verdict.should_stop():
                return GovernanceResponse(
                    verdict=approval.verdict,
                    reason=approval.reason,
                    approval_id=approval.approval_id,
                )

            if approval.approval_expiration_time:
                try:
                    expiry = parse_iso8601_utc(approval.approval_expiration_time)
                    if datetime.now(timezone.utc) >= expiry:
                        raise GovernanceApprovalExpiredError(
                            f"Approval expired at {approval.approval_expiration_time}"
                        )
                except ValueError:
                    logger.warning(
                        "Could not parse approval_expiration_time: %s",
                        approval.approval_expiration_time,
                    )

            logger.debug(
                "Approval pending for activity %s, polling again in %.1fs",
                activity_id,
                self._config.hitl_poll_interval,
            )
            time.sleep(self._config.hitl_poll_interval)

    async def aevaluate(
        self,
        payload: dict[str, Any],
        api_key: str,
        identity: AgentIdentity | None = None,
        *,
        idempotency_key: str | None = None,
        workload_private_key: str | None = None,
    ) -> GovernanceResponse:
        key = idempotency_key if idempotency_key is not None else str(uuid.uuid4())
        if (
            not key
            or len(key) > 200
            or not key.isascii()
            or not key.isprintable()
            or " " in key
            or "," in key
            or "idempotency_key_sha256" in payload
        ):
            raise GovernanceAPIError("Invalid operation key")
        deadline = time.monotonic() + min(30, self._config.api_timeout)
        body = json.dumps(
            {**payload, "idempotency_key_sha256": hashlib.sha256(key.encode()).hexdigest()},
            allow_nan=False,
        )
        for attempt in range(3):
            url, headers = await self._aprepare_request(
                api_key, "POST", EVALUATE_PATH, body, identity, workload_private_key
            )
            headers["Idempotency-Key"] = key
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                with suppress_governance_http():
                    response = await self._async_http.post(
                        url, content=body, headers=headers, timeout=left
                    )
                self._raise_auth_error(response, headers)
                if time.monotonic() >= deadline:
                    break
                if response.status_code == 200:
                    data = response.json()
                    result = GovernanceResponse.from_dict(data)
                    trace = self._get_trace(api_key)
                    if trace:
                        trace.log(httpx.URL(url).path, payload, data)
                    return result
                if response.status_code in (429, 503) and attempt < 2:
                    retry = response.headers.get("Retry-After", "")
                    if retry.isdecimal() and response.json().get("retryable") is True:
                        delay = int(retry) + random.uniform(0, 0.05)
                        if time.monotonic() + delay < deadline:
                            await asyncio.sleep(delay)
                            continue
                raise GovernanceAPIError(f"Governance refused (HTTP {response.status_code})")
            except (httpx.HTTPError, TypeError, ValueError, AttributeError) as exc:
                raise GovernanceAPIError("Unverified evaluation") from exc
        raise GovernanceAPIError("Governance deadline exceeded")

    async def apoll_approval(
        self,
        workflow_id: str,
        run_id: str,
        activity_id: str,
        api_key: str,
        identity: AgentIdentity | None = None,
        *,
        workload_private_key: str | None = None,
    ) -> ApprovalResponse:
        """Async approval poll using the active authentication route."""
        payload = {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "activity_id": activity_id,
        }
        body = json.dumps(payload)
        url, headers = await self._aprepare_request(
            api_key,
            "POST",
            APPROVAL_PATH,
            body,
            identity,
            workload_private_key,
        )

        try:
            with suppress_governance_http():
                response = await self._async_http.post(url, content=body, headers=headers)
            self._raise_auth_error(response, headers)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("Approval poll failed at %s: %s", url, exc)
            raise GovernanceAPIError(f"Approval poll failed: {exc}") from exc

        if response.status_code != 200:
            raise GovernanceAPIError("Approval response was not successful")
        data = response.json()
        trace = self._get_trace(api_key)
        if trace:
            trace.log(httpx.URL(url).path, payload, data)
        return ApprovalResponse.from_dict(data)

    async def await_for_approval(
        self,
        workflow_id: str,
        run_id: str,
        activity_id: str,
        api_key: str,
        identity: AgentIdentity | None = None,
        *,
        workload_private_key: str | None = None,
    ) -> GovernanceResponse:
        """Async HITL poll loop. Uses asyncio.sleep instead of time.sleep."""
        while True:
            approval = await self.apoll_approval(
                workflow_id,
                run_id,
                activity_id,
                api_key,
                identity,
                workload_private_key=workload_private_key,
            )

            if approval.verdict == Verdict.ALLOW:
                return GovernanceResponse(
                    verdict=Verdict.ALLOW,
                    reason=approval.reason,
                    approval_id=approval.approval_id,
                )

            if approval.verdict.should_stop():
                return GovernanceResponse(
                    verdict=approval.verdict,
                    reason=approval.reason,
                    approval_id=approval.approval_id,
                )

            if approval.approval_expiration_time:
                try:
                    expiry = parse_iso8601_utc(approval.approval_expiration_time)
                    if datetime.now(timezone.utc) >= expiry:
                        raise GovernanceApprovalExpiredError(
                            f"Approval expired at {approval.approval_expiration_time}"
                        )
                except ValueError:
                    logger.warning(
                        "Could not parse approval_expiration_time: %s",
                        approval.approval_expiration_time,
                    )

            logger.debug(
                "Approval pending for activity %s, polling again in %.1fs",
                activity_id,
                self._config.hitl_poll_interval,
            )
            await asyncio.sleep(self._config.hitl_poll_interval)

    def close(self) -> None:
        self._http.close()
        self._workload_auth.clear()

    async def aclose(self) -> None:
        await self._async_http.aclose()
        self._http.close()
        self._workload_auth.clear()

    def __enter__(self) -> GovernanceClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    async def __aenter__(self) -> GovernanceClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    @staticmethod
    def build_auth_headers(api_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-OpenBox-SDK-Version": __version__,
        }

    @staticmethod
    def build_request_headers(
        *,
        api_key: str,
        method: str,
        pathname: str,
        body: str,
        identity: AgentIdentity | None = None,
    ) -> dict[str, str]:
        headers = GovernanceClient.build_auth_headers(api_key)
        if identity is not None:
            headers.update(
                build_signed_identity_headers(
                    method=method,
                    pathname=pathname,
                    body=body,
                    identity=identity,
                )
            )
        return headers
