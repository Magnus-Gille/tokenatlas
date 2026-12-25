"""Pull cloud-session usage from the ingest service into a local `cloud` Claude root (TOKEN-210, design section 8).

The service stores digest rows (counters and ids, no text) that cloud sessions could not keep. `sync-cloud` pulls them after a
cursor, stores each event once by `dedupe_key`, rebuilds per-session transcripts in the layout the Claude collector reads and
lets the normal refresh import them. Everything that comes back is untrusted: ids and paths are validated, rows are reduced
to the same allowlist the hook uses, and a cloud `cwd` is only a label (it never reaches filesystem discovery).

State lives in `cloud/` next to the history database, not in it: the cursor and the event table commit together in one
transaction. Do not delete it to recover: it can hold events the service has already expired, and a full re-pull returns only
what the service still retains.
"""
from __future__ import annotations

import base64
import calendar
import errno
import http.client
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

INT_LIMIT = 2 ** 53  # the protocol's integer range (seq, generation); anything larger would not survive a JSON number or SQLite binding
DEFAULT_DB_NAME = "history.sqlite3"
PAGE_LIMIT = 1000
MAX_PAGES = 200  # a runaway server cannot keep one invocation busy forever
MAX_PAGE_BYTES = 8 * 1024 * 1024
TIMEOUT = 30.0
RETRY_STATUSES = (502, 503, 504)
RETRY_DELAY = 0.5
MAX_RETRY_DELAY = 5.0
def _retention_days():
    try:
        return max(1, int(os.environ.get("TOKENATLAS_CLOUD_RETENTION_DAYS", "90")))
    except ValueError:
        return 90


SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
AG_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
AG_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
AG_ORIGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
AG_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\-]{0,95}")
AG_DISPLAY_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\-() ]{0,95}")
AG_QUOTA_ERROR = re.compile(
    r"429 RESOURCE_EXHAUSTED \((individual quota|daily quota|weekly quota|quota)\)"
    r"( resets at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2}))?"
)
AG_COUNTERS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
AG_PRIMARY = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
CODEX_COUNTERS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")
REL_PATH = re.compile(r"(subagents/(workflows/wf_[A-Za-z0-9_-]{1,64}/)?agent-[A-Za-z0-9_-]{1,64}\.jsonl)?")
DEDUPE_KEY = re.compile(r"[0-9a-f]{64}")
ROW_KEYS = ("uuid", "timestamp", "sessionId", "requestId", "cwd", "entrypoint", "version", "effort", "gitBranch",
            "parentSessionId", "agentId", "attributionAgent", "isSidechain", "turn_id", "turnId")
MESSAGE_KEYS = ("id", "model", "role", "stop_reason", "turn_id", "turnId")
COUNTERS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
LABELS = ("service_tier", "speed", "inference_geo", "type")


class CloudSyncError(ValueError):
    """A configuration or service problem the person can act on."""


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2 ** 53 else None


def _counters(source, keys=COUNTERS):
    return {k: v for k in keys if isinstance(source, dict) and (v := _count(source.get(k))) is not None}


def _label(value, limit, pattern):
    return value if isinstance(value, str) and len(value) <= limit and re.fullmatch(pattern, value) else None


def _iteration(item):
    out = _counters(item)
    split = _counters(item.get("cache_creation"), ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))
    if split:
        out["cache_creation"] = split
    for key in ("type", "model"):
        if (v := _label(item.get(key), 64, r"[\w.\-\[\]:]+")) is not None:
            out[key] = v
    return out


def _usage(usage):
    out = _counters(usage)
    split = _counters(usage.get("cache_creation"), ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))
    if split:
        out["cache_creation"] = split
    thinking = _counters(usage.get("output_tokens_details"), ("thinking_tokens",))
    if thinking:
        out["output_tokens_details"] = thinking
    for key in LABELS:
        if (v := _label(usage.get(key), 32, r"[\w.\-]+")) is not None:
            out[key] = v
    if isinstance(usage.get("iterations"), list):
        iterations = [_iteration(i) for i in usage["iterations"][:64] if isinstance(i, dict)]
        if iterations:
            out["iterations"] = iterations
    return out


def _safe_cwd_label(raw):
    return "cloud:" + (re.sub(r"[^\w.\-]", "_", raw.rstrip("/").rsplit("/", 1)[-1])[:64] or "unknown")


