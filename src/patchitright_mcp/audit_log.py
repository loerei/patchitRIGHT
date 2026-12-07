"""Structured, bounded JSONL server audit logger for patchitRIGHT MCP."""

from __future__ import annotations

import hashlib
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
from typing import IO, Any, Mapping, Optional

DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per file
MIN_MAX_BYTES = 1024
MAX_ALLOWED_BYTES = 10 * 1024 * 1024  # 10 MiB cap
DEFAULT_MAX_FILES = 5
MAX_ALLOWED_FILES = 10
MAX_ERROR_CHARS = 240
MAX_PATH_CHARS = 256
MAX_GLOB_CHARS = 120
MAX_TRACKED_TARGETS = 64
SINK_WARN_INTERVAL_SECONDS = 60.0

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
        re.compile(
            r"""(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|token)\s*([=:])\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,'"&;]+)"""
        ),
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


def _bound_str(text: str, max_chars: int) -> str:
    if len(text) > max_chars:
        return text[:max_chars] + "...[truncated]"
    return text


def sanitize_path(
    raw_path: Optional[str],
    *,
    home_dir: Optional[str] = None,
    max_chars: int = MAX_PATH_CHARS,
) -> Optional[str]:
    """Replace leading user home directory with '~' and bound length."""
    if raw_path is None:
        return None
    text = str(raw_path)
    if not text:
        return text

    home = os.path.expanduser("~") if home_dir is None else home_dir
    if home and home != "~":
        norm_home = home.rstrip("/\\")
        if sys.platform == "win32":
            if text.lower() == norm_home.lower():
                text = "~"
            elif text.lower().startswith(norm_home.lower() + "\\") or text.lower().startswith(norm_home.lower() + "/"):
                text = "~" + text[len(norm_home):]
        else:
            if text == norm_home:
                text = "~"
            elif text.startswith(norm_home + "/"):
                text = "~" + text[len(norm_home):]
    return _bound_str(text, max_chars)


def _scrub_home_in_text(text: str, *, home_dir: Optional[str] = None) -> str:
    """Replace any embedded home-directory path occurrences with '~'."""
    home = os.path.expanduser("~") if home_dir is None else home_dir
    if not home or home == "~":
        return text
    norm_home = home.rstrip("/\\")
    if not norm_home:
        return text
    flags = re.IGNORECASE if sys.platform == "win32" else 0
    variants = {norm_home, norm_home.replace("\\", "/")}
    result = text
    for variant in sorted(variants, key=len, reverse=True):
        result = re.sub(re.escape(variant), "~", result, flags=flags)
    return result


def redact_text(
    text: str,
    *,
    max_chars: int = MAX_ERROR_CHARS,
    home_dir: Optional[str] = None,
) -> str:
    """Redact common credential patterns, scrub home paths, and bound length."""
    redacted = _scrub_home_in_text(text, home_dir=home_dir)
    for pattern, repl in _SECRET_PATTERNS:
        redacted = pattern.sub(repl, redacted)
    return _bound_str(redacted, max_chars)


def _summarize_error(raw_error: str) -> str:
    """Keep only the first diagnostic line so multiline validator code excerpts are not logged."""
    first_line = ""
    for line in raw_error.splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break
    return redact_text(first_line or raw_error, max_chars=MAX_ERROR_CHARS)


def _hash_ref(raw_id: str) -> str:
    """Derive a short non-reversible correlation fingerprint for retry/run identifiers."""
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:8]


def _canonical_target_key(raw_path: str) -> str:
    """Resolve relative, absolute, and symlink path aliases to a single canonical key."""
    cleaned = raw_path.strip()
    try:
        resolved = os.path.realpath(os.path.abspath(cleaned))
    except OSError:
        resolved = os.path.abspath(cleaned)
    return os.path.normcase(resolved)


