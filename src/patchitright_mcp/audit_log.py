"""Structured, bounded JSONL server audit logger for patchitRIGHT MCP."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per file
MIN_MAX_BYTES = 1024
MAX_ALLOWED_BYTES = 10 * 1024 * 1024  # 10 MiB cap
DEFAULT_MAX_FILES = 5
MAX_ALLOWED_FILES = 10
MAX_ERROR_CHARS = 300

_LEVELS: dict[str, int] = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "warn": 30,
    "error": 40,
}

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(sk-[A-Za-z0-9_\-]{12,})"), "[REDACTED]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,})"), "[REDACTED]"),
    (
        re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|token)\s*([=:])\s*([^\s,'\"&;]+)"),
        r"\1\2[REDACTED]",
    ),
)


def _is_enabled(env: Mapping[str, str]) -> bool:
    raw = env.get("PATCHITRIGHT_LOG_ENABLED", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _parse_level(env: Mapping[str, str]) -> int:
    raw = env.get("PATCHITRIGHT_LOG_LEVEL", "info").strip().lower()
    return _LEVELS.get(raw, _LEVELS["info"])


def _parse_max_bytes(env: Mapping[str, str], override: Optional[int] = None) -> int:
    if override is not None:
        return max(128, min(int(override), MAX_ALLOWED_BYTES))
    raw = env.get("PATCHITRIGHT_LOG_MAX_BYTES")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_BYTES
    try:
        parsed = int(raw.strip())
    except ValueError:
        return DEFAULT_MAX_BYTES
    return max(MIN_MAX_BYTES, min(parsed, MAX_ALLOWED_BYTES))


def _parse_max_files(env: Mapping[str, str], override: Optional[int] = None) -> int:
    if override is not None:
        return max(1, min(int(override), MAX_ALLOWED_FILES))
    raw = env.get("PATCHITRIGHT_LOG_MAX_FILES")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_FILES
    try:
        parsed = int(raw.strip())
    except ValueError:
        return DEFAULT_MAX_FILES
    return max(1, min(parsed, MAX_ALLOWED_FILES))


def resolve_log_path(
    *,
    platform_name: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    home_dir: Optional[Path] = None,
) -> Path:
    """Resolve the OS-standard or env-overridden JSONL server log path."""
    active_env = os.environ if env is None else env
    raw_override = active_env.get("PATCHITRIGHT_LOG_PATH", "").strip()
    if raw_override:
        override_path = Path(raw_override).expanduser()
        if raw_override.endswith(("/", "\\")) or (override_path.exists() and override_path.is_dir()):
            return override_path / "server.jsonl"
        return override_path

    plat = sys.platform if platform_name is None else platform_name
    home = Path.home() if home_dir is None else home_dir

    if plat == "win32":
        local_app_data = active_env.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (home / "AppData" / "Local")
        return base / "patchitright" / "logs" / "server.jsonl"
    if plat == "darwin":
        return home / "Library" / "Logs" / "patchitright" / "server.jsonl"

    xdg_state = active_env.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state) if xdg_state else (home / ".local" / "state")
    return base / "patchitright" / "logs" / "server.jsonl"


def sanitize_path(raw_path: Optional[str], *, home_dir: Optional[str] = None) -> Optional[str]:
    """Replace leading user home directory with '~' to avoid leaking local usernames."""
    if raw_path is None:
        return None
    text = str(raw_path)
    if not text:
        return text

    home = os.path.expanduser("~") if home_dir is None else home_dir
    if not home or home == "~":
        return text

    norm_home = home.rstrip("/\\")
    if sys.platform == "win32":
        if text.lower() == norm_home.lower():
            return "~"
        if text.lower().startswith(norm_home.lower() + "\\") or text.lower().startswith(norm_home.lower() + "/"):
            return "~" + text[len(norm_home):]
    else:
        if text == norm_home:
            return "~"
        if text.startswith(norm_home + "/"):
            return "~" + text[len(norm_home):]
    return text


def redact_text(text: str, *, max_chars: int = MAX_ERROR_CHARS) -> str:
    """Redact common credential patterns and bound length for log safety."""
    redacted = text
    for pattern, repl in _SECRET_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    if len(redacted) > max_chars:
        return redacted[:max_chars] + "...[truncated]"
    return redacted


def _extract_target_key(arguments: Mapping[str, Any]) -> Optional[str]:
    raw_target = arguments.get("target_file") or arguments.get("path") or arguments.get("file_path")
    if not isinstance(raw_target, str) or not raw_target.strip():
        return None
    norm = os.path.normpath(raw_target.strip())
    return norm.lower() if sys.platform == "win32" else norm


def _extract_safe_arg_metadata(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Extract non-sensitive request metadata without ever logging file contents or patches."""
    meta: dict[str, Any] = {}
    raw_target = arguments.get("target_file") or arguments.get("path") or arguments.get("file_path")
    if isinstance(raw_target, str) and raw_target:
        meta["target_file"] = sanitize_path(raw_target)

    raw_source = arguments.get("source_file")
    if isinstance(raw_source, str) and raw_source:
        meta["source_file"] = sanitize_path(raw_source)

    raw_glob = arguments.get("target_glob")
    if isinstance(raw_glob, str) and raw_glob:
        meta["target_glob"] = raw_glob

    for list_key in ("files", "target_files", "patches"):
        val = arguments.get(list_key)
        if isinstance(val, list):
            meta["target_count"] = len(val)
            break

    if "dry_run" in arguments and arguments["dry_run"] is not None:
        meta["dry_run"] = bool(arguments["dry_run"])

    if "allow_overwrite" in arguments or "overwrite" in arguments:
        meta["allow_overwrite"] = bool(arguments.get("allow_overwrite", arguments.get("overwrite", False)))

    retry_id = arguments.get("retry_run_id")
    if isinstance(retry_id, str) and retry_id:
        meta["retry_run_id"] = retry_id

    return meta