def clean_antigravity_row(row):
    """Reduce an Antigravity cloud digest row to its strict allowlist, or None."""
    if not isinstance(row, dict) or row.get("type") not in ("USER_INPUT", "PLANNER_RESPONSE", "ERROR_MESSAGE"):
        return None
    out = {"harness": "antigravity", "type": row["type"]}
    if (step := _count(row.get("step_index"))) is not None:
        out["step_index"] = step
    src = row.get("source")
    if src in ("USER_EXPLICIT", "USER", "MODEL"):
        out["source"] = src
    ts = row.get("created_at") or row.get("timestamp")
    if isinstance(ts, str) and len(ts) <= 64 and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})", ts):
        out["created_at"] = ts
    else:
        return None
    origin = row.get("origin")
    out["origin"] = origin if isinstance(origin, str) and AG_ORIGIN.fullmatch(origin) else "antigravity-web"
    if isinstance(row.get("cwd"), str) and len(row["cwd"]) <= 512:
        out["cwd"] = row["cwd"]
    parent_cid = row.get("parent_conversation_id")
    if isinstance(parent_cid, str) and ".." not in parent_cid and AG_SESSION_ID.fullmatch(parent_cid):
        out["parent_conversation_id"] = parent_cid
    if isinstance(row.get("model"), str) and AG_MODEL.fullmatch(row["model"]):
        out["model"] = row["model"]
    if isinstance(row.get("display_model"), str) and AG_DISPLAY_MODEL.fullmatch(row["display_model"]):
        out["display_model"] = row["display_model"]
    if isinstance(row.get("turn_id"), str) and AG_ID.fullmatch(row["turn_id"]):
        out["turn_id"] = row["turn_id"]
    if isinstance(row.get("response_id"), str) and AG_ID.fullmatch(row["response_id"]):
        out["response_id"] = row["response_id"]
    if row["type"] == "PLANNER_RESPONSE":
        counters = _counters(row, AG_COUNTERS)
        if not any(k in counters for k in AG_PRIMARY) or sum(counters.get(k, 0) for k in AG_PRIMARY) <= 0:
            return None
        out.update(counters)
    elif row["type"] == "ERROR_MESSAGE":
        err = row.get("error")
        if not isinstance(err, str) or not AG_QUOTA_ERROR.fullmatch(err):
            return None
        out["error"] = err
    return out


def clean_codex_cloud_row(row):
    """Reduce a Codex Cloud digest row (origin='codex-cloud') to its strict allowlist, or None."""
    if not isinstance(row, dict):
        return None
    ts = row.get("timestamp")
    if not (isinstance(ts, str) and len(ts) <= 64 and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})", ts)):
        return None
    counters = _counters(row, CODEX_COUNTERS)
    if not counters or sum(counters.values()) <= 0:
        return None
    out = {"harness": "codex", "origin": "codex-cloud", "timestamp": ts, **counters}
    for key in ("session_id", "task_id", "turn_id", "request_id", "response_id", "dedupe_key"):
        val = row.get(key)
        if isinstance(val, str) and AG_ID.fullmatch(val):
            out[key] = val
    for key, pat in (("model", AG_MODEL), ("effort", re.compile(r"[\w.\-]{1,32}")), ("service_tier", re.compile(r"[\w.\-]{1,32}"))):
        val = row.get(key)
        if isinstance(val, str) and pat.fullmatch(val):
            out[key] = val
    if isinstance(row.get("cwd"), str) and len(row["cwd"]) <= 512:
        out["cwd"] = row["cwd"]
    return out


def _row_harness(row):
    """Canonical harness name for a raw cloud event row, or None when unsupported."""
    if not isinstance(row, dict):
        return None
    h = row.get("harness")
    if h == "antigravity":
        return "antigravity"
    if h == "codex" or row.get("origin") == "codex-cloud" or row.get("entrypoint") == "codex-cloud":
        return "codex"
    if h in (None, "claude"):
        return "claude"
    return None


def clean_row(row):
    """The row reduced to what a digest may carry, or None when it is not a digest row at all."""
    harness = _row_harness(row)
    if harness == "antigravity":
        return clean_antigravity_row(row)
    if harness == "codex":
        return clean_codex_cloud_row(row)
    if harness != "claude":
        return None
    if row.get("type") not in ("assistant", "user"):
        return None
    out = {k: row[k] for k in ROW_KEYS if isinstance(row.get(k), (str, bool)) and (not isinstance(row[k], str) or len(row[k]) <= 512)}
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    out["type"] = row["type"]
    out["message"] = {k: message[k] for k in MESSAGE_KEYS if isinstance(message.get(k), str) and len(message[k]) <= 512}
    if row["type"] == "assistant":
        if not isinstance(message.get("usage"), dict):
            return None
        out["message"]["usage"] = _usage(message["usage"])
    else:
        out["message"] = {"role": "user"}  # a prompt marker only; the collector counts it as a turn start
    return out


