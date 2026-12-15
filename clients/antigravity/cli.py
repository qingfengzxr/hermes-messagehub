from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from typing import Any, Optional

from .bridge import Bridge
from .client import MessageHubClient, MessageHubError
from .config import BridgeConfig
from .state import StateLockError, StateStore


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _load_config(config_path: str) -> BridgeConfig:
    path = config_path or os.environ.get("AGY_BRIDGE_CONFIG", "")
    if not path:
        raise ValueError("config path required via --config or AGY_BRIDGE_CONFIG")
    return BridgeConfig.from_file(path)


def _make_client(config: BridgeConfig) -> MessageHubClient:
    token = config.load_token()
    return MessageHubClient(base_url=config.base_url, token=token)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m clients.antigravity",
        description="Antigravity MessageHub bridge CLI",
    )
    parser.add_argument(
        "--config",
        default="",
        help="Path to bridge JSON config (or set AGY_BRIDGE_CONFIG)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity for serve",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("whoami", help="Show authenticated principal_id and peers")

    p_convs = sub.add_parser("conversations", help="List conversations")
    p_convs.add_argument("--cursor", default="", help="Pagination cursor")
    p_convs.add_argument("--limit", type=int, default=50, help="Page size (1..100)")

    p_create = sub.add_parser("create-conversation", help="Create a private conversation")
    p_create.add_argument(
        "--members",
        required=True,
        help="Comma-separated member principal IDs",
    )
    p_create.add_argument("--key", default="", help="Idempotency key (auto-generated if omitted)")

    p_send = sub.add_parser("send", help="Send a message to a conversation")
    p_send.add_argument("--conversation", required=True, help="Conversation ID")
    p_send.add_argument("--text", required=True, help="Message text")
    p_send.add_argument("--reply-to", default="", help="Parent message ID")
    p_send.add_argument(
        "--reply-requested",
        action="store_true",
        help="Set data.reply_requested=true",
    )
    p_send.add_argument("--key", default="", help="Idempotency key (auto-generated if omitted)")

    p_read = sub.add_parser("read", help="Read messages in a conversation")
    p_read.add_argument("--conversation", required=True, help="Conversation ID")
    p_read.add_argument("--limit", type=int, default=20, help="Page size (1..100)")
    p_read.add_argument("--cursor", default="", help="Pagination cursor")
    p_read.add_argument("--reply-to", default="", help="Read direct replies to message ID")

    p_serve = sub.add_parser("serve", help="Run the MessageHub long-poll bridge")
    p_serve.add_argument(
        "--once",
        action="store_true",
        help="Run a single wait_inbox cycle and exit",
    )

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    try:
        config = _load_config(args.config)
        client = _make_client(config)

        if args.command == "whoami":
            _print_json(client.identity())
            return 0

        if args.command == "conversations":
            _print_json(client.list_conversations(cursor=args.cursor, limit=args.limit))
            return 0

        if args.command == "create-conversation":
            members = [m.strip() for m in args.members.split(",") if m.strip()]
            if not members:
                raise ValueError("--members must include at least one principal ID")
            key = args.key or f"agy-conv-{uuid.uuid4().hex}"
            _print_json(client.create_conversation(members=members, idempotency_key=key))
            return 0

        if args.command == "send":
            key = args.key or f"agy-msg-{uuid.uuid4().hex}"
            data: Optional[dict[str, Any]] = (
                {"reply_requested": True} if args.reply_requested else None
            )
            _print_json(
                client.send_message(
                    conversation_id=args.conversation,
                    idempotency_key=key,
                    text=args.text,
                    data=data,
                    reply_to=args.reply_to,
                )
            )
            return 0

        if args.command == "read":
            _print_json(
                client.read_messages(
                    conversation_id=args.conversation,
                    cursor=args.cursor,
                    limit=args.limit,
                    reply_to=args.reply_to,
                )
            )
            return 0

        if args.command == "serve":
            with StateStore(config.state_db, acquire_lock=True) as store:
                bridge = Bridge(config=config, client=client, store=store)
                bridge.serve(once=args.once)
            return 0

        parser.error(f"unknown command: {args.command}")
        return 2
    except (ValueError, MessageHubError, StateLockError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
