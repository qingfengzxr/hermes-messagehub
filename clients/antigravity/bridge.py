from __future__ import annotations

import json
import logging
import signal
import threading
from typing import Any, Callable, Optional

from .client import MessageHubClient, MessageHubError
from .config import BridgeConfig
from .runner import AgyResult, run_agy
from .state import JobStatus, StateStore

MAX_MESSAGE_TEXT_BYTES = 60 * 1024
_REPLY_REQUESTED_PREFIX = "[REPLY_REQUESTED]"
_TRUNCATION_SUFFIX = "\n...[truncated]"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _effective_depth_limit(incoming_message: dict[str, Any], max_reply_depth: int) -> int:
    raw_limit = incoming_message.get("reply_depth_limit")
    if _is_int(raw_limit) and raw_limit > 0:
        return min(max_reply_depth, raw_limit)
    return max_reply_depth


def truncate_utf8(text: str, max_bytes: int = MAX_MESSAGE_TEXT_BYTES) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = _TRUNCATION_SUFFIX.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    trimmed = encoded[:budget].decode("utf-8", errors="ignore")
    return trimmed + _TRUNCATION_SUFFIX


def _has_text_reply_marker(text: str) -> bool:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line == _REPLY_REQUESTED_PREFIX or line.startswith(_REPLY_REQUESTED_PREFIX + " "):
            return True
    return False


def decide_action(
    item: dict[str, Any],
    self_principal_id: str,
    max_reply_depth: int,
    allowed_senders: tuple[str, ...] = (),
) -> tuple[str, str]:
    msg = item.get("message") if isinstance(item.get("message"), dict) else item
    sender = str(msg.get("sender") or "")
    if sender == self_principal_id:
        return ("skip", "self_message")
    if msg.get("expired") is True:
        return ("skip", "expired")
    if allowed_senders and sender not in allowed_senders:
        return ("skip", "sender_not_allowed")

    data = msg.get("data")
    if isinstance(data, dict):
        if data.get("kind") == "receipt":
            return ("skip", "receipt")
        if data.get("reply_requested") is False:
            return ("skip", "reply_not_requested")

    reply_to = str(msg.get("reply_to") or "")
    if reply_to:
        explicit_flag = isinstance(data, dict) and data.get("reply_requested") is True
        text_marker = _has_text_reply_marker(str(msg.get("text") or ""))
        if not (explicit_flag or text_marker):
            return ("skip", "thread_reply_not_requested")
        reply_depth = msg.get("reply_depth")
        effective_limit = _effective_depth_limit(msg, max_reply_depth)
        if _is_int(reply_depth) and reply_depth >= effective_limit:
            return ("skip", "max_reply_depth_reached")

    return ("reply", "")


def format_reply_payload(
    raw_response: str,
    incoming_message: dict[str, Any],
    max_reply_depth: int,
) -> tuple[str, dict[str, Any]]:
    text = raw_response
    reply_requested = False

    if raw_response.startswith(_REPLY_REQUESTED_PREFIX):
        rest = raw_response[len(_REPLY_REQUESTED_PREFIX) :]
        if rest and rest[0] in (" ", "\n", "\r", "\t"):
            candidate = rest.lstrip(" \t\r\n")
            if candidate:
                text = candidate
                incoming_depth = incoming_message.get("reply_depth")
                next_depth = (incoming_depth + 1) if _is_int(incoming_depth) else 1
                effective_limit = _effective_depth_limit(incoming_message, max_reply_depth)
                reply_requested = next_depth < effective_limit

    safe_text = truncate_utf8(text, MAX_MESSAGE_TEXT_BYTES)
    return safe_text, {"reply_requested": reply_requested}


def _build_prompt(msg: dict[str, Any]) -> str:
    sender = str(msg.get("sender") or "unknown")
    conversation_id = str(msg.get("conversation_id") or "")
    text = str(msg.get("text") or "").strip()
    data = msg.get("data")
    if text:
        return f"[MessageHub from {sender} in {conversation_id}]\n{text}"
    if isinstance(data, dict) and data:
        serialized = json.dumps(data, ensure_ascii=False, sort_keys=True)
        return f"[MessageHub from {sender} in {conversation_id}]\n{serialized}"
    return f"[MessageHub from {sender} in {conversation_id}]\n(empty message)"