def clean_envelope(line):
    """(envelope fields, cleaned row) for one pulled NDJSON line, or None when anything about it is off."""
    try:
        env = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(env, dict):
        return None
    seq, key, session, path = env.get("seq"), env.get("dedupe_key"), env.get("session_id"), env.get("rel_path", "")
    if not (isinstance(seq, int) and not isinstance(seq, bool) and 0 <= seq < INT_LIMIT and isinstance(key, str) and DEDUPE_KEY.fullmatch(key)):
        return None
    raw_row = env.get("row")
    harness = _row_harness(raw_row)
    if harness in ("antigravity", "codex"):
        if not (isinstance(session, str) and ".." not in session and AG_SESSION_ID.fullmatch(session) and path == ""):
            return None
    elif harness == "claude":
        if not (isinstance(session, str) and SESSION_ID.fullmatch(session) and isinstance(path, str) and REL_PATH.fullmatch(path)):
            return None
    else:
        return None
    row = clean_row(raw_row)
    if row is None:
        return None
    text = lambda v, n: v if isinstance(v, str) and len(v) <= n and re.fullmatch(r"[\w.:\-]*", v) else ""
    received = env.get("received_at")
    received = received if isinstance(received, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,9})?Z", received) else ""
    if isinstance(row.get("cwd"), str):  # a cloud path is a label only: a non-absolute id never reaches local project discovery
        row["cwd"] = _safe_cwd_label(row["cwd"])
    return dict(seq=seq, dedupe_key=key, session_id=session, rel_path=path, source=text(env.get("source"), 64),
                token_id=text(env.get("token_id"), 64), received_at=received), row


# --- configuration -----------------------------------------------------------------------------------------------------

def is_configured():
    """True when a cloud pull URL and read token are both present in the environment."""
    base = (os.environ.get("TOKENATLAS_CLOUD_PULL_URL") or os.environ.get("TOKENATLAS_CLOUD_URL") or "").strip()
    token = os.environ.get("TOKENATLAS_CLOUD_READ_TOKEN", "").strip()
    return bool(base and token)


def endpoint():
    """(events URL, read token) from the environment; CloudSyncError when sync is not set up."""
    base = os.environ.get("TOKENATLAS_CLOUD_PULL_URL") or ""
    if not base:
        ingest = os.environ.get("TOKENATLAS_CLOUD_URL") or ""
        base = re.sub(r"/v1/ingest/?$", "/v1/events", ingest) if ingest else ""
    token = os.environ.get("TOKENATLAS_CLOUD_READ_TOKEN", "").strip()
    if not base or not token:
        raise CloudSyncError("cloud sync is not configured: set TOKENATLAS_CLOUD_URL (or TOKENATLAS_CLOUD_PULL_URL, the /v1/events URL) "
                             "and TOKENATLAS_CLOUD_READ_TOKEN (a `read` token)")
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        raise CloudSyncError("TOKENATLAS_CLOUD_READ_TOKEN must be printable ASCII without spaces")
    if not (base.startswith("https://") or re.match(r"http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?/", base)):
        raise CloudSyncError("the cloud URL must be https:// (plain http only for loopback); a bearer token is never sent in clear text")
    return base, token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _retry_delay(headers):
    """Bounded delay before retrying a transient HTTP error."""
    raw = headers.get("Retry-After") if headers else None
    if raw:
        try:
            delay = float(raw.strip())
            if math.isfinite(delay) and delay >= 0:
                return min(delay, MAX_RETRY_DELAY)
        except ValueError:
            pass
    return RETRY_DELAY