def _extract_result_metadata(result: Any) -> dict[str, Any]:
    """Extract safe outcome fields (is_error, action, run_id, truncated error) from CallToolResult."""
    meta: dict[str, Any] = {}
    is_error = bool(getattr(result, "isError", False))
    meta["is_error"] = is_error

    content = getattr(result, "content", None)
    text_payload: Optional[str] = None
    if isinstance(content, list) and content:
        first_text = getattr(content[0], "text", None)
        if isinstance(first_text, str):
            text_payload = first_text

    if text_payload is not None:
        try:
            parsed = json.loads(text_payload)
        except Exception:
            parsed = None

        if isinstance(parsed, dict):
            action = parsed.get("action")
            if isinstance(action, str) and action:
                meta["action"] = action
            run_id = parsed.get("run_id")
            if isinstance(run_id, str) and run_id:
                meta["run_id"] = run_id
            err = parsed.get("error")
            if isinstance(err, str) and err:
                meta["error"] = redact_text(err)
                if "TimeoutError" in err:
                    meta["outcome"] = "timeout"
        elif is_error:
            meta["error"] = redact_text(text_payload)

    if "outcome" not in meta:
        meta["outcome"] = "error" if is_error else "ok"
    return meta


@dataclass(frozen=True)
class ToolCallContext:
    """In-flight correlation token returned by begin_tool_call and passed to end_tool_call."""

    req_id: str
    tool: str
    started_monotonic: float
    target_key: Optional[str]
    target_file: Optional[str]


