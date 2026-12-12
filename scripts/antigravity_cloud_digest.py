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

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no flock
    fcntl = None

DEFAULT_ORIGIN = "antigravity-web"
MAX_COUNTER = 2**53 - 1
MAX_SCAN_BYTES = 8 * 1024 * 1024  # cap memory per hook run; remainder is picked up on subsequent runs
LOCK_WAIT = 1.0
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


def _locked(state: Path, cid: str):
    lock = (state / f"{cid}.lock").open("w")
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


def _run(payload: object, state: Path) -> int:
    if not isinstance(payload, dict):
        return 0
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

    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    _chmod_quiet(state, 0o700)

    if not transcript.is_file():
        return 0

    lock = _locked(state, cid)
    if lock is None:
        return 0

    with lock:
        offset_file = state / f"{cid}.offset"
        try:
            saved = json.loads(offset_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = None

        rows, new_offset, head, hashed = _scan(transcript, saved, origin=origin, cwd=cwd)
        if rows:
            spool = state / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            spool.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with spool.open("a", encoding="utf-8") as fh:
                fh.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
            _chmod_quiet(spool, 0o600)

        tmp_offset = state / f"{cid}.offset.{os.getpid()}.tmp"
        tmp_offset.write_text(
            json.dumps({"offset": new_offset, "head": head, "hashed": hashed}, separators=(",", ":")),
            encoding="utf-8",
        )
        _chmod_quiet(tmp_offset, 0o600)
        os.replace(tmp_offset, offset_file)
        return len(rows)


def run(payload: object, state: Path | None = None) -> int:
    """Handle one Antigravity hook payload; returns number of digested rows appended. Creates 0700 dirs / 0600 files."""
    target = default_state() if state is None else Path(state)
    old_umask = os.umask(0o077)
    try:
        return _run(payload, target)
    finally:
        os.umask(old_umask)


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
