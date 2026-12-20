"""Opt-in turn context: best-effort, local-only facts about the turn behind a ranked prompt.

One output shape for every harness (see `turn_context`). Every field is best effort: None/empty
when unknown, and nothing here raises. Reads local logs/DBs and, for commits, local git only:
no network, no model calls. Command text and tool output are scanned, never stored.
Activity and outcomes cover the parent turn only; child agents' files in `sources` are skipped.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .provenance import local_file
from urllib.parse import urlsplit

from .prompt_text import (
    _ag_arg_str, _ag_is_user_row, _ag_user_content, _antigravity_transcript_for,
    _blocks_text, _codex_genuine, _codex_prompt, _codex_text, _json_rows,
    _strip_antigravity_wrappers, _strip_claude_wrappers, sanitize,
)
from .why import (
    _CODEX_TURN_END, _antigravity_app_dir, _antigravity_root_metadata,
    _codex_event_turn_id, _codex_user_event_identity, _explicit_turn_id, _first_text,
    _is_genuine_user_row, _mapping, _meta_text, _open_sqlite_readonly,
    _pb_fields, _pb_packed_varints, _pb_str, _pb_timestamp, _uri_to_path,
    codex_session_index, parse_iso_timestamp,
)

_ERRORS = (OSError, OverflowError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, sqlite3.Error)
_PR_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
_PR_MERGE = re.compile(r"\bgh\s+pr\s+merge\s+#?(\d+)")
_SPAWN = re.compile(r"spawn_agent\s*\(")
_PR_REF = re.compile(r"(?:\bPR\s*#|/pull/)(\d+)", re.I)
_SAFE_TOOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}$")
_MCP_DUNDER = re.compile(r"^mcp__([A-Za-z0-9][A-Za-z0-9._-]{0,63})__.+")
_MCP_SINGLE = re.compile(r"^mcp_([A-Za-z0-9][A-Za-z0-9.-]{0,63})_.+")
_CODEX_NS = re.compile(r"^(?:functions\.)?([A-Za-z0-9][A-Za-z0-9._-]{0,63}):[A-Za-z0-9._-]+$")
_SKILL_PATH = re.compile(r"""(?:~|/)[^\s'"`]*?/skills/(?P<name>[A-Za-z0-9][A-Za-z0-9._:-]{0,80})/SKILL\.md""")
_SKILL_TOOLS = frozenset({"Skill", "skill", "use_skill", "load_skill"})
_SKILL_READ_TOOLS = frozenset({"Read", "read_file", "view_file", "read"})
_SKILL_SHELL_TOOLS = frozenset({"Bash", "bash", "exec", "exec_command", "shell", "shell_command", "local_shell", "run_command"})
_SHELL_WRITE_RE = re.compile(
    r">>\s*[^\s;&|]*SKILL\.md"
    r"|>\s*[^\s;&|]*SKILL\.md"
    r"|(?:^|[;&|(\n])\s*(?:sudo\s+)?tee\b[^;\n&|]*SKILL\.md"
    r"|(?:^|[;&|(\n])\s*(?:sudo\s+)?(?:cp|mv|install)\b[^;\n&|]*\s[^\s;&|]*SKILL\.md(?=\s*(?:$|[;&|)\n]))"
    r"|(?:^|[;&|(\n])\s*(?:sudo\s+)?sed\b[^;\n&|]*\s(?:-[A-Za-z]*i\S*|--in-place(?:=\S*)?)\b[^;\n&|]*SKILL\.md"
    r"|\*\*\*\s*(?:Add|Update|Delete)\s+File:[^\n]*SKILL\.md"
)
_CODEX_EXIT_NONZERO = re.compile(r"(?i)(?:process exited with code|exit code[:\s]+)\s*([1-9]\d*)")
_AG_ERROR_STATUS = frozenset({"ERROR", "FAILED", "CANCELLED", "CANCELED"})
_NON_PLUGIN_NS = frozenset({"default_api", "http", "https", "file", "data", "mailto"})
_CATEGORY = {  # tool name -> activity category; Codex exec is classified by its input instead
    "claude": {"Bash": "shell", **dict.fromkeys(("Edit", "Write", "MultiEdit", "NotebookEdit"), "edits"),
               "WebFetch": "web", "WebSearch": "web", "Agent": "subagents", "Task": "subagents"},
    "opencode": {"bash": "shell", **dict.fromkeys(("apply_patch", "edit", "write"), "edits"),
                 "webfetch": "web", "websearch": "web", "task": "subagents"},
    "pi": {"bash": "shell", "edit": "edits", "write": "edits", "web_search": "web", "fetch_content": "web",
           "get_search_content": "web", "subagent": "subagents"},
    "antigravity": {
        "run_command": "shell",
        **dict.fromkeys(("edit_file", "write_file", "replace_file_content", "multi_replace_file_content",
                         "write_to_file"), "edits"),
        "search_web": "web", "read_url_content": "web", "browser": "web", "browser_subagent": "web",
        "invoke_subagent": "subagents", "swarm": "subagents",
    },
}
_CODEX_SHELL = frozenset({"exec", "exec_command", "shell", "shell_command", "local_shell"})
_CODEX_ITEM_USER = frozenset({"UserMessage", "user_message", "userMessage"})


def _empty() -> dict:
    return {"title": None, "title_source": None, "cwd": None, "branch": None, "repository": None,
            "inputs": {"count": None, "first": None, "followups": []},
            "final": None, "activity": {"shell": None, "edits": None, "web": None, "subagents": None},
            "outcomes": {"prs": [], "commits": []}}


def _raw() -> dict:
    """Unsanitized facts a harness reader fills; `_finish` turns them into the public shape."""
    return {"title": None, "title_source": None, "cwd": None, "branch": None, "repo": None, "inputs": [],
            "count": None, "final": None, "act": None, "cmds": [], "start": None, "end": None}


def _repo_url(value: object) -> str | None:
    """Repository URL without credentials, query or fragment."""
    value = _meta_text(value, limit=512)
    if value is None:
        return None
    if "://" not in value:
        return value.split("?")[0].split("#")[0]
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if not host:
            return None
        if ":" in host:
            host = f"[{host}]"
        return f"{parts.scheme}://{host}{':' + str(parts.port) if parts.port else ''}{parts.path}"
    except ValueError:
        return None


def _dedupe(inputs: list[tuple[str, str]]) -> list[str]:
    """Collapse representations of one input: per text, the largest per-kind count, in first-seen order."""
    order, seen = [], {}
    for kind, text in inputs:
        key = " ".join(text.split())
        if key not in seen:
            order.append(key)
        seen.setdefault(key, {}).setdefault(kind, 0)
        seen[key][kind] += 1
    return [key for key in order for _ in range(max(seen[key].values()))]


def _prs(commands: list[str], final: str | None) -> list[str]:
    found = []
    for text in commands:
        if _PR_CREATE.search(text):
            found.append("created")
        found += ["#" + n for n in _PR_MERGE.findall(text)]
    found += ["#" + n for n in _PR_REF.findall(final or "")]
    found = list(dict.fromkeys(found))
    return (["created"] if "created" in found else []) + [x for x in found if x != "created"][:5]


def _stamp(value: object) -> str | None:
    found = parse_iso_timestamp(value)
    return found.isoformat() if found else None


def _span(raw: dict, *stamps: object) -> None:
    for found in sorted(s for s in map(_stamp, stamps) if s):
        raw["start"] = min(raw["start"] or found, found)
        raw["end"] = max(raw["end"] or found, found)


def _nlines(text: object) -> int:
    return len(text.splitlines()) if isinstance(text, str) else 0


def _claude_edit_lines(name: object, tool_input: dict) -> tuple[int, int] | None:
    """(added, removed) line counts of one Claude Edit/MultiEdit/Write call, numbers only (TOKEN-228): the lines of the text written and of the
    text replaced, not a diff, so a rewritten line counts once on each side. NotebookEdit and unknown shapes give None (not counted, not zero)."""
    if name == "Write":
        return (_nlines(tool_input.get("content")), 0) if isinstance(tool_input.get("content"), str) else None
    if name == "Edit":
        old, new = tool_input.get("old_string"), tool_input.get("new_string")
        return (_nlines(new), _nlines(old)) if isinstance(old, str) and isinstance(new, str) else None
    if name == "MultiEdit" and isinstance(tool_input.get("edits"), list):
        pairs = [(e.get("old_string"), e.get("new_string")) for e in tool_input["edits"] if isinstance(e, dict)]
        if pairs and all(isinstance(o, str) and isinstance(n, str) for o, n in pairs):
            return sum(_nlines(n) for _, n in pairs), sum(_nlines(o) for o, _ in pairs)
    return None


def _apply_patch_lines(text: object) -> tuple[int, int] | None:
    """Count added/removed diff body lines in an `apply_patch` or unified diff payload (excluding file headers, preserving `---`/`+++` inside hunks)."""
    if not isinstance(text, str) or not text:
        return None
    body = text
    begin = body.find("*** Begin Patch")
    if begin >= 0:
        end = body.find("*** End Patch", begin)
        body = body[begin:end] if end > begin else body[begin:]
    is_apply_patch = any(marker in body for marker in ("*** Add File:", "*** Update File:", "*** Delete File:", "*** Begin Patch"))
    has_patch_marker = is_apply_patch or ("\n@@ " in body) or body.startswith("@@ ") or ("\n@@\n" in body)
    if not has_patch_marker:
        return None
    added = removed = 0
    in_hunk = False
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(("*** Add File:", "*** Delete File:")):
            in_hunk = True
            i += 1
            continue
        if line.startswith("*** Update File:"):
            in_hunk = False
            i += 1
            continue
        if line.startswith("@@"):
            in_hunk = True
            i += 1
            continue
        if line.startswith(("*** ", "diff --git ", "index ")):
            in_hunk = False
            i += 1
            continue
        if line.startswith("\\ No newline"):
            i += 1
            continue
        if not in_hunk:
            # Before a hunk header, `--- ` / `+++ ` are unified-diff file headers.
            i += 1
            continue
        # Inside a unified-diff hunk (without `*** ` markers), only a paired `--- ` + `+++ ` begins a new file header.
        if not is_apply_patch and line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            in_hunk = False
            i += 2
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
        i += 1
    return (added, removed) if (added or removed) else None


def _parse_json_dict(value: object) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
    return {}


def _ag_arg_val(value: object) -> object:
    """Decode an Antigravity transcript tool arg (which may be a JSON-encoded string, list, or dict)."""
    if not isinstance(value, str):
        return value
    s = value.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "[" and s[-1] == "]") or (s[0] == "{" and s[-1] == "}")):
        try:
            return json.loads(s)
        except ValueError:
            pass
    return value


