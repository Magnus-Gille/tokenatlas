"""Opt-in prompt previews: read the user prompt behind a turn id from the local source log.

Only reading and sanitizing live here; storage and integration are elsewhere.
Nothing in this module raises for bad input: unreadable or unknown -> None.
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from .provenance import local_file

from .why import (
    antigravity_app_dir as _antigravity_app_dir,
    open_sqlite_readonly as _open_sqlite_readonly,
    pb_fields as _pb_fields, pb_str as _pb_str, pb_timestamp as _pb_timestamp,
    read_text_lines as _read_text_lines,
    CODEX_TURN_END as _CODEX_TURN_END,
    codex_event_turn_id as _codex_event_turn_id,
    codex_user_event_identity as _codex_user_event_identity,
    explicit_turn_id as _explicit_turn_id,
    first_text as _first_text,
    is_genuine_user_row as _is_genuine_user_row,
    mapping as _mapping, meta_text as _meta_text,
    parse_iso_timestamp,
)

REDACTED = "[redacted]"
_SECRET_PATTERNS = [re.compile(p, flags) for p, flags in (
    (r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)", re.S),
    (r"\bsk-[A-Za-z0-9_-]{8,}", 0),
    (r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})", 0),
    (r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", 0),
    (r"\bxox[abprs]-[A-Za-z0-9-]{8,}", 0),
    (r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*", 0),
    (r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{10,}", 0),
    (r"\bwhsec_[A-Za-z0-9]{10,}", 0),
    (r"\bAIza[0-9A-Za-z_-]{35}\b", 0),
)]
_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/-]{12,}=*")
_AUTHORIZATION = re.compile(r"""(?i)\b(authorization["']?\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?("[^"]*"|'[^']*'|\S+)""")
_KEY_VALUE = re.compile(
    r"""(?i)(\w*(?:password|passwd|secret|token|api[_-]?key)\w*["']?\s*[=:]\s*)("[^"]*"|'[^']*'|\S+)""")
_HEX_RUN = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
# base64-ish run: >=40 chars, must mix letters and digits so long plain words/paths are spared
_B64_RUN = re.compile(r"(?<![A-Za-z0-9+/_=-])(?=[A-Za-z0-9+/_-]*\d)(?=[A-Za-z0-9+/_-]*[A-Za-z])[A-Za-z0-9+/_-]{40,}={0,2}")
_MARKER_PARTIAL = re.compile(r"\[(?:r(?:e(?:d(?:a(?:c(?:t(?:e(?:d)?)?)?)?)?)?)?)?$")
_WRAPPERS = re.compile(
    r"<(system-reminder|command-message|command-args|local-command-stdout|local-command-stderr)\b[^>]*>.*?</\1>",
    re.S)
_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_AG_USER_REQUEST = re.compile(r"<USER_REQUEST\b[^>]*>(.*?)</USER_REQUEST>", re.S)
_AG_NOISE = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)\b[^>]*>.*?</\1>", re.S)


def sanitize(text: object, limit: int = 200) -> str | None:
    """Collapse whitespace, mask secrets, then truncate at a word boundary with an ellipsis."""
    if not isinstance(text, str):
        return None
    text = " ".join(text.split())
    if not text:
        return None
    text = _AUTHORIZATION.sub(lambda m: m.group(1) + REDACTED, text)
    text = _BEARER.sub(lambda m: m.group(1) + REDACTED, text)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _KEY_VALUE.sub(lambda m: m.group(1) + REDACTED, text)
    text = _HEX_RUN.sub(REDACTED, text)
    text = _B64_RUN.sub(REDACTED, text)
    if len(text) <= limit:
        return text
    cut = text[:max(0, limit)]
    if text[len(cut)] != " ":
        space = cut.rfind(" ")
        if space > len(cut) // 2:
            cut = cut[:space]
    cut = _MARKER_PARTIAL.sub("", cut).rstrip()
    return cut + "…"


def _json_rows(path: Path):
    # Shared line reader: also decodes compressed (.zst) Codex rollouts; plain files read exactly as before.
    for raw in _read_text_lines(path):
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        if isinstance(value, dict):
            yield value


def _blocks_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b["text"] if isinstance(b, dict) and b.get("type") in {"text", "input_text"}
            and isinstance(b.get("text"), str) else b if isinstance(b, str) else ""
            for b in content)
    return ""


