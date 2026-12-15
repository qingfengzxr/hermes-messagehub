from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass

from .config import BridgeConfig


@dataclass(frozen=True)
class AgyResult:
    ok: bool
    conversation_id: str
    response: str
    error: str
    duration_seconds: float


def build_agy_command(
    prompt: str,
    config: BridgeConfig,
    resume_conversation_id: str = "",
) -> list[str]:
    cmd = [
        config.agy_bin,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--print-timeout",
        f"{config.timeout_seconds}s",
    ]
    if config.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    if resume_conversation_id:
        cmd.extend(["--resume", resume_conversation_id])
    if config.project:
        cmd.extend(["--project", config.project])
    for directory in config.add_dirs:
        cmd.extend(["--add-dir", directory])
    if config.model:
        cmd.extend(["--model", config.model])
    if config.effort:
        cmd.extend(["--effort", config.effort])
    return cmd


def parse_agy_output(
    stdout: str,
    stderr: str,
    returncode: int,
    elapsed: float,
) -> AgyResult:
    raw = stdout.strip()
    if not raw:
        err = stderr.strip() or f"agy exited with code {returncode} and empty stdout"
        return AgyResult(
            ok=False,
            conversation_id="",
            response="",
            error=err,
            duration_seconds=elapsed,
        )
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        detail = stderr.strip() or raw[:200]
        return AgyResult(
            ok=False,
            conversation_id="",
            response="",
            error=f"malformed agy JSON output ({exc}): {detail}",
            duration_seconds=elapsed,
        )
    if not isinstance(payload, dict):
        return AgyResult(
            ok=False,
            conversation_id="",
            response="",
            error="agy JSON output was not an object",
            duration_seconds=elapsed,
        )

    conversation_id = str(payload.get("conversation_id") or "")
    status = str(payload.get("status") or "")
    response = payload.get("response")
    response_text = response if isinstance(response, str) else ""
    duration_raw = payload.get("duration_seconds")
    duration = (
        float(duration_raw)
        if isinstance(duration_raw, (int, float)) and not isinstance(duration_raw, bool)
        else elapsed
    )

    if returncode != 0 or status.upper() != "SUCCESS":
        err = (
            str(payload.get("error") or "")
            or stderr.strip()
            or f"agy failed (exit={returncode}, status={status or 'UNKNOWN'})"
        )
        return AgyResult(
            ok=False,
            conversation_id=conversation_id,
            response=response_text,
            error=err,
            duration_seconds=duration,
        )

    return AgyResult(
        ok=True,
        conversation_id=conversation_id,
        response=response_text,
        error="",
        duration_seconds=duration,
    )


def run_agy(
    prompt: str,
    config: BridgeConfig,
    resume_conversation_id: str = "",
) -> AgyResult:
    cmd = build_agy_command(prompt, config, resume_conversation_id=resume_conversation_id)
    start = time.monotonic()
    try:
        completed = subprocess.run(
            cmd,
            cwd=config.workdir or None,
            capture_output=True,
            text=True,
            timeout=config.timeout_seconds + 15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - start
        return AgyResult(
            ok=False,
            conversation_id=resume_conversation_id,
            response="",
            error=f"agy timed out after {config.timeout_seconds}s",
            duration_seconds=elapsed,
        )
    except OSError as exc:
        elapsed = time.monotonic() - start
        return AgyResult(
            ok=False,
            conversation_id=resume_conversation_id,
            response="",
            error=f"failed to launch agy: {exc}",
            duration_seconds=elapsed,
        )

    elapsed = time.monotonic() - start
    return parse_agy_output(
        completed.stdout,
        completed.stderr,
        completed.returncode,
        elapsed,
    )