def _extract_patch_from_value(val: object) -> tuple[int, int] | None:
    if isinstance(val, str):
        return _apply_patch_lines(val)
    if isinstance(val, list):
        str_elems = [x for x in val if isinstance(x, str)]
        for elem in str_elems:
            found = _apply_patch_lines(elem)
            if found is not None:
                return found
        if str_elems:
            return _apply_patch_lines("\n".join(str_elems))
    return None


def _codex_has_apply_patch(parsed_args: dict, raw_args: str) -> bool:
    if "apply_patch" in raw_args:
        return True
    for key in ("command", "cmd", "argv", "args"):
        val = parsed_args.get(key)
        if isinstance(val, list) and any(isinstance(x, str) and "apply_patch" in x for x in val):
            return True
    return False


def _codex_edit_lines(name: object, parsed_args: dict, raw_args: str) -> tuple[int, int] | None:
    """(added, removed) line counts of one Codex patch/edit/write tool call, numbers only."""
    if name in {"apply_patch", "patch"} or (name in _CODEX_SHELL and _codex_has_apply_patch(parsed_args, raw_args)):
        for key in ("patch", "patchText", "input", "diff", "content", "cmd", "command", "argv", "args"):
            found = _extract_patch_from_value(parsed_args.get(key))
            if found is not None:
                return found
        return _apply_patch_lines(raw_args)
    if name in {"write_file", "write", "write_to_file"}:
        for key in ("content", "Content", "CodeContent"):
            val = parsed_args.get(key)
            if isinstance(val, str):
                return (_nlines(val), 0)
    if name in {"edit", "edit_file"}:
        for old_k, new_k in (("old_string", "new_string"), ("oldText", "newText"), ("oldString", "newString"), ("Target", "Replacement")):
            old, new = parsed_args.get(old_k), parsed_args.get(new_k)
            if isinstance(old, str) and isinstance(new, str):
                return (_nlines(new), _nlines(old))
    return None


def _codex_output_failed(payload: dict) -> bool:
    status = payload.get("status")
    if isinstance(status, str) and status.lower() in {"error", "failed"}:
        return True
    if payload.get("is_error") is True:
        return True
    out = payload.get("output")
    if isinstance(out, dict):
        code = out.get("exit_code") if "exit_code" in out else out.get("returncode")
        if isinstance(code, int) and not isinstance(code, bool) and code != 0:
            return True
        st = out.get("status")
        if isinstance(st, str) and st.lower() in {"error", "failed"}:
            return True
        if out.get("is_error") is True or out.get("error"):
            return True
        return False
    if isinstance(out, str):
        parsed = _parse_json_dict(out)
        if parsed:
            code = parsed.get("exit_code") if "exit_code" in parsed else parsed.get("returncode")
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                return True
            meta = _mapping(parsed.get("metadata"))
            mcode = meta.get("exit_code") if "exit_code" in meta else meta.get("returncode")
            if isinstance(mcode, int) and not isinstance(mcode, bool) and mcode != 0:
                return True
            st = parsed.get("status")
            if isinstance(st, str) and st.lower() in {"error", "failed"}:
                return True
            if parsed.get("error"):
                return True
        if _CODEX_EXIT_NONZERO.search(out):
            return True
        low = out.lstrip().lower()
        if low.startswith(("error:", "apply_patch verification failed", "failed to apply patch", "failed to find expected lines")):
            return True
    return False


def _ag_result_failed(res: dict | None) -> bool:
    if not isinstance(res, dict):
        return False
    status = res.get("status")
    if isinstance(status, str) and status.upper() in _AG_ERROR_STATUS:
        return True
    if res.get("is_error") is True or res.get("error") or res.get("type") == "ERROR_MESSAGE":
        return True
    content = res.get("content")
    if isinstance(content, str):
        low = content.lstrip().lower()
        if low.startswith(("error:", "failed to edit", "target not found", "edit failed")):
            return True
    return False


def _antigravity_edit_lines(name: object, args: dict) -> tuple[int, int] | None:
    """(added, removed) line counts of one Antigravity edit/write call, numbers only."""
    if name == "edit_file":
        edits = _ag_arg_val(args.get("Edits"))
        if isinstance(edits, list):
            pairs = [(_ag_arg_str(e.get("Target")), _ag_arg_str(e.get("Replacement")))
                     for e in edits if isinstance(e, dict)]
            if pairs and all(isinstance(t, str) and isinstance(r, str) for t, r in pairs):
                return sum(_nlines(r) for _, r in pairs), sum(_nlines(t) for t, _ in pairs)
        tgt, rep = _ag_arg_str(args.get("Target")), _ag_arg_str(args.get("Replacement"))
        if isinstance(tgt, str) and isinstance(rep, str):
            return (_nlines(rep), _nlines(tgt))
    elif name == "write_file":
        content = _ag_arg_str(args.get("Content"))
        if isinstance(content, str):
            return (_nlines(content), 0)
    elif name == "write_to_file":
        content = _ag_arg_str(args.get("CodeContent") if args.get("CodeContent") is not None else args.get("Content"))
        if isinstance(content, str):
            return (_nlines(content), 0)
    elif name == "replace_file_content":
        tgt, rep = _ag_arg_str(args.get("TargetContent")), _ag_arg_str(args.get("ReplacementContent"))
        if isinstance(tgt, str) and isinstance(rep, str):
            return (_nlines(rep), _nlines(tgt))
    elif name == "multi_replace_file_content":
        chunks = _ag_arg_val(args.get("ReplacementChunks"))
        if isinstance(chunks, list):
            pairs = [(_ag_arg_str(c.get("TargetContent")), _ag_arg_str(c.get("ReplacementContent")))
                     for c in chunks if isinstance(c, dict)]
            if pairs and all(isinstance(t, str) and isinstance(r, str) for t, r in pairs):
                return sum(_nlines(r) for _, r in pairs), sum(_nlines(t) for t, _ in pairs)
        tgt, rep = _ag_arg_str(args.get("TargetContent")), _ag_arg_str(args.get("ReplacementContent"))
        if isinstance(tgt, str) and isinstance(rep, str):
            return (_nlines(rep), _nlines(tgt))
    return None


def _opencode_edit_lines(name: object, tool_input: dict) -> tuple[int, int] | None:
    """(added, removed) line counts of one OpenCode edit/write/apply_patch call, numbers only."""
    if name == "write":
        content = tool_input.get("content")
        return (_nlines(content), 0) if isinstance(content, str) else None
    if name == "edit":
        for old_k, new_k in (("oldString", "newString"), ("old_string", "new_string")):
            old, new = tool_input.get(old_k), tool_input.get(new_k)
            if isinstance(old, str) and isinstance(new, str):
                return (_nlines(new), _nlines(old))
    if name == "apply_patch":
        for key in ("patchText", "patch", "diff", "input", "content"):
            val = tool_input.get(key)
            if isinstance(val, str):
                found = _apply_patch_lines(val)
                if found is not None:
                    return found
    return None


def _pi_edit_lines(name: object, tool_args: dict) -> tuple[int, int] | None:
    """(added, removed) line counts of one Pi edit/write call, numbers only."""
    if name == "write":
        content = tool_args.get("content")
        return (_nlines(content), 0) if isinstance(content, str) else None
    if name == "edit":
        for old_k, new_k in (("oldText", "newText"), ("old_string", "new_string")):
            old, new = tool_args.get(old_k), tool_args.get(new_k)
            if isinstance(old, str) and isinstance(new, str):
                return (_nlines(new), _nlines(old))
    return None


