"""Comprehensive tests for Antigravity support (App, CLI, IDE, Web, SDK)."""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tokenatlas import (
    __main__ as cli,
    overhead,
    pricing,
    prompt_text,
    report,
    resume,
    sessions,
    turn_context,
    usage_profiles,
    why,
)
from tokenatlas.history import History

ROOT = Path(__file__).resolve().parent
START = datetime(1970, 1, 1, tzinfo=timezone.utc)
END = datetime(9999, 1, 1, tzinfo=timezone.utc)

settled_sources = patch.object(History, "_now_ns", new=lambda: 1 << 62)


# ---------------------------------------------------------------------------
# Minimal protobuf wire-format encoders for synthetic Antigravity SQLite DBs
# ---------------------------------------------------------------------------

def _pb_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_tag(field_num: int, wire_type: int) -> bytes:
    return _pb_varint((field_num << 3) | wire_type)


def _pb_int(field_num: int, value: int) -> bytes:
    return _pb_tag(field_num, 0) + _pb_varint(value)


def _pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _pb_tag(field_num, 2) + _pb_varint(len(payload)) + payload


def _pb_text(field_num: int, text: str) -> bytes:
    return _pb_bytes(field_num, text.encode("utf-8"))


def _pb_packed(field_num: int, values: list[int]) -> bytes:
    return _pb_bytes(field_num, b"".join(_pb_varint(v) for v in values))


def _pb_ts(iso: str) -> bytes:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    secs = int(dt.timestamp())
    nanos = dt.microsecond * 1000
    parts = [_pb_int(1, secs)]
    if nanos:
        parts.append(_pb_int(2, nanos))
    return b"".join(parts)


def _pb_usage(
    *,
    model_enum: int | None = None,
    fresh_input: int | None = None,
    output: int | None = None,
    cache_read: int | None = None,
    reasoning: int | None = None,
    non_reasoning_output: int | None = None,
    response_id: str | None = None,
) -> bytes:
    parts: list[bytes] = []
    if model_enum is not None:
        parts.append(_pb_int(1, model_enum))
    if fresh_input is not None:
        parts.append(_pb_int(2, fresh_input))
    if output is not None:
        parts.append(_pb_int(3, output))
    if cache_read is not None:
        parts.append(_pb_int(5, cache_read))
    if reasoning is not None:
        parts.append(_pb_int(9, reasoning))
    if non_reasoning_output is not None:
        parts.append(_pb_int(10, non_reasoning_output))
    if response_id is not None:
        parts.append(_pb_text(11, response_id))
    return b"".join(parts)


def _pb_gen_msg(
    *,
    model_enum: int | None = None,
    usage: bytes | None = None,
    raw_model: str | None = None,
    display_model: str | None = None,
    kv: dict[str, str] | None = None,
    errors: list[str] | None = None,
) -> bytes:
    parts: list[bytes] = []
    if model_enum is not None:
        parts.append(_pb_int(3, model_enum))
    if usage is not None:
        parts.append(_pb_bytes(4, usage))
    for err in errors or ():
        parts.append(_pb_bytes(17, _pb_text(3, err)))
    if raw_model is not None:
        parts.append(_pb_text(19, raw_model))
    for k, v in (kv or {}).items():
        parts.append(_pb_bytes(20, _pb_text(1, k) + _pb_text(2, v)))
    if display_model is not None:
        parts.append(_pb_text(21, display_model))
    return b"".join(parts)


def _pb_gen_metadata(
    gen_msgs: list[bytes],
    *,
    step_indices: list[int] | None = None,
    packed_steps: bool = True,
    exec_id: str | None = None,
) -> bytes:
    parts: list[bytes] = [_pb_bytes(1, m) for m in gen_msgs]
    if step_indices:
        if packed_steps:
            parts.append(_pb_packed(2, step_indices))
        else:
            for idx in step_indices:
                parts.append(_pb_int(2, idx))
    if exec_id is not None:
        parts.append(_pb_text(4, exec_id))
    return b"".join(parts)


def _pb_step_meta(
    *,
    created_at: str | None = None,
    completed_at: str | None = None,
    usage: bytes | None = None,
    model_enum: int | None = None,
    exec_id: str | None = None,
) -> bytes:
    parts: list[bytes] = []
    if created_at is not None:
        parts.append(_pb_bytes(1, _pb_ts(created_at)))
    if completed_at is not None:
        parts.append(_pb_bytes(8, _pb_ts(completed_at)))
    if usage is not None:
        parts.append(_pb_bytes(9, usage))
    if model_enum is not None:
        parts.append(_pb_int(11, model_enum))
    if exec_id is not None:
        parts.append(_pb_text(12, exec_id))
    return b"".join(parts)


def _pb_trajectory_meta_blob(
    *,
    workspace_uri: str | None = None,
    repo_name: str | None = None,
    repo_url: str | None = None,
    branch: str | None = None,
    started_at: str | None = None,
    parent_session: str | None = None,
    fallback_cwd: str | None = None,
) -> bytes:
    parts: list[bytes] = []
    if any(x is not None for x in (workspace_uri, repo_name, repo_url, branch)):
        ws: list[bytes] = []
        if workspace_uri is not None:
            ws.append(_pb_text(1, workspace_uri))
        if repo_name is not None or repo_url is not None:
            repo_parts: list[bytes] = []
            if repo_name is not None:
                repo_parts.append(_pb_text(1, repo_name))
            if repo_url is not None:
                repo_parts.append(_pb_text(2, repo_url))
            ws.append(_pb_bytes(3, b"".join(repo_parts)))
        if branch is not None:
            ws.append(_pb_text(4, branch))
        parts.append(_pb_bytes(1, b"".join(ws)))
    if started_at is not None:
        parts.append(_pb_bytes(2, _pb_ts(started_at)))
    if parent_session is not None:
        parts.append(_pb_text(5, parent_session))
    if fallback_cwd is not None:
        parts.append(_pb_text(7, fallback_cwd))
    return b"".join(parts)


CONV_DDL = """
CREATE TABLE trajectory_meta (cascade_id TEXT, source INTEGER);
CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB);
CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB);
CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, metadata BLOB);
"""

SUMMARY_DDL = """
CREATE TABLE conversation_summaries (
    conversation_id TEXT PRIMARY KEY,
    title TEXT,
    workspace_uris TEXT,
    source TEXT,
    parent_conversation_id TEXT,
    agent_name TEXT,
    app_data_dir TEXT
);
"""