def _get(url, token):
    """(status, headers, body); the service's answer, or CloudSyncError when none arrived.

    Retries once on transient gateway/availability responses (502, 503, 504) with a bounded delay.
    """
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "tokenatlas-sync-cloud/1",
                                               "Accept": "application/x-ndjson"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}) if re.match(r"http://", url) else urllib.request.ProxyHandler(), _NoRedirect)
    for attempt in range(2):
        try:
            with opener.open(req, timeout=TIMEOUT) as resp:
                body = bytearray()
                while len(body) <= MAX_PAGE_BYTES:  # one bounded read() may return less than the body without raising
                    chunk = resp.read(min(64 * 1024, MAX_PAGE_BYTES + 1 - len(body)))
                    if not chunk:
                        break
                    body += chunk
                length = resp.headers.get("Content-Length")
                if len(body) <= MAX_PAGE_BYTES and length is not None and length.strip().isdigit() and int(length) != len(body):
                    raise CloudSyncError("the cloud service's page was cut short (the connection closed early); nothing was stored, try again")
                return resp.status, resp.headers, bytes(body)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(64 * 1024)
            except (OSError, http.client.HTTPException):
                body = b""
            finally:
                exc.close()
            if attempt == 0 and exc.code in RETRY_STATUSES:
                time.sleep(_retry_delay(exc.headers))
                continue
            return exc.code, exc.headers, body
        except CloudSyncError:
            raise
        except http.client.IncompleteRead:
            raise CloudSyncError("the cloud service's page was cut short (the connection closed early); nothing was stored, try again") from None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            raise CloudSyncError(f"the cloud service did not answer ({type(exc).__name__})") from None  # the text can echo request headers


# --- local store -------------------------------------------------------------------------------------------------------

def directory(db):
    """The cloud store: `cloud/` next to the history database. Databases in one directory share it (see docs/cloud-sessions.md)."""
    return Path(db).expanduser().parent / "cloud"


def _is_link(path):
    """A symlink, or on Windows any reparse point (junction, mount point) the lstat shows."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _private_dir(path):
    """Create (0700) or verify one directory: not a symlink, owned by this user; a wider mode is tightened."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:  # lost a creation race: whatever now sits there gets the same checks
            st = os.lstat(path)
        else:
            if os.name != "nt":
                os.chmod(path, 0o700)  # the umask cannot widen 0700, but be explicit
            return
    if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:  # 0x400: a Windows reparse point (junction, mount point)
        raise PermissionError(errno.EPERM, f"{path} is a symlink, a reparse point or not a directory")
    if os.name == "nt":  # no POSIX owner or mode there; the profile's ACLs apply (history.py makes the same exception)
        return
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise PermissionError(errno.EPERM, f"{path} is owned by another user")
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)


def _private_dirs(folder, target):
    """Every directory from the store folder down to `target` is private."""
    _private_dir(folder)
    current = folder
    for part in target.relative_to(folder).parts:
        current = current / part
        _private_dir(current)