def _plugin_from_tool(name: object, args: dict | None = None) -> str | None:
    """Sanitized MCP server or plugin namespace for a tool call, else None."""
    if not isinstance(name, str) or not name:
        return None
    if name == "call_mcp_tool" and isinstance(args, dict):
        srv = _ag_arg_str(args.get("ServerName") or args.get("server_name") or args.get("server"))
        if isinstance(srv, str) and _SAFE_TOOL.match(srv):
            return srv
        return None
    m = _MCP_DUNDER.match(name)
    if m and _SAFE_TOOL.match(m.group(1)):
        return m.group(1)
    m = _MCP_SINGLE.match(name)
    if m and _SAFE_TOOL.match(m.group(1)):
        return m.group(1)
    m = _CODEX_NS.match(name)
    if m and m.group(1).lower() not in _NON_PLUGIN_NS and _SAFE_TOOL.match(m.group(1)):
        return m.group(1)
    return None


def _skills_from_tool(name: object, args: dict | None = None, raw_text: str | None = None) -> list[str]:
    """Sanitized skill names invoked or read by a tool call (read/skill tools only — authoring a SKILL.md does not count)."""
    found: list[str] = []
    if isinstance(name, str) and name in _SKILL_TOOLS and isinstance(args, dict):
        for key in ("skill", "name", "skill_name", "Skill", "Name"):
            val = _ag_arg_str(args.get(key))
            if isinstance(val, str) and _SAFE_TOOL.match(val):
                found.append(val)
                break
    candidates: list[str] = []
    if isinstance(name, str) and name in _SKILL_READ_TOOLS and isinstance(args, dict):
        for key in ("file_path", "path", "Path", "AbsolutePath", "absolute_path"):
            val = _ag_arg_str(args.get(key))
            if isinstance(val, str) and "SKILL.md" in val:
                candidates.append(val)
    elif isinstance(name, str) and name in _SKILL_SHELL_TOOLS:
        shell_texts: list[str] = []
        if isinstance(args, dict):
            for key in ("command", "CommandLine", "cmd", "input"):
                val = args.get(key)
                if isinstance(val, list):
                    val = " ".join(x for x in val if isinstance(x, str))
                else:
                    val = _ag_arg_str(val)
                if isinstance(val, str) and "SKILL.md" in val:
                    shell_texts.append(val)
        if not shell_texts and isinstance(raw_text, str) and "SKILL.md" in raw_text:
            shell_texts.append(raw_text)
        for txt in shell_texts:
            if not _SHELL_WRITE_RE.search(txt):
                candidates.append(txt)
    for text in candidates:
        for m in _SKILL_PATH.finditer(text):
            sname = m.group("name")
            if _SAFE_TOOL.match(sname):
                found.append(sname)
    return list(dict.fromkeys(found))


def _record_tool(tool_counts: dict[str, int], plugins: dict[str, int], skills: dict[str, int],
                 name: object, args: dict | None = None, raw_text: str | None = None) -> None:
    if isinstance(name, str) and _SAFE_TOOL.match(name):
        tool_counts[name] = tool_counts.get(name, 0) + 1
    plugin = _plugin_from_tool(name, args)
    if plugin:
        plugins[plugin] = plugins.get(plugin, 0) + 1
    for skill in _skills_from_tool(name, args, raw_text):
        skills[skill] = skills.get(skill, 0) + 1


def _sorted_counts(counts: dict[str, int]) -> dict[str, int]:
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _tools(raw: dict, harness: str, names_inputs: list[tuple[object, object]]) -> None:
    """Count tool calls per category; shell/Bash command text only feeds PR detection."""
    counts = {"shell": 0, "edits": 0, "web": 0, "subagents": 0}
    table = _CATEGORY[harness]
    for name, command in names_inputs:
        category = table.get(name) if isinstance(name, str) else None
        if category:
            counts[category] += 1
        if category == "shell" and isinstance(command, str):
            raw["cmds"].append(command)
    raw["act"] = counts


_ROW_CACHE = [False, None]  # [(path, mtime_ns, size), rows] for the file read last: callers that read many turns of one transcript parse it once


def _rows(path) -> list:
    """The decoded rows of a transcript. Within `reading_once()` the file read last is kept, never written anywhere."""
    if _ROW_CACHE[0] is False:  # caching off
        return list(_json_rows(path))
    try:
        st = os.stat(path)
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return list(_json_rows(path))
    if _ROW_CACHE[0] == key:
        return _ROW_CACHE[1]
    rows = list(_json_rows(path))
    _ROW_CACHE[:] = [key, rows]
    return rows


class reading_once:
    """`with reading_once():` turn_context calls reuse the decoded transcript of the file they read last (one file at a time, in memory only)."""
    _depth = 0  # nested uses share the outer cache

    def __enter__(self):
        if reading_once._depth == 0:
            _ROW_CACHE[:] = [(), None]
        reading_once._depth += 1
        return self

    def __exit__(self, *exc):
        reading_once._depth -= 1
        if reading_once._depth == 0:
            _ROW_CACHE[:] = [False, None]
        return False


def _first_file(sources: object, parent_only: bool = True):
    for source in sources if isinstance(sources, (list, tuple, set)) else [sources]:
        path = local_file(source)
        if path is not None and not (parent_only and "subagents" in path.parts):
            yield path


def _blocks(message: dict, row: dict) -> list:
    content = message.get("content", row.get("content"))
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _claude(sources: object, session: str, turn_id: str) -> dict | None:
    for path in _first_file(sources):
        rows = _rows(path)
        starts = [i for i, r in enumerate(rows) if _is_genuine_user_row(r) and _first_text(r, "uuid", "id") == turn_id]
        starts = starts or [i for i, r in enumerate(rows)
                            if _is_genuine_user_row(r) and _explicit_turn_id(r, _mapping(r.get("message"))) == turn_id]
        if not starts:
            continue
        raw, begin = _raw(), starts[0]
        end = next((i for i in range(begin + 1, len(rows))
                    if _is_genuine_user_row(rows[i]) and not rows[i].get("isSidechain")), len(rows))
        head = rows[begin]
        titles = [r.get("customTitle") for r in rows if r.get("type") == "custom-title"
                  and isinstance(r.get("customTitle"), str) and r["customTitle"].strip()]
        generated = [r.get("aiTitle") for r in rows if r.get("type") == "ai-title"
                     and isinstance(r.get("aiTitle"), str) and r["aiTitle"].strip()]  # Claude Code's own generated title (TOKEN-227)
        raw["title"], raw["title_source"] = (titles[-1], "custom-title") if titles else (
            (generated[-1], "ai-title") if generated else (None, None))
        body = [r for r in rows[begin + 1:end] if not r.get("isSidechain")]
        message = _mapping(head.get("message"))
        raw["inputs"] = [_strip_claude_wrappers(_blocks_text(message.get("content", head.get("content"))))]
        raw["count"] = 1
        calls, call_inputs, edit_lines, failed = {}, {}, {}, set()
        for row in [head, *body]:
            raw["cwd"] = raw["cwd"] or _meta_text(row.get("cwd"), limit=4096)
            raw["branch"] = raw["branch"] or _meta_text(row.get("gitBranch"), limit=256)
            _span(raw, row.get("timestamp"))
            if row.get("type") == "user":  # a failed edit (string not found, permission denied) changed nothing
                failed.update(b.get("tool_use_id") for b in _blocks(_mapping(row.get("message")), row) if b.get("type") == "tool_result" and b.get("is_error"))
            if row.get("type") != "assistant":
                continue
            for block in _blocks(_mapping(row.get("message")), row):
                if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                    raw["final"] = block["text"]
                elif block.get("type") == "tool_use":
                    tid = block.get("id") or id(block)
                    inp = _mapping(block.get("input"))
                    calls[tid] = (block.get("name"), inp.get("command"))
                    call_inputs[tid] = (block.get("name"), inp)
                    lines = _claude_edit_lines(block.get("name"), inp)
                    if lines is not None:
                        edit_lines[tid] = lines
        _tools(raw, "claude", list(calls.values()))
        tool_counts: dict[str, int] = {}
        plugins: dict[str, int] = {}
        skills: dict[str, int] = {}
        for name, inp in call_inputs.values():
            _record_tool(tool_counts, plugins, skills, name, inp)
        if tool_counts:
            raw["tool_counts"] = _sorted_counts(tool_counts)
        if plugins:
            raw["plugins"] = _sorted_counts(plugins)
        if skills:
            raw["skills"] = _sorted_counts(skills)
        kept_lines = [v for k, v in edit_lines.items() if k not in failed]
        failed_edits = sum(1 for k, (name, _) in call_inputs.items() if k in failed and _CATEGORY["claude"].get(name) == "edits")
        edited = [sum(v[i] for v in kept_lines) for i in (0, 1)]
        if any(edited):
            raw["act"]["lines_added"], raw["act"]["lines_removed"] = edited
        if kept_lines:
            raw["edits_with_lines"] = len(kept_lines)
        if failed_edits:
            raw["failed_edits"] = failed_edits
        return raw
    return None


