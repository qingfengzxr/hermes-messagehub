from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from clients.antigravity.bridge import Bridge, decide_action, format_reply_payload, truncate_utf8
from clients.antigravity.cli import main as cli_main
from clients.antigravity.client import MessageHubClient, MessageHubError
from clients.antigravity.config import BridgeConfig
from clients.antigravity.state import JobStatus, StateLockError, StateStore


class FakeHubState:
    def __init__(self, expected_token: str = "secret-hub-token") -> None:
        self.expected_token = expected_token
        self.principal_id = "antigravity"
        self.peers = [
            {"id": "antigravity", "name": "Antigravity", "active": True},
            {"id": "hermes", "name": "Hermes", "active": True},
        ]
        self.conversations: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.inbox: list[dict[str, Any]] = []
        self.acked_ids: list[str] = []
        self.sent_requests: list[dict[str, Any]] = []
        self.wait_requests: list[dict[str, Any]] = []
        self._seq = 0
        self._lock = threading.Lock()

    def enqueue_inbox_message(
        self,
        message_id: str,
        conversation_id: str,
        sender: str,
        text: str,
        data: dict[str, Any] | None = None,
        reply_to: str = "",
        reply_depth: int | None = None,
        reply_depth_limit: int = 0,
        expired: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            msg: dict[str, Any] = {
                "id": message_id,
                "conversation_id": conversation_id,
                "sequence": self._seq,
                "sender": sender,
                "text": text,
                "created_at": 1700000000 + self._seq,
                "expires_at": 1800000000,
                "expired": expired,
            }
            if data is not None:
                msg["data"] = data
            if reply_to:
                msg["reply_to"] = reply_to
            if reply_depth is not None:
                msg["reply_depth"] = reply_depth
            if reply_depth_limit > 0:
                msg["reply_depth_limit"] = reply_depth_limit
            item = {
                "message": msg,
                "delivery": {
                    "message_id": message_id,
                    "recipient": self.principal_id,
                    "sequence": self._seq,
                    "state": "pending",
                },
            }
            self.inbox.append(item)
            self.messages.append(msg)
            return item


def _make_handler(hub: FakeHubState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            if self.headers.get("Authorization") != f"Bearer {hub.expected_token}":
                self._send_json(401, {"error": "unauthenticated"})
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self._send_json(415, {"error": "unsupported_media_type"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                self._send_json(400, {"error": "invalid_request"})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"error": "invalid_request"})
                return

            with hub._lock:
                if self.path == "/v1/identity":
                    if body != {}:
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    self._send_json(
                        200,
                        {
                            "principal_id": hub.principal_id,
                            "peers": hub.peers,
                            "max_message_bytes": 65536,
                            "max_file_bytes": 1048576,
                            "max_chunk_bytes": 65536,
                        },
                    )
                    return

                if self.path == "/v1/conversations/create":
                    allowed = {"members", "idempotency_key"}
                    if set(body.keys()) != allowed:
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    conv_id = f"conv-{len(hub.conversations) + 1}"
                    conv = {
                        "id": conv_id,
                        "members": body["members"],
                        "created_at": 1700000001,
                        "closed": False,
                    }
                    hub.conversations[conv_id] = conv
                    self._send_json(200, conv)
                    return

                if self.path == "/v1/conversations/list":
                    if not set(body.keys()).issubset({"cursor", "limit"}):
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    self._send_json(
                        200,
                        {
                            "items": list(hub.conversations.values()),
                            "has_more": False,
                        },
                    )
                    return

                if self.path == "/v1/messages/send":
                    allowed = {
                        "conversation_id",
                        "idempotency_key",
                        "text",
                        "data",
                        "reply_to",
                        "attachment_ids",
                    }
                    if not set(body.keys()).issubset(allowed):
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    hub.sent_requests.append(body)
                    hub._seq += 1
                    msg_id = f"reply-{hub._seq}"
                    msg = {
                        "id": msg_id,
                        "conversation_id": body["conversation_id"],
                        "sequence": hub._seq,
                        "sender": hub.principal_id,
                        "text": body.get("text", ""),
                        "data": body.get("data"),
                        "reply_to": body.get("reply_to", ""),
                        "created_at": 1700000000 + hub._seq,
                        "expires_at": 1800000000,
                        "expired": False,
                    }
                    hub.messages.append(msg)
                    self._send_json(200, {"stored": True, "message": msg, "deliveries": []})
                    return

                if self.path == "/v1/messages/read":
                    allowed = {"conversation_id", "cursor", "limit", "reply_to"}
                    if not set(body.keys()).issubset(allowed) or "conversation_id" not in body:
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    if "reply_to" in body and not body["reply_to"]:
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    items = [
                        m for m in hub.messages if m["conversation_id"] == body["conversation_id"]
                    ]
                    self._send_json(200, {"items": items, "has_more": False})
                    return

                if self.path == "/v1/inbox/pull":
                    if not set(body.keys()).issubset({"cursor", "limit"}):
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    self._send_json(200, {"items": list(hub.inbox), "has_more": False})
                    return

                if self.path == "/v1/inbox/wait":
                    if not set(body.keys()).issubset({"wait_ms", "cursor", "limit"}):
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    wait_ms = body.get("wait_ms")
                    if not isinstance(wait_ms, int) or wait_ms < 1 or wait_ms > 20000:
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    hub.wait_requests.append(body)
                    self._send_json(200, {"items": list(hub.inbox), "has_more": False})
                    return

                if self.path == "/v1/inbox/ack":
                    if set(body.keys()) != {"message_ids"} or not isinstance(
                        body["message_ids"], list
                    ):
                        self._send_json(400, {"error": "invalid_request"})
                        return
                    acked = body["message_ids"]
                    hub.acked_ids.extend(acked)
                    hub.inbox = [
                        item for item in hub.inbox if item["message"]["id"] not in acked
                    ]
                    self._send_json(200, {"message_ids": acked, "acknowledged": True})
                    return

            self._send_json(404, {"error": "not_found"})

    return Handler


def _write_fake_agy(script_path: Path, log_path: Path, response_file: Path) -> None:
    script = f"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(log_path)!r})
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args}}) + "\\n")