class AuditLogger:
    """Thread-safe, bounded-rotation, non-blocking JSONL audit logger."""

    def __init__(
        self,
        *,
        log_path: Optional[Path] = None,
        max_bytes: Optional[int] = None,
        max_files: Optional[int] = None,
    ) -> None:
        self._explicit_path = log_path
        self._explicit_max_bytes = max_bytes
        self._explicit_max_files = max_files
        self._lock = threading.Lock()
        self._in_flight = 0
        self._target_in_flight: dict[str, int] = {}

    def _current_config(self) -> tuple[bool, int, Path, int, int]:
        env = os.environ
        enabled = _is_enabled(env)
        level = _parse_level(env)
        path = self._explicit_path if self._explicit_path is not None else resolve_log_path(env=env)
        max_bytes = _parse_max_bytes(env, self._explicit_max_bytes)
        max_files = _parse_max_files(env, self._explicit_max_files)
        return enabled, level, path, max_bytes, max_files

    def _rotate_locked(self, log_path: Path, max_files: int) -> None:
        """Rotate log_path -> .1 -> .2 ... up to max_files total files on disk."""
        if max_files <= 1:
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass
            return

        oldest = Path(f"{log_path}.{max_files - 1}")
        try:
            oldest.unlink(missing_ok=True)
        except OSError:
            pass

        for idx in range(max_files - 2, 0, -1):
            src = Path(f"{log_path}.{idx}")
            dst = Path(f"{log_path}.{idx + 1}")
            if src.exists():
                try:
                    os.replace(src, dst)
                except OSError:
                    pass

        if log_path.exists():
            try:
                os.replace(log_path, Path(f"{log_path}.1"))
            except OSError:
                pass

    def emit(self, level_name: str, record: dict[str, Any]) -> None:
        """Write one JSONL record if enabled and at/above configured level; never raises."""
        try:
            enabled, min_level, log_path, max_bytes, max_files = self._current_config()
            if not enabled:
                return
            record_level = _LEVELS.get(level_name.lower(), _LEVELS["info"])
            if record_level < min_level:
                return

            payload = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "level": level_name.lower(),
                "pid": os.getpid(),
                "tid": threading.get_ident(),
                **record,
            }
            line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
            line_bytes = len(line.encode("utf-8"))

            with self._lock:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    current_size = log_path.stat().st_size if log_path.exists() else 0
                except OSError:
                    current_size = 0

                if current_size > 0 and (current_size + line_bytes) > max_bytes:
                    self._rotate_locked(log_path, max_files)

                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(line)
        except Exception:
            # Non-blocking telemetry invariant: sink failures must never abort MCP tool calls.
            pass

    def begin_tool_call(self, tool_name: str, arguments: Optional[Mapping[str, Any]]) -> ToolCallContext:
        """Record start of an MCP tool call and track global + per-target concurrency."""
        args_map = arguments if isinstance(arguments, Mapping) else {}
        req_id = uuid.uuid4().hex[:12]
        target_key = _extract_target_key(args_map)
        arg_meta = _extract_safe_arg_metadata(args_map)

        with self._lock:
            self._in_flight += 1
            in_flight_now = self._in_flight
            target_in_flight_now = 0
            if target_key is not None:
                target_in_flight_now = self._target_in_flight.get(target_key, 0) + 1
                self._target_in_flight[target_key] = target_in_flight_now

        record: dict[str, Any] = {
            "event": "tool_start",
            "req_id": req_id,
            "tool": tool_name,
            "in_flight": in_flight_now,
            **arg_meta,
        }
        if target_key is not None:
            record["target_in_flight"] = target_in_flight_now

        self.emit("info", record)
        return ToolCallContext(
            req_id=req_id,
            tool=tool_name,
            started_monotonic=time.monotonic(),
            target_key=target_key,
            target_file=arg_meta.get("target_file"),
        )

    def end_tool_call(
        self,
        ctx: ToolCallContext,
        *,
        result: Any = None,
        exc: Optional[BaseException] = None,
    ) -> None:
        """Record completion of an MCP tool call with duration, outcome, and remaining concurrency."""
        duration_ms = round((time.monotonic() - ctx.started_monotonic) * 1000.0, 2)

        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            in_flight_after = self._in_flight
            if ctx.target_key is not None:
                remaining = self._target_in_flight.get(ctx.target_key, 1) - 1
                if remaining <= 0:
                    self._target_in_flight.pop(ctx.target_key, None)
                else:
                    self._target_in_flight[ctx.target_key] = remaining

        record: dict[str, Any] = {
            "event": "tool_end",
            "req_id": ctx.req_id,
            "tool": ctx.tool,
            "duration_ms": duration_ms,
            "in_flight": in_flight_after,
        }
        if ctx.target_file is not None:
            record["target_file"] = ctx.target_file

        level = "info"
        if exc is not None:
            level = "error"
            record["outcome"] = "exception"
            record["is_error"] = True
            record["error"] = redact_text(f"{type(exc).__name__}: {exc}")
        elif result is not None:
            res_meta = _extract_result_metadata(result)
            record.update(res_meta)
            if res_meta.get("is_error"):
                level = "warning" if res_meta.get("outcome") == "timeout" else "error"
        else:
            record["outcome"] = "unknown"

        self.emit(level, record)

    def log_debug(self, source: str, message: str) -> None:
        """Emit a structured debug diagnostic event (only persisted when level=debug)."""
        self.emit(
            "debug",
            {
                "event": "debug_step",
                "source": source,
                "message": redact_text(str(message), max_chars=500),
            },
        )


_DEFAULT_LOGGER = AuditLogger()


def get_audit_logger() -> AuditLogger:
    """Return the process-wide default AuditLogger instance."""
    return _DEFAULT_LOGGER