def _codex_item_text(payload: dict) -> str:
    item = _mapping(payload.get("item"))
    if item.get("type") not in _CODEX_ITEM_USER:
        return ""
    return _codex_prompt(_blocks_text(item.get("content")) or _first_text(item, "text", "message") or "")


def _codex_replay(rows: list[dict], turn_id: str) -> tuple[list[tuple[str, str]], list[dict]] | None:
    """Replay the extract_prompt/collect_codex turn assignment: (kind, text) inputs and the turn's rows."""
    cur, closed, found = None, False, False
    buf: list[tuple[str, str]] = []
    inputs: list[tuple[str, str]] = []
    body: list[dict] = []
    for row in rows:
        payload = _mapping(row.get("payload"))
        row_type, event_type = row.get("type"), payload.get("type")
        if row_type == "session_meta":
            continue
        explicit = _meta_text(_codex_event_turn_id(row, payload))
        genuine = _codex_genuine(row_type, event_type, payload)
        kind = "event" if row_type == "event_msg" else "resp"
        text = _codex_prompt(_codex_text(row, payload)) if genuine else ""
        if event_type == "item_completed":
            kind, text = "item", _codex_item_text(payload)
        ended = row_type == "event_msg" and event_type in _CODEX_TURN_END
        if explicit:
            if explicit != cur:
                cur, closed = explicit, False
                if cur == turn_id:
                    found = True
                    inputs += [] if text else buf[-1:]
            elif cur == turn_id:
                inputs += buf
            buf = []
            if cur == turn_id and text:
                inputs.append((kind, text))
        elif genuine:
            if text:
                buf.append((kind, text))
            continue
        if cur == turn_id and not closed:
            body.append(row)
        closed = closed or ended
    if cur == turn_id and not closed:
        inputs += buf
    return (inputs, body) if found else None


def _codex_legacy(rows: list[dict], turn_id: str) -> tuple[list[tuple[str, str]], list[dict]] | None:
    """Turn ids derived from a user event's own id: the turn runs to the next genuine user event."""
    inputs, body, active = [], [], False
    for row in rows:
        payload = _mapping(row.get("payload"))
        genuine = _codex_genuine(row.get("type"), payload.get("type"), payload)
        text = _codex_prompt(_codex_text(row, payload)) if genuine else ""
        if text:
            if active:
                break
            if _meta_text(_codex_user_event_identity(row, payload)) == turn_id:
                active, inputs = True, [("event", text)]
                continue
        if active and not _meta_text(_codex_event_turn_id(row, payload)):
            body.append(row)
    return (inputs, body) if active else None


def _codex_title(index: Path, session: str) -> str | None:
    best = (None, None)
    for row in _json_rows(index):
        if row.get("id") == session and isinstance(row.get("thread_name"), str) and row["thread_name"].strip():
            stamp = str(row.get("updated_at") or "")
            if best[0] is None or stamp >= best[0]:
                best = (stamp, row["thread_name"])
    return best[1]


def _codex(sources: object, session: str, turn_id: str, index: Path) -> dict | None:
    candidates = []
    for path in _first_file(sources):
        rows = _rows(path)
        meta = next((_mapping(r.get("payload")) for r in rows if r.get("type") == "session_meta"), {})
        found = _codex_replay(rows, turn_id) or _codex_legacy(rows, turn_id)
        if found:
            candidates.append((meta.get("id") == session, meta, found, path))
    if not candidates:
        return None
    _, meta, (inputs, body), _path = max(candidates, key=lambda c: c[0])
    raw = _raw()
    raw["title"] = _codex_title(index, session)
    raw["title_source"] = "thread_name" if raw["title"] else None
    git = _mapping(meta.get("git"))
    raw["cwd"], raw["branch"] = _meta_text(meta.get("cwd"), limit=4096), _meta_text(git.get("branch"), limit=256)
    raw["repo"] = git.get("repository_url")
    items, seen = [], set()  # UserMessage items are the reliable owner inputs; role=user rows also carry agent traffic
    for row in body:
        payload = _mapping(row.get("payload"))
        text = _codex_item_text(payload) if payload.get("type") == "item_completed" else ""
        item = _mapping(payload.get("item"))
        key = _meta_text(item.get("id")) or " ".join(text.split())
        if text and key not in seen:
            seen.add(key)
            items.append(text)
    if items:
        head = inputs[0][1] if inputs else None
        norm = lambda t: " ".join(t.split())
        lead = [head] if head and norm(head) not in {norm(t) for t in items} else []
        texts = lead + items
        raw["inputs"], raw["count"] = texts, len(texts)
    else:
        texts = _dedupe(inputs)
        raw["inputs"], raw["count"] = texts, len(texts) or None
    counts = {"shell": 0, "edits": 0, "web": 0, "subagents": 0}
    web_items = 0
    tool_counts: dict[str, int] = {}
    plugins: dict[str, int] = {}
    skills: dict[str, int] = {}
    edit_lines: dict[object, tuple[int, int]] = {}
    edit_call_ids: set[object] = set()
    failed: set[object] = set()
    for row in body:
        payload = _mapping(row.get("payload"))
        row_type, kind = row.get("type"), payload.get("type")
        _span(raw, row.get("timestamp"))
        if row_type == "turn_context":
            raw["cwd"] = _meta_text(payload.get("cwd"), default=raw["cwd"], limit=4096)
        if row_type == "response_item" and kind in {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}:
            cid = payload.get("call_id") or payload.get("id")
            if cid and _codex_output_failed(payload):
                failed.add(cid)
            continue
        if row_type == "response_item" and kind == "message" and payload.get("role") == "assistant":
            text = "\n".join(b["text"] for b in _blocks(payload, {}) if isinstance(b.get("text"), str))
            raw["final"] = text if text.strip() else raw["final"]
        elif row_type == "response_item" and kind == "web_search_call":
            counts["web"] += 1
            _record_tool(tool_counts, plugins, skills, "web_search_call")
        elif row_type == "event_msg" and kind == "item_completed" \
                and _mapping(payload.get("item")).get("type") in {"WebSearch", "web_search"}:
            web_items += 1
        elif row_type == "response_item" and kind in {"function_call", "custom_tool_call", "local_shell_call"}:
            name = payload.get("name") or ("local_shell" if kind == "local_shell_call" else None)
            args = payload.get("arguments") or payload.get("input") or json.dumps(payload.get("action") or "")
            args = args if isinstance(args, str) else json.dumps(args)
            parsed_args = _parse_json_dict(args)
            _record_tool(tool_counts, plugins, skills, name, parsed_args, args)
            cid = payload.get("call_id") or payload.get("id") or id(row)
            lines = _codex_edit_lines(name, parsed_args, args)
            if lines is not None:
                edit_lines[cid] = lines
            if name in _CODEX_SHELL:
                if _codex_has_apply_patch(parsed_args, args):
                    counts["edits"] += 1
                    edit_call_ids.add(cid)
                else:
                    counts["shell"] += 1
                counts["subagents"] += len(_SPAWN.findall(args))
                raw["cmds"].append(args)
            elif name in {"apply_patch", "patch", "write_file", "write", "edit", "edit_file"}:
                counts["edits"] += 1
                edit_call_ids.add(cid)
            elif isinstance(name, str) and (name.startswith("spawn") or "spawn_agent" in name):
                counts["subagents"] += 1
            elif isinstance(name, str) and name in {"web_search", "web.run", "web_fetch"}:
                counts["web"] += 1
    counts["web"] = max(counts["web"], web_items)
    kept_lines = [v for k, v in edit_lines.items() if k not in failed]
    failed_edits = sum(1 for cid in edit_call_ids if cid in failed)
    edited = [sum(v[i] for v in kept_lines) for i in (0, 1)]
    if any(edited):
        counts["lines_added"], counts["lines_removed"] = edited
    if kept_lines:
        raw["edits_with_lines"] = len(kept_lines)
    if failed_edits:
        raw["failed_edits"] = failed_edits
    raw["act"] = counts
    if tool_counts:
        raw["tool_counts"] = _sorted_counts(tool_counts)
    if plugins:
        raw["plugins"] = _sorted_counts(plugins)
    if skills:
        raw["skills"] = _sorted_counts(skills)
    return raw


def _load(text: object) -> dict:
    value = json.loads(text) if text else {}
    return value if isinstance(value, dict) else {}


