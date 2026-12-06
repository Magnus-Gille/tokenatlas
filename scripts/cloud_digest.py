#!/usr/bin/env python3
"""Stop-hook usage digest for Claude Code cloud sessions (TOKEN-201 proof of concept).

Runs inside an ephemeral cloud container. On every ``Stop`` it reads only the transcript lines added since the previous
run (a byte offset per file), reduces them to a digest in the *same JSONL shape* TokenAtlas's Claude collector already
reads, and writes it under a spool that mirrors the transcript layout, so the spool can be used as a Claude root:
``<state>/projects/<project>/<session>.jsonl`` and ``<session>/subagents/agent-*.jsonl``. If TOKENATLAS_CLOUD_URL (https)
is set it also POSTs the new lines (bearer token from TOKENATLAS_CLOUD_TOKEN); a failed POST leaves them queued.

The digest keeps request identity, timestamp, session, cwd, entrypoint, version, effort, model and an allowlist of numeric
usage counters. It drops all prompt, tool and assistant text; a prompt typed by the person becomes an empty marker row so
turn grouping still works.

The hook never blocks and never fails the session: every error is swallowed and the exit status is always 0.
Standard library only, so it runs in a bare container.
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no lock, the hook is not meant to run there
    fcntl = None

STATE_LOCK_WAIT = 1.0
_hook_deadline: float | None = None  # monotonic: the one deadline of the running hook, for every wait on shared state
STRANDED_NOTE = "queues not sent (another destination or unbound)"
STATE = Path(os.environ.get("TOKENATLAS_CLOUD_STATE", Path.home() / ".cache" / "tokenatlas-cloud"))
ROW_KEYS = ("uuid", "timestamp", "sessionId", "requestId", "cwd", "entrypoint", "version", "effort", "gitBranch",
            "parentSessionId", "agentId", "attributionAgent", "isSidechain", "turn_id", "turnId")
MESSAGE_KEYS = ("id", "model", "role", "stop_reason", "turn_id", "turnId")
COUNTERS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
LABELS = ("service_tier", "speed", "inference_geo", "type")
LABEL = re.compile(r"[\w.\-]{1,32}", re.ASCII)  # the receiver's LABEL and TAG rules (cloud-ingest/src/validate.ts): JS \w is ASCII
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-\[\]]{0,63}", re.ASCII)
_REMINDERS_ONLY = re.compile(r"\s*(?:<system-reminder>.*?</system-reminder>\s*)+", re.S)
_TOOL_RESULTS = ("tool_result", "tool_use_result")


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _counters(source: object, keys=COUNTERS) -> dict:
    return {k: v for k in keys if isinstance(source, dict) and (v := _count(source.get(k))) is not None}


def _iteration(item: dict) -> dict:
    out = _counters(item)
    split = _counters(item.get("cache_creation"), ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))
    if split:
        out["cache_creation"] = split
    for key, rule in (("type", LABEL), ("model", TAG)):  # an advisor iteration is priced on its own model
        value = item.get(key)
        if isinstance(value, str) and rule.fullmatch(value):
            out[key] = value
    return out


def safe_usage(usage: dict) -> dict:
    """Only numeric counters, the cache TTL split and a few short labels: nothing a prompt could travel in."""
    out = _counters(usage)
    split = _counters(usage.get("cache_creation"), ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))
    if split:
        out["cache_creation"] = split
    thinking = _counters(usage.get("output_tokens_details"), ("thinking_tokens",))
    if thinking:
        out["output_tokens_details"] = thinking
    for key in LABELS:
        value = usage.get(key)
        if isinstance(value, str) and LABEL.fullmatch(value):
            out[key] = value
    iterations = [_iteration(i) for i in usage.get("iterations", []) if isinstance(i, dict)] if isinstance(usage.get("iterations"), list) else []
    if iterations:
        out["iterations"] = iterations
    return out


def _injected_only(content) -> bool:
    """Mirror of the collector's rule: a user row that is only an interruption marker or system reminders is not a prompt."""
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        if any(isinstance(i, dict) and i.get("type") in (*_TOOL_RESULTS, "image") for i in content):
            return False
        texts = [i.get("text", "") for i in content if isinstance(i, dict) and i.get("type") == "text"]
        if not texts:
            return False
    else:
        return False
    joined = "\n".join(t for t in texts if isinstance(t, str)).strip()
    return bool(joined) and (joined.startswith("[Request interrupted by user") or bool(_REMINDERS_ONLY.fullmatch(joined)))