def write_conv_db(
    path: Path,
    *,
    cascade_id: str,
    source: int | None = 1,
    meta_blob: bytes | None = None,
    gen_rows: list[tuple[int, bytes]] | None = None,
    step_rows: list[tuple[int, int, int, bytes]] | None = None,
    wal: bool = False,
    checkpoint: bool = False,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    try:
        if wal:
            con.execute("PRAGMA journal_mode=WAL")
        con.executescript(CONV_DDL)
        con.execute("INSERT INTO trajectory_meta VALUES (?, ?)", (cascade_id, source))
        if meta_blob is not None:
            con.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (meta_blob,))
        for idx, blob in gen_rows or ():
            con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (idx, blob))
        for idx, stype, status, blob in step_rows or ():
            con.execute("INSERT INTO steps VALUES (?, ?, ?, ?)", (idx, stype, status, blob))
        con.commit()
        if wal and checkpoint:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    return path


def write_summary_db(app_dir: Path, rows: list[tuple]) -> Path:
    path = app_dir / "conversation_summaries.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    try:
        con.executescript(SUMMARY_DDL)
        for row in rows:
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        con.commit()
    finally:
        con.close()
    return path


def write_transcript(app_dir: Path, cid: str, rows: list[dict]) -> Path:
    path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def decode_report_payload(html: str) -> dict:
    match = re.search(
        r'<script id="report-data" type="application/octet-stream\+base64">([A-Za-z0-9+/=]+)</script>',
        html,
    )
    assert match is not None, "missing report-data script payload"
    return json.loads(gzip.decompress(base64.b64decode(match.group(1))).decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. Protobuf & SQLite Collector Tests
# ---------------------------------------------------------------------------

class AntigravityCollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_db_parsing_steps_15_and_23_gen_metadata_and_workspace_blob(self):
        app_dir = self.root / "antigravity"
        cid = "11111111-1111-4111-8111-111111111111"
        exec_id = "exec-turn-1"

        usage_main = _pb_usage(
            model_enum=42,
            fresh_input=1200,
            cache_read=8000,
            output=600,
            reasoning=400,
            response_id="resp-main-1",
        )
        # Step 23 auxiliary call omits output (field 3) and supplies reasoning + non_reasoning_output
        usage_aux = _pb_usage(
            model_enum=99,
            fresh_input=300,
            cache_read=500,
            reasoning=50,
            non_reasoning_output=75,
            response_id="resp-aux-1",
        )
        # Step-less gen_metadata entry (usage only in gen_metadata)
        usage_gm_only = _pb_usage(
            model_enum=42,
            fresh_input=100,
            cache_read=200,
            output=40,
            reasoning=10,
            response_id="resp-gm-only",
        )

        gm0 = _pb_gen_metadata(
            [
                _pb_gen_msg(
                    model_enum=42,
                    usage=usage_main,
                    raw_model="gemini-4-neon-high",
                    display_model="Gemini 4 Neon (High)",
                    kv={"trajectory_source": "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT"},
                ),
            ],
            step_indices=[1],
            packed_steps=True,
            exec_id=exec_id,
        )
        gm1 = _pb_gen_metadata(
            [
                _pb_gen_msg(
                    model_enum=99,
                    usage=usage_aux,
                    raw_model="gemini-3-flash-a",  # generic -> resolved from display_model
                    display_model="Gemini 3.5 Flash (Medium)",
                ),
            ],
            step_indices=[2],
            packed_steps=False,
            exec_id=exec_id,
        )
        gm2 = _pb_gen_metadata(
            [
                _pb_gen_msg(
                    model_enum=42,
                    usage=usage_gm_only,
                    raw_model="gemini-4-hydrogen-tiered-high",
                ),
            ],
            step_indices=[1],
            exec_id=exec_id,
        )

        meta_blob = _pb_trajectory_meta_blob(
            workspace_uri="file:///Users/dev/my%20repo",
            repo_name="my-repo",
            repo_url="https://github.com/acme/my-repo.git",
            branch="feat/ag",
            started_at="2026-09-03T10:00:00Z",
        )
        steps = [
            (0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:01Z", exec_id=exec_id)),
            (1, 15, 3, _pb_step_meta(created_at="2026-09-03T10:00:02Z", completed_at="2026-09-03T10:00:05Z", usage=usage_main, model_enum=42, exec_id=exec_id)),
            (2, 23, 3, _pb_step_meta(created_at="2026-09-03T10:00:06Z", completed_at="2026-09-03T10:00:08Z", usage=usage_aux, model_enum=99, exec_id=exec_id)),
        ]
        write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            source=1,
            meta_blob=meta_blob,
            gen_rows=[(0, gm0), (1, gm1), (2, gm2)],
            step_rows=steps,
        )

        diags: dict = {}
        records = why.collect_antigravity(app_dir, START, END, diagnostics=diags)
        self.assertEqual(diags["schema_errors"], 0)
        by_id = {r.call_id: r for r in records}
        self.assertEqual(set(by_id), {"resp-main-1", "resp-aux-1", "resp-gm-only"})

        r_main = by_id["resp-main-1"]
        self.assertEqual(r_main.harness, "antigravity")
        self.assertEqual(r_main.provider, "google")
        self.assertEqual(r_main.model, "gemini-4-neon")
        self.assertEqual(r_main.effort, "high")
        self.assertEqual(r_main.entrypoint, "antigravity-app")
        self.assertEqual(r_main.cwd, "/Users/dev/my repo")
        self.assertEqual(r_main.project, "my repo")
        self.assertEqual(r_main.turn_id, exec_id)
        self.assertEqual((r_main.fresh_input, r_main.cache_read, r_main.cache_write, r_main.output, r_main.reasoning),
                         (1200, 8000, 0, 600, 400))

        r_aux = by_id["resp-aux-1"]
        self.assertEqual(r_aux.model, "gemini-3.5-flash")
        self.assertEqual(r_aux.effort, "medium")
        self.assertEqual((r_aux.fresh_input, r_aux.cache_read, r_aux.output, r_aux.reasoning), (300, 500, 125, 50))

        r_gm = by_id["resp-gm-only"]
        self.assertEqual(r_gm.model, "gemini-4-hydrogen")
        self.assertEqual(r_gm.effort, "high")
        self.assertEqual((r_gm.fresh_input, r_gm.cache_read, r_gm.output, r_gm.reasoning), (100, 200, 40, 10))

    def test_wal_active_and_settled_wal_without_shm_read_cleanly(self):
        app_dir = self.root / "antigravity"
        cid_settled = "22222222-2222-4222-8222-222222222222"
        cid_active = "33333333-3333-4333-8333-333333333333"

        u1 = _pb_usage(fresh_input=500, cache_read=100, output=50, reasoning=20, response_id="resp-wal-settled")
        db_settled = write_conv_db(
            app_dir / "conversations" / f"{cid_settled}.db",
            cascade_id=cid_settled,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u1, raw_model="gemini-4-neon")], step_indices=[1]))],
            step_rows=[
                (0, 14, 3, _pb_step_meta(created_at="2026-09-03T11:00:00Z", exec_id="t-settled")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T11:00:05Z", usage=u1, exec_id="t-settled")),
            ],
            wal=True,
            checkpoint=True,
        )
        # Remove -wal and -shm to simulate a settled WAL-header DB in a read-only directory (forces immutable=1)
        for suffix in ("-wal", "-shm"):
            side = Path(str(db_settled) + suffix)
            if side.exists():
                side.unlink()

        # Create a second WAL DB with an uncheckpointed -wal and NO -shm
        u2 = _pb_usage(fresh_input=700, cache_read=200, output=80, response_id="resp-wal-active")
        db_active = app_dir / "conversations" / f"{cid_active}.db"
        db_active.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db_active)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.executescript(CONV_DDL)
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # Now write a transaction that stays in -wal
        con.execute("INSERT INTO trajectory_meta VALUES (?, 1)", (cid_active,))
        con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (_pb_gen_metadata([_pb_gen_msg(usage=u2, raw_model="gemini-4-hydrogen")], step_indices=[1]),))
        con.execute("INSERT INTO steps VALUES (0, 14, 3, ?)", (_pb_step_meta(created_at="2026-09-03T12:00:00Z", exec_id="t-active"),))
        con.execute("INSERT INTO steps VALUES (1, 15, 3, ?)", (_pb_step_meta(completed_at="2026-09-03T12:00:05Z", usage=u2, exec_id="t-active"),))
        con.commit()
        # Copy .db and -wal while connection is open (so -wal has real data), then drop -shm
        ro_dir = self.root / "ro-antigravity" / "conversations"
        ro_dir.mkdir(parents=True, exist_ok=True)
        (ro_dir / db_settled.name).write_bytes(db_settled.read_bytes())
        (ro_dir / db_active.name).write_bytes(db_active.read_bytes())
        wal_src = Path(str(db_active) + "-wal")
        self.assertTrue(wal_src.is_file() and wal_src.stat().st_size > 0)
        (ro_dir / f"{db_active.name}-wal").write_bytes(wal_src.read_bytes())
        con.close()

        # Make ro_dir read-only so plain mode=ro cannot create -shm
        if os.name != "nt":
            ro_dir.chmod(0o555)
            self.addCleanup(lambda: ro_dir.chmod(0o755))

        records = why.collect_antigravity(ro_dir.parent, START, END)
        by_id = {r.call_id: r for r in records}
        self.assertEqual(set(by_id), {"resp-wal-settled", "resp-wal-active"})
        self.assertEqual(by_id["resp-wal-settled"].fresh_input, 500)
        self.assertEqual(by_id["resp-wal-active"].fresh_input, 700)
        # Ensure we did not mutate the read-only directory
        self.assertFalse((ro_dir / f"{db_settled.name}-shm").exists())
        self.assertFalse((ro_dir / f"{db_active.name}-shm").exists())

    def test_conversation_summaries_and_last_conversations_enrichment(self):
        app_dir = self.root / "antigravity"
        cid1 = "44444444-4444-4444-8444-444444444444"
        cid2 = "55555555-5555-4555-8555-555555555555"

        write_summary_db(app_dir, [
            (cid1, "Refactor billing", json.dumps(["file:///work/billing"]), "CORTEX_TRAJECTORY_SOURCE_IDE", None, None, "antigravity-ide"),
        ])
        cache = app_dir / "cache" / "last_conversations.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"file:///work/cache-repo": cid2}), encoding="utf-8")

        u1 = _pb_usage(fresh_input=100, output=20, response_id="r-sum")
        u2 = _pb_usage(fresh_input=200, output=30, response_id="r-cache")
        write_conv_db(
            app_dir / "conversations" / f"{cid1}.db",
            cascade_id=cid1,
            source=None,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u1, raw_model="gemini-4-neon")], step_indices=[0]))],
            step_rows=[(0, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:00Z", usage=u1))],
        )
        write_conv_db(
            app_dir / "conversations" / f"{cid2}.db",
            cascade_id=cid2,
            source=1,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u2, raw_model="gemini-4-neon")], step_indices=[0]))],
            step_rows=[(0, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:01:00Z", usage=u2))],
        )

        records = {r.call_id: r for r in why.collect_antigravity(app_dir, START, END)}
        self.assertEqual(records["r-sum"].cwd, "/work/billing")
        self.assertEqual(records["r-sum"].project, "billing")
        self.assertEqual(records["r-sum"].entrypoint, "antigravity-ide")
        self.assertEqual(records["r-cache"].cwd, "/work/cache-repo")
        self.assertEqual(records["r-cache"].project, "cache-repo")
        self.assertEqual(records["r-cache"].entrypoint, "antigravity-app")

    def test_all_five_surfaces_and_usage_client_attribution(self):
        cases = [
            ("antigravity", "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT", 1, "antigravity-app", "antigravity_app"),
            ("antigravity-cli", "CORTEX_TRAJECTORY_SOURCE_CLI", 17, "antigravity-cli", "antigravity_cli"),
            ("antigravity-ide", "CORTEX_TRAJECTORY_SOURCE_IDE", None, "antigravity-ide", "antigravity_ide"),
            ("antigravity-web", "antigravity-web", None, "antigravity-web", "antigravity_web"),
            ("antigravity-sdk", "antigravity-sdk", None, "antigravity-sdk", "antigravity_sdk"),
        ]
        for idx, (dirname, traj_src, src_int, expected_origin, expected_client) in enumerate(cases):
            with self.subTest(surface=expected_origin):
                app_dir = self.root / f"surf-{idx}" / dirname
                cid = f"00000000-0000-4000-8000-{idx:012d}"
                u = _pb_usage(fresh_input=100, output=20, response_id=f"resp-{idx}")
                write_conv_db(
                    app_dir / "conversations" / f"{cid}.db",
                    cascade_id=cid,
                    source=src_int,
                    gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon", kv={"trajectory_source": traj_src})], step_indices=[0]))],
                    step_rows=[(0, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:00Z", usage=u))],
                )
                recs = why.collect_antigravity(app_dir, START, END)
                self.assertEqual(len(recs), 1)
                self.assertEqual(recs[0].entrypoint, expected_origin)
                self.assertEqual(usage_profiles.client_key("antigravity", recs[0].entrypoint), expected_client)

        self.assertEqual(usage_profiles.client_key("antigravity", "antigravity"), "antigravity")
        self.assertEqual(usage_profiles.client_key("antigravity", "new-unrecognized-surface"), "unknown")
        self.assertEqual(usage_profiles.client_key("antigravity", None), "unknown")

    def test_provider_inference_claude_and_openai_models_in_antigravity(self):
        app_dir = self.root / "antigravity"
        cid = "66666666-6666-4666-8666-666666666666"
        u_claude = _pb_usage(fresh_input=100, output=50, response_id="r-claude")
        u_gpt = _pb_usage(fresh_input=100, output=50, response_id="r-gpt")
        write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            gen_rows=[
                (0, _pb_gen_metadata([_pb_gen_msg(usage=u_claude, raw_model="claude-sonnet-4-6", kv={"used_claude": "true"})], step_indices=[0])),
                (1, _pb_gen_metadata([_pb_gen_msg(usage=u_gpt, raw_model="gpt-5", kv={"used_non_gemini_model": "true"})], step_indices=[1])),
            ],
            step_rows=[
                (0, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:00Z", usage=u_claude)),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:10Z", usage=u_gpt)),
            ],
        )
        recs = {r.call_id: r for r in why.collect_antigravity(app_dir, START, END)}
        self.assertEqual(recs["r-claude"].provider, "anthropic")
        self.assertEqual(recs["r-gpt"].provider, "openai")


# ---------------------------------------------------------------------------
# 2. Conformance Invariants
# ---------------------------------------------------------------------------

class AntigravityConformanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_reasoning_is_subset_of_output_never_added_twice(self):
        app_dir = self.root / "antigravity"
        cid = "77777777-7777-4777-8777-777777777777"
        u = _pb_usage(fresh_input=10, cache_read=20, output=1000, reasoning=700, response_id="r-reason")
        write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[0]))],
            step_rows=[(0, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:00Z", usage=u))],
        )
        recs = why.collect_antigravity(app_dir, START, END)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r.fresh_input, r.cache_read, r.cache_write, r.output, r.reasoning), (10, 20, 0, 1000, 700))
        self.assertEqual(r.fresh_input + r.cache_read + r.cache_write + r.output, 1030)

    def test_failed_generation_without_usage_adds_nothing(self):
        app_dir = self.root / "antigravity"
        cid = "88888888-8888-4888-8888-888888888888"
        u_ok = _pb_usage(fresh_input=50, output=10, response_id="r-ok")
        write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            gen_rows=[
                (0, _pb_gen_metadata([_pb_gen_msg(raw_model="gemini-4-neon", errors=["context canceled by user"])], step_indices=[0])),
                (1, _pb_gen_metadata([_pb_gen_msg(usage=u_ok, raw_model="gemini-4-neon")], step_indices=[1])),
            ],
            step_rows=[
                (0, 15, 5, _pb_step_meta(completed_at="2026-09-03T10:00:00Z")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=u_ok)),
            ],
        )
        recs = why.collect_antigravity(app_dir, START, END)
        self.assertEqual([r.call_id for r in recs], ["r-ok"])

    def test_429_resource_exhausted_emits_limit_event_with_zero_tokens(self):
        app_dir = self.root / "antigravity"
        cid_db = "99999999-9999-4999-8999-999999999999"
        write_conv_db(
            app_dir / "conversations" / f"{cid_db}.db",
            cascade_id=cid_db,
            gen_rows=[
                (0, _pb_gen_metadata([
                    _pb_gen_msg(
                        raw_model="gemini-4-neon",
                        errors=["429 RESOURCE_EXHAUSTED: individual quota reached; resets at 2026-09-03T15:00:00Z"],
                    )
                ], step_indices=[0], exec_id="exec-429")),
            ],
            step_rows=[(0, 15, 5, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="exec-429"))],
        )
        cid_tr = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        write_transcript(app_dir, cid_tr, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:05:00Z", "content": "hi"},
            {"step_index": 1, "type": "ERROR_MESSAGE", "created_at": "2026-09-03T10:05:02Z", "model": "gemini-4-neon",
             "error": "HTTP 429 RESOURCE_EXHAUSTED: daily quota exceeded, resets 2026-09-04T00:00:00Z"},
        ])

        recs = why.collect_antigravity(app_dir, START, END)
        self.assertEqual(len(recs), 2)
        for r in recs:
            self.assertEqual((r.fresh_input, r.cache_read, r.cache_write, r.output, r.reasoning), (0, 0, 0, 0, 0))
            self.assertIsNotNone(r.quota)
            self.assertEqual(r.quota["status"], "rejected")
        by_sess = {r.session_id: r for r in recs}
        self.assertEqual(by_sess[cid_db].quota["reached"], "individual_quota")
        self.assertEqual(by_sess[cid_db].quota["resets_at"], "2026-09-03T15:00:00+00:00")
        self.assertEqual(by_sess[cid_tr].quota["reached"], "daily")
        self.assertEqual(by_sess[cid_tr].quota["resets_at"], "2026-09-04T00:00:00+00:00")

    def test_db_and_sibling_transcript_counts_once_no_double_counting(self):
        app_dir = self.root / "antigravity"
        cid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        u = _pb_usage(fresh_input=400, cache_read=1000, output=150, reasoning=90, response_id="resp-dedup")
        write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[1]))],
            step_rows=[
                (0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="exec-1")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:04Z", usage=u, exec_id="exec-1")),
            ],
        )
        # Sibling transcript for the SAME conversation ID
        write_transcript(app_dir, cid, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "hi"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:04Z",
             "model": "gemini-4-neon", "input_tokens": 400, "cache_read_tokens": 1000, "output_tokens": 150,
             "reasoning_tokens": 90, "response_id": "resp-dedup"},
        ])

        sources = why.antigravity_sources(app_dir)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].suffix, ".db")
        recs = why.collect_antigravity(app_dir, START, END)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].call_id, "resp-dedup")

    def test_standalone_transcript_fallback_works(self):
        app_dir = self.root / "antigravity-web"
        cid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        write_transcript(app_dir, cid, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z",
             "content": "explain cache", "origin": "antigravity-web", "cwd": "/work/webproj"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:03Z",
             "model": "gemini-4-hydrogen", "input_tokens": 250, "cache_read_tokens": 750, "cache_write_tokens": 0,
             "output_tokens": 120, "reasoning_tokens": 60, "response_id": "resp-web-1"},
            # PLANNER_RESPONSE without usage should be skipped cleanly
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:05Z",
             "model": "gemini-4-hydrogen", "content": "no tokens"},
        ])
        recs = why.collect_antigravity(app_dir, START, END)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r.session_id, r.call_id, r.turn_id), (cid, "resp-web-1", "step:0"))
        self.assertEqual((r.entrypoint, r.cwd, r.project), ("antigravity-web", "/work/webproj", "webproj"))
        self.assertEqual((r.fresh_input, r.cache_read, r.output, r.reasoning), (250, 750, 120, 60))

    def test_subagent_parent_cascade_id_rolls_up_to_parent_turn(self):
        app_dir = self.root / "antigravity"
        parent_cid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        child_cid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"

        u_parent = _pb_usage(fresh_input=500, cache_read=1000, output=100, response_id="resp-parent")
        u_child = _pb_usage(fresh_input=300, cache_read=2000, output=200, response_id="resp-child")

        write_conv_db(
            app_dir / "conversations" / f"{parent_cid}.db",
            cascade_id=parent_cid,
            meta_blob=_pb_trajectory_meta_blob(workspace_uri="file:///work/app", started_at="2026-09-03T10:00:00Z"),
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u_parent, raw_model="gemini-4-neon")], step_indices=[1]))],
            step_rows=[
                (0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="exec-parent-1")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:02Z", usage=u_parent, exec_id="exec-parent-1")),
            ],
        )
        write_conv_db(
            app_dir / "conversations" / f"{child_cid}.db",
            cascade_id=child_cid,
            meta_blob=_pb_trajectory_meta_blob(workspace_uri="file:///work/app", started_at="2026-09-03T10:00:03Z"),
            gen_rows=[(0, _pb_gen_metadata([
                _pb_gen_msg(
                    usage=u_child,
                    raw_model="gemini-4-hydrogen",
                    kv={"parent_cascade_id": parent_cid, "subagent_type": "researcher"},
                )
            ], step_indices=[1]))],
            step_rows=[
                (0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:03Z", exec_id="exec-child-1")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:04Z", usage=u_child, exec_id="exec-child-1")),
            ],
        )

        recs = {r.call_id: r for r in why.collect_antigravity(app_dir, START, END)}
        self.assertEqual(recs["resp-child"].parent_session_id, parent_cid)
        self.assertEqual(recs["resp-child"].thread_kind, "subagent")
        self.assertEqual(recs["resp-child"].agent, "researcher")

        # Verify rollup in History + insights.top_prompts / sessions
        db_path = self.root / "history.sqlite3"
        with settled_sources, History(db_path) as h:
            h.refresh("antigravity", app_dir)
            obs = h.records()
        self.assertEqual(len(obs), 2)
        from tokenatlas import prompts
        top = prompts.top_prompts(obs, pricing.load_prices(), k=5)
        # Subagent rolls up into the parent turn!
        self.assertEqual(len(top["prompts"]), 1)
        p = top["prompts"][0]
        self.assertEqual(p["session"], parent_cid)
        self.assertEqual(p["subagents"], 1)
        self.assertEqual(p["requests"], 2)
        self.assertEqual(p["total_tokens"], (500 + 1000 + 100) + (300 + 2000 + 200))

    def test_antigravity_home_overrides_default_multi_surface_roots(self):
        custom = (self.root / "custom-ag").resolve()
        clean = {k: v for k, v in os.environ.items() if k != "ANTIGRAVITY_HOME"}
        with patch.dict(os.environ, clean, clear=True):
            self.assertEqual(
                why.antigravity_roots(),
                [why.ANTIGRAVITY_DIR, why.ANTIGRAVITY_CLI_DIR, why.ANTIGRAVITY_IDE_DIR],
            )
        with patch.dict(os.environ, {**clean, "ANTIGRAVITY_HOME": str(custom)}, clear=True):
            self.assertEqual(why.harness_root("antigravity"), (custom, "ANTIGRAVITY_HOME"))
            self.assertEqual(why.antigravity_roots(), [custom])
        with patch.dict(os.environ, {**clean, "HOME": str(custom), "USERPROFILE": str(custom), "ANTIGRAVITY_HOME": "~/ag-dir"}, clear=True):
            expected = Path("~/ag-dir").expanduser()
            self.assertEqual(why.harness_root("antigravity"), (expected, "ANTIGRAVITY_HOME"))
            self.assertEqual(why.antigravity_roots(), [expected])


