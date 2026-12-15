from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_LOCAL_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_base_url(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("base_url must be a non-empty string")
    cleaned = raw.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("https", "http"):
        raise ValueError("base_url must use https (or http for localhost/127.0.0.1)")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("base_url must include a valid host")
    if parsed.username or parsed.password:
        raise ValueError("base_url must not include credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url must not include query or fragment")
    if parsed.scheme == "http" and parsed.hostname.lower() not in _LOCAL_HTTP_HOSTS:
        raise ValueError("http base_url is only allowed for localhost or 127.0.0.1")
    return cleaned


def _validate_int_range(name: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < low or value > high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def _normalize_str_tuple(name: str, value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raise ValueError(f"{name} must be a list or tuple of strings")
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list or tuple of strings")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{name} entries must be non-empty strings")
        items.append(item.strip())
    return tuple(items)


@dataclass(frozen=True)
class BridgeConfig:
    base_url: str
    token_file: str
    state_db: str
    agy_bin: str = "/Users/cooper/.local/bin/agy"
    workdir: str = ""
    project: str = ""
    add_dirs: tuple[str, ...] = ()
    model: str = ""
    effort: str = ""
    timeout_seconds: int = 300
    wait_ms: int = 20000
    max_reply_depth: int = 8
    skip_permissions: bool = True
    allowed_senders: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", _validate_base_url(self.base_url))

        if not isinstance(self.token_file, str) or not self.token_file.strip():
            raise ValueError("token_file must be a non-empty path")
        object.__setattr__(self, "token_file", os.path.expanduser(self.token_file.strip()))

        if not isinstance(self.state_db, str) or not self.state_db.strip():
            raise ValueError("state_db must be a non-empty path")
        object.__setattr__(self, "state_db", os.path.expanduser(self.state_db.strip()))

        if not isinstance(self.agy_bin, str) or not self.agy_bin.strip():
            raise ValueError("agy_bin must be a non-empty path")
        object.__setattr__(self, "agy_bin", os.path.expanduser(self.agy_bin.strip()))

        for field_name in ("workdir", "project", "model", "effort"):
            val = getattr(self, field_name)
            if not isinstance(val, str):
                raise ValueError(f"{field_name} must be a string")
            cleaned = val.strip()
            if field_name in ("workdir", "project") and cleaned:
                cleaned = os.path.expanduser(cleaned)
            object.__setattr__(self, field_name, cleaned)

        norm_add_dirs = tuple(
            os.path.expanduser(p) for p in _normalize_str_tuple("add_dirs", self.add_dirs)
        )
        object.__setattr__(self, "add_dirs", norm_add_dirs)
        object.__setattr__(
            self,
            "allowed_senders",
            _normalize_str_tuple("allowed_senders", self.allowed_senders),
        )

        object.__setattr__(
            self,
            "timeout_seconds",
            _validate_int_range("timeout_seconds", self.timeout_seconds, 5, 3600),
        )
        object.__setattr__(
            self,
            "wait_ms",
            _validate_int_range("wait_ms", self.wait_ms, 1, 20000),
        )
        object.__setattr__(
            self,
            "max_reply_depth",
            _validate_int_range("max_reply_depth", self.max_reply_depth, 1, 32),
        )

        if not isinstance(self.skip_permissions, bool):
            raise ValueError("skip_permissions must be a boolean")

    def ensure_state_dir(self) -> Path:
        parent = Path(self.state_db).parent
        if not parent.exists():
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)
        return parent

    def load_token(self) -> str:
        path = Path(self.token_file)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"unable to read token_file {self.token_file}: {exc}") from exc
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"token_file {self.token_file} is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"token_file {self.token_file} must contain a JSON object")
        token = payload.get("token") or payload.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise ValueError(
                f"token_file {self.token_file} must contain non-empty 'token' or 'access_token'"
            )
        return token.strip()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BridgeConfig:
        if not isinstance(data, dict):
            raise ValueError("config must be a JSON object")
        allowed_keys = {
            "base_url",
            "token_file",
            "state_db",
            "agy_bin",
            "workdir",
            "project",
            "add_dirs",
            "model",
            "effort",
            "timeout_seconds",
            "wait_ms",
            "max_reply_depth",
            "skip_permissions",
            "allowed_senders",
        }
        unknown = set(data.keys()) - allowed_keys
        if unknown:
            raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
        missing = [k for k in ("base_url", "token_file", "state_db") if k not in data]
        if missing:
            raise ValueError(f"missing required config keys: {', '.join(missing)}")
        return cls(**data)

    @classmethod
    def from_file(cls, path: str | Path) -> BridgeConfig:
        cfg_path = Path(os.path.expanduser(str(path)))
        raw = cfg_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return cls.from_dict(data)