def _genuine_user(row: dict) -> bool:
    """A prompt typed by the person, by the same rule as the collector's (why._is_genuine_user_row)."""
    if row.get("type") != "user" or row.get("isMeta") is True or row.get("isCompactSummary") is True:
        return False
    content = (row.get("message") if isinstance(row.get("message"), dict) else {}).get("content", row.get("content"))
    if _injected_only(content):
        return False
    if isinstance(content, str):
        return bool(content)
    if not isinstance(content, list):
        return True
    return any(not isinstance(i, dict) or i.get("type") not in _TOOL_RESULTS for i in content)


def digest_row(row: object) -> dict | None:
    """The digest of one transcript row, or None when it carries neither usage nor a person's prompt."""
    if not isinstance(row, dict):
        return None
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    out = {k: row[k] for k in ROW_KEYS if isinstance(row.get(k), (str, bool)) and row.get(k) is not None}
    for key in ("cwd", "gitBranch"):  # optional metadata: dropped when the receiver would reject the whole row for it
        if isinstance(out.get(key), str) and (len(out[key]) > 200 or not out[key].isprintable()):
            del out[key]
    if row.get("type") == "assistant" and isinstance(message.get("usage"), dict):
        out["type"] = "assistant"
        out["message"] = {k: message[k] for k in MESSAGE_KEYS if isinstance(message.get(k), str)}
        for key in ("model", "role", "stop_reason"):  # a value the receiver would refuse costs the row: drop the label
            if key in out["message"] and not TAG.fullmatch(out["message"][key]):
                del out["message"][key]  # e.g. "<synthetic>" error rows
        out["message"]["usage"] = safe_usage(message["usage"])
        return out
    if _genuine_user(row):
        out["type"] = "user"  # no message.content: the collector counts a user row without a content list as a prompt
        out["message"] = {"role": "user"}
        return out
    return None


def new_digest(transcript: Path, offset: int) -> tuple[list[dict], int]:
    """Digest rows from complete lines after ``offset`` and the new offset (a half-written last line is left for later)."""
    return _scan(transcript, offset)[:2]


def _scan(transcript: Path, offset: int) -> tuple[list[dict], int, str, int]:
    """new_digest plus the checkpoint hash and the number of leading bytes it covers, taken from the same open file."""
    with transcript.open("rb") as fh:
        fh.seek(offset)
        data = fh.read()
        hashed = min(512, offset + data.rfind(b"\n") + 1)
        fh.seek(0)
        head = hashlib.sha256(fh.read(hashed)).hexdigest()[:16]
    complete = data[: data.rfind(b"\n") + 1]
    rows = []
    for line in complete.splitlines():
        try:
            digest = digest_row(json.loads(line))
        except ValueError:
            continue
        if digest:
            rows.append(digest)
    return rows, offset + len(complete), head, hashed


import time

CLIENT_PROTOCOL = "2"  # X-TokenAtlas-Client: the receiver answers 426 to a client that still clears its queue on any 2xx
USER_AGENT = f"tokenatlas-cloud-digest/{CLIENT_PROTOCOL}"
MAX_ROWS = 200  # API limits (docs/architecture/cloud-ingest.md section 3)
MAX_BODY = 250 * 1024  # a little under the 256 KB request cap
MAX_ROW = 16 * 1024
BUDGET = 4.5  # seconds of the hook's 5 s limit that this process may use
POST_TIMEOUT = 3.0
QUARANTINE_CAP = 1024 * 1024
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
REL_PATH = re.compile(r"(subagents/(workflows/wf_[A-Za-z0-9_-]{1,64}/)?agent-[A-Za-z0-9_-]{1,64}\.jsonl)?")
PERMANENT = ("conflict", "rejected", "row_too_large", "suppressed")  # never retried: moved to quarantine


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirected POST would silently become a GET with no body