# ---------------------------------------------------------------------------
# 3. End-to-End Integration Tests (History, CLI, Context, Overhead, Report, Hook)
# ---------------------------------------------------------------------------

class AntigravityIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.state = self.base / "state"
        self.db = self.state / "tokenatlas" / "history.sqlite3"

    def cli(self, *args, env=None):
        full_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_STATE_HOME": str(self.state),
            **(env or {}),
        }
        proc = subprocess.run(
            [sys.executable, "-m", "tokenatlas", *args],
            cwd=ROOT,
            env=full_env,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _build_rich_conversation(self, app_dir: Path, cid: str, *, origin_int: int = 1, traj_source: str = "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT", model: str = "gemini-4-neon"):
        exec_id = f"exec-{cid[:8]}"
        u1 = _pb_usage(fresh_input=2000, cache_read=12000, output=800, reasoning=500, response_id=f"resp-{cid[:8]}-1")
        u2 = _pb_usage(fresh_input=1000, cache_read=14000, output=400, reasoning=200, response_id=f"resp-{cid[:8]}-2")
        meta_blob = _pb_trajectory_meta_blob(
            workspace_uri="file:///Users/dev/tokenatlas",
            repo_name="tokenatlas",
            repo_url="https://github.com/acme/tokenatlas.git",
            branch="feat/antigravity",
            started_at="2026-09-03T10:00:00Z",
        )
        db_path = write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            source=origin_int,
            meta_blob=meta_blob,
            gen_rows=[
                (0, _pb_gen_metadata([_pb_gen_msg(usage=u1, raw_model=model, kv={"trajectory_source": traj_source})], step_indices=[1], exec_id=exec_id)),
                (1, _pb_gen_metadata([_pb_gen_msg(usage=u2, raw_model=model, kv={"trajectory_source": traj_source})], step_indices=[3], exec_id=exec_id)),
            ],
            step_rows=[
                (0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id=exec_id)),
                (1, 15, 3, _pb_step_meta(created_at="2026-09-03T10:00:01Z", completed_at="2026-09-03T10:00:05Z", usage=u1, exec_id=exec_id)),
                (2, 16, 3, _pb_step_meta(created_at="2026-09-03T10:00:06Z", completed_at="2026-09-03T10:00:07Z", exec_id=exec_id)),
                (3, 15, 3, _pb_step_meta(created_at="2026-09-03T10:00:08Z", completed_at="2026-09-03T10:00:12Z", usage=u2, exec_id=exec_id)),
            ],
            wal=True,
            checkpoint=True,
        )
        write_summary_db(app_dir, [
            (cid, "Add Antigravity support", json.dumps(["file:///Users/dev/tokenatlas"]), traj_source, None, None, app_dir.name),
        ])
        tr_path = write_transcript(app_dir, cid, [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-09-03T10:00:00Z",
                "content": "<ADDITIONAL_METADATA>os=mac</ADDITIONAL_METADATA>\n<USER_SETTINGS_CHANGE>mode=fast</USER_SETTINGS_CHANGE>\n<USER_REQUEST>Implement full Antigravity ingestion across all surfaces.</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-09-03T10:00:05Z",
                "model": model,
                "input_tokens": 2000,
                "cache_read_tokens": 12000,
                "output_tokens": 800,
                "reasoning_tokens": 500,
                "response_id": f"resp-{cid[:8]}-1",
                "content": "Let me inspect the skill and run tests.",
                "tool_calls": [
                    {"name": "read_file", "arguments": {"Path": "/Users/dev/.agents/skills/ship-it/SKILL.md"}},
                    {"name": "edit_file", "arguments": {"Path": "/Users/dev/tokenatlas/tokenatlas/why.py"}},
                    {"name": "run_command", "arguments": {"CommandLine": "gh pr view 42 --json url"}},
                    {"name": "search_web", "arguments": {"query": "gemini api pricing"}},
                    {"name": "invoke_subagent", "arguments": {"prompt": "verify tests"}},
                ],
            },
            {
                "step_index": 2,
                "source": "TOOL",
                "type": "TOOL_RESULT",
                "created_at": "2026-09-03T10:00:07Z",
                "content": "Skill body text " * 20,
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-09-03T10:00:12Z",
                "model": model,
                "input_tokens": 1000,
                "cache_read_tokens": 14000,
                "output_tokens": 400,
                "reasoning_tokens": 200,
                "response_id": f"resp-{cid[:8]}-2",
                "content": "Done! Implemented Antigravity ingestion and verified https://github.com/acme/tokenatlas/pull/42.",
            },
        ])
        return db_path, tr_path, exec_id

    def test_history_refresh_idempotency_and_wal_change_detection(self):
        app_dir = self.base / "ag-wal"
        cid = "12121212-1212-4121-8121-121212121212"
        u1 = _pb_usage(fresh_input=500, cache_read=1000, output=100, response_id="resp-w1")
        db_path = write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u1, raw_model="gemini-4-neon")], step_indices=[1]))],
            step_rows=[
                (0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="exec-w1")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:02Z", usage=u1, exec_id="exec-w1")),
            ],
            wal=True,
            checkpoint=True,
        )

        with settled_sources, History(self.db) as h:
            r1 = h.refresh("antigravity", app_dir)
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r1["files_parsed"], 1)
            self.assertEqual(r1["observations_seen"], 1)

            # Second refresh with no changes skips the settled .db
            r2 = h.refresh("antigravity", app_dir)
            self.assertEqual(r2["files_parsed"], 0)
            self.assertEqual(r2["files_skipped"], 1)
            self.assertEqual(len(h.records()), 1)

            # Append a new call in WAL mode WITHOUT checkpointing; fingerprint must detect the -wal change
            u2 = _pb_usage(fresh_input=600, cache_read=1500, output=120, response_id="resp-w2")
            con = sqlite3.connect(db_path)
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("INSERT INTO gen_metadata VALUES (1, ?)", (_pb_gen_metadata([_pb_gen_msg(usage=u2, raw_model="gemini-4-neon")], step_indices=[2]),))
            con.execute("INSERT INTO steps VALUES (2, 15, 3, ?)", (_pb_step_meta(completed_at="2026-09-03T10:01:00Z", usage=u2, exec_id="exec-w1"),))
            con.commit()
            try:
                r3 = h.refresh("antigravity", app_dir)
                self.assertEqual(r3["files_parsed"], 1)
                self.assertEqual(r3["observations_seen"], 2)
                self.assertEqual(len(h.records()), 2)
            finally:
                con.close()

    def test_prompt_text_and_turn_context_for_db_and_transcript(self):
        app_dir = self.base / "antigravity"
        cid = "34343434-3434-4343-8343-343434343434"
        db_path, tr_path, exec_id = self._build_rich_conversation(app_dir, cid)

        # Prompt extraction via .db (exec UUID -> step_index -> sibling transcript.jsonl)
        txt = prompt_text.extract_prompt("antigravity", str(db_path), cid, exec_id, limit=200)
        self.assertEqual(txt, "Implement full Antigravity ingestion across all surfaces.")

        # Prompt extraction via standalone transcript.jsonl + step:<N>
        txt_step = prompt_text.extract_prompt("antigravity", str(tr_path), cid, "step:0", limit=200)
        self.assertEqual(txt_step, "Implement full Antigravity ingestion across all surfaces.")

        # Turn context extraction
        ctx = turn_context.turn_context("antigravity", [str(db_path)], cid, exec_id)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["cwd"], "/Users/dev/tokenatlas")
        self.assertEqual(ctx["branch"], "feat/antigravity")
        self.assertIn("tokenatlas", ctx.get("repository") or "")
        self.assertEqual(ctx["title"], "Add Antigravity support")
        self.assertEqual(ctx["title_source"], "summary")
        self.assertEqual(ctx["activity"]["shell"], 1)
        self.assertEqual(ctx["activity"]["edits"], 1)
        self.assertEqual(ctx["activity"]["web"], 1)
        self.assertEqual(ctx["activity"]["subagents"], 1)
        self.assertIn("Implemented Antigravity ingestion", ctx.get("final") or "")

    def test_overhead_scans_antigravity_sessions_and_skills(self):
        ag_app = self.home / ".gemini" / "antigravity"
        ag_cli = self.home / ".gemini" / "antigravity-cli"
        cid1 = "56565656-5656-4565-8565-565656565656"
        cid2 = "78787878-7878-4787-8787-787878787878"
        self._build_rich_conversation(ag_app, cid1, origin_int=1, traj_source="CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT")
        self._build_rich_conversation(ag_cli, cid2, origin_int=17, traj_source="CORTEX_TRAJECTORY_SOURCE_CLI", model="gemini-4-hydrogen")

        code, out, err = self.cli("overhead", "--refresh", "--harness", "antigravity", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        ag_summary = data["harnesses"]["antigravity"]
        self.assertEqual(ag_summary["sessions"], 2)
        self.assertGreater(ag_summary["floor"]["median"], 0)
        skill_names = {s["name"] for s in ag_summary.get("skill_uses", [])}
        self.assertIn("ship-it", skill_names)

    def test_pricing_for_gemini_4_and_35_models(self):
        table = pricing.load_prices()
        models = {entry["model"]: entry for entry in table["models"]}
        for expected in (
            "gemini-4-carbon",
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-pro-preview",
        ):
            self.assertIn(expected, models)

        def obs(model: str, *, fresh: int = 1_000_000, cache_read: int = 1_000_000, output: int = 1_000_000):
            return {
                "harness": "antigravity",
                "provider": "google",
                "model": model,
                "tokens": {"fresh_input": fresh, "cache_read": cache_read, "cache_write": 0, "output": output, "reasoning": 0},
                "raw_usage": {},
                "tariff": None,
            }

        # Gemini 4 Neon: input $3.0/M, cache_read $0.15/M, output $15.0/M
        c_neon = pricing.price_observation(obs("gemini-4-neon"), table)
        self.assertIn(c_neon["status"], ("priced", "assumed"))
        self.assertAlmostEqual(c_neon["cost"], 18.15, places=4)

        # Gemini 4 Hydrogen alias (-tiered-high): input $1.5/M, cache_read $0.075/M, output $7.5/M
        c_h2 = pricing.price_observation(obs("gemini-4-hydrogen-tiered-high"), table)
        self.assertIn(c_h2["status"], ("priced", "assumed"))
        self.assertAlmostEqual(c_h2["cost"], 9.075, places=4)

        # Gemini 3.5 Flash: input $1.5/M, cache_read $0.15/M, output $9.0/M
        c_flash = pricing.price_observation(obs("gemini-3.5-flash"), table)
        self.assertIn(c_flash["status"], ("priced", "assumed"))
        self.assertAlmostEqual(c_flash["cost"], 10.65, places=4)

        # Gemini 3.1 Pro Preview long context (>200k input): input $4.0/M, cache_read $0.4/M, output $18.0/M
        c_pro_long = pricing.price_observation(obs("gemini-3.1-pro-preview", fresh=250_000, cache_read=0, output=100_000), table)
        self.assertIn(c_pro_long["status"], ("priced", "assumed"))
        self.assertAlmostEqual(c_pro_long["cost"], 2.8, places=4)

    def test_resume_command_and_sessions_headless_for_antigravity(self):
        cid = "90909090-9090-4909-8909-909090909090"
        self.assertEqual(
            resume.resume_command("antigravity", cid, "/Users/dev/app", windows=False),
            f"cd /Users/dev/app && agy --conversation {cid}",
        )
        self.assertEqual(
            resume.resume_command("antigravity", cid, None, windows=False),
            f"agy --conversation {cid}",
        )
        self.assertIn("antigravity", sessions.HARNESSES)
        self.assertIn("antigravity-sdk", sessions.HEADLESS)

    def test_end_to_end_cli_refresh_doctor_usage_top_sessions_plan_view_report(self):
        ag_app = self.home / ".gemini" / "antigravity"
        ag_cli = self.home / ".gemini" / "antigravity-cli"
        ag_ide = self.home / ".gemini" / "antigravity-ide"
        cid_app = "11112222-3333-4444-8555-666677778888"
        cid_cli = "22223333-4444-4555-8666-777788889999"
        cid_ide = "33334444-5555-4666-8777-888899990000"

        self._build_rich_conversation(ag_app, cid_app, origin_int=1, traj_source="CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT", model="gemini-4-neon")
        self._build_rich_conversation(ag_cli, cid_cli, origin_int=17, traj_source="CORTEX_TRAJECTORY_SOURCE_CLI", model="gemini-4-hydrogen")
        self._build_rich_conversation(ag_ide, cid_ide, origin_int=None, traj_source="CORTEX_TRAJECTORY_SOURCE_IDE", model="gemini-3.5-flash")

        # 1. refresh --all discovers all three default Antigravity roots
        code, out, err = self.cli("refresh", "--all")
        self.assertEqual(code, 0, err)
        ref = {x["harness"]: x for x in json.loads(out)["harnesses"]}
        self.assertIn("antigravity", ref)
        self.assertEqual(ref["antigravity"]["status"], "ok")
        self.assertEqual(ref["antigravity"]["observations_seen"], 6)

        # 2. doctor reports antigravity root
        code, out, err = self.cli("doctor")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertIn("antigravity", doc["roots"])
        self.assertEqual(doc["roots"]["antigravity"]["source"], "default")

        # 3. usage command works
        code, out, err = self.cli("usage", "--days", "3650", "--harness", "antigravity", "--json")
        self.assertEqual(code, 0, err)
        usage_out = json.loads(out)
        self.assertGreater(usage_out["totals"]["requests"], 0)

        # 4. top --keep-text --with-text --json extracts prompt text and resume command
        code, out, err = self.cli("top", "--harness", "antigravity", "--start", "2026-01-01", "--end", "2027-01-01", "--keep-text", "--with-text", "--json")
        self.assertEqual(code, 0, err)
        top_out = json.loads(out)
        self.assertEqual(len(top_out["prompts"]), 3)
        self.assertTrue(all(p["harness"] == "antigravity" for p in top_out["prompts"]))
        self.assertTrue(all("Implement full Antigravity ingestion" in (p.get("text") or "") for p in top_out["prompts"]))
        self.assertTrue(all(p.get("cost") is not None and p["cost"] > 0 for p in top_out["prompts"]))

        # 5. session command inspects an Antigravity session
        code, out, err = self.cli("session", f"antigravity:{cid_app}", "--json")
        self.assertEqual(code, 0, err)
        sess_out = json.loads(out)
        self.assertEqual(sess_out["root_key"], f"antigravity:{cid_app}")
        self.assertEqual(sess_out["root"]["harness"], "antigravity")

        # 6. plan set / remove for antigravity
        code, out, err = self.cli("plan", "set", "--harness", "antigravity", "ai-ultra")
        self.assertEqual(code, 0, err)
        self.assertEqual(usage_profiles.load(self.db)["plans"]["antigravity"], "ai-ultra")

        # 7. view default --harness antigravity
        code, out, err = self.cli("view", "default", "--harness", "antigravity")
        self.assertEqual(code, 0, err)

        # 8. report --html (private & shared/redacted)
        priv_html = self.base / "private.html"
        code, out, err = self.cli("report", "--html", str(priv_html), "--private", "--start", "2026-01-01", "--end", "2027-01-01", "--json")
        self.assertEqual(code, 0, err)
        priv_data = decode_report_payload(priv_html.read_text(encoding="utf-8"))
        self.assertEqual(report.REDACTION_REVISION, 7)
        self.assertEqual(
            set(priv_data["usage"]["source_keys"]),
            {"antigravity_app", "antigravity_cli", "antigravity_ide"},
        )
        manual_plans = [p for p in priv_data["usage"]["plans"] if p["harness"] == "antigravity" and p["source"] == "manual"]
        self.assertEqual(len(manual_plans), 1)
        self.assertEqual(manual_plans[0]["plan"], "ai-ultra")
        self.assertTrue(any("Implement full Antigravity ingestion" in v for v in priv_data.get("prompt_texts", {}).values()))

        shared_html = self.base / "shared.html"
        code, out, err = self.cli("report", "--html", str(shared_html), "--start", "2026-01-01", "--end", "2027-01-01", "--json")
        self.assertEqual(code, 0, err)
        shared_data = decode_report_payload(shared_html.read_text(encoding="utf-8"))
        shared_blob = json.dumps(shared_data)
        self.assertNotIn("prompt_texts", shared_data)
        self.assertNotIn("prompt_resume", shared_data)
        self.assertEqual(shared_data["usage"]["groups"], [])
        self.assertIsNotNone(report.read_report_state(shared_html))
        self.assertEqual(shared_data["view"]["defaults"].get("harness"), "antigravity")
        self.assertNotIn("Implement full Antigravity ingestion", shared_blob)
        self.assertNotIn("Add Antigravity support", shared_blob)
        self.assertNotIn("/Users/dev/tokenatlas", shared_blob)
        self.assertEqual(
            set(shared_data["usage"]["source_keys"]),
            {"antigravity_app", "antigravity_cli", "antigravity_ide"},
        )

        # 9. plan remove for antigravity
        code, out, err = self.cli("plan", "remove", "--harness", "antigravity")
        self.assertEqual(code, 0, err)
        self.assertNotIn("antigravity", usage_profiles.load(self.db)["plans"])

    def test_cloud_digest_hook_spools_redacted_transcript_and_imports_cleanly(self):
        script = ROOT / "scripts" / "antigravity_cloud_digest.py"
        self.assertTrue(script.is_file(), "scripts/antigravity_cloud_digest.py must exist")

        cid = "abababab-abab-4aba-8aba-abababababab"
        src_transcript = self.base / "remote-transcript.jsonl"
        state_dir = self.base / "cloud-spool"

        line1 = {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-09-03T10:00:00Z",
            "content": "TOP_SECRET_USER_PROMPT_DO_NOT_LEAK",
        }
        line2 = {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-09-03T10:00:04Z",
            "model": "gemini-4-neon",
            "input_tokens": 1500,
            "cache_read_tokens": 6000,
            "cache_write_tokens": 0,
            "output_tokens": 450,
            "reasoning_tokens": 300,
            "response_id": "resp-cloud-1",
            "content": "TOP_SECRET_ASSISTANT_REPLY",
            "thinking": "TOP_SECRET_THINKING",
            "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "TOP_SECRET_CMD"}}],
        }
        src_transcript.write_text(json.dumps(line1) + "\n" + json.dumps(line2) + "\n", encoding="utf-8")

        payload = {
            "conversationId": cid,
            "transcriptPath": str(src_transcript),
            "hookEventName": "Stop",
            "workspacePath": "/remote/secret-project",
        }
        hook_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home),
            "TOKENATLAS_ANTIGRAVITY_CLOUD_STATE": str(state_dir),
            "TOKENATLAS_ANTIGRAVITY_ORIGIN": "antigravity-web",
        }
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload),
            env=hook_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "", "hook must not print to stdout and interfere with Stop")

        spooled = state_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        self.assertTrue(spooled.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(spooled.stat().st_mode), 0o600)

        spooled_text = spooled.read_text(encoding="utf-8")
        for secret in ("TOP_SECRET_USER_PROMPT_DO_NOT_LEAK", "TOP_SECRET_ASSISTANT_REPLY", "TOP_SECRET_THINKING", "TOP_SECRET_CMD"):
            self.assertNotIn(secret, spooled_text)

        # Running the hook again with no new lines must NOT duplicate lines (incremental byte-offset checkpoint)
        proc2 = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), env=hook_env, capture_output=True, text=True)
        self.assertEqual(proc2.returncode, 0)
        self.assertEqual(len(spooled.read_text(encoding="utf-8").splitlines()), 2)

        # Append a 429 quota error + a second model call; hook should incrementally append only the new lines
        line3 = {
            "step_index": 2,
            "type": "ERROR_MESSAGE",
            "created_at": "2026-09-03T10:01:00Z",
            "model": "gemini-4-neon",
            "error": "429 RESOURCE_EXHAUSTED: individual quota reached; resets at 2026-09-03T12:00:00Z TOP_SECRET_ERR_PAYLOAD",
        }
        line4 = {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-09-03T10:02:00Z",
            "model": "gemini-4-hydrogen",
            "input_tokens": 200,
            "cache_read_tokens": 1000,
            "cache_write_tokens": 0,
            "output_tokens": 80,
            "reasoning_tokens": 30,
            "response_id": "resp-cloud-2",
        }
        with src_transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line3) + "\n" + json.dumps(line4) + "\n")

        proc3 = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), env=hook_env, capture_output=True, text=True)
        self.assertEqual(proc3.returncode, 0)
        spooled_after = spooled.read_text(encoding="utf-8")
        self.assertNotIn("TOP_SECRET_ERR_PAYLOAD", spooled_after)
        self.assertEqual(len(spooled_after.splitlines()), 4)

        # Malformed stdin still exits 0 silently
        proc_bad = subprocess.run([sys.executable, str(script)], input="{broken", env=hook_env, capture_output=True, text=True)
        self.assertEqual(proc_bad.returncode, 0)
        self.assertEqual(proc_bad.stdout.strip(), "")

        # Import spooled digest into TokenAtlas via CLI
        code, out, err = self.cli("refresh", "--harness", "antigravity", "--root", str(state_dir))
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["observations_seen"], 3)  # 2 model calls + 1 429 limit event

        with History(self.db) as h:
            obs = h.records(harness="antigravity", include_limit_events=True)
        self.assertEqual(len(obs), 3)
        self.assertTrue(all(o["origin"] == "antigravity-web" for o in obs))
        by_id = {o["id"]: o for o in obs}
        self.assertEqual(by_id["resp-cloud-1"]["tokens"]["fresh_input"], 1500)
        self.assertEqual(by_id["resp-cloud-1"]["tokens"]["reasoning"], 300)
        limit_obs = [o for o in obs if o.get("quota")]
        self.assertEqual(len(limit_obs), 1)
        self.assertEqual(limit_obs[0]["quota"]["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