def _opencode(sources: object, session: str, turn_id: str) -> dict | None:
    for path in _first_file(sources, parent_only=False):
        try:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        except (sqlite3.Error, OSError):
            continue
        try:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            head = db.execute("SELECT data, time_created FROM message WHERE id=? AND session_id=?",
                              (turn_id, session)).fetchone()
            if head is None:
                continue
            ses = db.execute("SELECT * FROM session WHERE id=?", (session,)).fetchone()
            msgs = db.execute("SELECT id, data, time_created, time_updated FROM message WHERE session_id=? "
                              "ORDER BY time_created, id", (session,)).fetchall()
            parts = db.execute("SELECT message_id, data FROM part WHERE session_id=? ORDER BY time_created, id",
                               (session,)).fetchall()
        except sqlite3.Error:
            continue
        finally:
            db.close()
        kids = {}
        for m in msgs:
            try:
                data = _load(m["data"])
            except ValueError:
                continue
            if data.get("role") == "assistant" and _first_text(data, "parentID", "parentId") == turn_id:
                kids[m["id"]] = (data, m)
        by_message = {}
        for p in parts:
            try:
                by_message.setdefault(p["message_id"], []).append(_load(p["data"]))
            except ValueError:
                continue
        raw = _raw()
        if ses is not None:
            keys = ses.keys()
            raw["title"] = ses["title"] if "title" in keys and isinstance(ses["title"], str) and ses["title"].strip() else None
            raw["title_source"] = "session.title" if raw["title"] else None
            raw["cwd"] = _meta_text(ses["directory"] if "directory" in keys else None, limit=4096)
        raw["inputs"] = ["\n".join(d["text"] for d in by_message.get(turn_id, []) if d.get("type") == "text"
                                   and isinstance(d.get("text"), str) and not d.get("synthetic"))]
        raw["count"] = 1
        calls, ms = [], [head["time_created"]]
        tool_counts: dict[str, int] = {}
        plugins: dict[str, int] = {}
        skills: dict[str, int] = {}
        added = removed = edits_with_lines = failed_edits = 0
        for mid, (data, m) in kids.items():
            ms += [m["time_created"], m["time_updated"], _mapping(data.get("time")).get("completed")]
            tools = [p for p in by_message.get(mid, []) if p.get("type") == "tool"]
            for p in tools:
                tname = p.get("tool")
                state = _mapping(p.get("state"))
                inp = _mapping(state.get("input"))
                calls.append((tname, inp.get("command")))
                _record_tool(tool_counts, plugins, skills, tname, inp)
                if state.get("status") == "error":
                    if _CATEGORY["opencode"].get(tname) == "edits":
                        failed_edits += 1
                else:
                    lines = _opencode_edit_lines(tname, inp)
                    if lines is not None:
                        added += lines[0]
                        removed += lines[1]
                        edits_with_lines += 1
            if any(p.get("type") == "patch" for p in by_message.get(mid, [])) \
                    and not any(_CATEGORY["opencode"].get(p.get("tool")) == "edits" for p in tools):
                calls.append(("edit", None))
            for p in by_message.get(mid, []):
                if p.get("type") == "text" and isinstance(p.get("text"), str) and p["text"].strip() \
                        and not p.get("synthetic"):
                    raw["final"] = p["text"]
        _tools(raw, "opencode", calls)
        if added or removed:
            raw["act"]["lines_added"], raw["act"]["lines_removed"] = added, removed
        if edits_with_lines:
            raw["edits_with_lines"] = edits_with_lines
        if failed_edits:
            raw["failed_edits"] = failed_edits
        if tool_counts:
            raw["tool_counts"] = _sorted_counts(tool_counts)
        if plugins:
            raw["plugins"] = _sorted_counts(plugins)
        if skills:
            raw["skills"] = _sorted_counts(skills)
        ms = [v for v in ms if isinstance(v, (int, float)) and not isinstance(v, bool)]
        try:
            if ms:
                raw["start"], raw["end"] = (datetime.fromtimestamp(f(ms) / 1000, tz=timezone.utc).isoformat() for f in (min, max))
        except (OverflowError, OSError, ValueError):
            raw["start"] = raw["end"] = None  # an extreme or invalid stamp only loses the commit window
        return raw
    return None


def _pi(sources: object, session: str, turn_id: str) -> dict | None:
    for path in _first_file(sources):
        rows = _rows(path)
        begin = next((i for i, r in enumerate(rows) if r.get("id") == turn_id and r.get("type", "message") == "message"
                      and _mapping(r.get("message")).get("role") == "user"), None)
        if begin is None:
            continue
        raw = _raw()
        header = next((r for r in rows if r.get("type") == "session"), {})
        raw["cwd"] = _meta_text(header.get("cwd"), limit=4096)
        names = [r.get("name") for r in rows if r.get("type") == "session_info" and isinstance(r.get("name"), str)
                 and r["name"].strip()]
        raw["title"], raw["title_source"] = (names[-1], "session_info") if names else (None, None)
        end = next((i for i in range(begin + 1, len(rows))
                    if rows[i].get("type") == "message" and _is_genuine_user_row(rows[i])), len(rows))
        head = _mapping(rows[begin].get("message"))
        raw["inputs"], raw["count"] = [_blocks_text(head.get("content"))], 1
        calls = []
        tool_counts: dict[str, int] = {}
        plugins: dict[str, int] = {}
        skills: dict[str, int] = {}
        edit_lines: dict[object, tuple[int, int]] = {}
        edit_call_ids: set[object] = set()
        failed: set[object] = set()
        for row in rows[begin:end]:
            _span(raw, row.get("timestamp"))
            message = _mapping(row.get("message"))
            if row.get("type") != "message":
                continue
            if message.get("role") == "toolResult" and message.get("isError"):
                tc_id = message.get("toolCallId") or message.get("tool_call_id")
                if tc_id:
                    failed.add(tc_id)
                continue
            if message.get("role") != "assistant":
                continue
            for block in _blocks(message, row):
                if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                    raw["final"] = block["text"]
                elif block.get("type") == "toolCall":
                    tname = block.get("name")
                    targs = _mapping(block.get("arguments"))
                    tid = block.get("id") or id(block)
                    calls.append((tname, targs.get("command")))
                    _record_tool(tool_counts, plugins, skills, tname, targs)
                    if _CATEGORY["pi"].get(tname) == "edits":
                        edit_call_ids.add(tid)
                    lines = _pi_edit_lines(tname, targs)
                    if lines is not None:
                        edit_lines[tid] = lines
        _tools(raw, "pi", calls)
        kept_lines = [v for k, v in edit_lines.items() if k not in failed]
        failed_edits = sum(1 for tid in edit_call_ids if tid in failed)
        edited = [sum(v[i] for v in kept_lines) for i in (0, 1)]
        if any(edited):
            raw["act"]["lines_added"], raw["act"]["lines_removed"] = edited
        if kept_lines:
            raw["edits_with_lines"] = len(kept_lines)
        if failed_edits:
            raw["failed_edits"] = failed_edits
        if tool_counts:
            raw["tool_counts"] = _sorted_counts(tool_counts)
        if plugins:
            raw["plugins"] = _sorted_counts(plugins)
        if skills:
            raw["skills"] = _sorted_counts(skills)
        return raw
    return None


def _ag_db_identity(path: Path) -> tuple[str, str | None]:
    """Return ``(cascade_id, parent_session_id)`` from an Antigravity `.db` file."""
    cid = path.stem
    parent: str | None = None
    try:
        with _open_sqlite_readonly(path) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "trajectory_meta" in tables:
                row = con.execute("SELECT cascade_id FROM trajectory_meta LIMIT 1").fetchone()
                if row and isinstance(row[0], str) and row[0]:
                    cid = row[0]
            if "trajectory_metadata_blob" in tables:
                blob_row = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main' LIMIT 1").fetchone()
                if blob_row and isinstance(blob_row[0], (bytes, bytearray)):
                    for f, w, v in _pb_fields(bytes(blob_row[0])):
                        if f == 5 and w == 2:
                            parent = _meta_text(_pb_str(v))
                            if parent:
                                break
            if parent is None and "gen_metadata" in tables:
                for (blob,) in con.execute("SELECT data FROM gen_metadata ORDER BY idx"):
                    if not isinstance(blob, (bytes, bytearray)):
                        continue
                    for f, w, v in _pb_fields(bytes(blob)):
                        if f != 1 or w != 2 or not isinstance(v, bytes):
                            continue
                        for mf, mw, mv in _pb_fields(v):
                            if mf != 20 or mw != 2 or not isinstance(mv, bytes):
                                continue
                            k = val = None
                            for kf, kw, kv in _pb_fields(mv):
                                if kf == 1 and kw == 2:
                                    k = _pb_str(kv)
                                elif kf == 2 and kw == 2:
                                    val = _pb_str(kv)
                            if k == "parent_cascade_id" and val:
                                parent = _meta_text(val)
                                break
                        if parent:
                            break
                    if parent:
                        break
    except (sqlite3.Error, OSError):
        pass
    if parent == cid:
        parent = None
    return cid, parent


def _ag_transcript_cid(path: Path) -> str | None:
    if path.parent.name == "logs" and path.parent.parent.name == ".system_generated":
        return path.parent.parent.parent.name
    return None


def _ag_db_start_ts(path: Path) -> datetime | None:
    """Earliest timestamp recorded in an Antigravity `.db` (`steps` or `trajectory_metadata_blob`)."""
    best: datetime | None = None
    try:
        with _open_sqlite_readonly(path) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "trajectory_metadata_blob" in tables:
                blob_row = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main' LIMIT 1").fetchone()
                if blob_row and isinstance(blob_row[0], (bytes, bytearray)):
                    for f, w, v in _pb_fields(bytes(blob_row[0])):
                        if f == 2 and w == 2:
                            ts = _pb_timestamp(v)
                            if ts is not None and (best is None or ts < best):
                                best = ts
            if "steps" in tables:
                for (smeta,) in con.execute("SELECT metadata FROM steps ORDER BY idx"):
                    if not isinstance(smeta, (bytes, bytearray)):
                        continue
                    for f, w, v in _pb_fields(bytes(smeta)):
                        if f in (1, 6, 7, 8) and w == 2:
                            ts = _pb_timestamp(v)
                            if ts is not None and (best is None or ts < best):
                                best = ts
    except (sqlite3.Error, OSError):
        pass
    return best