def _strip_claude_wrappers(text: str) -> str:
    text = _WRAPPERS.sub(" ", text)
    return _COMMAND_NAME.sub(lambda m: " " + m.group(1) + " ", text)


def _claude(path: Path, turn_id: str, limit: int) -> str | None:
    fallback = None
    for row in _json_rows(path):
        if not _is_genuine_user_row(row):
            continue
        message = _mapping(row.get("message"))
        if _first_text(row, "uuid", "id") == turn_id:
            found = row
            break
        if fallback is None and _explicit_turn_id(row, message) == turn_id:
            fallback = row
    else:
        found = fallback
    if found is None:
        return None
    message = _mapping(found.get("message"))
    return sanitize(_strip_claude_wrappers(_blocks_text(message.get("content", found.get("content")))), limit)


def _codex_text(row: dict, payload: dict) -> str:
    for mapping in (payload, row):
        for key in ("message", "text", "content"):
            found = _blocks_text(mapping.get(key))
            if found.strip():
                return found
    return ""


# Harness-injected context only; any other element (e.g. Codex goal mode's <objective>) is the user's prompt.
_CONTEXT_ELEMENT = re.compile(
    r"<(environment_context|user_instructions|permissions instructions|turn_aborted|user_shell_command|codex_internal_context)\b[^>]*>.*?</\1[^>]*>", re.S)
_OBJECTIVE = re.compile(r"<objective\b[^>]*>(.*?)</objective>", re.S)


def _codex_prompt(text: str) -> str:
    """The typed prompt: a goal-mode <objective> (even inside injected context), else the text minus injected context."""
    found = _OBJECTIVE.search(text)
    if found:
        return found.group(1).strip()
    return "" if _is_context_only(text) else _CONTEXT_ELEMENT.sub(" ", text).strip()


def _is_context_only(text: str) -> bool:
    """True for injected context (<environment_context>, <user_instructions>, AGENTS.md dumps), not a typed prompt."""
    text = text.strip()
    return text.startswith("# AGENTS.md instructions for") or not _CONTEXT_ELEMENT.sub("", text).strip()


def _codex_genuine(row_type: object, event_type: object, payload: dict) -> bool:
    return (row_type == "event_msg" and event_type in {"user_message", "user_input"}) or (
        row_type == "response_item" and event_type == "message" and payload.get("role") == "user")


def _codex_explicit_turn(explicit: str, turn_id: str, text: str, last: str | None, after: bool, limit: int) -> tuple[bool, str | None, str | None, bool]:
    if explicit == turn_id:
        if text:
            return True, sanitize(text, limit), last, after
        if last:
            return True, sanitize(last, limit), last, after
        return False, None, last, True
    if after:
        return True, None, None, after
    return False, None, None, after


def _codex_is_token_row(row_type: object, event_type: object) -> bool:
    return row_type == "token_usage_record" or (row_type == "event_msg" and event_type == "token_count")


def _codex(path: Path, turn_id: str, limit: int) -> str | None:
    """Replay collect_codex's turn assignment, tracking the user text behind each id."""
    last: str | None = None
    after = False
    seen_explicit = False
    for row in _json_rows(path):
        payload = _mapping(row.get("payload"))
        row_type, event_type = row.get("type"), payload.get("type")
        if row_type == "session_meta":
            continue
        explicit = _meta_text(_codex_event_turn_id(row, payload))
        text = _codex_prompt(_codex_text(row, payload)) if _codex_genuine(row_type, event_type, payload) else ""
        ended = row_type == "event_msg" and event_type in _CODEX_TURN_END
        if ended and not explicit:
            seen_explicit = False
        if explicit:
            seen_explicit = not ended
            done, found, last, after = _codex_explicit_turn(explicit, turn_id, text, last, after, limit)
            if done:
                return found
            continue
        if _codex_is_token_row(row_type, event_type):
            if after:
                return None
            continue
        if not text:
            continue
        if after:
            return sanitize(text, limit)
        last = text
        if not seen_explicit and _meta_text(_codex_user_event_identity(row, payload)) == turn_id:
            return sanitize(text, limit)
    return None


