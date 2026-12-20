#!/usr/bin/env python3
"""Stop/SessionStart hook usage digest for Antigravity Web, cloud and remote sessions.

Runs inside an ephemeral container or remote Antigravity environment. Reads the Antigravity hook
JSON payload from stdin, incrementally reads only newly appended complete lines from
``transcriptPath`` (checkpointing byte offset + leading-bytes SHA-256 hash), strips all prompt,
tool, thinking and assistant text, and appends minimal usage/turn/quota-error markers to:

    <state>/brain/<conversationId>/.system_generated/logs/transcript.jsonl

so ``tokenatlas refresh --harness antigravity --root <state>`` imports them cleanly.

The hook never blocks and never interferes with an Antigravity turn: it prints nothing to stdout,
swallows all errors, and always exits 0. Standard library only.
"""
from __future__ import annotations

import errno
import hashlib
import http.client
import json
import math
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.request
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no flock
    fcntl = None

DEFAULT_ORIGIN = "antigravity-web"
MAX_COUNTER = 2**53 - 1
MAX_SCAN_BYTES = 8 * 1024 * 1024  # cap memory per hook run; remainder is picked up on subsequent runs
LOCK_WAIT = 1.0
STATE_LOCK_WAIT = 1.0
_hook_deadline: float | None = None
CLIENT_PROTOCOL = "2"  # X-TokenAtlas-Client: matches cloud-ingest/src/handler.ts
USER_AGENT = f"tokenatlas-antigravity-digest/{CLIENT_PROTOCOL}"
MAX_ROWS = 200
MAX_BODY = 250 * 1024
MAX_ROW = 16 * 1024
MAX_PENDING_BYTES = 16 * 1024 * 1024
BUDGET = 4.5
POST_TIMEOUT = 3.0
QUARANTINE_CAP = 1024 * 1024
MAX_RETRY_AFTER = 24 * 3600
PERMANENT = ("conflict", "rejected", "row_too_large", "suppressed")
CONVERSATION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)
ORIGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", re.ASCII)
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\-]{0,95}", re.ASCII)
DISPLAY_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\-() ]{0,95}", re.ASCII)
ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", re.ASCII)
RESET_ISO_RE = re.compile(r"\b(20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d))\b", re.ASCII)

TOKEN_COUNTERS = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
)
PRIMARY_COUNTERS = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
)