def _ag_subagent_activity(
    session: str,
    child_sources: dict[str, tuple[Path | None, Path | None, str | None]],
    summaries: dict[str, dict],
    turn_start: datetime | None,
    next_turn_start: datetime | None,
) -> dict[str, int] | None:
    """Aggregate child subagent tool calls spawned during `[turn_start, next_turn_start)` without altering parent `activity`."""
    if not child_sources or turn_start is None:
        return None
    resolved: dict[str, tuple[str | None, Path | None, list[dict]]] = {}
    for cid, (cdb, ctf, cparent) in sorted(child_sources.items()):
        parent = cparent or (summaries.get(cid) or {}).get("parent_session")
        tf = ctf or (_antigravity_transcript_for(cdb, cid) if cdb is not None else None)
        if tf is None:
            continue
        child_rows = list(_json_rows(tf))
        if parent is None:
            for row in child_rows:
                rp = _meta_text(row.get("parent_conversation_id") or row.get("parent_session_id"))
                if rp and rp != cid:
                    parent = rp
                    break
        resolved[cid] = (parent, cdb, child_rows)

    # Only include verified descendants of `session` (direct children or transitive grandchildren); drop unknown-parent files.
    descendants: set[str] = set()
    changed = True
    while changed:
        changed = False
        for cid, (parent, _, _) in resolved.items():
            if cid not in descendants and parent is not None and (parent == session or parent in descendants):
                descendants.add(cid)
                changed = True

    valid_rows_list: list[list[dict]] = []
    for cid in sorted(descendants):
        _, cdb, child_rows = resolved[cid]
        child_start = _ag_db_start_ts(cdb) if cdb is not None else None
        for row in child_rows:
            ts = parse_iso_timestamp(row.get("created_at") or row.get("timestamp"))
            if ts is not None and (child_start is None or ts < child_start):
                child_start = ts
        if child_start is None:
            continue
        if child_start < turn_start or (next_turn_start is not None and child_start >= next_turn_start):
            continue
        valid_rows_list.append(child_rows)
    if not valid_rows_list:
        return None
    counts = {"shell": 0, "edits": 0, "web": 0, "subagents": 0}
    table = _CATEGORY["antigravity"]
    for child_rows in valid_rows_list:
        for row in child_rows:
            if row.get("type") != "PLANNER_RESPONSE":
                continue
            tool_calls = row.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                name = tc.get("name")
                category = table.get(name) if isinstance(name, str) else None
                if category:
                    counts[category] += 1
    return counts


def _antigravity(sources: object, session: str, turn_id: str) -> dict | None:
    db_path: Path | None = None
    transcript_path: Path | None = None
    fallback_transcript: Path | None = None
    child_sources: dict[str, tuple[Path | None, Path | None, str | None]] = {}
    for path in _first_file(sources):
        if path.suffix == ".db" and path.name != "conversation_summaries.db":
            cid, parent = _ag_db_identity(path)
            if cid == session:
                db_path = db_path or path
            else:
                prev_db, prev_tf, prev_parent = child_sources.get(cid, (None, None, None))
                child_sources[cid] = (prev_db or path, prev_tf, prev_parent or parent)
        elif path.name in ("transcript.jsonl", "transcript_full.jsonl"):
            cid = _ag_transcript_cid(path)
            if cid == session:
                transcript_path = transcript_path or path
            elif cid is None:
                fallback_transcript = fallback_transcript or path
            else:
                prev_db, prev_tf, prev_parent = child_sources.get(cid, (None, None, None))
                child_sources[cid] = (prev_db, prev_tf or path, prev_parent)

    if transcript_path is None and db_path is not None:
        transcript_path = _antigravity_transcript_for(db_path, session)
    if transcript_path is None:
        transcript_path = fallback_transcript
    if db_path is None and transcript_path is not None:
        app_dir = _antigravity_app_dir(transcript_path)
        cand = app_dir / "conversations" / f"{session}.db"
        if cand.is_file():
            db_path = cand
    if db_path is None and transcript_path is None:
        return None

    raw = _raw()
    app_dir = _antigravity_app_dir(db_path or transcript_path)
    summaries = _antigravity_root_metadata(app_dir)
    summary = summaries.get(session) or (summaries.get(db_path.stem) if db_path else None) or {}
    if summary.get("title"):
        raw["title"] = summary["title"]
        raw["title_source"] = "summary"

    db_steps: list[tuple[int, int | None, str | None, datetime | None]] = []
    gm_exec_steps: dict[str, list[int]] = {}
    if db_path is not None:
        try:
            with _open_sqlite_readonly(db_path) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "trajectory_metadata_blob" in tables:
                    blob_row = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main' LIMIT 1").fetchone()
                    if blob_row and isinstance(blob_row[0], (bytes, bytearray)):
                        for f, w, v in _pb_fields(bytes(blob_row[0])):
                            if f == 1 and w == 2 and isinstance(v, bytes):
                                for wf, ww, wv in _pb_fields(v):
                                    if wf in (1, 2) and ww == 2 and raw["cwd"] is None:
                                        raw["cwd"] = _uri_to_path(_pb_str(wv))
                                    elif wf == 3 and ww == 2 and isinstance(wv, bytes) and raw["repo"] is None:
                                        repo_name = repo_url = None
                                        for rf, rw, rv in _pb_fields(wv):
                                            if rf == 1 and rw == 2 and repo_name is None:
                                                repo_name = _meta_text(_pb_str(rv), limit=512)
                                            elif rf == 2 and rw == 2 and repo_url is None:
                                                repo_url = _meta_text(_pb_str(rv), limit=512)
                                        raw["repo"] = repo_url or repo_name
                                    elif wf == 4 and ww == 2 and raw["branch"] is None:
                                        raw["branch"] = _meta_text(_pb_str(wv), limit=256)
                            elif f == 7 and w == 2 and raw["cwd"] is None:
                                raw["cwd"] = _uri_to_path(_pb_str(v))
                if "steps" in tables:
                    for sidx, stype, smeta in con.execute("SELECT idx, step_type, metadata FROM steps ORDER BY idx"):
                        created_at = completed_at = None
                        step_exec_id: str | None = None
                        if isinstance(smeta, (bytes, bytearray)):
                            for f, w, v in _pb_fields(bytes(smeta)):
                                if f == 1 and w == 2 and created_at is None:
                                    created_at = _pb_timestamp(v)
                                elif f in (8, 7, 6) and w == 2 and completed_at is None:
                                    completed_at = _pb_timestamp(v)
                                elif f == 12 and w == 2 and step_exec_id is None:
                                    step_exec_id = _meta_text(_pb_str(v))
                        db_steps.append((sidx, stype, step_exec_id, completed_at or created_at))
                if "gen_metadata" in tables:
                    for (blob,) in con.execute("SELECT data FROM gen_metadata ORDER BY idx"):
                        if not isinstance(blob, (bytes, bytearray)):
                            continue
                        s_indices: list[int] = []
                        g_exec: str | None = None
                        for f, w, v in _pb_fields(bytes(blob)):
                            if f == 2 and w == 2 and isinstance(v, bytes):
                                s_indices.extend(_pb_packed_varints(v))
                            elif f == 2 and w == 0 and isinstance(v, int):
                                s_indices.append(v)
                            elif f == 4 and w == 2 and g_exec is None:
                                g_exec = _meta_text(_pb_str(v))
                        if g_exec and s_indices:
                            gm_exec_steps.setdefault(g_exec, []).extend(s_indices)
        except (sqlite3.Error, OSError):
            pass

    raw["cwd"] = raw["cwd"] or summary.get("cwd")
    rows = _rows(transcript_path) if transcript_path is not None else []

    start_step: int | None = None
    end_step: int | None = None
    span_rows: list[dict] | None = None
    next_turn_row: dict | None = None

    user_db_steps = [(sidx, eid or f"step:{sidx}") for sidx, stype, eid, _ in db_steps if stype in (14, 101)]
    user_row_steps = [r["step_index"] for r in rows if _ag_is_user_row(r) and isinstance(r.get("step_index"), int)]

    if turn_id.startswith("step:"):
        try:
            target = int(turn_id[5:])
        except ValueError:
            return None
        if target in user_row_steps or any(sidx == target for sidx, _ in user_db_steps):
            start_step = target
            next_candidates = [s for s in user_row_steps if s > target] + [s for s, _ in user_db_steps if s > target]
            end_step = min(next_candidates) if next_candidates else None
    else:
        for sidx, tid in user_db_steps:
            if tid == turn_id:
                start_step = sidx
                end_step = next((ns for ns, nt in user_db_steps if ns > sidx and nt != turn_id), None)
                break
        if start_step is None:
            matched_indices = [sidx for sidx, _, eid, _ in db_steps if eid == turn_id]
            matched_indices.extend(gm_exec_steps.get(turn_id, ()))
            if matched_indices:
                first_m, last_m = min(matched_indices), max(matched_indices)
                prev_u = [sidx for sidx, _ in user_db_steps if sidx <= first_m]
                start_step = prev_u[-1] if prev_u else first_m
                end_step = next((ns for ns, _ in user_db_steps if ns > last_m), None)
        if start_step is None:
            for pos, row in enumerate(rows):
                if _ag_is_user_row(row) and _meta_text(row.get("turn_id")) == turn_id:
                    sidx = row.get("step_index")
                    if isinstance(sidx, int):
                        start_step = sidx
                        end_step = next(
                            (r["step_index"] for r in rows[pos + 1:]
                             if _ag_is_user_row(r) and isinstance(r.get("step_index"), int)
                             and _meta_text(r.get("turn_id")) != turn_id),
                            None,
                        )
                    else:
                        end_pos = next(
                            (i for i in range(pos + 1, len(rows))
                             if _ag_is_user_row(rows[i]) and _meta_text(rows[i].get("turn_id")) != turn_id),
                            len(rows),
                        )
                        span_rows = rows[pos:end_pos]
                        next_turn_row = rows[end_pos] if end_pos < len(rows) else None
                    break

    if start_step is None and span_rows is None:
        return None

    next_turn_start: datetime | None = None
    if start_step is not None:
        for sidx, _stype, _eid, ts in db_steps:
            if sidx >= start_step and (end_step is None or sidx < end_step) and ts is not None:
                _span(raw, ts.isoformat())
            elif end_step is not None and sidx == end_step and ts is not None:
                if next_turn_start is None or ts < next_turn_start:
                    next_turn_start = ts
        if end_step is not None:
            for r in rows:
                if isinstance(r.get("step_index"), int) and r["step_index"] == end_step:
                    ts = parse_iso_timestamp(r.get("created_at") or r.get("timestamp"))
                    if ts is not None and (next_turn_start is None or ts < next_turn_start):
                        next_turn_start = ts
        span_rows = [
            r for r in rows
            if isinstance(r.get("step_index"), int)
            and r["step_index"] >= start_step
            and (end_step is None or r["step_index"] < end_step)
        ]
    elif next_turn_row is not None:
        next_turn_start = parse_iso_timestamp(next_turn_row.get("created_at") or next_turn_row.get("timestamp"))

    calls: list[tuple[object, object]] = []
    tool_counts: dict[str, int] = {}
    plugins: dict[str, int] = {}
    skills: dict[str, int] = {}
    added = removed = edits_with_lines = failed_edits = 0
    span_list = list(span_rows or ())
    by_step = {r["step_index"]: r for r in span_list if isinstance(r.get("step_index"), int)}
    by_call_id: dict[str, dict] = {}
    for r in span_list:
        if r.get("type") not in ("PLANNER_RESPONSE", "USER_INPUT"):
            ckey = r.get("tool_call_id") or r.get("call_id")
            if isinstance(ckey, str) and ckey:
                by_call_id[ckey] = r
    for pos, row in enumerate(span_list):
        _span(raw, row.get("created_at"), row.get("timestamp"))
        raw["cwd"] = raw["cwd"] or _uri_to_path(row.get("cwd"))
        if _ag_is_user_row(row):
            text = _strip_antigravity_wrappers(_ag_user_content(row))
            if text.strip():
                raw["inputs"].append(text)
        elif row.get("type") == "PLANNER_RESPONSE":
            text = _blocks_text(row.get("content"))
            if text.strip():
                raw["final"] = text
            row_failed = isinstance(row.get("status"), str) and row["status"].upper() in _AG_ERROR_STATUS
            sidx = row.get("step_index")
            tool_calls = row.get("tool_calls")
            if isinstance(tool_calls, list):
                for j, tc in enumerate(tool_calls):
                    if not isinstance(tc, dict):
                        continue
                    name = tc.get("name")
                    args = _mapping(tc.get("args") or tc.get("arguments") or tc.get("input"))
                    _record_tool(tool_counts, plugins, skills, name, args)
                    res = None
                    tc_id = tc.get("id") or tc.get("call_id") or tc.get("tool_call_id")
                    if isinstance(tc_id, str) and tc_id in by_call_id:
                        res = by_call_id[tc_id]
                    elif isinstance(sidx, int):
                        cand = by_step.get(sidx + 1 + j)
                        if cand is not None and cand.get("type") not in ("PLANNER_RESPONSE", "USER_INPUT"):
                            res = cand
                    elif pos + 1 + j < len(span_list):
                        cand = span_list[pos + 1 + j]
                        if cand.get("type") not in ("PLANNER_RESPONSE", "USER_INPUT"):
                            res = cand
                    tc_failed = row_failed or (isinstance(tc.get("status"), str) and tc["status"].upper() in _AG_ERROR_STATUS) or _ag_result_failed(res)
                    if tc_failed:
                        if _CATEGORY["antigravity"].get(name) == "edits":
                            failed_edits += 1
                    else:
                        lines = _antigravity_edit_lines(name, args)
                        if lines is not None:
                            added += lines[0]
                            removed += lines[1]
                            edits_with_lines += 1
                    cmd = _ag_arg_str(args.get("CommandLine") or args.get("command") or args.get("cmd"))
                    calls.append((name, cmd))

    if span_list:
        raw["count"] = len(raw["inputs"]) or None
        _tools(raw, "antigravity", calls)
        if added or removed:
            raw["act"]["lines_added"], raw["act"]["lines_removed"] = added, removed
        if edits_with_lines:
            raw["edits_with_lines"] = edits_with_lines
        if failed_edits:
            raw["failed_edits"] = failed_edits
    if tool_counts:
        raw["tool_counts"] = _sorted_counts(tool_counts)
    if plugins:
        raw["plugins"] = _sorted_counts(plugins)
    if skills:
        raw["skills"] = _sorted_counts(skills)
    turn_start = parse_iso_timestamp(raw["start"])
    sub_act = _ag_subagent_activity(session, child_sources, summaries, turn_start, next_turn_start)
    if sub_act is not None:
        raw["sub_act"] = sub_act
    return raw