def _open(folder):
    folder.parent.mkdir(parents=True, exist_ok=True)
    _private_dir(folder)
    database = folder / "events.sqlite3"
    if _is_link(database):
        raise PermissionError(errno.EPERM, f"{database} is a symlink")
    try:
        fd = os.open(database, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError(errno.EPERM, f"{database} is a symlink") from None
        raise
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    c = sqlite3.connect(database, timeout=30)
    try:
        _schema(c)
    except BaseException:
        c.close()
        raise
    return c


def _schema(c):
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (
            dedupe_key TEXT PRIMARY KEY, generation INTEGER, seq INTEGER NOT NULL, source TEXT, token_id TEXT,
            session_id TEXT NOT NULL, rel_path TEXT NOT NULL, received_at TEXT, row TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS dirty (session_id TEXT PRIMARY KEY, rev INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS events_session ON events (session_id, rel_path, generation, seq);
    """)
    if "rev" not in [r[1] for r in c.execute("PRAGMA table_info(dirty)")]:  # a store from before revisions
        try:
            with c:
                c.execute("ALTER TABLE dirty ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def _state(c, key, default=None):
    r = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def _set(c, key, value):
    c.execute("INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def _set_max(c, key, value):
    stored = _state(c, key)
    try:
        keep = stored is not None and float(stored) >= float(value)
    except ValueError:
        keep = False
    if not keep:
        _set(c, key, value)


def _ts(value):
    """Epoch seconds of an ingest timestamp (`...Z`, with or without fraction), None when it is not one."""
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z", value) if isinstance(value, str) else None
    if not m:
        return None
    try:
        return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) + float(m.group(2) or 0)
    except (ValueError, OverflowError):
        return None


def _no_constant(name):
    raise ValueError(f"{name} is not JSON")


def _generation(cursor):
    """The generation inside an opaque cursor, for ordering only: 0 for no cursor, CloudSyncError when it is not one the Worker would
    accept (cloud-ingest/src/cursor.ts: string t, integers g >= 1 and s >= 0, optional integer d >= 0)."""
    if not cursor:
        return 0
    bad = CloudSyncError("the cloud service sent a malformed cursor")
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("utf-8"), parse_constant=_no_constant)  # strictly UTF-8 and no NaN/Infinity, as JSON.parse(atob(..)) in the Worker
    except (ValueError, TypeError, RecursionError):
        raise bad from None
    integer = lambda v, low: isinstance(v, int) and not isinstance(v, bool) and low <= v < INT_LIMIT
    if not (isinstance(decoded, dict) and isinstance(decoded.get("t"), str) and integer(decoded.get("g"), 1) and integer(decoded.get("s"), 0)
            and integer(decoded.get("d", 0), 0)):
        raise bad
    return decoded["g"]


def _store_event(c, env, row, generation):
    """Store one event once; True when it is new. The caller owns the transaction. A new event bumps its session's revision."""
    cur = c.execute("INSERT OR IGNORE INTO events (dedupe_key, generation, seq, source, token_id, session_id, rel_path, received_at, row) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (env["dedupe_key"], generation, env["seq"], env["source"], env["token_id"], env["session_id"],
                     env["rel_path"], env["received_at"], json.dumps(row, separators=(",", ":"))))
    if not cur.rowcount:
        return False
    c.execute("INSERT INTO dirty (session_id, rev) VALUES (?, 1) ON CONFLICT(session_id) DO UPDATE SET rev = rev + 1", (env["session_id"],))
    last = _state(c, "last_event_at", "")
    if env["received_at"] and (_ts(env["received_at"]) or 0) > (_ts(last) or 0):
        _set(c, "last_event_at", env["received_at"])
    return True


def _write_private(target, rows):
    """Write a transcript through a unique 0600 temporary file (never a predictable name, never through a symlink) and replace atomically."""
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for (row,) in rows:
                fh.write(row + "\n")
        os.replace(name, target)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def _codex_rollout_lines(session, raw_rows):
    """Convert stored Codex Cloud digest rows into Codex rollout JSONL lines."""
    if not raw_rows:
        return []
    first = json.loads(raw_rows[0][0])
    meta = {
        "type": "session_meta",
        "timestamp": first.get("timestamp"),
        "payload": {
            "id": session,
            "originator": "codex-cloud",
            "model_provider": "openai",
            "source": "codex-cloud",
            **({"cwd": first["cwd"]} if first.get("cwd") else {}),
        },
    }
    out = [(json.dumps(meta, separators=(",", ":")),)]
    current_model = None
    for idx, (raw,) in enumerate(raw_rows):
        row = json.loads(raw)
        model = row.get("model")
        effort = row.get("effort")
        if model and model != current_model:
            current_model = model
            tc = {
                "type": "turn_context",
                "timestamp": row.get("timestamp"),
                "payload": {
                    "model": model,
                    **({"effort": effort} if effort else {}),
                    **({"cwd": row["cwd"]} if row.get("cwd") else {}),
                    **({"turn_id": row["turn_id"]} if row.get("turn_id") else {}),
                },
            }
            out.append((json.dumps(tc, separators=(",", ":")),))
        usage = {k: int(row.get(k, 0)) for k in CODEX_COUNTERS}
        usage["total_tokens"] = (
            usage["input_tokens"]
            + usage["output_tokens"]
        )
        ev = {
            "type": "event_msg",
            "timestamp": row.get("timestamp"),
            "ordinal": row.get("request_id") or row.get("response_id") or row.get("dedupe_key") or f"cloud-{idx}",
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": usage},
                **({"turn_id": row["turn_id"]} if row.get("turn_id") else {}),
            },
        }
        out.append((json.dumps(ev, separators=(",", ":")),))
    return out


def _write_root(c, folder, sessions):
    """Rebuild the transcripts of the given (session, revision) pairs from the stored events, in delivery order.

    Claude rows go under ``projects/cloud/``, Antigravity rows under
    ``antigravity/brain/<cid>/.system_generated/logs/transcript.jsonl``, and Codex Cloud rows under
    ``codex/sessions/rollout-<session>.jsonl``.
    Each session is rebuilt under the store's write lock (BEGIN IMMEDIATE), from the marker check through the file replacement to the
    marker deletion: no other puller can store an event or publish a transcript in between, so an older rebuild can never land
    over a newer one, and a marker is only cleared for rows that were written. Another writer's finished work shows as no marker."""
    claude_root = folder / "projects" / "cloud"
    ag_root = folder / "antigravity" / "brain"
    codex_root = folder / "codex" / "sessions"
    published = 0
    for session in sorted(s for s, _ in sessions):
        c.execute("BEGIN IMMEDIATE")
        try:
            if c.execute("SELECT 1 FROM dirty WHERE session_id=?", (session,)).fetchone() is None:
                c.rollback()  # somebody else rebuilt it already
                continue
            rows_all = c.execute(
                "SELECT rel_path, row FROM events WHERE session_id=? ORDER BY generation, seq", (session,)
            ).fetchall()
            claude_by_rel = {}
            ag_rows = []
            codex_rows = []
            for rel, raw in rows_all:
                try:
                    h = json.loads(raw).get("harness")
                except (ValueError, AttributeError):
                    h = None
                if h == "antigravity":
                    ag_rows.append((raw,))
                elif h == "codex":
                    codex_rows.append((raw,))
                else:
                    claude_by_rel.setdefault(rel, []).append((raw,))
            for rel, rows in claude_by_rel.items():
                target = claude_root / (f"{session}.jsonl" if not rel else f"{session}/{rel}")
                _private_dirs(folder, target.parent)
                _write_private(target, rows)
            if ag_rows:
                target = ag_root / session / ".system_generated" / "logs" / "transcript.jsonl"
                _private_dirs(folder, target.parent)
                _write_private(target, ag_rows)
            if codex_rows:
                target = codex_root / f"rollout-{session}.jsonl"
                _private_dirs(folder, target.parent)
                _write_private(target, _codex_rollout_lines(session, codex_rows))
            c.execute("DELETE FROM dirty WHERE session_id=?", (session,))
            c.commit()
            published += 1
        except BaseException:
            c.rollback()
            raise
    return published


def _flush(c, folder):
    """Rebuild every session whose stored events are not in the root yet (an interrupted pull, a deleted root); returns how many this call published."""
    root = folder / "projects" / "cloud"
    if not root.is_dir():
        with c:
            c.execute("INSERT OR IGNORE INTO dirty (session_id) SELECT DISTINCT session_id FROM events")
    has_ag = c.execute("SELECT 1 FROM events WHERE json_extract(row, '$.harness')='antigravity' LIMIT 1").fetchone() is not None
    if has_ag and not (folder / "antigravity" / "brain").is_dir():
        with c:
            c.execute("INSERT OR IGNORE INTO dirty (session_id) SELECT DISTINCT session_id FROM events WHERE json_extract(row, '$.harness')='antigravity'")
    has_codex = c.execute("SELECT 1 FROM events WHERE json_extract(row, '$.harness')='codex' LIMIT 1").fetchone() is not None
    if has_codex and not (folder / "codex" / "sessions").is_dir():
        with c:
            c.execute("INSERT OR IGNORE INTO dirty (session_id) SELECT DISTINCT session_id FROM events WHERE json_extract(row, '$.harness')='codex'")
    pending = [(r[0], r[1]) for r in c.execute("SELECT session_id, rev FROM dirty")]
    published = _write_root(c, folder, pending)
    _private_dirs(folder, root)
    return published


def _store_problem(exc, folder, what):
    """A CloudSyncError whose recovery advice fits the failure; none of it advises removing the store (it may hold events the service no longer has)."""
    text = str(exc).lower()
    if isinstance(exc, PermissionError):
        return CloudSyncError(f"{what}: permission denied or an untrusted path at {folder}; the store must be a private directory you own (nothing was changed)")
    if getattr(exc, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)) or "disk is full" in text or "no space" in text:
        return CloudSyncError(f"{what}: the disk is full; free space and run sync-cloud again (stored events are kept)")
    if isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text):
        return CloudSyncError(f"{what}: the store is busy (another tokenatlas process holds it); retry shortly")
    if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError) and any(w in text for w in ("not a database", "malformed", "corrupt")):
        return CloudSyncError(f"{what}: the store looks damaged. Copy {folder} somewhere safe before changing it: it may hold events the "
                              "service no longer retains, and a full pull recovers only events the service still retains")
    return CloudSyncError(f"{what} ({type(exc).__name__}); the store at {folder} was left as it is, retry sync-cloud")



