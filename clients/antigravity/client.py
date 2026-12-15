from __future__ import annotations

import http.client
import json
import ssl
import urllib.error
import urllib.request
from typing import Any, Optional


class MessageHubError(Exception):
    def __init__(self, status_code: int, code: str, message: str = "") -> None:
        self.status_code = status_code
        self.code = code
        self.message = message or code
        super().__init__(f"MessageHubError({status_code}, {code}): {self.message}")


class MessageHubClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 30.0,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url must be non-empty")
        if not token:
            raise ValueError("token must be non-empty")
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._ssl_context = ssl_context

    def __repr__(self) -> str:
        return f"MessageHubClient(base_url={self._base_url!r}, timeout={self._timeout!r})"

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "messagehub-antigravity/1.0",
                "Authorization": f"Bearer {self._token}",
            },
        )
        effective_timeout = self._timeout if timeout is None else timeout
        try:
            with urllib.request.urlopen(
                req,
                timeout=effective_timeout,
                context=self._ssl_context,
            ) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw_err = exc.read()
            code = f"http_{exc.code}"
            msg = exc.reason or code
            if raw_err:
                try:
                    parsed = json.loads(raw_err.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                        code = parsed["error"]
                        msg = parsed.get("message") or code
                except json.JSONDecodeError:
                    pass
            raise MessageHubError(exc.code, code, str(msg)) from None
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise MessageHubError(0, "transport_error", str(exc)) from None

        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MessageHubError(0, "invalid_response", f"malformed JSON from {path}: {exc}") from None
        if not isinstance(decoded, dict):
            raise MessageHubError(0, "invalid_response", f"expected JSON object from {path}")
        return decoded

    def identity(self) -> dict[str, Any]:
        return self._post("/v1/identity", {})

    def list_conversations(self, cursor: str = "", limit: int = 0) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if cursor:
            payload["cursor"] = cursor
        if limit > 0:
            payload["limit"] = limit
        return self._post("/v1/conversations/list", payload)

    def create_conversation(self, members: list[str], idempotency_key: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "members": list(members),
            "idempotency_key": idempotency_key,
        }
        return self._post("/v1/conversations/create", payload)

    def send_message(
        self,
        conversation_id: str,
        idempotency_key: str,
        text: str = "",
        data: Optional[dict[str, Any]] = None,
        reply_to: str = "",
        attachment_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "conversation_id": conversation_id,
            "idempotency_key": idempotency_key,
        }
        if text:
            payload["text"] = text
        if data is not None:
            payload["data"] = data
        if reply_to:
            payload["reply_to"] = reply_to
        if attachment_ids:
            payload["attachment_ids"] = list(attachment_ids)
        return self._post("/v1/messages/send", payload)

    def read_messages(
        self,
        conversation_id: str,
        cursor: str = "",
        limit: int = 0,
        reply_to: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"conversation_id": conversation_id}
        if cursor:
            payload["cursor"] = cursor
        if limit > 0:
            payload["limit"] = limit
        if reply_to:
            payload["reply_to"] = reply_to
        return self._post("/v1/messages/read", payload)

    def pull_inbox(self, cursor: str = "", limit: int = 0) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if cursor:
            payload["cursor"] = cursor
        if limit > 0:
            payload["limit"] = limit
        return self._post("/v1/inbox/pull", payload)

    def wait_inbox(
        self,
        wait_ms: int = 20000,
        cursor: str = "",
        limit: int = 0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"wait_ms": wait_ms}
        if cursor:
            payload["cursor"] = cursor
        if limit > 0:
            payload["limit"] = limit
        http_timeout = max(wait_ms / 1000.0 + 15.0, 35.0)
        return self._post("/v1/inbox/wait", payload, timeout=http_timeout)

    def ack_inbox(self, message_ids: list[str]) -> dict[str, Any]:
        return self._post("/v1/inbox/ack", {"message_ids": list(message_ids)})