# The project directory is untrusted: its .git/config is repository-local and can name programs. `git log
# --format=%s` can reach these callbacks, each neutralised below (an empty/`false`/`/dev/null` value makes git fail
# closed or do nothing; it never runs a program from the repository):
#   log.showSignature -> gpg.program / gpg.openpgp.program / gpg.ssh.program / gpg.x509.program (signature verify)
#   core.pager / pager.log / GIT_PAGER (pager, normally off without a tty)
#   diff.external / diff.<driver>.command / diff.<driver>.textconv (only with patch output; --format never shows it)
#   core.fsmonitor (hook or daemon run on index refresh)
#   core.alternateRefsCommand (external-object alternates: `--all` reads alternate refs)
#   lazy fetch of promisor objects -> core.sshCommand, core.gitProxy, credential.helper, remote.<n>.uploadpack,
#     url.<base>.insteadOf transports, GIT_ASKPASS (blocked by protocol.allow=never and GIT_NO_LAZY_FETCH)
#   core.hooksPath (git log runs no hooks; defence in depth)
# Not reachable by log: gpg.ssh.defaultKeyCommand (signing only), filter.<driver>.* (checkout), core.editor.
_GIT_SAFE_CONFIG = [
    arg for pair in (
        "core.fsmonitor=false", "log.showSignature=false", "gpg.program=false", "gpg.openpgp.program=false",
        "gpg.ssh.program=false", "gpg.x509.program=false", "core.pager=cat", "pager.log=false", "diff.external=",
        "core.sshCommand=false", "protocol.allow=never", "core.hooksPath=/dev/null", "core.alternateRefsCommand=",
        "core.alternateRefsPrefixes=", "core.askPass=false", "core.gitProxy=false", "credential.helper=",
        "protocol.ext.allow=never", "protocol.file.allow=never", "protocol.http.allow=never",
        "protocol.https.allow=never", "protocol.git.allow=never", "protocol.ssh.allow=never",
    ) for arg in ("-c", pair)]


def _git_env() -> dict:
    """Allowlisted environment. GIT_ALLOW_PROTOCOL is an environment allowlist that repository config
    (`protocol.<name>.allow=always`) cannot override; empty means no transport, so no `ext::` program."""
    env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_PAGER="cat", GIT_ASKPASS="false", GIT_SSH_COMMAND="false", GIT_ALLOW_PROTOCOL="")
    return env  # GIT_EXTERNAL_DIFF and other GIT_* variables are not inherited


def git_commits(cwd: object, start: object, end: object) -> list[str]:
    """Up to 5 commit subjects between start and end (datetime or ISO text) from local git; [] on any error."""
    try:
        since, until = (v.isoformat() if isinstance(v, datetime) else v for v in (start, end))
        if not (isinstance(cwd, (str, Path)) and Path(cwd).is_dir() and isinstance(since, str) and isinstance(until, str)):
            return []
        done = subprocess.run(
            ["git", *_GIT_SAFE_CONFIG, "--no-pager", "-C", str(cwd), "log", "--all", "--no-show-signature", "--no-ext-diff",
             "--no-textconv", f"--since={since}", f"--until={until}", "--format=%s", "-n", "5"],
            capture_output=True, text=True, timeout=5, env=_git_env(), stdin=subprocess.DEVNULL)
        if done.returncode != 0:
            return []
        return [s for s in (sanitize(line, 100) for line in done.stdout.splitlines()) if s][:5]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return []


