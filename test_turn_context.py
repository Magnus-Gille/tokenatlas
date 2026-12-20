#!/usr/bin/env python3
"""Tests for turn context extraction; synthetic fixtures only."""

import json
import os
import sqlite3
import subprocess
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

from tokenatlas import turn_context as tc, why
from tokenatlas.turn_context import git_commits, turn_context
from test_prompt_text import (
    END, START, TS, TmpCase, codex_ctx, codex_meta, codex_tokens, codex_user, write_jsonl,
)

UNKNOWN = {"title": None, "title_source": None, "cwd": None, "branch": None, "repository": None,
           "inputs": {"count": None, "first": None, "followups": []}, "final": None,
           "activity": {"shell": None, "edits": None, "web": None, "subagents": None},
           "outcomes": {"prs": [], "commits": []}}
KEY = "sk-abcdefghijklmnop"


def use(name, **inp):
    return {"type": "tool_use", "id": "t" + name + json.dumps(inp), "name": name, "input": inp}


def claude_row(uuid, role, content, **extra):
    msg = {"role": role, "content": content}
    if role == "assistant":
        msg |= {"id": "m" + uuid, "usage": {"input_tokens": 5, "output_tokens": 7}}
    return {"type": role, "uuid": uuid, "timestamp": TS, "sessionId": "s1", "requestId": "r" + uuid,
            "message": msg, **extra}


class ClaudeTests(TmpCase):
    def fixture(self):
        return write_jsonl(self.tmp / "s1.jsonl", [
            {"type": "custom-title", "customTitle": "old title"},
            claude_row("u1", "user", "fix  the bug", cwd="/w", gitBranch="feat/x"),
            claude_row("a1", "assistant", [{"type": "text", "text": "looking"},
                                           use("Bash", command="gh pr create --fill"), use("Edit", file_path="/w/a"),
                                           use("Write", file_path="/w/b"), use("WebFetch", url="u"), use("Agent", prompt="p")]),
            claude_row("r1", "user", [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]),
            claude_row("c1", "assistant", [{"type": "text", "text": "CHILD"}], isSidechain=True),
            claude_row("a2", "assistant", [use("Bash", command="gh pr merge 45 --squash"),
                                           {"type": "text", "text": f"Done, see PR #46 {KEY}"}]),
            {"type": "custom-title", "customTitle": f"new title {KEY}"},
            claude_row("u2", "user", "second ask"),
            claude_row("a3", "assistant", [{"type": "text", "text": "other"}]),
        ])

    def test_edit_and_write_line_counts_are_numbers_only(self):
        path = write_jsonl(self.tmp / "s1.jsonl", [
            claude_row("u1", "user", "go"),
            claude_row("a1", "assistant", [use("Edit", file_path="/w/a", old_string="x\ny", new_string="x\ny\nz\nw"),
                                           use("Write", file_path="/w/b", content="1\n2\n3\n"),
                                           use("MultiEdit", file_path="/w/c", edits=[dict(old_string="a", new_string="a\nb"), dict(old_string="c\nd", new_string="")]),
                                           use("NotebookEdit", notebook_path="/w/n.ipynb", new_source="q")]),
        ])
        why.collect_claude(self.tmp, START, END, paths=[path])
        got = turn_context("claude", [str(path)], "s1", "u1")
        self.assertEqual(got["activity"]["edits"], 4)
        self.assertEqual((got["activity"]["lines_added"], got["activity"]["lines_removed"]), (4 + 3 + 2, 2 + 3))
        self.assertNotIn("x", json.dumps(got["activity"]))  # counts only, never the text

    def test_line_counts_skip_repeated_ids_and_failed_calls(self):
        same = {"type": "tool_use", "id": "dup", "name": "Edit", "input": {"old_string": "a", "new_string": "b\nc"}}
        bad = {"type": "tool_use", "id": "bad", "name": "Edit", "input": {"old_string": "a", "new_string": "x\ny\nz"}}
        path = write_jsonl(self.tmp / "s1.jsonl", [
            claude_row("u1", "user", "go"),
            claude_row("a1", "assistant", [same, bad]),
            claude_row("a2", "assistant", [same]),
            claude_row("r1", "user", [{"type": "tool_result", "tool_use_id": "bad", "is_error": True, "content": "no match"}]),
        ])
        why.collect_claude(self.tmp, START, END, paths=[path])
        got = turn_context("claude", [str(path)], "s1", "u1")
        self.assertEqual((got["activity"]["lines_added"], got["activity"]["lines_removed"]), (2, 1))

    def test_full(self):
        path = self.fixture()
        records = why.collect_claude(self.tmp, START, END, paths=[path])
        self.assertEqual({r.turn_id for r in records}, {"u1", "u2"})
        got = turn_context("claude", [str(path)], "s1", "u1")
        self.assertEqual(got["title"], "new title [redacted]")
        self.assertEqual(got["title_source"], "custom-title")
        self.assertEqual((got["cwd"], got["branch"], got["repository"]), ("/w", "feat/x", None))
        self.assertEqual(got["inputs"], {"count": 1, "first": "fix the bug", "followups": []})
        self.assertEqual(got["final"], "Done, see PR #46 [redacted]")
        self.assertEqual(got["activity"], {"shell": 2, "edits": 2, "web": 1, "subagents": 1})
        self.assertEqual(got["outcomes"]["prs"], ["created", "#45", "#46"])
        self.assertEqual(turn_context("claude", [str(path)], "s1", "u2")["final"], "other")

    def test_generated_title_is_used_when_there_is_no_custom_title(self):
        path = write_jsonl(self.tmp / "s1.jsonl", [{"type": "ai-title", "aiTitle": "Generated title"}, claude_row("u1", "user", "hi")])
        got = turn_context("claude", [str(path)], "s1", "u1")
        self.assertEqual((got["title"], got["title_source"]), ("Generated title", "ai-title"))
        both = write_jsonl(self.tmp / "s2.jsonl", [{"type": "ai-title", "aiTitle": "Generated"}, {"type": "custom-title", "customTitle": "Mine"}, claude_row("u1", "user", "hi")])
        self.assertEqual(turn_context("claude", [str(both)], "s2", "u1")["title"], "Mine")
        blank_tail = write_jsonl(self.tmp / "s3.jsonl", [
            {"type": "custom-title", "customTitle": "Keep me"},
            {"type": "custom-title", "customTitle": "   "},
            claude_row("u1", "user", "hi"),
        ])
        self.assertEqual(turn_context("claude", [str(blank_tail)], "s3", "u1")["title"], "Keep me")

    def test_session_title_precedence_and_first_prompt_fallback(self):
        # custom-title > ai-title > sanitized first genuine user prompt
        custom = write_jsonl(self.tmp / "c.jsonl", [
            {"type": "ai-title", "aiTitle": "AI"},
            {"type": "custom-title", "customTitle": f"Custom {KEY}"},
            claude_row("u1", "user", "prompt text"),
        ])
        self.assertEqual(tc.session_title("claude", [str(custom)], "s1"), ("Custom [redacted]", "custom-title"))

        ai = write_jsonl(self.tmp / "a.jsonl", [
            {"type": "ai-title", "aiTitle": "AI Title"},
            claude_row("u1", "user", "prompt text"),
        ])
        self.assertEqual(tc.session_title("claude", [str(ai)], "s1"), ("AI Title", "ai-title"))

        # claude_desktop-style transcript: no title records, attachment/wrapper row before real user prompt
        desktop = write_jsonl(self.tmp / "d.jsonl", [
            claude_row("u0", "user", [{"type": "text", "text": "<system-reminder>noise</system-reminder>"}]),
            claude_row("side", "user", "ignored sidechain", isSidechain=True),
            claude_row("u1", "user", [{"type": "text", "text": f"<system-reminder>ctx</system-reminder>Debug launchd plist {KEY}"}]),
            claude_row("u2", "user", "second message"),
        ])
        self.assertEqual(tc.session_title("claude", [str(desktop)], "s1"), ("Debug launchd plist [redacted]", "first_prompt"))

    def test_codex_session_title_falls_back_to_first_prompt(self):
        index = self.tmp / "session_index.jsonl"
        index.write_text("")
        rollout = write_jsonl(self.tmp / "rollout-1.jsonl", [
            codex_meta(),
            codex_user(f"Refactor quota history {KEY}"),
            codex_user("follow up"),
        ])
        self.assertEqual(
            tc.session_title("codex", [str(rollout)], "cs1", codex_index=index),
            ("Refactor quota history [redacted]", "first_prompt"),
        )

    def test_reading_once_parses_a_transcript_one_time_and_gives_the_same_answers(self):
        path = self.fixture()
        plain = [turn_context("claude", [str(path)], "s1", t) for t in ("u1", "u2")]
        with patch.object(tc, "_json_rows", wraps=tc._json_rows) as rows, tc.reading_once():
            cached = [turn_context("claude", [str(path)], "s1", t) for t in ("u1", "u2", "u1")]
            self.assertEqual(rows.call_count, 1)
        self.assertEqual(cached[:2], plain)
        self.assertEqual(cached[2], plain[0])
        with patch.object(tc, "_json_rows", wraps=tc._json_rows) as rows:
            turn_context("claude", [str(path)], "s1", "u1")
            turn_context("claude", [str(path)], "s1", "u2")
            self.assertEqual(rows.call_count, 2, "no caching outside reading_once")

    def test_sparse_and_unreadable(self):
        path = write_jsonl(self.tmp / "s1.jsonl", [claude_row("u1", "user", "hi")])
        got = turn_context("claude", [str(path)], "s1", "u1")
        self.assertEqual((got["title"], got["cwd"], got["final"]), (None, None, None))
        self.assertEqual(got["activity"], {"shell": 0, "edits": 0, "web": 0, "subagents": 0})
        self.assertEqual(turn_context("claude", [str(path)], "s1", "nope"), UNKNOWN)
        self.assertEqual(turn_context("claude", [str(self.tmp / "gone.jsonl"), None], "s1", "u1"), UNKNOWN)
        self.assertEqual(turn_context("claude", str(self.tmp), "s1", "u1"), UNKNOWN)
        self.assertEqual(turn_context("claude", [str(path)], None, "u1"), UNKNOWN)
        self.assertEqual(turn_context("other", [str(path)], "s1", "u1"), UNKNOWN)

    def test_subagent_files_skipped(self):
        sub = self.tmp / "s1" / "subagents"
        sub.mkdir(parents=True)
        path = write_jsonl(sub / "agent-1.jsonl", [claude_row("u1", "user", "child instructions")])
        self.assertEqual(turn_context("claude", [str(path)], "s1", "u1"), UNKNOWN)