cfg = json.loads(Path({str(response_file)!r}).read_text(encoding="utf-8"))
if cfg.get("exit_code", 0) != 0:
    sys.stderr.write(cfg.get("stderr", "simulated agy failure"))
    sys.exit(cfg["exit_code"])

resume_id = ""
if "--resume" in args:
    idx = args.index("--resume")
    if idx + 1 < len(args):
        resume_id = args[idx + 1]

out = {{
    "conversation_id": resume_id or cfg.get("conversation_id", "agy-conv-001"),
    "status": cfg.get("status", "SUCCESS"),
    "response": cfg.get("response", "hello from fake agy"),
    "duration_seconds": 0.12,
}}
print(json.dumps(out))
"""
    script_path.write_text(script, encoding="utf-8")
    os.chmod(script_path, 0o755)


class BridgeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.token_value = "tok_live_super_secret_value_12345"
        self.token_file = self.root / "token.json"
        self.token_file.write_text(json.dumps({"token": self.token_value}), encoding="utf-8")
        self.state_db = self.root / "state" / "bridge.sqlite3"
        self.agy_log = self.root / "agy_calls.jsonl"
        self.agy_resp = self.root / "agy_resp.json"
        self.agy_resp.write_text(
            json.dumps({"conversation_id": "agy-conv-100", "response": "Ack from Antigravity"}),
            encoding="utf-8",
        )
        self.fake_agy = self.root / "fake_agy.py"
        _write_fake_agy(self.fake_agy, self.agy_log, self.agy_resp)

        self.hub = FakeHubState(expected_token=self.token_value)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.hub))
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

        self.config = BridgeConfig(
            base_url=self.base_url,
            token_file=str(self.token_file),
            state_db=str(self.state_db),
            agy_bin=str(self.fake_agy),
            workdir=str(self.root),
            timeout_seconds=30,
            wait_ms=1000,
            max_reply_depth=4,
            skip_permissions=True,
        )
        self.config_file = self.root / "config.json"
        self.config_file.write_text(
            json.dumps(
                {
                    "base_url": self.base_url,
                    "token_file": str(self.token_file),
                    "state_db": str(self.state_db),
                    "agy_bin": str(self.fake_agy),
                    "workdir": str(self.root),
                    "timeout_seconds": 30,
                    "wait_ms": 1000,
                    "max_reply_depth": 4,
                    "skip_permissions": True,
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _read_agy_calls(self) -> list[list[str]]:
        if not self.agy_log.exists():
            return []
        lines = [line for line in self.agy_log.read_text(encoding="utf-8").splitlines() if line]
        return [json.loads(line)["args"] for line in lines]

    def test_config_validation_and_token_redaction(self) -> None:
        with self.assertRaises(ValueError):
            BridgeConfig(
                base_url="http://example.com",
                token_file=str(self.token_file),
                state_db=str(self.state_db),
            )
        with self.assertRaises(ValueError):
            BridgeConfig(
                base_url="https://example.com",
                token_file=str(self.token_file),
                state_db=str(self.state_db),
                wait_ms=25000,
            )

        https_cfg = BridgeConfig(
            base_url="https://hub.example.com/",
            token_file=str(self.token_file),
            state_db=str(self.state_db),
        )
        self.assertEqual(https_cfg.base_url, "https://hub.example.com")
        self.assertEqual(https_cfg.load_token(), self.token_value)
        self.assertNotIn(self.token_value, repr(https_cfg))
        self.assertNotIn(self.token_value, str(https_cfg))

        client = MessageHubClient(self.base_url, self.token_value)
        self.assertNotIn(self.token_value, repr(client))

        # Support access_token key as well
        alt_token_file = self.root / "alt_token.json"
        alt_token_file.write_text(json.dumps({"access_token": "alt_tok_999"}), encoding="utf-8")
        alt_cfg = BridgeConfig(
            base_url=self.base_url,
            token_file=str(alt_token_file),
            state_db=str(self.state_db),
        )
        self.assertEqual(alt_cfg.load_token(), "alt_tok_999")

    def test_cli_discovery_and_messaging(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--config", str(self.config_file), "whoami"])
        self.assertEqual(rc, 0)
        ident = json.loads(buf.getvalue())
        self.assertEqual(ident["principal_id"], "antigravity")
        self.assertEqual(len(ident["peers"]), 2)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--config",
                    str(self.config_file),
                    "create-conversation",
                    "--members",
                    "antigravity,hermes",
                    "--key",
                    "conv-key-1",
                ]
            )
        self.assertEqual(rc, 0)
        conv = json.loads(buf.getvalue())
        self.assertEqual(conv["id"], "conv-1")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--config", str(self.config_file), "conversations"])
        self.assertEqual(rc, 0)
        convs = json.loads(buf.getvalue())
        self.assertEqual(len(convs["items"]), 1)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--config",
                    str(self.config_file),
                    "send",
                    "--conversation",
                    "conv-1",
                    "--text",
                    "ping",
                    "--reply-requested",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(self.hub.sent_requests[-1]["data"], {"reply_requested": True})

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--config", str(self.config_file), "read", "--conversation", "conv-1"])
        self.assertEqual(rc, 0)
        read_out = json.loads(buf.getvalue())
        self.assertEqual(len(read_out["items"]), 1)

    def test_root_message_resume_and_duplicate_delivery(self) -> None:
        self.hub.enqueue_inbox_message(
            message_id="msg-1",
            conversation_id="conv-chat",
            sender="hermes",
            text="First task",
        )

        client = MessageHubClient(self.base_url, self.config.load_token())
        with StateStore(self.state_db, acquire_lock=True) as store:
            # Verify state dir created with 0700
            dir_mode = stat.S_IMODE(os.stat(self.state_db.parent).st_mode)
            self.assertEqual(dir_mode, 0o700)

            bridge = Bridge(self.config, client, store)
            bridge.serve(once=True)

            calls = self._read_agy_calls()
            self.assertEqual(len(calls), 1)
            self.assertIn("--dangerously-skip-permissions", calls[0])
            self.assertNotIn("--sandbox", calls[0])
            self.assertNotIn("--resume", calls[0])

            self.assertEqual(store.get_agy_conversation_id("conv-chat"), "agy-conv-100")
            self.assertEqual(len(self.hub.sent_requests), 1)
            sent = self.hub.sent_requests[0]
            self.assertEqual(sent["reply_to"], "msg-1")
            self.assertEqual(sent["idempotency_key"], "agy-reply-msg-1")
            self.assertEqual(sent["data"], {"reply_requested": False})
            self.assertIn("msg-1", self.hub.acked_ids)

            # Second message in same Hub conversation should pass --resume agy-conv-100
            self.hub.enqueue_inbox_message(
                message_id="msg-2",
                conversation_id="conv-chat",
                sender="hermes",
                text="Follow-up task",
            )
            bridge.serve(once=True)

            calls = self._read_agy_calls()
            self.assertEqual(len(calls), 2)
            self.assertIn("--resume", calls[1])
            resume_idx = calls[1].index("--resume")
            self.assertEqual(calls[1][resume_idx + 1], "agy-conv-100")
            self.assertEqual(self.hub.sent_requests[1]["idempotency_key"], "agy-reply-msg-2")

            # Duplicate redelivery of already-ACKED msg-1 must NOT re-run agy, only re-ACK
            dup_item = self.hub.enqueue_inbox_message(
                message_id="msg-1",
                conversation_id="conv-chat",
                sender="hermes",
                text="First task",
            )
            ack_count_before = len(self.hub.acked_ids)
            outcome = bridge.process_item(dup_item)
            self.assertEqual(outcome, "already_acked")
            self.assertEqual(len(self._read_agy_calls()), 2)
            self.assertEqual(len(self.hub.acked_ids), ack_count_before + 1)

    def test_crash_recovery_reconciles_replied_without_rerun(self) -> None:
        self.hub.enqueue_inbox_message(
            message_id="msg-crash",
            conversation_id="conv-recover",
            sender="hermes",
            text="Already replied before crash",
        )
        with StateStore(self.state_db, acquire_lock=True) as store:
            store.claim_or_get("msg-crash", "conv-recover", "hermes")
            store.mark_replied("msg-crash", "reply-old", "previous reply")

        client = MessageHubClient(self.base_url, self.config.load_token())
        with StateStore(self.state_db, acquire_lock=True) as store:
            bridge = Bridge(self.config, client, store)
            reconciled = bridge.reconcile_pending_acks()
            self.assertEqual(reconciled, 1)
            self.assertIn("msg-crash", self.hub.acked_ids)
            self.assertEqual(len(self._read_agy_calls()), 0)
            self.assertEqual(store.list_pending_acks(), [])
            job = store.claim_or_get("msg-crash", "conv-recover", "hermes")
            self.assertEqual(job.status, JobStatus.ACKED)

    def test_loop_guard_and_reply_requested_prefix(self) -> None:
        # Pure decide_action checks
        self.assertEqual(
            decide_action(
                {"message": {"sender": "hermes", "data": {"reply_requested": False}}},
                "antigravity",
                4,
            )[0],
            "skip",
        )
        self.assertEqual(
            decide_action(
                {
                    "message": {
                        "sender": "hermes",
                        "reply_to": "m0",
                        "reply_depth": 4,
                        "data": {"reply_requested": True},
                    }
                },
                "antigravity",
                4,
            )[0],
            "skip",
        )
        self.assertEqual(
            decide_action(
                {
                    "message": {
                        "sender": "hermes",
                        "reply_to": "m0",
                        "reply_depth": 3,
                        "data": {"reply_requested": True},
                    }
                },
                "antigravity",
                4,
            )[0],
            "reply",
        )

        # Pure format_reply_payload checks
        body, data = format_reply_payload(
            "[REPLY_REQUESTED] Please run the follow-up check.",
            {"reply_depth": 2},
            max_reply_depth=4,
        )
        self.assertEqual(body, "Please run the follow-up check.")
        self.assertEqual(data, {"reply_requested": True})

        # At limit (next_depth == 4 >= 4): reply_requested becomes False
        body2, data2 = format_reply_payload(
            "[REPLY_REQUESTED] Final turn.",
            {"reply_depth": 3},
            max_reply_depth=4,
        )
        self.assertEqual(body2, "Final turn.")
        self.assertEqual(data2, {"reply_requested": False})

        # End-to-end: reply_requested=False and over-depth are skipped and ACKed without calling agy
        self.hub.enqueue_inbox_message(
            message_id="msg-noreply",
            conversation_id="conv-loop",
            sender="hermes",
            text="FYI only",
            data={"reply_requested": False},
        )
        self.hub.enqueue_inbox_message(
            message_id="msg-overdepth",
            conversation_id="conv-loop",
            sender="hermes",
            text="Too deep",
            data={"reply_requested": True},
            reply_to="msg-prev",
            reply_depth=4,
        )
        self.hub.enqueue_inbox_message(
            message_id="msg-continue",
            conversation_id="conv-loop",
            sender="hermes",
            text="Ask back",
            data={"reply_requested": True},
            reply_to="msg-prev",
            reply_depth=1,
        )
        self.agy_resp.write_text(
            json.dumps(
                {
                    "conversation_id": "agy-conv-loop",
                    "response": "[REPLY_REQUESTED] What is the server status?",
                }
            ),
            encoding="utf-8",
        )

        client = MessageHubClient(self.base_url, self.config.load_token())
        with StateStore(self.state_db, acquire_lock=True) as store:
            bridge = Bridge(self.config, client, store)
            bridge.serve(once=True)

        self.assertEqual(len(self._read_agy_calls()), 1)
        self.assertIn("msg-noreply", self.hub.acked_ids)
        self.assertIn("msg-overdepth", self.hub.acked_ids)
        self.assertIn("msg-continue", self.hub.acked_ids)
        self.assertEqual(len(self.hub.sent_requests), 1)
        self.assertEqual(self.hub.sent_requests[0]["text"], "What is the server status?")
        self.assertEqual(self.hub.sent_requests[0]["data"], {"reply_requested": True})

    def test_dual_receiver_lock_prevents_second_instance(self) -> None:
        with StateStore(self.state_db, acquire_lock=True):
            with self.assertRaises(StateLockError):
                StateStore(self.state_db, acquire_lock=True)

    def test_utf8_truncation_respects_byte_limit(self) -> None:
        text = "测" * 50000
        truncated = truncate_utf8(text, max_bytes=1024)
        self.assertLessEqual(len(truncated.encode("utf-8")), 1024)
        self.assertTrue(truncated.endswith("...[truncated]"))

    def test_non_pilot_agent_reply_text_marker_triggers_reply(self) -> None:
        action, reason = decide_action(
            {
                "message": {
                    "id": "msg-non-pilot",
                    "conversation_id": "conv-live",
                    "sender": "heng",
                    "reply_to": "msg-root",
                    "data": {"kind": "agent_reply"},
                    "text": "最终答复如下：\n\n[REPLY_REQUESTED] 请回复 PONG 完成验证。",
                }
            },
            self_principal_id="antigravity",
            max_reply_depth=8,
            allowed_senders=("heng",),
        )
        self.assertEqual((action, reason), ("reply", ""))


if __name__ == "__main__":
    unittest.main()