def _finish(raw: dict, limit: int, start: object, end: object) -> dict:
    out = _empty()
    title = sanitize(raw["title"], 200)
    out["title"], out["title_source"] = title, raw["title_source"] if title else None
    cwd = _meta_text(raw["cwd"], limit=4096)  # raw: only the local git lookup below uses it
    out["cwd"] = sanitize(cwd, 4096)
    out["branch"] = sanitize(_meta_text(raw["branch"], limit=256), 256)
    out["repository"] = sanitize(_repo_url(raw["repo"]), 512)
    texts = [t for t in raw["inputs"] if isinstance(t, str)]
    out["inputs"] = {"count": raw["count"], "first": sanitize(texts[0], 200) if texts else None,
                     "followups": [s for s in (sanitize(t, 100) for t in texts[1:6]) if s]}
    out["final"] = sanitize(raw["final"], limit)
    out["activity"] = dict(raw["act"] or out["activity"])
    if raw.get("sub_act") is not None:
        out["subagent_activity"] = dict(raw["sub_act"])
    if raw.get("tool_counts"):
        out["tool_counts"] = dict(raw["tool_counts"])
    if raw.get("plugins"):
        out["plugins"] = dict(raw["plugins"])
    if raw.get("skills"):
        out["skills"] = dict(raw["skills"])
    if raw.get("edits_with_lines"):
        out["edits_with_lines"] = raw["edits_with_lines"]
    if raw.get("failed_edits"):
        out["failed_edits"] = raw["failed_edits"]
    out["outcomes"]["prs"] = _prs(raw["cmds"], raw["final"])
    out["outcomes"]["commits"] = git_commits(cwd, raw["start"] or start, raw["end"] or end)
    return out


def _session_title_claude(sources: object, limit: int) -> tuple[str | None, str | None]:
    fallback_prompt: str | None = None
    for path in _first_file(sources):
        rows = _rows(path)
        titles = [r.get("customTitle") for r in rows if r.get("type") == "custom-title"
                  and isinstance(r.get("customTitle"), str) and r["customTitle"].strip()]
        if titles:
            got = sanitize(titles[-1], limit)
            if got:
                return got, "custom-title"
        generated = [r.get("aiTitle") for r in rows if r.get("type") == "ai-title"
                     and isinstance(r.get("aiTitle"), str) and r["aiTitle"].strip()]
        if generated:
            got = sanitize(generated[-1], limit)
            if got:
                return got, "ai-title"
        if fallback_prompt is None:
            for row in rows:
                if row.get("isSidechain") or not _is_genuine_user_row(row):
                    continue
                message = _mapping(row.get("message"))
                text = _strip_claude_wrappers(_blocks_text(message.get("content", row.get("content"))))
                got = sanitize(text, limit)
                if got:
                    fallback_prompt = got
                    break
    return (fallback_prompt, "first_prompt") if fallback_prompt else (None, None)


def _session_title_codex(sources: object, session: str, index: Path, limit: int) -> tuple[str | None, str | None]:
    title = sanitize(_codex_title(index, session), limit)
    if title:
        return title, "thread_name"
    for path in _first_file(sources):
        for row in _rows(path):
            payload = _mapping(row.get("payload"))
            row_type, event_type = row.get("type"), payload.get("type")
            if row_type == "session_meta":
                continue
            if _codex_genuine(row_type, event_type, payload):
                got = sanitize(_codex_prompt(_codex_text(row, payload)), limit)
                if got:
                    return got, "first_prompt"
    return None, None


def _session_title_opencode(sources: object, session: str, limit: int) -> tuple[str | None, str | None]:
    for path in _first_file(sources, parent_only=False):
        try:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        except (sqlite3.Error, OSError):
            continue
        try:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            ses = db.execute("SELECT title FROM session WHERE id=?", (session,)).fetchone()
            if ses is not None and isinstance(ses["title"], str) and ses["title"].strip():
                got = sanitize(ses["title"], limit)
                if got:
                    return got, "session.title"
            msgs = db.execute("SELECT id, data FROM message WHERE session_id=? ORDER BY time_created, id", (session,)).fetchall()
            for m in msgs:
                try:
                    data = _load(m["data"])
                except ValueError:
                    continue
                if data.get("role") != "user":
                    continue
                parts = db.execute("SELECT data FROM part WHERE message_id=? AND session_id=? ORDER BY time_created, id",
                                   (m["id"], session)).fetchall()
                texts = []
                for p in parts:
                    try:
                        pdata = _load(p["data"])
                    except ValueError:
                        continue
                    if pdata.get("type") == "text" and isinstance(pdata.get("text"), str) and not pdata.get("synthetic"):
                        texts.append(pdata["text"])
                got = sanitize("\n".join(texts), limit)
                if got:
                    return got, "first_prompt"
        except sqlite3.Error:
            continue
        finally:
            db.close()
    return None, None


def _session_title_pi(sources: object, limit: int) -> tuple[str | None, str | None]:
    for path in _first_file(sources):
        rows = _rows(path)
        names = [r.get("name") for r in rows if r.get("type") == "session_info"
                 and isinstance(r.get("name"), str) and r["name"].strip()]
        if names:
            got = sanitize(names[-1], limit)
            if got:
                return got, "session_info"
        for row in rows:
            if row.get("type", "message") == "message" and _mapping(row.get("message")).get("role") == "user":
                got = sanitize(_blocks_text(_mapping(row.get("message")).get("content")), limit)
                if got:
                    return got, "first_prompt"
    return None, None


def _session_title_antigravity(sources: object, session: str, limit: int) -> tuple[str | None, str | None]:
    db_path: Path | None = None
    transcript_path: Path | None = None
    for path in _first_file(sources):
        if path.suffix == ".db" and path.name != "conversation_summaries.db":
            cid, _ = _ag_db_identity(path)
            if cid == session:
                db_path = db_path or path
        elif path.name in ("transcript.jsonl", "transcript_full.jsonl"):
            cid = _ag_transcript_cid(path)
            if cid == session or cid is None:
                transcript_path = transcript_path or path
    if transcript_path is None and db_path is not None:
        transcript_path = _antigravity_transcript_for(db_path, session)
    if db_path is None and transcript_path is None:
        return None, None
    app_dir = _antigravity_app_dir(db_path or transcript_path)
    summaries = _antigravity_root_metadata(app_dir)
    summary = summaries.get(session) or (summaries.get(db_path.stem) if db_path else None) or {}
    if summary.get("title"):
        got = sanitize(summary["title"], limit)
        if got:
            return got, "summary"
    if transcript_path is not None:
        for row in _rows(transcript_path):
            if _ag_is_user_row(row):
                got = sanitize(_strip_antigravity_wrappers(_ag_user_content(row)), limit)
                if got:
                    return got, "first_prompt"
    return None, None


def session_title(harness: str, sources: object, session: object, limit: int = 200,
                  codex_index: str | Path | None = None) -> tuple[str | None, str | None]:
    """Best-effort sanitized `(title, title_source)` for a root session from local logs only.
    Order: explicit title (`custom-title` / `ai-title` / `thread_name` / `session.title` / `session_info` / `summary`)
    then sanitized first genuine user prompt (`first_prompt`). Never raises and never writes."""
    try:
        if not isinstance(session, str) or not session:
            return None, None
        if harness == "claude":
            return _session_title_claude(sources, limit)
        if harness == "codex":
            return _session_title_codex(sources, session, Path(codex_index) if codex_index else codex_session_index(), limit)
        if harness == "opencode":
            return _session_title_opencode(sources, session, limit)
        if harness == "pi":
            return _session_title_pi(sources, limit)
        if harness == "antigravity":
            return _session_title_antigravity(sources, session, limit)
    except _ERRORS:
        return None, None
    return None, None


def turn_context(harness: str, sources: object, session: object, turn_id: object, start: object = None,
                 end: object = None, limit: int = 400, codex_index: str | Path | None = None) -> dict:
    """Best-effort context of the parent turn `(harness, session, turn_id)`; unknown fields are None/empty."""
    try:
        if not isinstance(turn_id, str) or not turn_id or not isinstance(session, str):
            return _empty()
        if harness == "claude":
            raw = _claude(sources, session, turn_id)
        elif harness == "codex":
            raw = _codex(sources, session, turn_id, Path(codex_index) if codex_index else codex_session_index())
        elif harness == "opencode":
            raw = _opencode(sources, session, turn_id)
        elif harness == "pi":
            raw = _pi(sources, session, turn_id)
        elif harness == "antigravity":
            raw = _antigravity(sources, session, turn_id)
        else:
            raw = None
        return _finish(raw, limit, start, end) if raw else _empty()
    except _ERRORS:
        return _empty()