def _extract_target_keys(arguments: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract canonical tracking keys for single-file and batch tool calls."""
    keys: list[str] = []
    seen: set[str] = set()

    def _add(raw_val: Any) -> None:
        if len(keys) >= MAX_TRACKED_TARGETS:
            return
        if isinstance(raw_val, str) and raw_val.strip():
            key = _canonical_target_key(raw_val)
            if key not in seen:
                seen.add(key)
                keys.append(key)

    _add(arguments.get("target_file") or arguments.get("path") or arguments.get("file_path"))

    for list_key in ("files", "patches"):
        items = arguments.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, Mapping):
                    _add(item.get("target_file") or item.get("path") or item.get("file_path"))

    target_files = arguments.get("target_files")
    if isinstance(target_files, list):
        for item in target_files:
            _add(item)

    return tuple(keys)


def _extract_safe_arg_metadata(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Extract non-sensitive request metadata without ever logging file contents or patches."""
    meta: dict[str, Any] = {}
    raw_target = arguments.get("target_file") or arguments.get("path") or arguments.get("file_path")
    if isinstance(raw_target, str) and raw_target:
        meta["target_file"] = sanitize_path(raw_target, max_chars=MAX_PATH_CHARS)

    raw_source = arguments.get("source_file")
    if isinstance(raw_source, str) and raw_source:
        meta["source_file"] = sanitize_path(raw_source, max_chars=MAX_PATH_CHARS)

    raw_glob = arguments.get("target_glob")
    if isinstance(raw_glob, str) and raw_glob:
        meta["target_glob"] = sanitize_path(raw_glob, max_chars=MAX_GLOB_CHARS)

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
        meta["retry_ref"] = _hash_ref(retry_id)

    return meta


def _extract_result_metadata(result: Any) -> dict[str, Any]:
    """Extract safe outcome fields (is_error, action, run_ref, single-line error summary)."""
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
                meta["run_ref"] = _hash_ref(run_id)
            err = parsed.get("error")
            if isinstance(err, str) and err:
                meta["error"] = _summarize_error(err)
                if "TimeoutError" in err:
                    meta["outcome"] = "timeout"
        elif is_error:
            meta["error"] = _summarize_error(text_payload)

    if "outcome" not in meta:
        meta["outcome"] = "error" if is_error else "ok"
    return meta


def _open_append_restricted(log_path: Path) -> IO[str]:
    """Open log file for append with owner-only 0o600 permissions on POSIX."""
    if os.name != "nt":
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")
    return open(log_path, "a", encoding="utf-8")


@dataclass(frozen=True)
class ToolCallContext:
    """In-flight correlation token returned by begin_tool_call and passed to end_tool_call."""

    req_id: str
    tool: str
    started_monotonic: float
    target_keys: tuple[str, ...]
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
        self._last_warn_monotonic: Optional[float] = None

    def _current_config(self) -> tuple[bool, int, Path, int, int]:
        env = os.environ
        enabled = _is_enabled(env)
        level = _parse_level(env)
        path = self._explicit_path if self._explicit_path is not None else resolve_log_path(env=env)
        max_bytes = _parse_max_bytes(env, self._explicit_max_bytes)
        max_files = _parse_max_files(env, self._explicit_max_files)
        return enabled, level, path, max_bytes, max_files

    def _warn_sink_failure(self, message: str) -> None:
        """Emit a rate-limited diagnostic strictly to stderr without raising."""
        now = time.monotonic()
        if self._last_warn_monotonic is not None and (now - self._last_warn_monotonic) < SINK_WARN_INTERVAL_SECONDS:
            return
        self._last_warn_monotonic = now
        try:
            sys.stderr.write(f"[patchitright-audit] {message}\n")
        except Exception:
            pass

    def _prune_excess_backups_locked(self, log_path: Path, max_files: int) -> None:
        """Remove any leftover numbered backups with suffix >= max_files."""
        prefix = f"{log_path.name}."
        try:
            for entry in log_path.parent.iterdir():
                if not entry.name.startswith(prefix):
                    continue
                suffix = entry.name[len(prefix):]
                if suffix.isdigit() and int(suffix) >= max_files:
                    try:
                        entry.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def _rotate_locked(self, log_path: Path, max_files: int) -> bool:
        """Rotate log_path -> .1 -> .2 ... up to max_files total files. Returns True if active file cleared."""
        self._prune_excess_backups_locked(log_path, max_files)

        if max_files <= 1:
            try:
                log_path.unlink(missing_ok=True)
                return True
            except OSError:
                return False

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
                return True
            except OSError:
                return False
        return True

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
            if line_bytes > max_bytes:
                self._warn_sink_failure(f"dropped oversized audit record ({line_bytes} > {max_bytes} bytes)")
                return

            with self._lock:
                if os.name != "nt":
                    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    log_path.parent.mkdir(parents=True, exist_ok=True)

                try:
                    current_size = log_path.stat().st_size if log_path.exists() else 0
                except OSError:
                    current_size = 0

                if current_size > 0 and (current_size + line_bytes) > max_bytes:
                    rotated = self._rotate_locked(log_path, max_files)
                    if not rotated:
                        self._warn_sink_failure("audit log rotation failed; skipping write to respect size cap")
                        return

                with _open_append_restricted(log_path) as fh:
                    fh.write(line)
        except Exception as exc:
            # Non-blocking telemetry invariant: sink failures must never abort MCP tool calls.
            self._warn_sink_failure(f"audit sink write failed: {type(exc).__name__}")

    def begin_tool_call(self, tool_name: str, arguments: Optional[Mapping[str, Any]]) -> ToolCallContext:
        """Record start of an MCP tool call and track global + per-target concurrency."""
        args_map = arguments if isinstance(arguments, Mapping) else {}
        req_id = uuid.uuid4().hex[:12]
        target_keys = _extract_target_keys(args_map)
        arg_meta = _extract_safe_arg_metadata(args_map)

        with self._lock:
            self._in_flight += 1
            in_flight_now = self._in_flight
            max_target_in_flight = 0
            for key in target_keys:
                count = self._target_in_flight.get(key, 0) + 1
                self._target_in_flight[key] = count
                if count > max_target_in_flight:
                    max_target_in_flight = count

        record: dict[str, Any] = {
            "event": "tool_start",
            "req_id": req_id,
            "tool": tool_name,
            "in_flight": in_flight_now,
            **arg_meta,
        }
        if target_keys:
            record["target_in_flight"] = max_target_in_flight

        self.emit("info", record)
        return ToolCallContext(
            req_id=req_id,
            tool=tool_name,
            started_monotonic=time.monotonic(),
            target_keys=target_keys,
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
            for key in ctx.target_keys:
                remaining = self._target_in_flight.get(key, 1) - 1
                if remaining <= 0:
                    self._target_in_flight.pop(key, None)
                else:
                    self._target_in_flight[key] = remaining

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
            record["error"] = _summarize_error(f"{type(exc).__name__}: {exc}")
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