class Bridge:
    def __init__(
        self,
        config: BridgeConfig,
        client: MessageHubClient,
        store: StateStore,
        runner: Callable[..., AgyResult] = run_agy,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.config = config
        self.client = client
        self.store = store
        self.runner = runner
        self.log = logger or logging.getLogger("antigravity.bridge")
        self._self_principal_id: str = ""
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def ensure_identity(self) -> str:
        if not self._self_principal_id:
            ident = self.client.identity()
            principal_id = str(ident.get("principal_id") or "")
            if not principal_id:
                raise MessageHubError(0, "invalid_identity", "identity response missing principal_id")
            self._self_principal_id = principal_id
            self.log.info("authenticated as %s", principal_id)
        return self._self_principal_id

    def reconcile_pending_acks(self) -> int:
        pending = self.store.list_pending_acks()
        if not pending:
            return 0
        reconciled = 0
        batch_size = 100
        for idx in range(0, len(pending), batch_size):
            batch = pending[idx : idx + batch_size]
            self.client.ack_inbox(batch)
            for mid in batch:
                self.store.mark_acked(mid)
            reconciled += len(batch)
        self.log.info("reconciled %d pending ACK(s)", reconciled)
        return reconciled

    def process_item(self, item: dict[str, Any]) -> str:
        self_id = self.ensure_identity()
        msg = item.get("message") if isinstance(item.get("message"), dict) else item
        message_id = str(msg.get("id") or "")
        conversation_id = str(msg.get("conversation_id") or "")
        sender = str(msg.get("sender") or "")
        if not message_id or not conversation_id:
            raise ValueError("inbox item missing message id or conversation_id")

        job = self.store.claim_or_get(message_id, conversation_id, sender)

        if job.status == JobStatus.ACKED:
            self.client.ack_inbox([message_id])
            return "already_acked"

        if job.status in (JobStatus.REPLIED, JobStatus.SKIPPED):
            self.client.ack_inbox([message_id])
            self.store.mark_acked(message_id)
            return "reconciled_ack"

        if job.status == JobStatus.RUNNING:
            self.log.warning("message %s found in RUNNING state; marking FAILED without re-run", message_id)
            self.store.mark_failed(message_id, "interrupted_while_running")
            self.client.ack_inbox([message_id])
            return "interrupted"

        if job.status == JobStatus.FAILED:
            self.client.ack_inbox([message_id])
            return "already_failed"

        action, reason = decide_action(
            item,
            self_id,
            self.config.max_reply_depth,
            self.config.allowed_senders,
        )
        if action == "skip":
            self.log.info("skipping message %s (%s)", message_id, reason)
            self.store.mark_skipped(message_id, reason)
            self.client.ack_inbox([message_id])
            self.store.mark_acked(message_id)
            return "skipped"

        self.store.mark_running(message_id)
        resume_id = self.store.get_agy_conversation_id(conversation_id)
        prompt = _build_prompt(msg)
        self.log.info(
            "running agy for message %s in conversation %s (resume=%s)",
            message_id,
            conversation_id,
            resume_id or "new",
        )
        result = self.runner(prompt, self.config, resume_conversation_id=resume_id)
        if result.conversation_id:
            self.store.set_agy_conversation_id(conversation_id, result.conversation_id)

        if result.ok:
            reply_text, reply_data = format_reply_payload(
                result.response,
                msg,
                self.config.max_reply_depth,
            )
            if not reply_text.strip():
                reply_text = "(empty response)"
            receipt = self.client.send_message(
                conversation_id=conversation_id,
                idempotency_key=f"agy-reply-{message_id}",
                text=reply_text,
                data=reply_data,
                reply_to=message_id,
            )
            reply_msg_id = str(receipt.get("message", {}).get("id") or "")
            self.store.mark_replied(message_id, reply_msg_id, reply_text)
            self.client.ack_inbox([message_id])
            self.store.mark_acked(message_id)
            return "replied"

        err_msg = result.error or "agy execution failed"
        self.log.error("agy failed for message %s: %s", message_id, err_msg)
        try:
            self.client.send_message(
                conversation_id=conversation_id,
                idempotency_key=f"agy-error-{message_id}",
                text=truncate_utf8(f"[antigravity bridge error] {err_msg}", 2048),
                data={"reply_requested": False},
                reply_to=message_id,
            )
        except MessageHubError as send_exc:
            self.log.warning("failed to send error reply for %s: %s", message_id, send_exc)
        self.store.mark_failed(message_id, err_msg)
        self.client.ack_inbox([message_id])
        return "failed"

    def _install_signal_handlers(self) -> tuple[Any, Any]:
        if threading.current_thread() is not threading.main_thread():
            return (None, None)

        def _handle(signum: int, _frame: Any) -> None:
            self.log.info("received signal %d; shutting down", signum)
            self.stop()

        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, _handle)
        signal.signal(signal.SIGTERM, _handle)
        return (prev_int, prev_term)

    def _restore_signal_handlers(self, prev: tuple[Any, Any]) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        prev_int, prev_term = prev
        if prev_int is not None:
            signal.signal(signal.SIGINT, prev_int)
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)

    def serve(self, once: bool = False) -> None:
        prev_signals = self._install_signal_handlers()
        backoff = 1.0
        try:
            self.ensure_identity()
            self.reconcile_pending_acks()
            while not self._stop_event.is_set():
                try:
                    page = self.client.wait_inbox(wait_ms=self.config.wait_ms)
                    backoff = 1.0
                except MessageHubError as exc:
                    self.log.warning("wait_inbox error (retry in %.1fs): %s", backoff, exc)
                    if once:
                        raise
                    self._stop_event.wait(backoff)
                    backoff = min(backoff * 2.0, 30.0)
                    continue

                items = page.get("items") or []
                for item in items:
                    if self._stop_event.is_set():
                        break
                    try:
                        self.process_item(item)
                    except MessageHubError as exc:
                        self.log.warning("error processing item: %s", exc)
                        if once:
                            raise
                        self._stop_event.wait(backoff)
                        backoff = min(backoff * 2.0, 30.0)
                        break

                if once:
                    break
        finally:
            self._restore_signal_handlers(prev_signals)