def _opencode(path: Path, session: str, turn_id: str, limit: int) -> str | None:
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except (sqlite3.Error, OSError):
        return None
    try:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(
            "SELECT p.data FROM part AS p JOIN message AS m ON m.id = p.message_id "
            "WHERE m.id = ? AND m.session_id = ? ORDER BY p.time_created, p.id",
            (turn_id, session)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    texts = []
    for (raw,) in rows:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict) and data.get("type") == "text" and isinstance(data.get("text"), str) \
                and not data.get("synthetic"):
            texts.append(data["text"])
    return sanitize("\n".join(texts), limit)


def _pi(path: Path, turn_id: str, limit: int) -> str | None:
    for row in _json_rows(path):
        message = _mapping(row.get("message"))
        if row.get("id") == turn_id and message.get("role") == "user":
            return sanitize(_blocks_text(message.get("content")), limit)
    return None


def _strip_antigravity_wrappers(text: str) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = _AG_NOISE.sub(" ", text)
    matches = _AG_USER_REQUEST.findall(cleaned)
    if matches:
        return "\n".join(m.strip() for m in matches if m.strip())
    return cleaned.strip()


def _ag_arg_str(value: object) -> str | None:
    """Decode Antigravity transcript tool args, which may be double-encoded JSON strings."""
    if not isinstance(value, str):
        return None
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return value


def _antigravity_transcript_for(path: Path, session: str | None = None, *, prefer_full: bool = False) -> Path | None:
    if path.name in ("transcript.jsonl", "transcript_full.jsonl"):
        if prefer_full and path.name == "transcript.jsonl":
            full = path.with_name("transcript_full.jsonl")
            if full.is_file():
                return full
        return path if path.is_file() else None
    if path.suffix == ".db":
        app_dir = _antigravity_app_dir(path)
        cids = [path.stem]
        if isinstance(session, str) and session and session != path.stem:
            cids.append(session)
        names = ("transcript_full.jsonl", "transcript.jsonl") if prefer_full else ("transcript.jsonl", "transcript_full.jsonl")
        for cid in cids:
            logs_dir = app_dir / "brain" / cid / ".system_generated" / "logs"
            for name in names:
                candidate = logs_dir / name
                if candidate.is_file():
                    return candidate
    return None