class PostResult:
    """Outcome of one POST. Truthy only for a 2xx; ``status`` is None when no HTTP answer arrived at all."""

    def __init__(self, status=None, retry_after=None, body=b""):
        self.status, self.retry_after, self.body = status, retry_after, body

    def __bool__(self):
        return self.status is not None and 200 <= self.status < 300


def _retry_seconds(value) -> int | None:
    """Retry-After as seconds from now: delta-seconds or an HTTP-date."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, int(when.timestamp() - time.time()))
    except (TypeError, ValueError, IndexError):
        return None


def _post(url: str, token: str, body: bytes, timeout: float = POST_TIMEOUT) -> PostResult:
    local = re.match(r"http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?/", url)
    if not url.startswith("https://") and not local:
        return PostResult()  # never send a bearer token in clear text
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-ndjson", "Authorization": f"Bearer {token}",
        "X-TokenAtlas-Client": CLIENT_PROTOCOL, "User-Agent": USER_AGENT})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(req, timeout=max(0.2, timeout)) as resp:
            return PostResult(resp.status, None, resp.read(1024 * 1024))
    except urllib.error.HTTPError as exc:  # a refusal that still carries a status (and, for 429, Retry-After)
        retry = _retry_seconds(exc.headers.get("Retry-After") if exc.headers else None)
        try:
            return PostResult(exc.code, retry, exc.read(1024 * 1024))
        except (OSError, http.client.HTTPException):  # a body cut short still leaves the status and Retry-After
            return PostResult(exc.code, retry)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):  # a redirect left unfollowed, a dropped connection, a timeout
        return PostResult()


def _files(transcript: Path) -> list[tuple[str, Path]]:
    """(path relative to the session, file): the main transcript, its subagent transcripts and workflow subagents."""
    found = [("", transcript)]
    base = transcript.with_suffix("") / "subagents"
    for pattern in ("agent-*.jsonl", "workflows/wf_*/agent-*.jsonl"):
        for sub in sorted(base.glob(pattern)):
            relative = sub.relative_to(base.parent).as_posix()
            if REL_PATH.fullmatch(relative):  # names the receiver would reject are not queued
                found.append((relative, sub))
    return found


def _head(path: Path, length: int = 512) -> str:
    with path.open("rb") as fh:
        return hashlib.sha256(fh.read(length)).hexdigest()[:16]


def _read_offset(file: Path, transcript: Path) -> int:
    try:
        saved = json.loads(file.read_text())
        offset, head = int(saved["offset"]), saved["head"]
        hashed = int(saved.get("hashed", min(offset, 512)))  # leading bytes covered; older checkpoints hashed min(offset, 512)
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    if offset > transcript.stat().st_size or head != _head(transcript, hashed):
        return 0  # rewritten (compaction): start over, receivers dedup on row identity
    return offset


# --- send state: back-off, disabled flag and the queue counters, one small JSON file per state directory -------------------

def _load_send_state(state: Path) -> dict:
    try:
        data = json.loads((state / "send-state.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _mutate_state(state: Path, change) -> bool:
    """Apply ``change(now)`` to the send-state file as it is now, under the state lock (waited for at most a second and
    never past the hook's deadline). True when the update was written."""
    try:
        with (state / ".state.lock").open("w") as lock:  # a dot name no session id can have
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
            tmp = state / f"send-state.json.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(now, separators=(",", ":")))
            os.replace(tmp, state / "send-state.json")
        return True
    except OSError:
        return False


def _retry_floor(send: dict) -> float:
    """A deadline that holds for every destination: an older state file kept one number in ``retry_until``."""
    legacy = send.get("retry_until")
    return max(float(legacy) if isinstance(legacy, (int, float)) and not isinstance(legacy, bool) else 0.0,
               float(send.get("retry_floor", 0) or 0))


def _retry_map(send: dict) -> dict:
    value = send.get("retry_until")
    return value if isinstance(value, dict) else {}  # an older state file held one number


def _save_send_state(state: Path, data: dict, before: dict, session: str) -> bool:
    """Merge this hook's changes into the file as it is now: sessions share it, each only owns what it changed."""
    def change(now: dict) -> None:
        for key in ("backoff_until", "failures", "disabled_for", "last_ok"):
            if data.get(key) != before.get(key):
                if data.get(key) is None:
                    now.pop(key, None)
                else:
                    now[key] = data[key]
        floor = _retry_floor(now)
        if floor > time.time():
            now["retry_floor"] = floor
        else:
            now.pop("retry_floor", None)
        theirs = dict(_retry_map(now))
        for tag, until in _retry_map(data).items():  # server-directed deadlines only ever grow, per destination
            if until != _retry_map(before).get(tag):
                theirs[tag] = max(float(theirs.get(tag, 0)), float(until))
        now["retry_until"] = theirs
        now["quarantined"] = int(now.get("quarantined", 0)) + int(data.get("quarantined", 0)) - int(before.get("quarantined", 0))
        if session in data.get("queued", {}):
            now.setdefault("queued", {})[session] = data["queued"][session]

    return _mutate_state(state, change)


def _dest_tag(url: str, token: str) -> str:
    """Identity of an ingest destination: the receiver derives tenant and source from the token."""
    return hashlib.sha256(f"{url}\0{token}".encode()).hexdigest()[:16]


def _token_tag(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _warn(state: Path, text: str) -> None:
    try:
        (state / "WARNING.txt").write_text(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {text}\n")
    except OSError:
        pass


def _quarantine(state: Path, send: dict, line: bytes, status: str, code: str | None = None) -> None:
    send["quarantined"] = int(send.get("quarantined", 0)) + 1
    path = state / "quarantine.jsonl"
    try:
        if path.exists() and path.stat().st_size > QUARANTINE_CAP:
            return  # counted, not stored: a bad batch must not fill the disk
        with path.open("a") as fh:
            fh.write(json.dumps({"status": status, "code": code, "row": line.decode("utf-8", "replace").strip()}, separators=(",", ":")) + "\n")
    except OSError:
        pass


MAX_RETRY_AFTER = 24 * 3600


def _backoff(send: dict, retry_after: int | None, tag: str = "", fixed: int | None = None) -> None:
    send["failures"] = int(send.get("failures", 0)) + 1
    if retry_after is not None:  # the server said when: kept per destination and apart from our own back-off
        until = time.time() + min(max(retry_after, 1), MAX_RETRY_AFTER)
        retry = dict(_retry_map(send))
        retry[tag] = max(float(retry.get(tag, 0)), until)
        send["retry_until"] = retry
        return
    send["backoff_until"] = time.time() + (fixed if fixed is not None else min(30 * 2 ** (send["failures"] - 1), 3600))


def _from_worker(res: PostResult) -> bool:
    try:
        return isinstance(json.loads(res.body).get("error"), dict)
    except (ValueError, AttributeError, TypeError):
        return False


def _take(lines: list[bytes], max_rows: int) -> int:
    """How many leading lines fit one request (row and byte caps); always at least one."""
    count, size = 0, 0
    for line in lines[:max_rows]:
        if count and size + len(line) > MAX_BODY:
            break
        count, size = count + 1, size + len(line)
    return max(count, 1)


def _write_queue(pending: Path, lines: list[bytes]) -> None:
    if not lines:
        pending.write_bytes(b"")
        return
    tmp = pending.with_name(pending.name + ".tmp")
    tmp.write_bytes(b"".join(lines))
    os.replace(tmp, pending)


def _with_session(line: bytes, session: str) -> bytes:
    """Rows queued by the first hook version lack ``session``, which the receiver refuses: fill it from the queue name."""
    try:
        row = json.loads(line)
    except ValueError:
        return line
    if isinstance(row, dict) and "session" not in row:
        return json.dumps({**row, "session": session}, separators=(",", ":")).encode() + b"\n"
    return line


def _retry_file(state: Path, tag: str) -> float:
    """The Retry-After deadline kept in retry_until.<tag> when the shared state could not be updated."""
    try:
        return float((state / f"retry_until.{tag}").read_text())
    except (OSError, ValueError):
        return 0.0


def _send_queue(pending: Path, session: str, url: str, token: str, state: Path, deadline: float, last_chance: bool = False) -> None:
    """Send what is queued, within the time budget. Per-line receipts decide what leaves the queue (design section 7)."""
    send = _load_send_state(state)
    before = json.loads(json.dumps(send))
    tag = _dest_tag(url, token)
    # complete, non-blank lines only; nothing is parsed until a batch is actually sent
    lines = [l for l in pending.read_bytes().splitlines(keepends=True) if l.endswith(b"\n") and l.strip()] if pending.exists() else []
    try:
        if send.get("disabled_for") in (_token_tag(token), f"426:{CLIENT_PROTOCOL}"):
            return  # the token (or this client) was refused; nothing changes until the token or the script does
        if time.time() < max(float(_retry_map(send).get(tag, 0)), _retry_floor(send), _retry_file(state, tag)):
            return  # this destination named a time: even the container's last chance waits for it
        if time.time() < float(send.get("backoff_until", 0)) and not last_chance:
            return  # SessionEnd is the container's last chance, so it tries anyway
        max_rows = MAX_ROWS
        while lines and deadline - time.monotonic() > 0.5:
            if len(lines[0]) > MAX_ROW:  # one oversized row must not block the queue
                _quarantine(state, send, lines.pop(0), "row_too_large", "client_size_check")
                _write_queue(pending, lines)
                continue
            n = _take(lines, max_rows)
            batch = [_with_session(l, session) for l in lines[:n]]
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
                    _backoff(send, None)  # a missing or short receipt keeps the whole batch
                    break
                kept = []
                for line, (status, code) in zip(batch, statuses):
                    if status in ("accepted", "duplicate"):
                        continue
                    if status in PERMANENT:
                        _quarantine(state, send, line, status, code)
                    else:
                        kept.append(line)  # quota or an unknown status: retry later
                lines = kept + lines[n:]
                _write_queue(pending, lines)
                if kept:
                    _backoff(send, None, tag, fixed=300)  # quota: do not hammer until the next window
                    break
                send["failures"], send["last_ok"] = 0, time.time()
            elif res.status == 413:
                if n > 1:
                    max_rows = max(1, n // 2)
                    continue
                _quarantine(state, send, lines.pop(0), "row_too_large", "http_413")
                _write_queue(pending, lines)
            elif res.status in (401, 403, 426) and not _from_worker(res):
                _backoff(send, None)  # an edge or proxy refusal says nothing about the token
                break
            elif res.status in (401, 403):
                send["disabled_for"] = _token_tag(token)
                _warn(state, f"ingest token rejected (HTTP {res.status}); sending is off until TOKENATLAS_CLOUD_TOKEN changes")
                break
            elif res.status == 426:
                send["disabled_for"] = f"426:{CLIENT_PROTOCOL}"
                _warn(state, "ingest endpoint requires a newer cloud_digest.py (HTTP 426); sending is off until it is updated")
                break
            else:  # 429, 5xx, timeout, refusal: keep everything and wait
                _backoff(send, res.retry_after if res.status in (429, 503) else None, tag)
                break
    finally:
        send.setdefault("queued", {})[session] = len(lines)  # what a reclaimed container would lose, early returns included
        if send != before and not _save_send_state(state, send, before, session):
            mine, theirs = _retry_map(send).get(tag), _retry_map(before).get(tag)
            if mine and mine != theirs:  # the shared state is busy: keep the server's deadline where the next hook reads it
                try:
                    (state / f"retry_until.{tag}").write_text(str(mine))
                except OSError:
                    pass


def _sizes(transcript: Path) -> dict:
    out = {}
    for _, file in _files(transcript):
        try:
            out[file] = file.stat().st_size
        except OSError:
            pass
    return out


def _digest_session(transcript: Path, session: str, state: Path, wait: float, deadline: float | None = None,
                    pending: Path | None = None, final: bool = False) -> int:
    """Digest new transcript lines (main, subagents, workflow subagents) into the spool and the pending queue.

    ``final`` (SessionEnd) is the last chance: it keeps rescanning every file whenever one grows until the settle window
    (``wait`` seconds from now) closes, so a half-written line completed later is caught. Other hooks wait once, and
    only when the first pass found nothing."""
    project = transcript.parent.name or "project"
    total = 0
    pending = pending or state / f"{session}.pending.jsonl"
    settle_end = time.monotonic() + max(0.0, wait)
    for attempt in range(1000 if final else 2):
        seen = _sizes(transcript)  # taken before reading, so a row appended mid-pass counts as growth
        for relative, file in _files(transcript):
            if deadline is not None and time.monotonic() > deadline:
                return total  # offsets are saved per file: the next hook carries on from here
            offset_file = state / f"{session}.{hashlib.sha256(relative.encode()).hexdigest()[:8]}.offset"
            rows, offset, head, hashed = _scan(file, _read_offset(offset_file, file))
            if rows:
                spool = state / "projects" / project / (f"{session}.jsonl" if not relative else f"{session}/{relative}")
                spool.parent.mkdir(parents=True, exist_ok=True)
                with spool.open("a") as fh:
                    fh.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
                with pending.open("a") as fh:
                    fh.write("".join(json.dumps({**r, "session": session, "_path": relative}, separators=(",", ":")) + "\n" for r in rows))
            offset_file.write_text(json.dumps({"offset": offset, "head": head, "hashed": hashed}))
            total += len(rows)
        # The transcript can lag the hook: give the last usage row a moment to land (always at SessionEnd).
        if wait <= 0 or (not final and (attempt or total)) or not _grew(transcript, settle_end, seen):
            break
    return total


def _grew(transcript: Path, end: float, seen: dict) -> bool:
    """True once any transcript file differs from the sizes ``seen`` before the pass (checked at once, then polled until ``end``)."""
    while True:
        if _sizes(transcript) != seen:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)


def _locked(state: Path, session: str, until: float | None = None):
    """The session lock, polled until ``until`` (monotonic); one attempt when None. None when it stayed taken."""
    lock = (state / f"{session}.lock").open("w")
    while fcntl:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if until is None or time.monotonic() >= until:
                lock.close()
                return None
            time.sleep(0.05)
    return lock


def _qlocked(state: Path, name: str, until: float | None = None):
    """A queue's own lock (<queue>.qlock, never a session's or the state's), polled like _locked."""
    lock = (state / f"{name}.qlock").open("w")
    while fcntl:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if until is None or time.monotonic() >= until:
                lock.close()
                return None
            time.sleep(0.05)
    return lock


def _queue_rows(path: Path) -> int:
    """Complete rows in a queue, for reporting only: never use it to decide that a queue is empty."""
    try:
        return sum(1 for l in path.read_bytes().splitlines(keepends=True) if l.endswith(b"\n") and l.strip())
    except OSError:
        return 0


def _claim(state: Path, name: str, url: str, token: str) -> bool:
    """May this queue be used with the current URL and token? Call under the queue's lock.

    Yes when it is bound to this destination, or when it is confirmed missing or zero bytes (it is bound now). Otherwise
    only the owner's override: TOKENATLAS_CLOUD_REBIND=1 takes over any queue (a rotated token),
    TOKENATLAS_CLOUD_ADOPT_LEGACY=1 only a queue whose binding file is missing. Any other read error keeps the binding.
    A takeover is written down before anything is appended or sent; if that fails the queue is not used."""
    want = _dest_tag(url, token)
    dest = state / f"{name}.dest"
    try:
        bound = dest.read_text().strip()
    except FileNotFoundError:
        bound = None
    except OSError:
        return False
    if bound == want:
        return True
    try:
        size = (state / f"{name}.pending.jsonl").stat().st_size
    except FileNotFoundError:
        size = 0
    except OSError:
        return False
    if size == 0:
        allowed = True  # nothing to relabel
    elif bound is None:
        allowed = os.getenv("TOKENATLAS_CLOUD_ADOPT_LEGACY") == "1" or os.getenv("TOKENATLAS_CLOUD_REBIND") == "1"
    else:
        allowed = os.getenv("TOKENATLAS_CLOUD_REBIND") == "1"
    if not allowed:
        return False
    try:
        dest.write_text(want)
    except OSError:
        return False
    return True


def _report_stranded(state: Path, stranded: dict, cleared: list) -> None:
    """One state update (and one WARNING.txt) for the queues a pass left unsent, and the ones that are sendable again."""
    remaining = []

    def change(now: dict) -> None:
        table = now.setdefault("stranded", {})
        for name in cleared:
            table.pop(name, None)
        for name, rows in stranded.items():
            table[name] = rows
            now.setdefault("queued", {})[name] = rows
        remaining.extend(table)

    if not stranded and not cleared:
        return
    if not _mutate_state(state, change):
        return  # the update did not land: keep the existing warning as it is
    if remaining:
        _warn(state, f"{STRANDED_NOTE}: {len(remaining)} queue(s) ({', '.join(sorted(remaining))[:200]}); "
                     "TOKENATLAS_CLOUD_REBIND=1 sends them with the current settings after a token rotation, "
                     "TOKENATLAS_CLOUD_ADOPT_LEGACY=1 adopts unbound ones")
    else:
        try:
            if STRANDED_NOTE in (state / "WARNING.txt").read_text():
                (state / "WARNING.txt").unlink()  # resolved
        except OSError:
            pass


def _select_unbound(state: Path, session: str, until: float, stack) -> str | None:
    """Lock the first unbound queue that carries no binding. A drained queue loses a leftover binding; one that still
    holds a backlog keeps it and the rows go to the next name, so an unbound row never inherits a binding."""
    for name in [f"{session[:48]}_unbound"] + [f"{session[:48]}_unbound{i}" for i in range(2, 10)]:
        lock = _qlocked(state, name, until)
        if lock is None:
            return None
        try:
            bound = (state / f"{name}.dest").exists()
            size = (state / f"{name}.pending.jsonl").stat().st_size if (state / f"{name}.pending.jsonl").exists() else 0
            if bound and size == 0:
                (state / f"{name}.dest").unlink()
                bound = False
            if not bound:
                stack.enter_context(lock)
                return name
        except OSError:
            lock.close()
            return None
        lock.close()
    return None


def _deferred_owner(state: Path, session: str) -> str | None:
    try:
        return (state / f"{session}.defer").read_text().strip() or None
    except OSError:
        return None


def _set_deferred(state: Path, session: str, tag: str | None) -> None:
    """Remember which destination owns the unread range when its queue was busy; None once the range is read."""
    try:
        if tag is None:
            (state / f"{session}.defer").unlink(missing_ok=True)
        else:
            (state / f"{session}.defer").write_text(tag)
    except OSError:
        pass


def _select_queue(state: Path, session: str, url: str, token: str, until: float, stack) -> str | None:
    """Pick (and lock, on stack) the queue this hook may append to, before anything is read or appended.

    Unconfigured rows go to an unbound queue that later needs adoption. Configured rows go to the session's own queue, or,
    when that still holds a backlog for another destination, to a queue of their own (the backlog is never relabelled).
    None when a queue is busy or cannot be claimed: nothing is appended and offsets stay, the next hook retries."""
    if not url:
        return _select_unbound(state, session, until, stack)
    else:
        names = [session, f"{session[:48]}_{_dest_tag(url, token)[:8]}"]
    stranded = {}
    for name in names:
        lock = _qlocked(state, name, until)
        if lock is None:
            return None
        if not url or _claim(state, name, url, token):
            stack.enter_context(lock)
            if url:
                known = _load_send_state(state).get("stranded", {})
                _report_stranded(state, stranded, [name] if name in known else [])
            return name
        stranded[name] = _queue_rows(state / f"{name}.pending.jsonl")  # recorded while the queue is locked
        lock.close()
    _report_stranded(state, stranded, [])
    return None


def run(payload: dict, state: Path = STATE) -> int:
    """Handle one hook payload (Stop by default); returns the number of digest rows queued. Files it makes are 0600."""
    old = os.umask(0o077)
    try:
        return _run(payload, state)
    finally:
        os.umask(old)
        globals()["_hook_deadline"] = None


def _run(payload: dict, state: Path) -> int:
    global _hook_deadline
    deadline = _hook_deadline = time.monotonic() + BUDGET
    event = payload.get("hook_event_name")
    transcript = Path(payload.get("transcript_path") or "")
    session = str(payload.get("session_id") or transcript.stem)
    url, token = os.environ.get("TOKENATLAS_CLOUD_URL"), os.environ.get("TOKENATLAS_CLOUD_TOKEN", "")
    total, handled = 0, False
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(state, 0o700)  # the queue holds usage, working directories and branches
    except OSError:
        pass
    if transcript.is_file() and SESSION_ID.fullmatch(session):
        lock = _locked(state, session, deadline - 1.0)  # overlapping hooks take turns, within the budget
        if lock:
            handled = True
            with lock, contextlib.ExitStack() as held:
                wait = float(os.getenv("TOKENATLAS_CATCHUP_SECONDS", "1.0")) if event in ("Stop", "SessionEnd") else 0.0
                tag = _dest_tag(url, token) if url else "unbound"
                owner = _deferred_owner(state, session)
                if owner and owner != tag and os.getenv("TOKENATLAS_CLOUD_REBIND") != "1":
                    name = None  # an earlier hook left this range for another destination: do not read it into this one
                    _warn(state, f"session {session}: unread transcript range deferred for another destination; "
                                 "it is read when that URL/token is back (TOKENATLAS_CLOUD_REBIND=1 overrides)")
                else:
                    name = _select_queue(state, session, url or "", token, deadline - 1.0, held)
                    _set_deferred(state, session, tag if name is None else None)
                if name:  # the queue is locked and claimed before anything is read or appended
                    pending = state / f"{name}.pending.jsonl"
                    total = _digest_session(transcript, session, state, min(wait, max(0.0, deadline - time.monotonic() - 2.0)),
                                            deadline - 1.0, pending, event == "SessionEnd")
                    if url and pending.exists() and pending.stat().st_size:
                        try:
                            _send_queue(pending, name, url, token, state, deadline, event == "SessionEnd")
                        except Exception:  # noqa: BLE001 - offline or refused: keep the lines queued
                            pass
    if url and event in ("SessionStart", "SessionEnd"):
        # A resumed or ending container flushes the queues other sessions left behind, if they belong to this destination.
        stranded, cleared = {}, []
        known = _load_send_state(state).get("stranded", {})
        for other in sorted(state.glob("*.pending.jsonl")):
            name = other.name[: -len(".pending.jsonl")]
            if (name == session and handled) or not SESSION_ID.fullmatch(name) or time.monotonic() > deadline - 0.5:
                continue
            lock = _qlocked(state, name)
            if lock:
                with lock:
                    if not _claim(state, name, url, token):  # decided under the queue's lock
                        rows = _queue_rows(other)
                        if rows:
                            stranded[name] = rows
                        continue
                    if name in known:
                        cleared.append(name)
                    try:
                        _send_queue(other, name, url, token, state, deadline, event == "SessionEnd")
                    except Exception:  # noqa: BLE001
                        pass
        _report_stranded(state, stranded, cleared)
    return total


def main() -> int:
    try:
        run(json.load(sys.stdin))
    except Exception:  # noqa: BLE001 - a hook must never break the session
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