def default_state() -> Path:
    raw = os.environ.get("TOKENATLAS_ANTIGRAVITY_CLOUD_STATE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".cache" / "tokenatlas-antigravity-cloud"


def default_origin() -> str:
    raw = os.environ.get("TOKENATLAS_ANTIGRAVITY_ORIGIN", "").strip()
    if raw and ORIGIN_RE.fullmatch(raw):
        return raw
    return DEFAULT_ORIGIN


def _valid_cid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or ".." in s or not CONVERSATION_ID_RE.fullmatch(s):
        return None
    return s


def _valid_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    return s if s and ID_RE.fullmatch(s) else None


def _valid_origin(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    return s if s and ORIGIN_RE.fullmatch(s) else None


def _valid_model(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    return s if s and MODEL_RE.fullmatch(s) else None


def _valid_display_model(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    return s if s and DISPLAY_MODEL_RE.fullmatch(s) else None


def _valid_ts(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    return s if len(s) <= 64 and ISO_TS_RE.fullmatch(s) else None


def _valid_cwd(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or len(s) > 400 or not s.isprintable() or any(ch in s for ch in ("\n", "\r", "\t")):
        return None
    return s


def _count(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_COUNTER:
        return value
    return None


def _sanitized_quota_error(row: dict) -> str | None:
    """Return a fixed-vocabulary sanitized quota error marker, or None if not a quota/429 error."""
    raw = row.get("error") or row.get("content")
    if not isinstance(raw, str) or not raw.strip():
        return None
    low = raw.lower()
    is_quota = "resource_exhausted" in low or (
        "quota" in low and any(tok in low for tok in ("429", "reached", "exceeded", "limit"))
    )
    if not is_quota:
        return None
    if "individual quota" in low:
        kind = "individual quota"
    elif "daily" in low:
        kind = "daily quota"
    elif "weekly" in low:
        kind = "weekly quota"
    else:
        kind = "quota"
    m = RESET_ISO_RE.search(raw)
    if m:
        return f"429 RESOURCE_EXHAUSTED ({kind}) resets at {m.group(1)}"
    return f"429 RESOURCE_EXHAUSTED ({kind})"


def digest_row(row: object, *, origin: str | None = None, cwd: str | None = None) -> dict | None:
    """Reduce one Antigravity transcript row to a text-free allowlisted digest, or None."""
    if not isinstance(row, dict):
        return None
    row_type = row.get("type")
    if not isinstance(row_type, str):
        return None

    step_index = _count(row.get("step_index"))
    created_at = _valid_ts(row.get("created_at") or row.get("timestamp"))
    eff_origin = _valid_origin(row.get("origin")) or _valid_origin(origin)
    eff_cwd = _valid_cwd(row.get("cwd")) or _valid_cwd(cwd)
    parent_cid = _valid_cid(row.get("parent_conversation_id") or row.get("parent_session_id"))

    def _base(typ: str, source: str | None = None) -> dict:
        out: dict = {}
        if step_index is not None:
            out["step_index"] = step_index
        if source is not None:
            out["source"] = source
        out["type"] = typ
        if created_at is not None:
            out["created_at"] = created_at
        return out

    def _attach_meta(out: dict) -> dict:
        if eff_origin is not None:
            out["origin"] = eff_origin
        if eff_cwd is not None:
            out["cwd"] = eff_cwd
        if parent_cid is not None:
            out["parent_conversation_id"] = parent_cid
        return out

    if row_type == "USER_INPUT":
        if row.get("source") not in ("USER_EXPLICIT", "USER", None):
            return None
        out = _base("USER_INPUT", "USER_EXPLICIT")
        turn_id = _valid_id(row.get("turn_id"))
        if turn_id is not None:
            out["turn_id"] = turn_id
        return _attach_meta(out)

    if row_type == "PLANNER_RESPONSE":
        usage_src = row
        counters: dict[str, int] = {}
        for key in TOKEN_COUNTERS:
            val = _count(usage_src.get(key))
            if val is not None:
                counters[key] = val
        if not any(k in counters for k in PRIMARY_COUNTERS):
            return None
        if sum(counters.get(k, 0) for k in PRIMARY_COUNTERS) <= 0:
            return None
        out = _base("PLANNER_RESPONSE", "MODEL")
        model = _valid_model(row.get("model"))
        if model is not None:
            out["model"] = model
        display_model = _valid_display_model(row.get("display_model"))
        if display_model is not None:
            out["display_model"] = display_model
        out.update(counters)
        response_id = _valid_id(row.get("response_id") or row.get("request_id"))
        if response_id is not None:
            out["response_id"] = response_id
        return _attach_meta(out)

    if row_type == "ERROR_MESSAGE":
        err = _sanitized_quota_error(row)
        if err is None:
            return None
        out = _base("ERROR_MESSAGE")
        model = _valid_model(row.get("model"))
        if model is not None:
            out["model"] = model
        out["error"] = err
        return _attach_meta(out)

    return None


def _scan(
    transcript: Path,
    saved: object = None,
    *,
    origin: str | None = None,
    cwd: str | None = None,
    max_bytes: int | None = None,
) -> tuple[list[dict], int, str, int]:
    """Read up to ``max_bytes`` (default ``MAX_SCAN_BYTES``) of complete lines added since ``saved``.

    Returns (rows, new_offset, head_hash, hashed_len). Any unread tail beyond the cap
    remains unconsumed and is picked up on the next hook invocation.
    """
    with transcript.open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        offset = 0
        try:
            saved_offset = int(saved["offset"])
            saved_head = saved["head"]
            saved_hashed = int(saved["hashed"])
            prefix = fh.read(512)
            if (
                0 <= saved_offset <= size
                and 0 <= saved_hashed <= len(prefix)
                and hashlib.sha256(prefix[:saved_hashed]).hexdigest()[:16] == saved_head
            ):
                offset = saved_offset
        except (TypeError, KeyError, ValueError):
            pass
        fh.seek(offset)
        limit = max(1, int(MAX_SCAN_BYTES if max_bytes is None else max_bytes))
        data = fh.read(limit)
        last_nl = data.rfind(b"\n")
        if last_nl >= 0:
            complete = data[: last_nl + 1]
            new_offset = offset + len(complete)
        elif len(data) == limit:
            # A single line exceeded max_bytes: advance past it once its newline lands so we never stall.
            complete = b""
            skipped = len(data)
            new_offset = offset
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl >= 0:
                    new_offset = offset + skipped + nl + 1
                    break
                skipped += len(chunk)
        else:
            complete = b""
            new_offset = offset
        hashed = min(512, new_offset)
        fh.seek(0)
        head = hashlib.sha256(fh.read(hashed)).hexdigest()[:16]

    rows: list[dict] = []
    for line in complete.splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        digested = digest_row(parsed, origin=origin, cwd=cwd)
        if digested is not None:
            rows.append(digested)
    return rows, new_offset, head, hashed


def _infer_cid_from_path(transcript: Path) -> str | None:
    parts = transcript.parts
    if len(parts) >= 4 and parts[-1] == "transcript.jsonl" and parts[-2] == "logs" and parts[-3] == ".system_generated":
        return _valid_cid(parts[-4])
    return _valid_cid(transcript.parent.name)


def _is_link_or_reparse(st: os.stat_result) -> bool:
    """True for POSIX symlinks or Windows reparse points (symlinks, junctions, mount points)."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _reject_symlink_file(path: Path) -> None:
    """Refuse symlinks/reparse points and non-regular files via lstat before open (needed on Windows where O_NOFOLLOW is absent)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if _is_link_or_reparse(st) or not stat.S_ISREG(st.st_mode):
        raise PermissionError(errno.EPERM, f"{path} is a symlink, a reparse point or not a regular file")


def _ensure_private_dir(path: Path) -> None:
    """Create (0700 on POSIX) or verify directory chain without following symlinks or Windows reparse points."""
    parts: list[Path] = []
    cur = path
    while True:
        parts.append(cur)
        try:
            st = os.lstat(cur)
            if _is_link_or_reparse(st) or not stat.S_ISDIR(st.st_mode):
                raise PermissionError(errno.EPERM, f"{cur} is a symlink, a reparse point or not a directory")
            break
        except FileNotFoundError:
            parent = cur.parent
            if parent == cur:
                raise
            cur = parent
    for target in reversed(parts[:-1]):
        try:
            os.mkdir(target, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(target)
        if _is_link_or_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise PermissionError(errno.EPERM, f"{target} is a symlink, a reparse point or not a directory")
        if os.name != "nt":
            _chmod_quiet(target, 0o700)
    if os.name != "nt":
        _chmod_quiet(path, 0o700)


def _open_private_append(path: Path):
    """Open a regular file for append without following symlinks (0600 on POSIX)."""
    _reject_symlink_file(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(errno.EPERM, f"{path} is not a regular file")
        if os.name != "nt" and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _open_private_lock(path: Path):
    """Open a regular lock file without following symlinks (0600 on POSIX)."""
    _reject_symlink_file(path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(errno.EPERM, f"{path} is not a regular file")
        if os.name != "nt" and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        return os.fdopen(fd, "r+", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _read_private_bytes(path: Path, max_bytes: int | None = None) -> bytes:
    """Read a regular file without following symlinks (bounded by max_bytes when set)."""
    _reject_symlink_file(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(errno.EPERM, f"{path} is not a regular file")
        with os.fdopen(fd, "rb") as fh:
            return fh.read() if max_bytes is None else fh.read(max_bytes)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _write_private_atomic(path: Path, data: bytes | str) -> None:
    """Atomically write bytes/text to a regular file (0600 on POSIX) without following symlinks."""
    _reject_symlink_file(path)
    raw = data.encode("utf-8") if isinstance(data, str) else data
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    _reject_symlink_file(tmp)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(errno.EPERM, f"{tmp} is not a regular file")
        if os.name != "nt" and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _locked(state: Path, cid: str):
    try:
        lock = _open_private_lock(state / f"{cid}.lock")
    except OSError:
        return None
    end = time.monotonic() + LOCK_WAIT
    while fcntl:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= end:
                lock.close()
                return None
            time.sleep(0.02)
    return lock


def _chmod_quiet(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirected POST would silently become a GET with no body


class PostResult:
    """Outcome of one POST. Truthy only for a 2xx; ``status`` is None when no HTTP answer arrived at all."""

    def __init__(self, status=None, retry_after=None, body=b"", api_header=None):
        self.status, self.retry_after, self.body, self.api_header = status, retry_after, body, api_header

    def __bool__(self):
        return self.status is not None and 200 <= self.status < 300


def _retry_seconds(value) -> int | None:
    """Retry-After as seconds from now: delta-seconds or an HTTP-date."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return int(value) if len(value) <= 10 else MAX_RETRY_AFTER
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, math.ceil(when.timestamp() - time.time()))
    except (TypeError, ValueError, IndexError):
        return None


def _post(url: str, token: str, body: bytes, timeout: float = POST_TIMEOUT) -> PostResult:
    local = re.match(r"http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?/", url)
    if not url.startswith("https://") and not local:
        return PostResult()  # never send a bearer token in clear text
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-ndjson",
            "Authorization": f"Bearer {token}",
            "X-TokenAtlas-Client": CLIENT_PROTOCOL,
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(
            req, timeout=max(0.2, timeout)
        ) as resp:
            api_hdr = resp.headers.get("X-TokenAtlas-Api") if resp.headers else None
            return PostResult(resp.status, None, resp.read(1024 * 1024), api_hdr)
    except urllib.error.HTTPError as exc:
        retry = _retry_seconds(exc.headers.get("Retry-After") if exc.headers else None)
        api_hdr = exc.headers.get("X-TokenAtlas-Api") if exc.headers else None
        try:
            return PostResult(exc.code, retry, exc.read(1024 * 1024), api_hdr)
        except (OSError, http.client.HTTPException):
            return PostResult(exc.code, retry, b"", api_hdr)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return PostResult()


def _load_send_state(state: Path) -> dict:
    try:
        data = json.loads(_read_private_bytes(state / "send-state.json", 256 * 1024).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _mutate_state(state: Path, change) -> bool:
    try:
        with _open_private_lock(state / ".state.lock") as lock:
            end = time.monotonic() + STATE_LOCK_WAIT
            if _hook_deadline is not None:
                end = min(end, _hook_deadline)
            while fcntl:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= end:
                        return False
                    time.sleep(0.02)
            now = _load_send_state(state)
            change(now)
            _write_private_atomic(state / "send-state.json", json.dumps(now, separators=(",", ":")))
        return True
    except OSError:
        return False


def _save_send_state(state: Path, data: dict, before: dict, session: str) -> bool:
    def change(now: dict) -> None:
        for key in ("backoff_until", "failures", "disabled_for", "last_ok"):
            if data.get(key) != before.get(key):
                if data.get(key) is None:
                    now.pop(key, None)
                else:
                    now[key] = data[key]
        if data.get("retry_until") != before.get("retry_until"):
            now["retry_until"] = max(float(now.get("retry_until", 0)), float(data["retry_until"]))
        now["quarantined"] = int(now.get("quarantined", 0)) + int(data.get("quarantined", 0)) - int(before.get("quarantined", 0))
        if session in data.get("queued", {}):
            now.setdefault("queued", {})[session] = data["queued"][session]

    return _mutate_state(state, change)


def _token_tag(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _warn(state: Path, text: str) -> None:
    try:
        _write_private_atomic(state / "WARNING.txt", f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {text}\n")
    except OSError:
        pass


def _quarantine(state: Path, send: dict, line: bytes, status: str, code: str | None = None) -> None:
    send["quarantined"] = int(send.get("quarantined", 0)) + 1
    path = state / "quarantine.jsonl"
    try:
        if path.exists():
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > QUARANTINE_CAP:
                return
        with _open_private_append(path) as fh:
            fh.write(json.dumps({"status": status, "code": code, "row": line.decode("utf-8", "replace").strip()}, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _backoff(send: dict, retry_after: int | None, fixed: int | None = None) -> None:
    send["failures"] = int(send.get("failures", 0)) + 1
    if retry_after is not None:
        send["retry_until"] = max(float(send.get("retry_until", 0)), time.time() + min(max(retry_after, 1), MAX_RETRY_AFTER))
        return
    send["backoff_until"] = time.time() + (fixed if fixed is not None else min(30 * 2 ** (send["failures"] - 1), 3600))


def _from_worker(res: PostResult) -> bool:
    if not res.api_header:
        return False
    try:
        return isinstance(json.loads(res.body).get("error"), dict)
    except (ValueError, AttributeError, TypeError):
        return False


def _take(lines: list[bytes], max_rows: int) -> int:
    count, size = 0, 0
    for line in lines[:max_rows]:
        if count and size + len(line) > MAX_BODY:
            break
        count, size = count + 1, size + len(line)
    return max(count, 1)


def _write_queue(pending: Path, lines: list[bytes]) -> None:
    _write_private_atomic(pending, b"".join(lines))


def _count_rows(path: Path) -> int:
    count = 0
    try:
        data = _read_private_bytes(path, MAX_PENDING_BYTES)
        count = data.count(b"\n")
    except OSError:
        pass
    return count


def _fallback_floor(state: Path) -> float:
    try:
        return float(_read_private_bytes(state / "retry_until.fallback", 256).decode("utf-8"))
    except (OSError, ValueError):
        return 0.0


def _keep_fallback(state: Path, until: float) -> None:
    try:
        _write_private_atomic(state / "retry_until.fallback", str(max(until, _fallback_floor(state))))
    except OSError:
        pass


def _retry_deadline(state: Path, send: dict) -> float:
    return max(float(send.get("retry_until", 0)), float(_load_send_state(state).get("retry_until", 0) or 0), _fallback_floor(state))


def _with_wire_meta(line: bytes, cid: str) -> bytes:
    try:
        row = json.loads(line)
    except ValueError:
        return line
    if isinstance(row, dict):
        changed = False
        if row.get("harness") != "antigravity":
            row["harness"] = "antigravity"
            changed = True
        if "session" not in row:
            row["session"] = cid
            changed = True
        if changed:
            return json.dumps(row, separators=(",", ":")).encode("utf-8") + b"\n"
    return line


def _send_queue(pending: Path, cid: str, url: str, token: str, state: Path, deadline: float, last_chance: bool = False) -> None:
    send = _load_send_state(state)
    before = json.loads(json.dumps(send))
    lines: list[bytes] = []
    queued = _count_rows(pending)
    read = False
    try:
        if send.get("disabled_for") in (_token_tag(token), f"426:{CLIENT_PROTOCOL}"):
            return
        if time.time() < _retry_deadline(state, send):
            return
        if time.time() < float(send.get("backoff_until", 0)) and not last_chance:
            return
        lines = [l for l in _read_private_bytes(pending, MAX_PENDING_BYTES).splitlines(keepends=True) if l.endswith(b"\n") and l.strip()]
        read = True
        max_rows = MAX_ROWS
        while lines and deadline - time.monotonic() > 0.5:
            if len(lines[0]) > MAX_ROW:
                _quarantine(state, send, lines.pop(0), "row_too_large", "client_size_check")
                _write_queue(pending, lines)
                continue
            if time.time() < _retry_deadline(state, send):
                break
            n = _take(lines, max_rows)
            batch = [_with_wire_meta(l, cid) for l in lines[:n]]
            res = _post(url, token, b"".join(batch), min(POST_TIMEOUT, deadline - time.monotonic() - 0.2))
            if res.status == 200:
                try:
                    by_line = {}
                    for r in json.loads(res.body)["results"]:
                        number = r["line"]
                        if type(number) is not int or number in by_line:
                            raise ValueError("bad or repeated line number")
                        by_line[number] = (r["status"], r.get("code"))
                    if sorted(by_line) != list(range(1, len(batch) + 1)):
                        raise ValueError("incomplete receipt")
                    statuses = [by_line[i] for i in range(1, len(batch) + 1)]
                except (ValueError, KeyError, TypeError):
                    _backoff(send, None)
                    break
                kept = []
                for line, (status, code) in zip(batch, statuses):
                    if status in ("accepted", "duplicate"):
                        continue
                    if status in PERMANENT:
                        _quarantine(state, send, line, status, code)
                    else:
                        kept.append(line)
                lines = kept + lines[n:]
                _write_queue(pending, lines)
                if kept:
                    _backoff(send, None, fixed=300)
                    break
                send["failures"], send["last_ok"] = 0, time.time()
            elif res.status == 413:
                if not _from_worker(res):
                    _backoff(send, None)
                    break
                if n > 1:
                    max_rows = max(1, n // 2)
                    continue
                _quarantine(state, send, lines.pop(0), "row_too_large", "http_413")
                _write_queue(pending, lines)
            elif res.status in (401, 403, 426) and not _from_worker(res):
                _backoff(send, None)
                break
            elif res.status in (401, 403):
                send["disabled_for"] = _token_tag(token)
                _warn(state, f"ingest token rejected (HTTP {res.status}); sending is off until TOKENATLAS_CLOUD_TOKEN changes")
                break
            elif res.status == 426:
                send["disabled_for"] = f"426:{CLIENT_PROTOCOL}"
                _warn(state, "ingest endpoint requires a newer antigravity_cloud_digest.py (HTTP 426); sending is off until it is updated")
                break
            else:
                _backoff(send, res.retry_after if res.status in (429, 503) else None)
                break
    finally:
        send.setdefault("queued", {})[cid] = len(lines) if read else queued
        if send != before and not _save_send_state(state, send, before, cid) and send.get("retry_until") != before.get("retry_until"):
            _keep_fallback(state, float(send["retry_until"]))


def _run(payload: object, state: Path) -> int:
    global _hook_deadline
    if not isinstance(payload, dict):
        return 0
    deadline = _hook_deadline = time.monotonic() + BUDGET
    raw_transcript = payload.get("transcriptPath") or payload.get("transcript_path")
    if not isinstance(raw_transcript, str) or not raw_transcript.strip():
        return 0
    transcript = Path(raw_transcript).expanduser()

    cid = _valid_cid(
        payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("session_id")
    ) or _infer_cid_from_path(transcript)
    if not cid:
        return 0

    origin = (
        _valid_origin(payload.get("origin"))
        or _valid_origin(payload.get("trajectorySource") or payload.get("trajectory_source"))
        or default_origin()
    )
    cwd = _valid_cwd(
        payload.get("workspacePath")
        or payload.get("workspace_path")
        or payload.get("cwd")
    )
    event = payload.get("hook_event_name") or payload.get("hookEventName")
    url, token = os.getenv("TOKENATLAS_CLOUD_URL"), os.getenv("TOKENATLAS_CLOUD_TOKEN", "")

    try:
        _ensure_private_dir(state)
    except OSError:
        return 0

    lock = _locked(state, cid)
    if lock is None:
        return 0

    pending = state / f"{cid}.pending.jsonl"
    digested_count = 0
    with lock:
        try:
            if transcript.is_file():
                offset_file = state / f"{cid}.offset"
                try:
                    saved = json.loads(_read_private_bytes(offset_file, 64 * 1024).decode("utf-8"))
                except (OSError, ValueError):
                    saved = None

                rows, new_offset, head, hashed = _scan(transcript, saved, origin=origin, cwd=cwd)
                if rows:
                    spool = state / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
                    _ensure_private_dir(spool.parent)
                    with _open_private_append(spool) as fh:
                        fh.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
                    wire_rows = [{**r, "harness": "antigravity", "session": cid} for r in rows if r.get("created_at")]
                    if wire_rows:
                        try:
                            cur_size = os.lstat(pending).st_size if pending.exists() else 0
                        except OSError:
                            cur_size = MAX_PENDING_BYTES
                        if cur_size < MAX_PENDING_BYTES:
                            payload_text = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in wire_rows)
                            if cur_size + len(payload_text.encode("utf-8")) <= MAX_PENDING_BYTES:
                                with _open_private_append(pending) as fh:
                                    fh.write(payload_text)
                _write_private_atomic(
                    offset_file,
                    json.dumps({"offset": new_offset, "head": head, "hashed": hashed}, separators=(",", ":")),
                )
                digested_count = len(rows)
        except OSError:
            return digested_count
        finally:
            try:
                pst = os.lstat(pending)
                has_pending = stat.S_ISREG(pst.st_mode) and pst.st_size > 0
            except OSError:
                has_pending = False
            if url and has_pending:
                try:
                    _send_queue(pending, cid, url, token, state, deadline, event == "SessionEnd")
                except Exception:  # noqa: BLE001 - offline or refused: keep the lines queued
                    pass
    return digested_count


def run(payload: object, state: Path | None = None) -> int:
    """Handle one Antigravity hook payload; returns number of digested rows appended. Creates 0700 dirs / 0600 files."""
    target = default_state() if state is None else Path(state)
    old_umask = os.umask(0o077)
    try:
        return _run(payload, target)
    finally:
        os.umask(old_umask)
        globals()["_hook_deadline"] = None


def main() -> int:
    try:
        raw = sys.stdin.read()
        if raw.strip():
            run(json.loads(raw))
    except Exception:  # noqa: BLE001 - a hook must never block or fail an Antigravity turn
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