def _antigravity_db_turn_info(db_path: Path, turn_id: str) -> dict:
    """Resolve an Antigravity turn id against `.db` `steps` / `gen_metadata`.

    Returns dict with keys: ``target_step``, ``end_step``, ``user_ordinal``,
    ``target_ts``, ``has_user_exec``, ``seen_in_db``.
    """
    empty = {"target_step": None, "end_step": None, "user_ordinal": None,
             "target_ts": None, "has_user_exec": False, "seen_in_db": False}
    try:
        with _open_sqlite_readonly(db_path) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "steps" not in tables:
                return empty
            user_steps: list[tuple[int, str | None, object]] = []
            any_match_step: int | None = None
            has_user_exec = False
            for sidx, stype, smeta in con.execute("SELECT idx, step_type, metadata FROM steps ORDER BY idx"):
                exec_id = None
                created_at = completed_at = None
                if isinstance(smeta, (bytes, bytearray)):
                    for f, w, v in _pb_fields(bytes(smeta)):
                        if f == 1 and w == 2 and created_at is None:
                            created_at = _pb_timestamp(v)
                        elif f in (8, 7, 6) and w == 2 and completed_at is None:
                            completed_at = _pb_timestamp(v)
                        elif f == 12 and w == 2 and exec_id is None:
                            exec_id = _meta_text(_pb_str(v))
                ts = created_at or completed_at
                if stype in (14, 101):
                    user_steps.append((sidx, exec_id, ts))
                    if exec_id:
                        has_user_exec = True
                elif exec_id == turn_id and any_match_step is None:
                    any_match_step = sidx

            matched_ordinal: int | None = None
            if turn_id.startswith("step:"):
                try:
                    want = int(turn_id[5:])
                except ValueError:
                    return empty
                for ordinal, (sidx, _eid, _ts) in enumerate(user_steps):
                    if sidx == want:
                        matched_ordinal = ordinal
                        break
            else:
                for ordinal, (sidx, eid, _ts) in enumerate(user_steps):
                    if eid == turn_id:
                        matched_ordinal = ordinal
                        break
                if matched_ordinal is None and any_match_step is not None:
                    for ordinal, (sidx, _eid, _ts) in enumerate(user_steps):
                        if sidx <= any_match_step:
                            matched_ordinal = ordinal
                        else:
                            break
                    if matched_ordinal is None:
                        return {**empty, "has_user_exec": has_user_exec, "seen_in_db": True}

            if matched_ordinal is not None:
                start_idx, start_eid, start_ts = user_steps[matched_ordinal]
                start_tid = start_eid or f"step:{start_idx}"
                end_idx = next(
                    (ns for ns, neid, _ in user_steps[matched_ordinal + 1:]
                     if (neid or f"step:{ns}") != start_tid),
                    None,
                )
                return {
                    "target_step": start_idx,
                    "end_step": end_idx,
                    "user_ordinal": matched_ordinal,
                    "target_ts": start_ts,
                    "has_user_exec": has_user_exec,
                    "seen_in_db": True,
                }

            if not turn_id.startswith("step:") and "gen_metadata" in tables:
                for (blob,) in con.execute("SELECT data FROM gen_metadata ORDER BY idx"):
                    if not isinstance(blob, (bytes, bytearray)):
                        continue
                    for f, w, v in _pb_fields(bytes(blob)):
                        if f == 4 and w == 2 and _meta_text(_pb_str(v)) == turn_id:
                            return {**empty, "has_user_exec": has_user_exec, "seen_in_db": True}
            return {**empty, "has_user_exec": has_user_exec, "seen_in_db": False}
    except (sqlite3.Error, OSError):
        return empty


def _ag_is_user_row(row: dict) -> bool:
    return row.get("type") == "USER_INPUT" and row.get("source") in ("USER_EXPLICIT", "USER", None)


def _ag_user_content(row: dict) -> str:
    raw = row.get("content")
    if raw is None:
        raw = row.get("text", row.get("message"))
    return _blocks_text(raw)


def _ag_pick_user_row(user_rows: list[dict], turn_id: str, info: dict) -> dict | None:
    """Resolve the matching USER_INPUT row, tolerating App 2.0 step-index offsets between `.db` and `transcript.jsonl`."""
    target_step = info["target_step"]
    end_step = info["end_step"]
    target_ts = info["target_ts"]
    user_ordinal = info["user_ordinal"]

    # 1. Exact step_index match
    if target_step is not None:
        for row in user_rows:
            if row.get("step_index") == target_step:
                return row
    # 2. Explicit row turn_id match
    for row in user_rows:
        if _meta_text(row.get("turn_id")) == turn_id:
            return row
    # 3. Nearest USER_INPUT inside the turn's [target_step, end_step) span (e.g. App 2.0 step_type=101 offset)
    if target_step is not None:
        in_span = [
            row for row in user_rows
            if isinstance(row.get("step_index"), int)
            and row["step_index"] >= target_step
            and (end_step is None or row["step_index"] < end_step)
        ]
        if in_span:
            return min(in_span, key=lambda r: r["step_index"])
    # 4. Closest timestamp match (handles backward or shifted step_index offsets)
    if target_ts is not None:
        best: tuple[float, dict] | None = None
        for row in user_rows:
            row_ts = parse_iso_timestamp(row.get("created_at") or row.get("timestamp"))
            if row_ts is None:
                continue
            delta = abs((row_ts - target_ts).total_seconds())
            if delta <= 10.0 and (best is None or delta < best[0]):
                best = (delta, row)
        if best is not None:
            return best[1]
    # 5. Matching user-turn ordinal
    if user_ordinal is not None and 0 <= user_ordinal < len(user_rows):
        return user_rows[user_ordinal]
    return None