# --- pull ----------------------------------------------------------------------------------------------------------------

def _begin_if_current(c, cursor):
    """Take the store's write lock and check the stored cursor is still the one the request used; False (lock released) when another
    puller moved it, so the response is dropped instead of being applied on top of the other puller's progress."""
    c.execute("BEGIN IMMEDIATE")
    if (_state(c, "cursor") or None) != (cursor or None):
        c.rollback()
        return False
    return True


def pull(db, now=None):
    """Pull everything after the stored cursor; returns a result dict. The root is rebuilt only for sessions that gained events."""
    url, token = endpoint()
    folder = directory(db)
    try:
        c = _open(folder)
    except (OSError, sqlite3.Error) as exc:
        raise _store_problem(exc, folder, "the local cloud store cannot be opened") from None
    now = now if now is not None else time.time()
    result = dict(pages=0, events_new=0, events_seen=0, rejected=0, sessions_touched=0, reset=False, root=str(folder / "projects"))
    touched = set()
    stale = False
    try:
        cursor = _state(c, "cursor")
        last_pull = float(_state(c, "last_pull_at", 0) or 0)
        if cursor and last_pull and now - last_pull > _retention_days() * 86400:
            result["warning"] = (f"the last pull was more than {_retention_days()} days ago: rows the service already deleted are missing "
                                 "(set TOKENATLAS_CLOUD_RETENTION_DAYS to the service's retention)")
        for _ in range(MAX_PAGES):
            query = f"?limit={PAGE_LIMIT}" + (f"&after={cursor}" if cursor else "")
            status, headers, body = _get(url + query, token)
            if status == 410 and cursor:
                if not _begin_if_current(c, cursor):
                    stale = True
                    break
                cursor = None  # expired or reset: re-pull from zero, the event table absorbs the overlap by dedupe_key
                result["reset"] = True
                with c:
                    c.execute("DELETE FROM state WHERE key='cursor'")
                    _set(c, "caught_up", 0)  # the server's rows are being walked again
                continue
            if status in (401, 403):
                raise CloudSyncError(f"the cloud service refused the read token (HTTP {status})")
            if status != 200:
                raise CloudSyncError(f"the cloud service answered HTTP {status}")
            if len(body) > MAX_PAGE_BYTES:
                raise CloudSyncError("the cloud service sent an oversized page")
            next_cursor = headers.get("X-Next-Cursor") or ""
            if next_cursor and not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", next_cursor):
                raise CloudSyncError("the cloud service sent a malformed cursor")
            lines = [l for l in body.split(b"\n") if l.strip()]
            if lines and not next_cursor:
                raise CloudSyncError("the cloud service sent a page without a cursor")
            generation = _generation(next_cursor)
            if not _begin_if_current(c, cursor):
                stale = True
                break
            with c:  # the page, the new cursor and the caught-up state commit together
                for line in lines:
                    parsed = clean_envelope(line)
                    result["events_seen"] += 1
                    if parsed is None:
                        result["rejected"] += 1
                        continue
                    env, row = parsed
                    if _store_event(c, env, row, generation):
                        result["events_new"] += 1
                        touched.add(env["session_id"])
                if next_cursor:
                    _set(c, "cursor", next_cursor)
                _set_max(c, "last_pull_at", int(now))  # concurrent pullers may commit out of start order: the stamps never move back
                if lines:
                    _set(c, "caught_up", 0)  # rows arrived: the tail may still be on the server until a later pull sees an empty page
                else:
                    _set(c, "caught_up", 1)
                    _set_max(c, "caught_up_at", int(now))  # the quiet window of session_gaps is measured here, not at report time
            result["pages"] += 1
            if not lines:
                break
            cursor = next_cursor or cursor
        else:
            result["warning"] = "stopped after the page limit; run sync-cloud again to continue"
        if stale:
            result["warning"] = "another sync-cloud advanced the cursor meanwhile; this page was discarded and the next run continues from there"
        result["sessions_touched"] = len(touched)
        result.update(freshness(c, now))
        return result
    except (OSError, sqlite3.Error) as exc:
        raise _store_problem(exc, folder, "the local cloud store failed") from None
    finally:
        earlier = sys.exc_info()[1]  # the pull's own failure, kept as context when the rebuild fails too
        try:
            try:
                result["sessions_rebuilt"] = _flush(c, folder)  # also after an interrupted pull: committed pages always reach the root
                if (folder / "antigravity" / "brain").is_dir():
                    result["antigravity_root"] = str(folder / "antigravity")
                if (folder / "codex" / "sessions").is_dir():
                    result["codex_root"] = str(folder / "codex" / "sessions")
            except (OSError, sqlite3.Error) as exc:
                problem = _store_problem(exc, folder, "could not rebuild the cloud transcripts; the events are stored and the next sync-cloud retries")
                if earlier is not None:
                    problem = CloudSyncError(f"{problem} (the pull itself also failed: {earlier})")
                raise problem from exc
        finally:
            c.close()