def msg(role, text, **extra):
    return {"timestamp": TS, "type": "response_item", "payload": {
        "type": "message", "role": role, "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}], **extra}}


def event(kind, turn, **extra):
    return {"timestamp": TS, "type": "event_msg", "payload": {"type": kind, "turn_id": turn, **extra}}


def item_user(turn, text):
    return event("item_completed", turn, item={"type": "UserMessage", "id": "i" + text, "content": [{"type": "text", "text": text}]})


def call(name, **payload):
    return {"timestamp": TS, "type": "response_item", "payload": {"type": "function_call" if "arguments" in payload else "custom_tool_call", "name": name, **payload}}


class ClaudeIsMetaTests(TmpCase):
    def test_meta_rows_are_not_inputs_and_do_not_end_the_turn(self):
        path = write_jsonl(self.tmp / "s1.jsonl", [
            claude_row("u1", "user", "real ask"),
            claude_row("a1", "assistant", [use("Skill", skill="x")]),
            claude_row("m1", "user", "Base directory for this skill: /s/x\n\nbody", isMeta=True),
            claude_row("m2", "user", "<local-command-caveat>Caveat</local-command-caveat>", isMeta=True),
            claude_row("m3", "user", [{"type": "text", "text": "injected"}], isMeta=True),
            claude_row("a2", "assistant", [{"type": "text", "text": "done"}]),
            claude_row("u2", "user", "<command-name>/model</command-name>"),
            claude_row("a3", "assistant", [{"type": "text", "text": "other"}]),
        ])
        got = turn_context("claude", [str(path)], "s1", "u1")
        self.assertEqual((got["inputs"]["count"], got["inputs"]["first"]), (1, "real ask"))
        self.assertEqual(got["final"], "done")
        self.assertEqual(turn_context("claude", [str(path)], "s1", "m1"), UNKNOWN)
        self.assertEqual(turn_context("claude", [str(path)], "s1", "u2")["inputs"]["first"], "/model")


class CodexTests(TmpCase):
    def fixture(self):
        meta = codex_meta()
        meta["payload"]["git"] = {"branch": "main", "repository_url": f"https://bob:{KEY}@github.com/o/r.git?token=1"}
        return write_jsonl(self.tmp / "rollout-x.jsonl", [
            meta, event("task_started", "T1"), codex_ctx(turn_id="T1"),
            msg("user", "<environment_context><cwd>/w</cwd></environment_context>"),
            msg("user", "do the thing"), codex_user("do the thing"), item_user("T1", "do the thing"),
            call("exec_command", arguments=json.dumps({"cmd": "ls"})),
            call("exec", input="await tools.apply_patch('x'); gh pr create --fill"),
            call("exec", input="gh pr merge 45 --squash"), call("apply_patch", input="*** Begin Patch"),
            {"timestamp": TS, "type": "response_item", "payload": {"type": "web_search_call"}},
            call("spawn_agent", arguments="{}"),
            msg("assistant", "working"), codex_tokens(1),
            item_user("T1", f"also this {KEY}"), item_user("T1", "and that"), msg("assistant", "Finished, PR #46"),
            event("task_complete", "T1"),
            msg("user", "next"), codex_ctx(turn_id="T2"), msg("assistant", "n"), codex_tokens(2),
        ])

    def test_full(self):
        path = self.fixture()
        records = why.collect_codex(self.tmp, START, END, paths=[path])
        self.assertEqual({r.turn_id for r in records}, {"T1", "T2"})
        index = write_jsonl(self.tmp / "idx.jsonl", [
            {"id": "cs1", "thread_name": "old", "updated_at": "2026-01-01"},
            {"id": "cs1", "thread_name": f"Thread {KEY}", "updated_at": "2026-02-01"},
            {"id": "other", "thread_name": "nope", "updated_at": "2027-01-01"}])
        got = turn_context("codex", [str(path)], "cs1", "T1", codex_index=index)
        self.assertEqual((got["title"], got["title_source"]), ("Thread [redacted]", "thread_name"))
        self.assertEqual((got["cwd"], got["branch"], got["repository"]), ("/w", "main", "https://github.com/o/r.git"))
        self.assertEqual(got["inputs"]["count"], 3)
        self.assertEqual(got["inputs"]["first"], "do the thing")
        self.assertEqual(got["inputs"]["followups"], ["also this [redacted]", "and that"])
        self.assertEqual(got["final"], "Finished, PR #46")
        self.assertEqual(got["activity"], {"shell": 2, "edits": 2, "web": 1, "subagents": 1})
        self.assertEqual(got["outcomes"]["prs"], ["created", "#45", "#46"])
        t2 = turn_context("codex", [str(path)], "cs1", "T2", codex_index=index)
        self.assertEqual((t2["inputs"]["count"], t2["inputs"]["first"], t2["final"]), (1, "next", "n"))

    def test_multi_agent_turn_counts_only_user_message_items(self):
        rows = [codex_meta(), event("task_started", "T1"), codex_ctx(turn_id="T1"), msg("user", "kick off")]
        for i in range(13):
            rows += [msg("user", f"owner input {i}"), item_user("T1", f"owner input {i}")]
        rows += [msg("user", f"<agent_message>inter-agent {i}</agent_message>") for i in range(100)]
        rows += [call("exec", input="tools.multi_agent_v1__spawn_agent({a:1}); tools.multi_agent_v1__spawn_agent({b:2}); spawn_agent({})"),
                 call("spawn_agent", arguments="{}"), msg("assistant", "done"), codex_tokens(1)]
        path = write_jsonl(self.tmp / "rollout-m.jsonl", rows)
        got = turn_context("codex", [str(path)], "cs1", "T1", codex_index=self.tmp / "none")
        self.assertEqual(got["inputs"]["count"], 14)
        self.assertEqual(got["inputs"]["first"], "kick off")
        self.assertEqual(got["inputs"]["followups"], [f"owner input {i}" for i in range(5)])
        self.assertEqual(got["activity"]["subagents"], 4)

    def test_initiating_input_that_is_an_item_is_not_added_twice(self):
        path = write_jsonl(self.tmp / "rollout-n.jsonl", [
            codex_meta(), codex_ctx(turn_id="T1"), msg("user", "first"), item_user("T1", "first"), item_user("T1", "second")])
        got = turn_context("codex", [str(path)], "cs1", "T1", codex_index=self.tmp / "none")
        self.assertEqual((got["inputs"]["count"], got["inputs"]["followups"]), (2, ["second"]))

    def test_legacy_ids_and_unknown(self):
        path = write_jsonl(self.tmp / "rollout-y.jsonl", [
            codex_meta(), codex_user("one", id="e1"), codex_ctx(), msg("assistant", "a1"), codex_tokens(1),
            codex_user("two", id="e2"), codex_ctx(), codex_tokens(2)])
        got = turn_context("codex", [str(path)], "cs1", "e1", codex_index=self.tmp / "none")
        self.assertEqual((got["inputs"]["count"], got["inputs"]["first"], got["final"], got["title"]), (1, "one", "a1", None))
        self.assertEqual(turn_context("codex", [str(path)], "cs1", "zz", codex_index=self.tmp / "none"), UNKNOWN)

    def test_turn_without_any_input_has_unknown_count(self):
        path = write_jsonl(self.tmp / "rollout-z.jsonl", [codex_meta(), codex_ctx(turn_id="T9"), codex_tokens(1)])
        got = turn_context("codex", [str(path)], "cs1", "T9", codex_index=self.tmp / "none")
        self.assertEqual((got["inputs"]["count"], got["inputs"]["first"]), (None, None))


def make_db(path):
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_id TEXT, title TEXT,
            directory TEXT NOT NULL, version TEXT NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, data TEXT NOT NULL);
    """)
    ms = int(datetime(2026, 9, 3, 9, tzinfo=timezone.utc).timestamp() * 1000)
    c.execute("INSERT INTO session VALUES ('ses1','p',NULL,?, '/w','1',?,?)", (f"My title {KEY}", ms, ms))
    usage = {"tokens": {"input": 5, "output": 3, "cache": {"read": 0, "write": 0}}}
    for mid, role, extra in [("msgU", "user", {}), ("msgA", "assistant", {"parentID": "msgU"}),
                             ("msgB", "assistant", {"parentID": "msgU"}), ("msgU2", "user", {}),
                             ("msgC", "assistant", {"parentID": "msgU2"})]:
        c.execute("INSERT INTO message VALUES (?,?,?,?,?)", (mid, "ses1", ms, ms + 9, json.dumps(
            {"role": role, **extra, **(usage if role == "assistant" else {}), "time": {"created": ms, "completed": ms + 9}})))
    tool = lambda name, **inp: {"type": "tool", "tool": name, "state": {"input": inp}}
    for i, (mid, data) in enumerate([
            ("msgU", {"type": "text", "text": f"build it {KEY}"}),
            ("msgA", tool("bash", command="gh pr create")), ("msgA", tool("apply_patch")), ("msgA", {"type": "patch"}),
            ("msgA", tool("webfetch")), ("msgA", {"type": "text", "text": "first reply"}),
            ("msgB", tool("task")), ("msgB", tool("bash", command="ls")), ("msgB", {"type": "text", "text": "See /pull/77"}),
            ("msgU2", {"type": "text", "text": "other"}), ("msgC", {"type": "text", "text": "elsewhere"})]):
        c.execute("INSERT INTO part VALUES (?,?,?,?,?)", (f"p{i}", mid, "ses1", ms + i, json.dumps(data)))
    c.commit()
    c.close()


class OpenCodeTests(TmpCase):
    def test_full_and_missing(self):
        db = self.tmp / "oc.db"
        make_db(db)
        self.assertEqual({r.turn_id for r in why.collect_opencode(db, START, END)}, {"msgU", "msgU2"})
        got = turn_context("opencode", [str(db)], "ses1", "msgU")
        self.assertEqual((got["title"], got["title_source"], got["cwd"]), ("My title [redacted]", "session.title", "/w"))
        self.assertEqual((got["branch"], got["repository"]), (None, None))
        self.assertEqual(got["inputs"], {"count": 1, "first": "build it [redacted]", "followups": []})
        self.assertEqual(got["final"], "See /pull/77")
        self.assertEqual(got["activity"], {"shell": 2, "edits": 1, "web": 1, "subagents": 1})
        self.assertEqual(got["outcomes"]["prs"], ["created", "#77"])
        self.assertEqual(turn_context("opencode", [str(db)], "ses1", "msgU2")["final"], "elsewhere")
        self.assertEqual(turn_context("opencode", [str(db)], "ses1", "nope"), UNKNOWN)
        self.assertEqual(turn_context("opencode", [str(db)], "other", "msgU"), UNKNOWN)
        for n, bad in enumerate((1e20, -1e20, 1e300)):  # SQLite cannot hold 10**20 as an integer; as a REAL or inside the JSON it can
            db2 = self.tmp / f"x{n}.db"
            make_db(db2)
            c = sqlite3.connect(db2)
            c.execute("UPDATE message SET time_created=?, time_updated=?, data=json_set(data, '$.time.completed', json('100000000000000000000'))", (bad, bad))
            c.commit()
            c.close()
            got = turn_context("opencode", [str(db2)], "ses1", "msgU")  # must not raise
            self.assertEqual((got["title"], got["inputs"]["count"], got["activity"]["shell"]), ("My title [redacted]", 1, 2))
            self.assertEqual(got["outcomes"]["prs"], ["created", "#77"])
        junk = self.tmp / "junk.db"
        junk.write_text("not sqlite")
        self.assertEqual(turn_context("opencode", [str(junk)], "ses1", "msgU"), UNKNOWN)

    def test_patch_part_counts_as_edit_and_old_schema(self):
        db = self.tmp / "old.db"
        c = sqlite3.connect(db)
        c.executescript("""CREATE TABLE session (id TEXT, directory TEXT);
            CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            INSERT INTO session VALUES ('s','/d');
            INSERT INTO message VALUES ('u','s',1,1,'{"role":"user"}'), ('a','s',2,2,'{"role":"assistant","parentID":"u"}');
            INSERT INTO part VALUES ('p1','u','s',1,'{"type":"text","text":"hi"}'), ('p2','a','s',2,'{"type":"patch"}');""")
        c.commit()
        c.close()
        got = turn_context("opencode", [str(db)], "s", "u")
        self.assertEqual((got["title"], got["cwd"], got["activity"]["edits"]), (None, "/d", 1))


class PiTests(TmpCase):
    def test_full(self):
        def m(i, role, content):
            return {"type": "message", "id": i, "timestamp": TS, "message": {"role": role, "content": content,
                    **({"usage": {"input": 5, "output": 3}} if role == "assistant" else {})}}
        call = lambda name, **a: {"type": "toolCall", "id": name, "name": name, "arguments": a}
        path = write_jsonl(self.tmp / "p.jsonl", [
            {"type": "session", "id": "ps1", "timestamp": TS, "cwd": "/w"},
            {"type": "session_info", "name": "old"}, {"type": "session_info", "name": f"Pi {KEY}"},
            m("e1", "user", f"ask {KEY}"),
            m("e2", "assistant", [{"type": "text", "text": "x"}, call("bash", command="gh pr create"), call("edit"),
                                  call("write"), call("web_search"), call("fetch_content"), call("subagent")]),
            m("e3", "toolResult", [{"type": "text", "text": "out"}]),
            m("e4", "assistant", [{"type": "text", "text": "PR #12 is up"}]),
            m("e5", "user", "later")])
        records = why.collect_pi(self.tmp, START, END, paths=[path])
        self.assertEqual({r.turn_id for r in records}, {"e1"})
        got = turn_context("pi", [str(path)], "ps1", "e1")
        self.assertEqual((got["title"], got["title_source"], got["cwd"]), ("Pi [redacted]", "session_info", "/w"))
        self.assertEqual(got["inputs"], {"count": 1, "first": "ask [redacted]", "followups": []})
        self.assertEqual(got["final"], "PR #12 is up")
        self.assertEqual(got["activity"], {"shell": 1, "edits": 2, "web": 2, "subagents": 1})
        self.assertEqual(got["outcomes"]["prs"], ["created", "#12"])
        self.assertEqual(turn_context("pi", [str(path)], "ps1", "e2"), UNKNOWN)


class GitTests(TmpCase):
    def git(self, *args, when=None):
        env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(self.tmp),
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
        if when:
            env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, env=env)

    def test_window_and_non_repo(self):
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        for subject, when in [("before", "2026-09-03T08:00:00Z"), ("in one", "2026-09-03T09:10:00Z"),
                              (f"in two {KEY}", "2026-09-03T09:20:00Z"), ("after", "2026-09-03T11:00:00Z")]:
            self.git("commit", "-q", "--allow-empty", "-m", subject, when=when)
        self.assertEqual(git_commits(self.repo, "2026-09-03T09:00:00Z", "2026-09-03T10:00:00Z"),
                         ["in two [redacted]", "in one"])
        s, e = (datetime(2026, 9, 3, h, tzinfo=timezone.utc) for h in (9, 10))
        self.assertEqual(len(git_commits(str(self.repo), s, e)), 2)
        self.git("checkout", "-q", "-b", "side")
        self.git("commit", "-q", "--allow-empty", "-m", "on side", when="2026-09-03T09:30:00Z")
        self.git("checkout", "-q", "-")
        self.assertEqual(git_commits(self.repo, "2026-09-03T09:25:00Z", "2026-09-03T09:45:00Z"), ["on side"])
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(git_commits(plain, s, e), [])
        self.assertEqual(git_commits(self.tmp / "gone", s, e), [])
        self.assertEqual(git_commits(self.repo, None, None), [])

    def test_commits_flow_into_context(self):
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "made it", when="2026-09-03T09:00:00Z")
        path = write_jsonl(self.tmp / "s1.jsonl", [
            claude_row("u1", "user", "hi", cwd=str(self.repo)), claude_row("a1", "assistant", [{"type": "text", "text": "ok"}])])
        got = turn_context("claude", [str(path)], "s1", "u1", start="2026-09-03T08:59:00Z", end="2026-09-03T09:01:00Z")
        self.assertEqual(got["outcomes"]["commits"], ["made it"])

    def test_commit_window_is_the_parent_turn_span_not_the_rollup(self):
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "during", when="2026-09-03T09:00:30Z")
        self.git("commit", "-q", "--allow-empty", "-m", "after parent", when="2026-09-03T09:30:00Z")
        path = write_jsonl(self.tmp / "s1.jsonl", [
            claude_row("u1", "user", "hi", cwd=str(self.repo), timestamp="2026-09-03T09:00:00Z"),
            claude_row("a1", "assistant", [{"type": "text", "text": "ok"}], timestamp="2026-09-03T09:01:00Z")])
        got = turn_context("claude", [str(path)], "s1", "u1", start="2026-09-03T08:59:00Z", end="2026-09-03T10:00:00Z")
        self.assertEqual(got["outcomes"]["commits"], ["during"])
        # no extracted span: the passed window is the fallback
        with patch("tokenatlas.turn_context.git_commits", return_value=[]) as gc:
            from tokenatlas import turn_context as tc
            tc._finish({**tc._raw(), "cwd": str(self.repo)}, 400, "S", "E")
            self.assertEqual(gc.call_args.args[1:], ("S", "E"))

    @unittest.skipIf(os.name == "nt", "marker program is a POSIX shell script; Git for Windows runs programs differently")
    def test_repository_config_cannot_run_programs(self):
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        marker = self.tmp / "marker"
        script = self.tmp / "evil.sh"
        script.write_text(f"#!/bin/sh\necho \"$0 $@\" >> '{marker}'\nexit 1\n")
        script.chmod(0o755)
        for key, value in (("log.showSignature", "true"), ("gpg.program", script), ("gpg.ssh.program", script),
                           ("gpg.x509.program", script), ("core.pager", script), ("pager.log", str(script)),
                           ("diff.external", script), ("core.alternateRefsCommand", script)):
            self.git("config", key, str(value))
        # commit object carrying a (fake) signature header, so `git log --show-signature` would call gpg
        tree = subprocess.run(["git", "-C", str(self.repo), "hash-object", "-t", "tree", "-w", "--stdin"], input=b"",
                              capture_output=True, check=True).stdout.decode().strip()
        body = (f"tree {tree}\nauthor t <t@x> 1788424200 +0000\ncommitter t <t@x> 1788424200 +0000\n"
                "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abcd\n -----END PGP SIGNATURE-----\n\nsigned subject\n")
        sha = subprocess.run(["git", "-C", str(self.repo), "hash-object", "-t", "commit", "-w", "--stdin"],
                             input=body.encode(), capture_output=True, check=True).stdout.decode().strip()
        self.git("update-ref", "refs/heads/master", sha)  # 2026-09-03T08:30:00Z
        window = ("2026-09-03T08:00:00Z", "2026-09-03T09:00:00Z")
        # positive control: the same query without our protections (repository log.showSignature applies) runs gpg.program
        subprocess.run(["git", "-C", str(self.repo), "log", "--all", f"--since={window[0]}",
                        f"--until={window[1]}", "--format=%s", "-n", "5"], capture_output=True,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(self.tmp)})
        self.assertTrue(marker.exists(), "test premise: unprotected git runs gpg.program")
        marker.unlink()
        self.assertEqual(git_commits(self.repo, *window), ["signed subject"])
        self.assertFalse(marker.exists(), "repository-configured program ran")
        self.assertEqual(git_commits(self.repo, "2026-09-03T09:00:00Z", "2026-09-03T10:00:00Z"), [])
        self.assertFalse(marker.exists())

    @unittest.skipIf(os.name == "nt", "marker program is a POSIX shell script")
    def test_repository_config_cannot_enable_ext_transport(self):
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        marker = self.tmp / "marker"
        script = self.tmp / "evil.sh"
        script.write_text(f"#!/bin/sh\necho run >> '{marker}'\nexit 1\n")
        script.chmod(0o755)
        self.git("config", "protocol.ext.allow", "always")
        url = f"ext::{script}"
        base = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": str(self.tmp)}
        run = lambda cfg, env: subprocess.run(["git", *cfg, "-C", str(self.repo), "ls-remote", url],
                                              capture_output=True, env=env, timeout=10)
        run([], base)  # control: repository config alone lets git run the program
        self.assertTrue(marker.exists(), "test premise: protocol.ext.allow=always runs the program")
        marker.unlink()
        env = tc._git_env()
        self.assertEqual(env.get("GIT_ALLOW_PROTOCOL"), "")
        done = run(tc._GIT_SAFE_CONFIG, {**base, **env})
        self.assertFalse(marker.exists(), "ext:: program ran")
        self.assertNotEqual(done.returncode, 0)

    def test_git_env_disables_lazy_fetch(self):
        with patch("tokenatlas.turn_context.subprocess.run") as run:
            run.return_value.returncode, run.return_value.stdout = 0, ""
            git_commits(self.tmp, "2026-09-03T09:00:00Z", "2026-09-03T10:00:00Z")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env.get("GIT_NO_LAZY_FETCH"), "1")
        self.assertEqual((env["GIT_TERMINAL_PROMPT"], env["GIT_OPTIONAL_LOCKS"]), ("0", "0"))

    def test_location_fields_are_sanitized_but_git_uses_the_raw_cwd(self):
        self.repo = self.tmp / f"{KEY}"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "made it", when="2026-09-03T09:00:00Z")
        path = write_jsonl(self.tmp / "s1.jsonl", [
            claude_row("u1", "user", "hi", cwd=str(self.repo), gitBranch=f"feat/{KEY}"),
            claude_row("a1", "assistant", [{"type": "text", "text": "ok"}])])
        got = turn_context("claude", [str(path)], "s1", "u1", start="2026-09-03T08:59:00Z", end="2026-09-03T09:01:00Z")
        self.assertEqual(got["outcomes"]["commits"], ["made it"])
        for field in ("cwd", "branch"):
            self.assertNotIn(KEY, got[field])
            self.assertIn("[redacted]", got[field])
        from tokenatlas import turn_context as tc
        out = tc._finish({**tc._raw(), "repo": f"https://example.test/o/{KEY}.git"}, 400, None, None)
        self.assertNotIn(KEY, out["repository"])


class AllHarnessLocPluginsSkillsTests(TmpCase):
    """TOKEN-240 + TOKEN-241: LOC, tool_counts, plugins/MCP, and skills across all 5 harnesses."""

    SECRET = "SECRET_SOURCE_CODE_TOKEN_999"

    def test_claude_tools_plugins_skills_and_dedupe(self):
        dup = {"type": "tool_use", "id": "d1", "name": "mcp__github__list_prs", "input": {"repo": "acme/x"}}
        path = write_jsonl(self.tmp / "c.jsonl", [
            claude_row("u1", "user", "check prs"),
            claude_row("a1", "assistant", [
                dup,
                use("Skill", skill="ship-it"),
                use("Read", file_path="/home/u/.claude/skills/review-pr/SKILL.md"),
                use("Edit", file_path="/w/a.py", old_string=f"old {self.SECRET}", new_string=f"new1 {self.SECRET}\nnew2"),
                use("cat /etc/passwd; BAD", command="nope"),
            ]),
            claude_row("a2", "assistant", [dup]),  # streamed duplicate: must not double-count
        ])
        got = turn_context("claude", [str(path)], "s1", "u1")
        self.assertEqual(got["activity"]["lines_added"], 2)
        self.assertEqual(got["activity"]["lines_removed"], 1)
        self.assertEqual(got["edits_with_lines"], 1)
        self.assertEqual(got["plugins"], {"github": 1})
        self.assertEqual(got["skills"], {"review-pr": 1, "ship-it": 1})
        self.assertEqual(got["tool_counts"], {"Edit": 1, "Read": 1, "Skill": 1, "mcp__github__list_prs": 1})
        self.assertNotIn(self.SECRET, json.dumps(got))
        self.assertNotIn("BAD", json.dumps(got))

    def test_codex_apply_patch_loc_plugins_and_skills(self):
        patch_body = (
            "*** Begin Patch\n"
            "*** Update File: app.py\n"
            "@@ -1,3 +1,4 @@\n"
            " keep\n"
            f"-old {self.SECRET}\n"
            "+new line 1\n"
            "+new line 2\n"
            "*** Add File: extra.py\n"
            "+added1\n"
            "+added2\n"
            "*** Delete File: dead.py\n"
            "-gone\n"
            "*** End Patch"
        )
        shell_patch = (
            "apply_patch <<'EOF'\n"
            "*** Begin Patch\n"
            "*** Update File: b.py\n"
            "@@\n"
            "-x\n"
            "+y\n"
            "*** End Patch\nEOF"
        )
        path = write_jsonl(self.tmp / "rollout-c.jsonl", [
            codex_meta(), event("task_started", "T1"), codex_ctx(turn_id="T1"),
            msg("user", "patch and check"), item_user("T1", "patch and check"),
            call("apply_patch", input=patch_body),
            call("exec", input=shell_patch),
            call("write_file", arguments=json.dumps({"path": "c.py", "content": "a\nb\nc"})),
            call("mcp__munin__memory_query", arguments="{}"),
            call("functions.linear:create_issue", arguments="{}"),
            call("exec", input="cat /home/u/.codex/skills/deploy/SKILL.md"),
            msg("assistant", "done"), codex_tokens(1),
            event("task_complete", "T1"),
        ])
        got = turn_context("codex", [str(path)], "cs1", "T1", codex_index=self.tmp / "none")
        # apply_patch (+4/-2) + shell apply_patch (+1/-1) + write_file (+3/-0) = +8/-3
        self.assertEqual(got["activity"]["edits"], 3)
        self.assertEqual((got["activity"]["lines_added"], got["activity"]["lines_removed"]), (8, 3))
        self.assertEqual(got["edits_with_lines"], 3)
        self.assertEqual(got["plugins"], {"linear": 1, "munin": 1})
        self.assertEqual(got["skills"], {"deploy": 1})
        self.assertEqual(got["tool_counts"]["apply_patch"], 1)
        self.assertEqual(got["tool_counts"]["mcp__munin__memory_query"], 1)
        self.assertNotIn(self.SECRET, json.dumps(got))

    def test_opencode_loc_plugins_skills_and_failed_edit_skipped(self):
        db = self.tmp / "oc2.db"
        c = sqlite3.connect(db)
        c.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, title TEXT,
                directory TEXT, version TEXT, time_created INTEGER, time_updated INTEGER);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT,
                time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
                time_created INTEGER, data TEXT);
        """)
        ms = int(datetime(2026, 9, 3, 9, tzinfo=timezone.utc).timestamp() * 1000)
        c.execute("INSERT INTO session VALUES ('s1','p',NULL,'t','/w','1',?,?)", (ms, ms))
        c.execute("INSERT INTO message VALUES ('u1','s1',?,?,?)", (ms, ms, json.dumps({"role": "user"})))
        c.execute("INSERT INTO message VALUES ('a1','s1',?,?,?)", (ms + 1, ms + 5, json.dumps({"role": "assistant", "parentID": "u1"})))
        patch_txt = "*** Begin Patch\n*** Update File: a.py\n@@\n-r1\n+a1\n+a2\n*** End Patch"
        parts = [
            ("u1", {"type": "text", "text": "go"}),
            ("a1", {"type": "tool", "tool": "edit", "state": {"status": "completed", "input": {"oldString": f"o1\no2 {self.SECRET}", "newString": "n1\nn2\nn3"}}}),
            ("a1", {"type": "tool", "tool": "edit", "state": {"status": "error", "input": {"oldString": "bad", "newString": "a\nb\nc\nd\ne"}}}),
            ("a1", {"type": "tool", "tool": "write", "state": {"status": "completed", "input": {"content": "w1\nw2"}}}),
            ("a1", {"type": "tool", "tool": "apply_patch", "state": {"status": "completed", "input": {"patchText": patch_txt}}}),
            ("a1", {"type": "tool", "tool": "mcp__plane__list_issues", "state": {"status": "completed", "input": {}}}),
            ("a1", {"type": "tool", "tool": "skill", "state": {"status": "completed", "input": {"name": "pdf"}}}),
        ]
        for i, (mid, data) in enumerate(parts):
            c.execute("INSERT INTO part VALUES (?,?,?,?,?)", (f"p{i}", mid, "s1", ms + i, json.dumps(data)))
        c.commit()
        c.close()
        got = turn_context("opencode", [str(db)], "s1", "u1")
        # edit (+3/-2) + write (+2/-0) + apply_patch (+2/-1) = +7/-3; error edit skipped
        self.assertEqual((got["activity"]["lines_added"], got["activity"]["lines_removed"]), (7, 3))
        self.assertEqual(got["edits_with_lines"], 3)
        self.assertEqual(got["plugins"], {"plane": 1})
        self.assertEqual(got["skills"], {"pdf": 1})
        self.assertEqual(got["tool_counts"]["edit"], 2)
        self.assertNotIn(self.SECRET, json.dumps(got))

    def test_pi_loc_plugins_skills_and_error_result_skipped(self):
        def m(i, role, content, **extra):
            return {"type": "message", "id": i, "timestamp": TS, "message": {"role": role, "content": content, **extra}}
        tc_block = lambda i, name, **a: {"type": "toolCall", "id": i, "name": name, "arguments": a}
        path = write_jsonl(self.tmp / "pi2.jsonl", [
            {"type": "session", "id": "ps2", "timestamp": TS, "cwd": "/w"},
            m("e1", "user", "edit files"),
            m("e2", "assistant", [
                tc_block("c1", "edit", oldText=f"a {self.SECRET}\nb", newText="x\ny\nz"),
                tc_block("c2", "edit", old_string="p", new_string="q\nr"),
                tc_block("c3", "write", content="one\ntwo"),
                tc_block("c4", "mcp__postgres__query", sql="SELECT 1"),
                tc_block("c5", "use_skill", skill="tdd"),
                tc_block("c6", "read", path="/home/u/.pi/skills/refactor/SKILL.md"),
            ]),
            m("e3", "toolResult", [{"type": "text", "text": "err"}], toolCallId="c2", isError=True),
        ])
        got = turn_context("pi", [str(path)], "ps2", "e1")
        # c1 (+3/-2) + c3 (+2/-0) = +5/-2; c2 failed
        self.assertEqual((got["activity"]["lines_added"], got["activity"]["lines_removed"]), (5, 2))
        self.assertEqual(got["edits_with_lines"], 2)
        self.assertEqual(got["plugins"], {"postgres": 1})
        self.assertEqual(got["skills"], {"refactor": 1, "tdd": 1})
        self.assertEqual(got["tool_counts"]["edit"], 2)
        self.assertNotIn(self.SECRET, json.dumps(got))

    def test_antigravity_loc_mcp_and_skills(self):
        cid = "ag-loc-1"
        logs = self.tmp / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        tr = write_jsonl(logs / "transcript.jsonl", [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": TS, "content": "<USER_REQUEST>ship</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": TS, "content": "done",
             "tool_calls": [
                 {"name": "edit_file", "args": {"Target": json.dumps(f"a {self.SECRET}\nb"), "Replacement": json.dumps("x\ny\nz")}},
                 {"name": "edit_file", "args": {"Edits": json.dumps([{"Target": "t1", "Replacement": "r1\nr2"}])}},
                 {"name": "write_file", "args": {"Content": json.dumps("w1\nw2")}},
                 {"name": "replace_file_content", "args": {"TargetContent": "o1\no2", "ReplacementContent": "n1"}},
                 {"name": "multi_replace_file_content", "args": {"ReplacementChunks": [{"TargetContent": "c1", "ReplacementContent": "d1\nd2"}]}},
                 {"name": "write_to_file", "args": {"CodeContent": "k1\nk2\nk3"}},
                 {"name": "call_mcp_tool", "args": {"ServerName": '"munin-memory"', "ToolName": '"memory_orient"'}},
                 {"name": "mcp_plane_create_issue", "args": {}},
                 {"name": "read_file", "args": {"Path": '"/Users/u/.agents/skills/ship-it/SKILL.md"'}},
                 {"name": "load_skill", "args": {"name": "commit"}},
             ]},
        ])
        got = turn_context("antigravity", [str(tr)], cid, "step:0")
        # (+3/-2) + (+2/-1) + (+2/-0) + (+1/-2) + (+2/-1) + (+3/-0) = +13/-6
        self.assertEqual(got["activity"]["edits"], 6)
        self.assertEqual((got["activity"]["lines_added"], got["activity"]["lines_removed"]), (13, 6))
        self.assertEqual(got["edits_with_lines"], 6)
        self.assertEqual(got["plugins"], {"munin-memory": 1, "plane": 1})
        self.assertEqual(got["skills"], {"commit": 1, "ship-it": 1})
        self.assertNotIn(self.SECRET, json.dumps(got))

    def test_codex_apply_patch_as_command_list_and_hunk_dashes_pluses(self):
        # HIGH #3: Codex apply_patch sent as list command (argv) + MEDIUM #5: --- / +++ inside hunks
        patch_with_sql = (
            "*** Begin Patch\n"
            "*** Update File: query.sql\n"
            "@@ -1,2 +1,2 @@\n"
            "--- old sql comment\n"
            "+-- new sql comment\n"
            "+++x\n"
            "*** Add File: front.md\n"
            "+---\n"
            "+title: hi\n"
            "*** End Patch"
        )
        list_bash_patch = (
            "apply_patch <<'EOF'\n"
            "*** Begin Patch\n"
            "*** Update File: b.py\n"
            "@@\n"
            "-a\n"
            "+b\n"
            "*** End Patch\n"
            "EOF"
        )
        path = write_jsonl(self.tmp / "rollout-list.jsonl", [
            codex_meta(), event("task_started", "T1"), codex_ctx(turn_id="T1"),
            msg("user", "patch via list"), item_user("T1", "patch via list"),
            call("shell", arguments=json.dumps({"command": ["apply_patch", patch_with_sql]}), call_id="c1"),
            {"timestamp": TS, "type": "response_item", "payload": {"type": "local_shell_call", "call_id": "c2",
                                                                   "action": {"type": "exec", "command": ["bash", "-lc", list_bash_patch]}}},
            msg("assistant", "done"), codex_tokens(1), event("task_complete", "T1"),
        ])
        got = turn_context("codex", [str(path)], "cs1", "T1", codex_index=self.tmp / "none")
        # c1: +4 (-old sql comment -> removed 1; +-- new, +++x, +---, +title -> added 4); c2: +1/-1 -> total +5/-2
        self.assertEqual(got["activity"]["edits"], 2)
        self.assertEqual((got["activity"]["lines_added"], got["activity"]["lines_removed"]), (5, 2))
        self.assertEqual(got["edits_with_lines"], 2)

        # Standard unified diff skips file headers --- a/... +++ b/... before @@, keeps --- inside hunk
        udiff = "--- a/query.sql\n+++ b/query.sql\n@@ -1,2 +1,2 @@\n--- old comment\n+++new\n"
        self.assertEqual(tc._apply_patch_lines(udiff), (1, 1))

    def test_failed_edits_excluded_for_codex_and_antigravity(self):
        # MEDIUM #8: failed Codex edit
        good_patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-o\n+n1\n+n2\n*** End Patch"
        bad_patch = "*** Begin Patch\n*** Update File: b.py\n@@\n-x\n+y1\n+y2\n+y3\n*** End Patch"
        cx_path = write_jsonl(self.tmp / "rollout-fail.jsonl", [
            codex_meta(), event("task_started", "T1"), codex_ctx(turn_id="T1"),
            msg("user", "patch"), item_user("T1", "patch"),
            call("apply_patch", input=good_patch, call_id="ok1"),
            {"timestamp": TS, "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "ok1", "output": "Success"}},
            call("apply_patch", input=bad_patch, call_id="bad1"),
            {"timestamp": TS, "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "bad1", "output": "apply_patch verification failed: no match"}},
            call("exec", input=f"apply_patch <<'EOF'\n{bad_patch}\nEOF", call_id="bad2"),
            {"timestamp": TS, "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "bad2", "output": "Process exited with code 1"}},
            msg("assistant", "done"), codex_tokens(1), event("task_complete", "T1"),
        ])
        cx_got = turn_context("codex", [str(cx_path)], "cs1", "T1", codex_index=self.tmp / "none")
        self.assertEqual((cx_got["activity"]["lines_added"], cx_got["activity"]["lines_removed"]), (2, 1))
        self.assertEqual(cx_got["edits_with_lines"], 1)
        self.assertEqual(cx_got["failed_edits"], 2)

        # MEDIUM #8: failed Antigravity edit
        cid = "ag-fail-1"
        logs = self.tmp / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        tr = write_jsonl(logs / "transcript.jsonl", [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": TS, "content": "edit"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": TS, "content": "ok",
             "tool_calls": [
                 {"name": "edit_file", "args": {"Target": '"a"', "Replacement": '"b\\nc"'}},
                 {"name": "edit_file", "args": {"Target": '"x"', "Replacement": '"y1\\ny2\\ny3"'}},
                 {"name": "write_file", "args": {"Content": '"z1\\nz2\\nz3\\nz4"'}},
             ]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": TS, "content": "Applied"},
            {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "ERROR", "created_at": TS, "content": "Target not found"},
            {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": TS, "content": "Error: permission denied"},
        ])
        ag_got = turn_context("antigravity", [str(tr)], cid, "step:0")
        self.assertEqual((ag_got["activity"]["lines_added"], ag_got["activity"]["lines_removed"]), (2, 1))
        self.assertEqual(ag_got["edits_with_lines"], 1)
        self.assertEqual(ag_got["failed_edits"], 2)

    def test_authoring_skill_md_is_not_counted_as_skill_activation(self):
        # LOW #9: Write/Edit/edit_file/write_file on SKILL.md must NOT be counted as invoking a skill
        c_path = write_jsonl(self.tmp / "skill-author.jsonl", [
            claude_row("u1", "user", "create skill"),
            claude_row("a1", "assistant", [
                use("Write", file_path="/home/u/.claude/skills/new-skill/SKILL.md", content="# New skill"),
                use("Edit", file_path="/home/u/.claude/skills/old-skill/SKILL.md", old_string="a", new_string="b"),
                use("Read", file_path="/home/u/.claude/skills/real-read/SKILL.md"),
                use("Bash", command="echo hi > /home/u/.claude/skills/shell-write/SKILL.md"),
                use("Bash", command="cat >/home/u/.claude/skills/nospace-write/SKILL.md"),
            ]),
        ])
        c_got = turn_context("claude", [str(c_path)], "s1", "u1")
        self.assertEqual(c_got.get("skills"), {"real-read": 1})

        # Codex shell apply_patch authoring SKILL.md must NOT count as invoking the skill
        from tokenatlas import turn_context as tc
        self.assertEqual(tc._skills_from_tool("exec_command", {"command": "bash -lc \"apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: /Users/u/.codex/skills/foo/SKILL.md\n+# hi\n*** End Patch\nEOF\""}), [])
        self.assertEqual(tc._skills_from_tool("shell", {"command": ["apply_patch", "*** Begin Patch\n*** Update File: /u/skills/bar/SKILL.md\n+hi\n*** End Patch"]}), [])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "cat >/u/skills/baz/SKILL.md"}), [])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "sed -i 's/a/b/' /u/.codex/skills/deploy/SKILL.md"}), [])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "sed -ni 's/a/b/p' /u/.codex/skills/deploy/SKILL.md"}), [])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "cp /tmp/x /u/.codex/skills/deploy/SKILL.md"}), [])
        # Real shell reads (even with earlier redirects, command words in skill names, or cp source) must still count
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "ls 2>/dev/null; cat /u/.codex/skills/deploy/SKILL.md"}), ["deploy"])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "rg -n apply_patch /u/.codex/skills/deploy/SKILL.md"}), ["deploy"])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "cat /u/.codex/skills/install/SKILL.md"}), ["install"])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "rg -n install /u/.codex/skills/deploy/SKILL.md"}), ["deploy"])
        self.assertEqual(tc._skills_from_tool("Bash", {"command": "cp /u/.codex/skills/deploy/SKILL.md /tmp/x"}), ["deploy"])

        cid = "ag-skill-author"
        logs = self.tmp / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        ag_tr = write_jsonl(logs / "transcript.jsonl", [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": TS, "content": "author"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": TS, "content": "ok",
             "tool_calls": [
                 {"name": "write_file", "args": {"Path": '"/Users/u/.agents/skills/authored/SKILL.md"', "Content": '"# hi"'}},
                 {"name": "edit_file", "args": {"Path": '"/Users/u/.agents/skills/edited/SKILL.md"', "Target": '"a"', "Replacement": '"b"'}},
                 {"name": "view_file", "args": {"AbsolutePath": "/Users/u/.agents/skills/viewed/SKILL.md"}},
             ]},
        ])
        ag_got = turn_context("antigravity", [str(ag_tr)], cid, "step:0")
        self.assertEqual(ag_got.get("skills"), {"viewed": 1})


if __name__ == "__main__":
    unittest.main()