def _antigravity(path: Path, session: str, turn_id: str, limit: int) -> str | None:
    transcript = _antigravity_transcript_for(path, session)
    if transcript is None:
        return None
    db_path = path if path.suffix == ".db" else None
    if db_path is None:
        app_dir = _antigravity_app_dir(transcript)
        cid = (transcript.parent.parent.parent.name
               if transcript.parent.name == "logs" and transcript.parent.parent.name == ".system_generated"
               else session or transcript.parent.name)
        if cid:
            cand = app_dir / "conversations" / f"{cid}.db"
            if cand.is_file():
                db_path = cand

    user_rows = [row for row in _json_rows(transcript) if _ag_is_user_row(row)]
    if not user_rows:
        return None

    if turn_id.startswith("step:"):
        try:
            target_step = int(turn_id[5:])
        except ValueError:
            return None
        for row in user_rows:
            if row.get("step_index") == target_step:
                return sanitize(_strip_antigravity_wrappers(_ag_user_content(row)), limit)
        if db_path is not None:
            info = _antigravity_db_turn_info(db_path, turn_id)
            if info["target_step"] is not None:
                found = _ag_pick_user_row(user_rows, turn_id, info)
                if found is not None:
                    return sanitize(_strip_antigravity_wrappers(_ag_user_content(found)), limit)
        return None

    has_db_exec = False
    seen_in_db = False
    if db_path is not None:
        info = _antigravity_db_turn_info(db_path, turn_id)
        has_db_exec = info["has_user_exec"]
        seen_in_db = info["seen_in_db"]
        if info["target_step"] is not None:
            found = _ag_pick_user_row(user_rows, turn_id, info)
            if found is not None:
                return sanitize(_strip_antigravity_wrappers(_ag_user_content(found)), limit)
            return None

    saw_row_turn_id = False
    for row in user_rows:
        row_tid = _meta_text(row.get("turn_id"))
        if row_tid:
            saw_row_turn_id = True
            if row_tid == turn_id:
                return sanitize(_strip_antigravity_wrappers(_ag_user_content(row)), limit)
    if not saw_row_turn_id and len(user_rows) == 1 and (not has_db_exec or seen_in_db):
        return sanitize(_strip_antigravity_wrappers(_ag_user_content(user_rows[0])), limit)
    return None


def extract_prompt(harness: str, source: object, session: object, turn_id: object, limit: int = 200) -> str | None:
    """Sanitized preview of the user prompt that started `turn_id`, or None. Never raises."""
    try:
        if not isinstance(turn_id, str) or not turn_id or not isinstance(source, (str, Path)):
            return None
        path = local_file(source)
        if path is None:
            return None
        if harness == "claude":
            return _claude(path, turn_id, limit)
        if harness == "codex":
            return _codex(path, turn_id, limit)
        if harness == "opencode":
            return _opencode(path, session, turn_id, limit) if isinstance(session, str) else None
        if harness == "pi":
            return _pi(path, turn_id, limit)
        if harness == "antigravity":
            return _antigravity(path, session if isinstance(session, str) else "", turn_id, limit)
    except (OSError, ValueError, sqlite3.Error):
        return None
    return None


# Shared transcript text helpers exported for turn_context.
ag_arg_str = _ag_arg_str
ag_is_user_row = _ag_is_user_row
ag_user_content = _ag_user_content
antigravity_transcript_for = _antigravity_transcript_for
blocks_text = _blocks_text
codex_genuine = _codex_genuine
codex_prompt = _codex_prompt
codex_text = _codex_text
json_rows = _json_rows
strip_antigravity_wrappers = _strip_antigravity_wrappers
strip_claude_wrappers = _strip_claude_wrappers