QUIET_SECONDS = 2 * 3600  # rows only ship at a Stop, so a long turn is silent: a session quiet for less than this may simply be running


def session_gaps(c, now=None):
    """Sessions that end on a prompt or a `tool_use` row with nothing after it (TOKEN-212), most recently active first.

    The hook ships an assistant row with stop_reason `tool_use` and a genuine user prompt, never the tool results between them, so a
    session that finished normally ends on an assistant row with another stop reason. One that ends otherwise was interrupted by the
    person, is still running, or lost its tail (the container died before the final flush): the rows cannot tell which. Sessions quiet
    for under QUIET_SECONDS are not counted, and nothing is counted while the pull has not caught up (the tail may still be on the
    server). The quiet window is measured at the last pull that reached the end of the server's rows, not at the clock: opening a
    report later cannot turn a session into a gap, only a later pull that still finds it unfinished can. `now` is accepted for old
    callers and ignored. A tail lost after an intermediate row is invisible here: this is a visible hint, not proof of completeness.
    """
    anchor = _state(c, "caught_up_at")  # no fallback: a store from before it has no terminal-pull time and reports nothing until one happens
    if _state(c, "caught_up") != "1" or not anchor:
        return []
    try:
        cutoff = float(anchor) - QUIET_SECONDS
    except ValueError:
        return []
    out = []
    for session, last_type, stop in c.execute(
            "SELECT e.session_id, json_extract(e.row, '$.type'), json_extract(e.row, '$.message.stop_reason') FROM events e "
            "WHERE e.rel_path = '' AND COALESCE(json_extract(e.row, '$.harness'), 'claude') = 'claude' "
            "AND e.rowid = (SELECT rowid FROM events y WHERE y.session_id = e.session_id AND y.rel_path = '' "
            "AND COALESCE(json_extract(y.row, '$.harness'), 'claude') = 'claude' "
            "ORDER BY y.generation DESC, y.seq DESC LIMIT 1) ORDER BY e.session_id").fetchall():
        if not (last_type == "user" or (last_type == "assistant" and stop == "tool_use")):
            continue
        stamps = [t for (r,) in c.execute("SELECT received_at FROM events WHERE session_id=?", (session,)) if (t := _ts(r)) is not None]
        if stamps and max(stamps) <= cutoff:  # numeric: millisecond stamps do not sort against whole-second ones as text
            out.append((max(stamps), session))
    return [s for _, s in sorted(out, reverse=True)]


