#!/usr/bin/env python3
"""Tests for tool, plugin/MCP, skill, and LOC activity aggregation (TOKEN-240, TOKEN-241)."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tokenatlas import activity, pricing, prompts, turn_context as tc
from test_prompt_text import codex_ctx, codex_meta, codex_tokens, write_jsonl
from test_turn_context import call, claude_row, event, item_user, msg, use

PRICES = pricing.load_prices()
SECRET_CODE = "TOP_SECRET_SOURCE_LINE_7788"
SECRET_PROMPT = "TOP_SECRET_USER_PROMPT_4455"


def make_rec(
    rid: str,
    harness: str,
    provider: str,
    model: str,
    session: str,
    turn_id: str,
    ts: str,
    sources: list[str],
    *,
    fresh: int = 1000,
    read: int = 2000,
    write: int = 0,
    out: int = 200,
    thread_kind: str = "main",
    id_synthetic: bool = False,
    complete: bool = True,
) -> dict:
    return {
        "id": rid,
        "ts": ts,
        "harness": harness,
        "provider": provider,
        "model": model,
        "session": session,
        "agent": "main",
        "effort": "high",
        "tariff": None,
        "project_label": "app",
        "project_id": "/w/app",
        "complete": complete,
        "thread_kind": thread_kind,
        "parent_session": None,
        "turn_id": turn_id,
        "turn_confidence": "observed",
        "origin": harness,
        "machine": "m1",
        "id_synthetic": id_synthetic,
        "warnings": [],
        "sources": sources,
        "tokens": {
            "fresh_input": fresh,
            "cache_read": read,
            "cache_write": write,
            "output": out,
            "reasoning": 0,
        },
        "raw_usage": {},
        "accounting_basis": "request_top_level",
        "confidence": {},
    }


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()

    def _build_all_five_harnesses(self):
        ts_day1 = "2026-09-03T10:00:00Z"  # Thursday
        ts_day2 = "2026-09-04T14:00:00Z"  # Friday (same ISO week: 2026-08-31)
        ts_week2 = "2026-09-08T09:00:00Z"  # Tuesday next week (ISO week: 2026-09-07)

        # 1. Claude (day 1)
        claude_path = write_jsonl(self.tmp / "claude.jsonl", [
            claude_row("cu1", "user", f"{SECRET_PROMPT} claude", timestamp=ts_day1),
            claude_row("ca1", "assistant", [
                use("Edit", file_path="/w/a.py", old_string=f"old {SECRET_CODE}", new_string="n1\nn2\nn3"),
                use("Write", file_path="/w/b.py", content="w1\nw2"),
                use("NotebookEdit", notebook_path="/w/n.ipynb", new_source="nb"),  # no line count -> partial
                use("mcp__github__list_prs", repo="acme/app"),
                use("Skill", skill="ship-it"),
            ], timestamp=ts_day1),
        ])

        # 2. Codex (day 1)
        patch_txt = (
            "*** Begin Patch\n"
            "*** Update File: main.py\n"
            "@@ -1,2 +1,4 @@\n"
            f"-old {SECRET_CODE}\n"
            "+line1\n"
            "+line2\n"
            "+line3\n"
            "*** End Patch"
        )
        codex_path = write_jsonl(self.tmp / "rollout-1.jsonl", [
            codex_meta(),
            {**event("task_started", "T1"), "timestamp": ts_day1},
            {**codex_ctx(turn_id="T1"), "timestamp": ts_day1},
            {**msg("user", f"{SECRET_PROMPT} codex"), "timestamp": ts_day1},
            {**item_user("T1", f"{SECRET_PROMPT} codex"), "timestamp": ts_day1},
            {**call("apply_patch", input=patch_txt), "timestamp": ts_day1},
            {**call("mcp__github__create_pr", arguments="{}"), "timestamp": ts_day1},
            {**call("functions.linear:list_issues", arguments="{}"), "timestamp": ts_day1},
            {**call("exec", input="cat /home/u/.codex/skills/ship-it/SKILL.md"), "timestamp": ts_day1},
            {**msg("assistant", "done"), "timestamp": ts_day1},
            {**codex_tokens(1), "timestamp": ts_day1},
            {**event("task_complete", "T1"), "timestamp": ts_day1},
        ])

        # 3. OpenCode (day 2)
        oc_path = self.tmp / "opencode.db"
        con = sqlite3.connect(oc_path)
        con.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, title TEXT,
                directory TEXT, version TEXT, time_created INTEGER, time_updated INTEGER);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT,
                time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
                time_created INTEGER, data TEXT);
        """)
        ms = int(datetime.fromisoformat(ts_day2.replace("Z", "+00:00")).timestamp() * 1000)
        con.execute("INSERT INTO session VALUES ('ocs1','p',NULL,'oc','/w','1',?,?)", (ms, ms))
        con.execute("INSERT INTO message VALUES ('ou1','ocs1',?,?,?)", (ms, ms, json.dumps({"role": "user"})))
        con.execute("INSERT INTO message VALUES ('oa1','ocs1',?,?,?)", (ms + 1, ms + 5, json.dumps({"role": "assistant", "parentID": "ou1"})))
        for i, (mid, data) in enumerate([
            ("ou1", {"type": "text", "text": f"{SECRET_PROMPT} opencode"}),
            ("oa1", {"type": "tool", "tool": "edit", "state": {"status": "completed", "input": {"oldString": "x", "newString": "y\nz"}}}),
            ("oa1", {"type": "tool", "tool": "skill", "state": {"status": "completed", "input": {"name": "pdf"}}}),
            ("oa1", {"type": "tool", "tool": "mcp__plane__get_issue", "state": {"status": "completed", "input": {}}}),
        ]):
            con.execute("INSERT INTO part VALUES (?,?,?,?,?)", (f"p{i}", mid, "ocs1", ms + i, json.dumps(data)))
        con.commit()
        con.close()

        # 4. Pi (day 2)
        pi_path = write_jsonl(self.tmp / "pi.jsonl", [
            {"type": "session", "id": "pis1", "timestamp": ts_day2, "cwd": "/w"},
            {"type": "message", "id": "pu1", "timestamp": ts_day2, "message": {"role": "user", "content": f"{SECRET_PROMPT} pi"}},
            {"type": "message", "id": "pa1", "timestamp": ts_day2, "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "pt1", "name": "write", "arguments": {"content": f"p1 {SECRET_CODE}\np2\np3\np4"}},
                {"type": "toolCall", "id": "pt2", "name": "use_skill", "arguments": {"skill": "tdd"}},
            ]}},
        ])

        # 5. Antigravity (week 2)
        ag_cid = "ag-sess-1"
        ag_logs = self.tmp / "antigravity" / "brain" / ag_cid / ".system_generated" / "logs"
        ag_logs.mkdir(parents=True)
        ag_path = write_jsonl(ag_logs / "transcript.jsonl", [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": ts_week2,
             "content": f"<USER_REQUEST>{SECRET_PROMPT} antigravity</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": ts_week2, "content": "ok",
             "tool_calls": [
                 {"name": "edit_file", "args": {"Target": '"old1"', "Replacement": '"new1\\nnew2"'}},
                 {"name": "call_mcp_tool", "args": {"ServerName": '"munin-memory"', "ToolName": '"memory_orient"'}},
                 {"name": "read_file", "args": {"Path": '"/Users/u/.agents/skills/ship-it/SKILL.md"'}},
             ]},
        ])

        records = [
            make_rec("r1", "claude", "anthropic", "claude-sonnet-5", "s1", "cu1", ts_day1, [str(claude_path)], fresh=4000, read=6000, out=500),
            make_rec("r2", "codex", "openai", "gpt-5.1-codex-max", "cs1", "T1", ts_day1, [str(codex_path)], fresh=2000, read=3000, out=400),
            make_rec("r3", "opencode", "anthropic", "claude-sonnet-5", "ocs1", "ou1", ts_day2, [str(oc_path)], fresh=1000, read=1000, out=200),
            make_rec("r4", "pi", "anthropic", "claude-sonnet-5", "pis1", "pu1", ts_day2, [str(pi_path)], fresh=1500, read=500, out=300),
            make_rec("r5", "antigravity", "google", "gemini-4-neon", ag_cid, "step:0", ts_week2, [str(ag_path)], fresh=3000, read=7000, out=600),
        ]
        local = frozenset(str(p) for p in (claude_path, codex_path, oc_path, pi_path, ag_path))
        return records, local

    def test_all_five_harnesses_totals_entities_loc_buckets_and_no_leaks(self):
        records, local = self._build_all_five_harnesses()
        assigned = prompts.assign_prompts(records)
        view = activity.build_activity(records, assigned, PRICES, local=local, by="day", tz=timezone.utc)

        # Required top-level schema
        self.assertEqual(set(view), {
            "by", "timezone", "coverage", "totals", "tools", "plugins", "skills",
            "loc_by_harness", "buckets", "notes",
        })
        self.assertEqual((view["by"], view["timezone"]), ("day", "UTC"))
        self.assertEqual(view["coverage"], {"turns_read": 5, "turns_sampled": 5, "turns_total": 5, "unreadable_turns": 0})

        tot = view["totals"]
        # LOC: claude (+5/-1) + codex (+3/-1) + opencode (+2/-1) + pi (+4/-0) + antigravity (+2/-1) = +16/-4, net +12
        self.assertEqual((tot["lines_added"], tot["lines_removed"], tot["net_lines"]), (16, 4, 12))
        self.assertEqual(tot["edits"], 7)  # claude 3 + codex 1 + opencode 1 + pi 1 + ag 1
        self.assertEqual(tot["edits_with_lines"], 6)  # claude NotebookEdit lacks lines
        self.assertTrue(tot["lines_partial"])
        self.assertEqual(tot["plugin_calls"], 5)  # github x2, linear x1, plane x1, munin-memory x1
        self.assertEqual(tot["skill_calls"], 5)   # ship-it x3, pdf x1, tdd x1
        self.assertGreater(tot["attributed_tokens"], 0)
        self.assertGreater(tot["attributed_cost"], 0)
        self.assertTrue(tot["cost_complete"])
        self.assertAlmostEqual(tot["tokens_per_loc"], tot["attributed_tokens"] / 20.0)
        self.assertAlmostEqual(tot["cost_per_loc"], tot["attributed_cost"] / 20.0)

        # Plugins cross-harness aggregation
        plugins_by_name = {p["name"]: p for p in view["plugins"]}
        self.assertEqual(plugins_by_name["github"]["calls"], 2)
        self.assertEqual(plugins_by_name["github"]["turns"], 2)
        self.assertEqual(plugins_by_name["github"]["harnesses"], ["claude", "codex"])
        self.assertEqual(plugins_by_name["munin-memory"]["harnesses"], ["antigravity"])
        self.assertEqual(plugins_by_name["plane"]["harnesses"], ["opencode"])
        self.assertEqual(plugins_by_name["linear"]["harnesses"], ["codex"])

        # Skills cross-harness aggregation
        skills_by_name = {s["name"]: s for s in view["skills"]}
        self.assertEqual(skills_by_name["ship-it"]["calls"], 3)
        self.assertEqual(skills_by_name["ship-it"]["harnesses"], ["antigravity", "claude", "codex"])
        self.assertEqual(skills_by_name["pdf"]["harnesses"], ["opencode"])
        self.assertEqual(skills_by_name["tdd"]["harnesses"], ["pi"])

        # LOC by harness covers all 5 harnesses
        loc_by_h = {h["harness"]: h for h in view["loc_by_harness"]}
        self.assertEqual(set(loc_by_h), {"claude", "codex", "opencode", "pi", "antigravity"})
        self.assertTrue(loc_by_h["claude"]["lines_partial"])
        self.assertFalse(loc_by_h["codex"]["lines_partial"])
        self.assertEqual((loc_by_h["antigravity"]["lines_added"], loc_by_h["antigravity"]["lines_removed"]), (2, 1))

        # Day buckets
        self.assertEqual([b["bucket"] for b in view["buckets"]], ["2026-09-03", "2026-09-04", "2026-09-08"])
        b1 = view["buckets"][0]
        self.assertEqual((b1["lines_added"], b1["lines_removed"], b1["net_lines"]), (8, 2, 6))
        self.assertEqual(b1["plugins"], {"github": 2, "linear": 1})
        self.assertEqual(b1["skills"], {"ship-it": 2})

        # Week buckets combine Thu 2026-09-03 + Fri 2026-09-04 into Monday 2026-08-31
        weekly = activity.build_activity(records, assigned, PRICES, local=local, by="week", tz=timezone.utc)
        self.assertEqual([b["bucket"] for b in weekly["buckets"]], ["2026-08-31", "2026-09-07"])
        self.assertEqual(weekly["buckets"][0]["lines_added"], 14)

        # Privacy: zero source code, prompt text, or local file paths in JSON or rendered text
        blob = json.dumps(view)
        rendered = "\n".join(activity.render_activity_text(view))
        for leak in (SECRET_CODE, SECRET_PROMPT, str(self.tmp)):
            self.assertNotIn(leak, blob)
            self.assertNotIn(leak, rendered)
        self.assertIn("Plugins / MCP", rendered)
        self.assertIn("Skills", rendered)
        self.assertIn("Lines of Code by Harness", rendered)
        self.assertIn("github", rendered)
        self.assertIn("ship-it", rendered)

    def test_missing_local_logs_sampling_unpriced_and_synthetic_rows(self):
        records, local = self._build_all_five_harnesses()
        # Add an unpriced turn with no local log, plus a synthetic duplicate that must be ignored
        records.append(make_rec("r6", "claude", "anthropic", "mystery-unpriced", "s_gone", "u_gone",
                                "2026-09-05T10:00:00Z", [str(self.tmp / "missing.jsonl")], fresh=50000, read=0, out=100))
        records.append(make_rec("r_syn", "claude", "anthropic", "claude-sonnet-5", "s1", "cu1",
                                "2026-09-03T10:00:00Z", [next(iter(local))], fresh=999999, id_synthetic=True))
        assigned = prompts.assign_prompts(records)

        # Empty local -> 0 readable turns, never raises, honest notes
        empty = activity.build_activity(records, assigned, PRICES, local=frozenset(), tz=timezone.utc)
        self.assertEqual(empty["coverage"]["turns_read"], 0)
        self.assertEqual(empty["coverage"]["turns_total"], 6)
        self.assertEqual(empty["coverage"]["unreadable_turns"], 6)
        self.assertIsNone(empty["totals"]["attributed_cost"])
        self.assertIsNone(empty["totals"]["tokens_per_loc"])
        self.assertIn("No readable local turn logs", "\n".join(activity.render_activity_text(empty)))

        # max_turns=2 picks the 2 largest turns (r6 = 50,100 unreadable + r5 = 10,600 antigravity readable)
        sampled = activity.build_activity(records, assigned, PRICES, local=local, max_turns=2, tz=timezone.utc)
        self.assertEqual(sampled["coverage"], {"turns_read": 1, "turns_sampled": 2, "turns_total": 6, "unreadable_turns": 1})
        self.assertEqual(sampled["totals"]["attributed_tokens"], 10600)
        self.assertTrue(any("Sampled the 2 largest of 6" in n for n in sampled["notes"]))

        # Unpriced readable turn sets cost=None and cost_complete=False
        p = write_jsonl(self.tmp / "unp.jsonl", [
            claude_row("uu1", "user", "hi", timestamp="2026-09-05T12:00:00Z"),
            claude_row("ua1", "assistant", [use("Bash", command="ls")], timestamp="2026-09-05T12:00:01Z"),
        ])
        u_recs = [make_rec("ru1", "claude", "anthropic", "mystery-model", "su1", "uu1",
                           "2026-09-05T12:00:00Z", [str(p)], fresh=500, read=0, out=50)]
        u_view = activity.build_activity(u_recs, prompts.assign_prompts(u_recs), PRICES, local=frozenset([str(p)]), tz=timezone.utc)
        self.assertIsNone(u_view["totals"]["attributed_cost"])
        self.assertFalse(u_view["totals"]["cost_complete"])
        self.assertIsNone(u_view["totals"]["tokens_per_loc"])
        self.assertIsNone(u_view["totals"]["cost_per_loc"])

    def test_memo_avoids_rereading_and_invalid_args_raise(self):
        records, local = self._build_all_five_harnesses()
        assigned = prompts.assign_prompts(records)
        memo = {}
        with patch.object(tc, "turn_context", wraps=tc.turn_context) as spy:
            first = activity.build_activity(records, assigned, PRICES, local=local, memo=memo, tz=timezone.utc)
            self.assertEqual(spy.call_count, 5)
            second = activity.build_activity(records, assigned, PRICES, local=local, memo=memo, tz=timezone.utc)
            self.assertEqual(spy.call_count, 5)
        self.assertEqual(first, second)

        with self.assertRaises(ValueError):
            activity.build_activity(records, assigned, PRICES, by="month")
        with self.assertRaises(ValueError):
            activity.build_activity(records, assigned, PRICES, max_turns=-1)

    def test_tokens_per_loc_uses_only_edit_turns_and_failed_edits_not_partial(self):
        # LOW #11 & #12: read-only turns must NOT inflate tokens_per_loc / cost_per_loc,
        # and a failed Claude edit must NOT flip lines_partial=True when all succeeded edits have line counts.
        ts1 = "2026-09-03T10:00:00Z"
        ts2 = "2026-09-03T11:00:00Z"
        p_edit = write_jsonl(self.tmp / "edit_turn.jsonl", [
            claude_row("u_edit", "user", "fix bug", timestamp=ts1),
            claude_row("a_edit", "assistant", [
                {"type": "tool_use", "id": "ok_e", "name": "Edit", "input": {"file_path": "/w/a.py", "old_string": "a", "new_string": "b\nc\nd"}},
                {"type": "tool_use", "id": "bad_e", "name": "Edit", "input": {"file_path": "/w/a.py", "old_string": "nope", "new_string": "x\ny"}},
            ], timestamp=ts1),
            claude_row("r_edit", "user", [{"type": "tool_result", "tool_use_id": "bad_e", "is_error": True, "content": "not found"}], timestamp=ts1),
        ])
        p_read = write_jsonl(self.tmp / "read_turn.jsonl", [
            claude_row("u_read", "user", "explain code", timestamp=ts2),
            claude_row("a_read", "assistant", [use("Read", file_path="/w/a.py")], timestamp=ts2),
        ])
        recs = [
            make_rec("re1", "claude", "anthropic", "claude-sonnet-5", "s_e", "u_edit", ts1, [str(p_edit)], fresh=1000, read=1000, out=0),  # 2000 tokens, +3/-1 = 4 LOC
            make_rec("rr1", "claude", "anthropic", "claude-sonnet-5", "s_r", "u_read", ts2, [str(p_read)], fresh=50000, read=50000, out=0),  # 100000 tokens, 0 LOC
        ]
        view = activity.build_activity(recs, prompts.assign_prompts(recs), PRICES,
                                       local=frozenset([str(p_edit), str(p_read)]), tz=timezone.utc)
        tot = view["totals"]
        self.assertEqual((tot["lines_added"], tot["lines_removed"]), (3, 1))
        self.assertEqual(tot["edits"], 2)
        self.assertEqual(tot["edits_with_lines"], 1)
        self.assertLessEqual(tot["edits_with_lines"], tot["edits"])
        self.assertFalse(tot["lines_partial"], "failed edit must not flip lines_partial when all succeeded edits have line counts")
        # attributed_tokens covers both turns (102,000), while tokens_per_loc uses ONLY the edit turn (2,000 / 4 = 500)
        self.assertEqual(tot["attributed_tokens"], 102000)
        self.assertAlmostEqual(tot["tokens_per_loc"], 2000 / 4.0)
        self.assertAlmostEqual(view["loc_by_harness"][0]["tokens_per_loc"], 2000 / 4.0)
        self.assertFalse(view["loc_by_harness"][0]["lines_partial"])


if __name__ == "__main__":
    unittest.main()