def without_ids(cloud):
    """The cloud freshness block as a report may carry it: counts and times, never session ids."""
    return {k: v for k, v in cloud.items() if k != "incomplete_sessions"} if cloud else cloud


def redact_imports(imports):
    """Import entries as a report may carry them: for the cloud root the error text names transcript files, which are session ids."""
    def is_cloud(root):  # a `cloud[-x]/projects` pair anywhere in the root's ancestry: <dir>/cloud/projects, its descendants, earlier revisions' cloud-*/projects
        parts = Path(str(root)).parts
        return any(parts[i + 1] == "projects" and re.fullmatch(r"cloud(-[^/\\]+)?", parts[i]) for i in range(len(parts) - 1))
    out = []
    for entry in imports or []:
        if isinstance(entry, dict) and is_cloud(entry.get("root")) and entry.get("errors"):
            entry = dict(entry, errors=[f"{len(entry['errors'])} cloud import problem(s); the detail is in doctor --json"])
        out.append(entry)
    return out


def freshness(c, now=None):
    """Numbers for the report's cloud line: sessions, rows, the newest event and the last pull."""
    sessions = c.execute("SELECT COUNT(DISTINCT session_id) FROM events").fetchone()[0]
    events = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    gaps = session_gaps(c)
    return dict(sessions=sessions, events=events, last_event_at=_state(c, "last_event_at") or None,
                last_pull_at=int(float(_state(c, "last_pull_at", 0) or 0)) or None,
                incomplete=len(gaps), incomplete_sessions=gaps[:20])


def status(db):
    """Freshness of the local cloud copy without touching the network; None when sync never ran."""
    folder = directory(db)
    path = folder / "events.sqlite3"
    if _is_link(folder) or _is_link(path) or not path.is_file():
        return None
    try:
        c = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)  # read-only: a report never writes here
        try:
            return freshness(c)
        finally:
            c.close()
    except (OSError, sqlite3.Error):
        return None  # a damaged store only hides the cloud line; the next sync-cloud repairs or rebuilds it


