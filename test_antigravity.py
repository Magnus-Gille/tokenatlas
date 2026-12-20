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


# ---------------------------------------------------------------------------
# 4. Carbon-evaluation follow-ups: TOKEN-235 .. TOKEN-239
# ---------------------------------------------------------------------------

from datetime import timedelta  # noqa: E402

from tokenatlas import cache_spend, insights  # noqa: E402

AG_T0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
PRICE_TABLE = pricing.load_prices()


def ag_req(n, seconds, *, fresh=0, read=0, model="gemini-4-neon", session="s1", agent="main", effort="high",
           reasoning=None, output=5, provider="google", **extra):
    rec = {
        "id": f"a{n}", "ts": (AG_T0 + timedelta(seconds=seconds)).isoformat(), "harness": "antigravity",
        "provider": provider, "model": model, "session": session, "agent": agent, "effort": effort,
        "tariff": None, "project_label": "app", "project_id": "/w/app", "complete": True,
        "thread_kind": "main", "parent_session": None, "turn_id": None, "turn_confidence": "absent",
        "origin": "antigravity-app", "machine": "m1", "id_synthetic": False, "warnings": [], "sources": [],
        "tokens": {"fresh_input": fresh, "cache_read": read, "cache_write": 0, "output": output, "reasoning": reasoning},
        "raw_usage": {}, "accounting_basis": "request_top_level", "confidence": {},
    }
    rec.update(extra)
    return rec


def implicit(records, **kw):
    return cache_spend.analyze(records, PRICE_TABLE, **kw)["implicit_cache"]


def implicit_causes(result):
    return {c["cause"]: c for c in result["causes"] if c["requests"]}


class AntigravityImplicitCacheTests(unittest.TestCase):
    """TOKEN-235: Gemini implicit caching has no cache_write; a dropped prefix shows up as fresh_input instead of cache_read."""

    NEON_PENALTY_PER_TOKEN = (3.0 - 0.15) / 1e6

    def test_healthy_thread_has_no_implicit_recache(self):
        records = [ag_req(1, 0, fresh=100_000)] + [
            ag_req(n, n * 30, fresh=2_000, read=100_000 + 2_000 * (n - 2)) for n in range(2, 8)]
        result = implicit(records)
        self.assertEqual(result["recache_requests"], 0)
        self.assertEqual(result["lost_tokens"], 0)
        self.assertEqual(result["applicable"]["requests"], 7)
        self.assertEqual(implicit_causes(result), {})

    def test_every_implicit_cause_idle_gap_model_switch_mid_turn_eviction(self):
        records = [
            ag_req(1, 0, fresh=100_000),                                              # cold start: never an implicit cause
            ag_req(2, 10, fresh=1_000, read=99_000),                                  # healthy
            ag_req(3, 10 + 600, fresh=100_000, read=1_000),                           # 10 min later: idle gap
            ag_req(4, 10 + 600 + 20, fresh=1_000, read=99_000),                       # healthy again
            ag_req(5, 10 + 600 + 40, fresh=100_000, read=500, model="gemini-4-hydrogen"),  # model switch, no pause
            ag_req(6, 10 + 600 + 60, fresh=100_000, read=500, model="gemini-4-hydrogen"),  # nothing changed, 20s: mid-turn eviction
        ]
        result = implicit(records)
        found = {c: v["requests"] for c, v in implicit_causes(result).items()}
        self.assertEqual(found, {"idle_gap": 1, "model_switch": 1, "mid_turn_eviction": 1})
        self.assertEqual(result["recache_requests"], 3)
        # lost = min(prev_input - cache_read, fresh_input) per event
        lost = implicit_causes(result)
        self.assertEqual(lost["idle_gap"]["lost_tokens"], 99_000)         # min(100000 - 1000, 100000)
        self.assertEqual(lost["model_switch"]["lost_tokens"], 99_500)         # min(prev input 100_000 - read 500, fresh 100_000)
        self.assertEqual(lost["mid_turn_eviction"]["lost_tokens"], 100_000)   # min(prev input 100_500 - read 500, fresh 100_000)

    def test_penalty_is_lost_tokens_times_input_minus_cache_read_rate(self):
        records = [ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 300, fresh=99_000, read=1_000)]
        result = implicit(records)
        entry = implicit_causes(result)["idle_gap"]
        self.assertEqual(entry["lost_tokens"], 99_000)
        self.assertAlmostEqual(entry["penalty_cost_usd"], 99_000 * self.NEON_PENALTY_PER_TOKEN, places=9)
        self.assertAlmostEqual(result["penalty_cost_usd"], 99_000 * self.NEON_PENALTY_PER_TOKEN, places=9)
        self.assertAlmostEqual(entry["share_of_penalty_cost"], 1.0)
        self.assertEqual(result["by_model"][0]["model"], "gemini-4-neon")
        self.assertAlmostEqual(result["by_model"][0]["penalty_cost_usd"], 99_000 * self.NEON_PENALTY_PER_TOKEN, places=9)
        self.assertEqual(result["sessions"][0]["recaches"], 1)
        self.assertEqual(result["sessions"][0]["longest_gap_minutes"], 5.0)

    def test_idle_threshold_is_three_minutes(self):
        just_under = implicit([ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 179, fresh=99_000, read=1_000)])
        exactly = implicit([ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 180, fresh=99_000, read=1_000)])
        self.assertEqual(set(implicit_causes(just_under)), {"mid_turn_eviction"})
        self.assertEqual(set(implicit_causes(exactly)), {"idle_gap"})

    def test_small_or_partial_drops_are_not_recaches(self):
        below_min = implicit([ag_req(1, 0, fresh=100, read=3_000), ag_req(2, 600, fresh=3_000, read=100)])
        partial = implicit([ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 600, fresh=60_000, read=40_000)])  # read >= 20% of prev
        mostly_cached = implicit([ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 600, fresh=6_000, read=500_000)])
        for result in (below_min, partial, mostly_cached):
            self.assertEqual(result["recache_requests"], 0, result["causes"])

    def test_checkpoint_and_limit_events_do_not_reset_context(self):
        records = [
            ag_req(1, 0, fresh=1_000, read=99_000),
            ag_req(2, 5, fresh=41, model="antigravity-checkpoint", output=0),        # tiny internal step in the middle
            ag_req(3, 10, fresh=0, read=0, output=0, limit_event=True),              # 429, zero tokens
            ag_req(4, 400, fresh=99_000, read=1_000),                                # real drop relative to request 1
        ]
        result = implicit(records)
        self.assertEqual({c: v["requests"] for c, v in implicit_causes(result).items()}, {"idle_gap": 1})
        self.assertEqual(implicit_causes(result)["idle_gap"]["lost_tokens"], 99_000)
        # the checkpoint is not an applicable request for a recache but never counted as a recache itself
        self.assertEqual(result["recache_requests"], 1)

    def test_subagents_are_their_own_threads(self):
        records = [ag_req(1, 0, fresh=1_000, read=99_000),
                   ag_req(2, 300, fresh=99_000, read=1_000, agent="worker:verifier")]  # a different prefix, not a drop
        self.assertEqual(implicit(records)["recache_requests"], 0)

    def test_unpriced_model_penalty_is_unknown_not_zero(self):
        records = [ag_req(1, 0, fresh=1_000, read=99_000, model="mystery-model"),
                   ag_req(2, 400, fresh=99_000, read=1_000, model="mystery-model")]
        result = implicit(records)
        self.assertEqual(result["recache_requests"], 1)
        self.assertIsNone(result["penalty_cost_usd"])
        self.assertIsNone(implicit_causes(result)["idle_gap"]["penalty_cost_usd"])
        self.assertEqual(implicit_causes(result)["idle_gap"]["unpriced_requests"], 1)

    def test_synthetic_identity_rows_are_excluded_not_counted(self):
        records = [ag_req(1, 0, fresh=1_000, read=99_000),
                   ag_req(2, 400, fresh=99_000, read=1_000, id_synthetic=True)]
        result = implicit(records)
        self.assertEqual(result["recache_requests"], 0)
        self.assertEqual(result["applicable"]["excluded_ambiguous_requests"], 1)

    def test_claude_ttl_what_if_and_totals_are_unaffected_by_antigravity_rows(self):
        from test_cache_spend import req as claude_req  # same T0/shape as the Claude cache-spend tests

        claude = [claude_req(1, 0, write=50_000), claude_req(2, 7, write=52_000)]
        base = cache_spend.analyze(claude, PRICE_TABLE)
        mixed = cache_spend.analyze(claude + [ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 400, fresh=99_000, read=1_000)], PRICE_TABLE)
        for key in ("applicable", "causes", "ttl_what_if", "recache_cost_usd", "cache_write_cost_usd", "by_model"):
            self.assertEqual(mixed[key], base[key], key)
        self.assertEqual(mixed["applicable"]["harness"], "claude")
        self.assertEqual(mixed["implicit_cache"]["recache_requests"], 1)
        # no 5m/1h what-if for Antigravity
        self.assertNotIn("ttl_what_if", mixed["implicit_cache"])
        self.assertTrue(any("5-minute vs 1-hour" in a for a in mixed["implicit_cache"]["assumptions"]))

    def test_scoped_counted_set_hides_requests_outside_the_scope(self):
        from tokenatlas import prompts

        records = [ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 400, fresh=99_000, read=1_000)]
        only_second = {prompts.ident(records[1])}
        result = implicit(records, counted=only_second)
        # the first request is outside the scope: it cannot be the basis of a recache attribution
        self.assertEqual(result["recache_requests"], 0)
        self.assertEqual(result["applicable"]["requests"], 1)

    def test_text_render_mentions_implicit_drops_and_no_ttl_advice(self):
        records = [ag_req(1, 0, fresh=1_000, read=99_000), ag_req(2, 400, fresh=99_000, read=1_000)]
        text = cache_spend.render_text(cache_spend.analyze(records, PRICE_TABLE))
        self.assertIn("Implicit cache drops", text)
        self.assertIn("idle", text.lower())

    def test_cli_cache_works_on_an_antigravity_only_history(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        app_dir = base / "home" / ".gemini" / "antigravity"
        cid = "c0c0c0c0-c0c0-4c0c-8c0c-c0c0c0c0c0c0"
        usages = [
            _pb_usage(fresh_input=1_000, cache_read=99_000, output=100, response_id="ic-1"),
            _pb_usage(fresh_input=99_000, cache_read=1_000, output=100, response_id="ic-2"),
        ]
        write_conv_db(
            app_dir / "conversations" / f"{cid}.db",
            cascade_id=cid,
            gen_rows=[(i, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[i + 1], exec_id="ex-1")) for i, u in enumerate(usages)],
            step_rows=[
                (0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="ex-1")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:10Z", usage=usages[0], exec_id="ex-1")),
                (2, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:10:10Z", usage=usages[1], exec_id="ex-1")),
            ],
        )
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(base / "home"), "USERPROFILE": str(base / "home"),
               "XDG_STATE_HOME": str(base / "state"), "ANTIGRAVITY_HOME": str(app_dir)}
        run = lambda *a: subprocess.run([sys.executable, "-m", "tokenatlas", *a], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(run("refresh", "--harness", "antigravity").returncode, 0)
        proc = run("cache", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["implicit_cache"]["recache_requests"], 1)
        self.assertEqual(result["implicit_cache"]["causes"][0]["cause"], "idle_gap")


class AntigravityReasoningShareTests(unittest.TestCase):
    """TOKEN-237: reasoning is a subset of output; the fact reports its share and API-equivalent cost without adding it twice."""

    def facts(self, records, **kw):
        result = insights.cost_facts(records, PRICE_TABLE, **kw)
        return {f["id"]: f for f in result["facts"]}, result

    def test_share_cost_and_breakdown_by_model_and_effort(self):
        records = [
            ag_req(1, 0, fresh=1_000, read=1_000, output=1_000, reasoning=700),                              # neon high  $15/M output
            ag_req(2, 60, fresh=1_000, read=1_000, output=1_000, reasoning=300, effort="medium"),            # neon medium
            ag_req(3, 120, fresh=1_000, read=1_000, output=2_000, reasoning=500, model="gemini-4-hydrogen"),  # hydrogen high $7.5/M
            ag_req(4, 180, fresh=1_000, read=1_000, output=400, reasoning=None),                             # reasoning not recorded
        ]
        facts, _ = self.facts(records)
        fact = facts["reasoning_share"]
        v = fact["values"]
        self.assertEqual((v["reasoning_tokens"], v["output_tokens"]), (1_500, 4_000))
        self.assertAlmostEqual(v["share"], 1_500 / 4_000)
        self.assertEqual((v["observed_requests"], v["unobserved_requests"]), (3, 1))
        self.assertAlmostEqual(v["reasoning_cost"], (700 + 300) * 15 / 1e6 + 500 * 7.5 / 1e6)
        self.assertTrue(v["cost_complete"])
        by = {(m["harness"], m["model"], m["effort"]): m for m in v["by_model"]}
        self.assertEqual(set(by), {("antigravity", "gemini-4-neon", "high"), ("antigravity", "gemini-4-neon", "medium"),
                                   ("antigravity", "gemini-4-hydrogen", "high")})
        self.assertEqual(by[("antigravity", "gemini-4-neon", "high")]["reasoning_tokens"], 700)
        self.assertAlmostEqual(by[("antigravity", "gemini-4-neon", "high")]["share"], 0.7)
        self.assertAlmostEqual(by[("antigravity", "gemini-4-hydrogen", "high")]["reasoning_cost"], 500 * 7.5 / 1e6)

    def test_reasoning_is_never_added_to_total_cost(self):
        with_reasoning = [ag_req(1, 0, fresh=1_000, read=1_000, output=1_000, reasoning=900)]
        without = [ag_req(1, 0, fresh=1_000, read=1_000, output=1_000, reasoning=None)]
        a, _ = self.facts(with_reasoning)
        b, _ = self.facts(without)
        self.assertEqual(a["cost_parts"]["values"]["parts"], b["cost_parts"]["values"]["parts"])
        self.assertNotIn("reasoning_share", b)  # nothing observed: omitted, not zero

    def test_zero_reasoning_and_zero_output_rows_are_omitted(self):
        facts, _ = self.facts([ag_req(1, 0, fresh=1_000, output=0, reasoning=0), ag_req(2, 10, fresh=1_000, output=50, reasoning=0)])
        self.assertNotIn("reasoning_share", facts)

    def test_unpriced_models_keep_tokens_but_lower_bound_the_cost(self):
        records = [ag_req(1, 0, fresh=1_000, output=1_000, reasoning=500),
                   ag_req(2, 10, fresh=1_000, output=1_000, reasoning=500, model="mystery-model")]
        v = self.facts(records)[0]["reasoning_share"]["values"]
        self.assertEqual(v["reasoning_tokens"], 1_000)
        self.assertFalse(v["cost_complete"])
        self.assertAlmostEqual(v["reasoning_cost"], 500 * 15 / 1e6)
        self.assertEqual((v["priced_observed_requests"], v["unpriced_observed_requests"]), (1, 1))

    def test_synthetic_ids_and_other_harnesses_follow_the_same_rules(self):
        records = [ag_req(1, 0, fresh=1_000, output=1_000, reasoning=500, id_synthetic=True),
                   ag_req(2, 10, fresh=1_000, output=1_000, reasoning=100)]
        v = self.facts(records)[0]["reasoning_share"]["values"]
        self.assertEqual(v["observed_requests"], 1)  # the ambiguous request is in no total
        self.assertEqual(v["reasoning_tokens"], 100)

    def test_redaction_name_callback_and_public_vocabulary_apply_to_the_breakdown(self):
        records = [ag_req(1, 0, fresh=10, output=100, reasoning=50, effort="private-effort"),
                   ag_req(2, 10, fresh=10, output=100, reasoning=50, harness="secret-harness")]
        v = self.facts(records, name=lambda provider, model: "redacted-model")[0]["reasoning_share"]["values"]
        for m in v["by_model"]:
            self.assertEqual(m["model"], "redacted-model")
            self.assertIn(m["harness"], insights.PUBLIC_HARNESS | {"other"})
            self.assertIn(m["effort"], insights.PUBLIC_EFFORT | {"other", "unknown"})
        self.assertNotIn("private-effort", json.dumps(v))
        self.assertNotIn("secret-harness", json.dumps(v))

    def test_fact_order_is_additive_and_renders_in_text(self):
        records = [ag_req(1, 0, fresh=1_000, read=1_000, output=1_000, reasoning=700)]
        result = insights.cost_facts(records, PRICE_TABLE)
        ids = [f["id"] for f in result["facts"]]
        self.assertLess(ids.index("cost_parts"), ids.index("reasoning_share"))
        text = insights.render_text(result)
        self.assertIn("reasoning tokens: 700 of 1,000 output tokens", text)
        self.assertIn("API-equivalent reasoning cost", text)

    def test_claude_only_history_is_unchanged(self):
        claude = ag_req(1, 0, fresh=1_000, output=1_000, reasoning=None, harness="claude", provider="anthropic", model="claude-sonnet-5")
        facts, _ = self.facts([claude])
        self.assertNotIn("reasoning_share", facts)


class AntigravitySwarmRoleAndCheckpointTests(unittest.TestCase):
    """TOKEN-238 (concrete swarm roles) and TOKEN-239 (CLI step_type 23 checkpoint is an explicit, unpriced model)."""

    PARENT = "d1d1d1d1-d1d1-4d1d-8d1d-d1d1d1d1d1d1"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Path(self.tmp.name).resolve() / "antigravity"

    def child(self, cid, *, kv=None, summary_agent=None, brief=None, brief_type="USER_INPUT", with_db=True):
        usage = _pb_usage(fresh_input=500, cache_read=100, output=50, response_id=f"resp-{cid[:8]}")
        kv = {"parent_cascade_id": self.PARENT, **(kv or {})}
        if with_db:
            write_conv_db(
                self.app / "conversations" / f"{cid}.db",
                cascade_id=cid,
                gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=usage, raw_model="gemini-4-neon", kv=kv)], step_indices=[1]))],
                step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="x")),
                           (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:03Z", usage=usage, exec_id="x"))],
            )
        if brief is not None:
            write_transcript(self.app, cid, [
                {"step_index": 0, "source": "SYSTEM" if brief_type == "SYSTEM_MESSAGE" else "USER_EXPLICIT",
                 "type": brief_type, "created_at": "2026-09-03T10:00:00Z", "content": brief},
            ])
        if summary_agent is not None:
            write_summary_db(self.app, [(cid, "t", json.dumps(["file:///w/app"]), "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT", self.PARENT, summary_agent, "antigravity")])

    def agent_of(self, cid):
        recs = [r for r in why.collect_antigravity(self.app, START, END) if r.session_id == cid]
        self.assertTrue(recs)
        return {r.agent for r in recs}

    def test_role_from_board_brief_you_are_and_leading_mention(self):
        cases = {
            "a1a1a1a1-0000-4000-8000-000000000001": ("@verifier We are on branch x. Run tests.", "worker:verifier"),
            "a1a1a1a1-0000-4000-8000-000000000002": ("Your assignment (recorded on the board as #5 for @core-cli): do things", "worker:core-cli"),
            "a1a1a1a1-0000-4000-8000-000000000003": ("You are monitor, one agent in a swarm working together.", "worker:monitor"),
            "a1a1a1a1-0000-4000-8000-000000000004": ("<USER_REQUEST>@web-pricing do the pricing</USER_REQUEST>", "worker:web-pricing"),
        }
        for cid, (brief, expected) in cases.items():
            with self.subTest(expected=expected):
                self.child(cid, kv={"subagent_type": "worker"}, brief=brief)
                self.assertEqual(self.agent_of(cid), {expected})

    def test_summary_agent_name_wins_over_transcript_and_non_generic_subagent_type_is_kept(self):
        cid_a = "b2b2b2b2-0000-4000-8000-000000000001"
        self.child(cid_a, kv={"subagent_type": "worker"}, summary_agent="verifier", brief="@monitor something")
        self.assertEqual(self.agent_of(cid_a), {"worker:verifier"})
        cid_b = "b2b2b2b2-0000-4000-8000-000000000002"
        self.child(cid_b, kv={"subagent_type": "researcher"}, brief="@monitor something")
        self.assertEqual(self.agent_of(cid_b), {"researcher"})

    def test_system_message_body_is_inspected_too(self):
        cid = "b3b3b3b3-0000-4000-8000-000000000001"
        self.child(cid, kv={"subagent_type": "worker"}, brief="You are this swarm's stall monitor.", brief_type="SYSTEM_MESSAGE")
        self.assertEqual(self.agent_of(cid), {"worker:monitor"})

    def test_unreliable_or_missing_brief_falls_back_to_plain_worker(self):
        cases = {
            "c3c3c3c3-0000-4000-8000-000000000001": "Please help me fix this bug in the parser.",
            "c3c3c3c3-0000-4000-8000-000000000002": "You are the best! @@@ nothing",
            "c3c3c3c3-0000-4000-8000-000000000003": "@" + "x" * 80,          # not a valid slug
            "c3c3c3c3-0000-4000-8000-000000000004": "@coordinator please check",  # a stop word is never a role
        }
        for cid, brief in cases.items():
            with self.subTest(brief=brief[:30]):
                self.child(cid, kv={"subagent_type": "worker"}, brief=brief)
                self.assertEqual(self.agent_of(cid), {"worker"})
        no_brief = "c3c3c3c3-0000-4000-8000-000000000005"
        self.child(no_brief, kv={"subagent_type": "worker"})
        self.assertEqual(self.agent_of(no_brief), {"worker"})

    def test_roles_are_sanitized_and_never_leak_free_text(self):
        cid = "d4d4d4d4-0000-4000-8000-000000000001"
        self.child(cid, kv={"subagent_type": "worker"}, brief="@Verifier;rm -rf /  SECRET PROMPT")
        agent = next(iter(self.agent_of(cid)))
        self.assertRegex(agent, r"^worker(:[a-z0-9][a-z0-9_-]{0,31})?$")
        self.assertNotIn("SECRET", agent)

    def test_main_conversations_keep_their_agent(self):
        cid = "e5e5e5e5-0000-4000-8000-000000000001"
        usage = _pb_usage(fresh_input=10, output=5, response_id="main-1")
        write_conv_db(self.app / "conversations" / f"{cid}.db", cascade_id=cid,
                      gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=usage, raw_model="gemini-4-neon")], step_indices=[0]))],
                      step_rows=[(0, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:00Z", usage=usage))])
        write_transcript(self.app, cid, [{"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "@verifier hi", "created_at": "2026-09-03T10:00:00Z"}])
        self.assertEqual(self.agent_of(cid), {"main"})

    def test_transcript_only_subagent_role(self):
        cid = "f6f6f6f6-0000-4000-8000-000000000001"
        write_summary_db(self.app, [(cid, "t", None, None, self.PARENT, None, None)])
        write_transcript(self.app, cid, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "@verifier run the suite"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:05Z", "model": "gemini-4-neon",
             "input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 10, "response_id": "t-role-1"},
        ])
        self.assertEqual(self.agent_of(cid), {"worker:verifier"})

    def test_harness_revision_was_bumped_so_old_rows_are_reimported(self):
        from tokenatlas import history
        self.assertGreaterEqual(history.HARNESS_REVISION["antigravity"], 2)

    def test_cli_step_type_23_checkpoint_has_an_explicit_unpriced_model(self):
        cid = "a7a7a7a7-0000-4000-8000-000000000001"
        self.app = self.app.parent / "antigravity-cli"
        ok = _pb_usage(fresh_input=2_000, cache_read=500, output=100, response_id="real-call", model_enum=7)
        checkpoint = _pb_usage(model_enum=1050, fresh_input=41, output=0, response_id=None)
        write_conv_db(
            self.app / "conversations" / f"{cid}.db", cascade_id=cid, source=17,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(model_enum=7, usage=ok, raw_model="gemini-4-neon")], step_indices=[1]))],
            step_rows=[
                (0, 14, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="x")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:03Z", usage=ok, exec_id="x")),
                (2, 23, 3, _pb_step_meta(completed_at="2026-09-03T10:00:04Z", usage=checkpoint, model_enum=1050, exec_id="x")),
            ],
        )
        recs = {r.model: r for r in why.collect_antigravity(self.app, START, END)}
        self.assertEqual(set(recs), {"gemini-4-neon", "antigravity-checkpoint"})
        self.assertEqual(recs["antigravity-checkpoint"].provider, "google")
        self.assertEqual(recs["antigravity-checkpoint"].entrypoint, "antigravity-cli")
        self.assertEqual(recs["antigravity-checkpoint"].fresh_input, 41)

    def test_explicit_source_int_beats_a_generic_root_directory_name(self):
        cid = "a9a9a9a9-0000-4000-8000-000000000001"
        u = _pb_usage(fresh_input=300, cache_read=100, output=20, response_id="src17")
        write_conv_db(
            self.app / "conversations" / f"{cid}.db", cascade_id=cid, source=17,  # CLI conversation stored under a dir named 'antigravity'
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[1]))],
            step_rows=[(1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:04Z", usage=u))],
        )
        self.assertEqual({r.entrypoint for r in why.collect_antigravity(self.app, START, END)}, {"antigravity-cli"})

    def test_step_23_with_a_real_gen_metadata_model_is_not_relabelled(self):
        cid = "a8a8a8a8-0000-4000-8000-000000000001"
        u = _pb_usage(fresh_input=300, cache_read=100, output=20, response_id="aux-real")
        write_conv_db(
            self.app / "conversations" / f"{cid}.db", cascade_id=cid,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-3.5-flash")], step_indices=[1]))],
            step_rows=[(1, 23, 3, _pb_step_meta(completed_at="2026-09-03T10:00:04Z", usage=u))],
        )
        self.assertEqual({r.model for r in why.collect_antigravity(self.app, START, END)}, {"gemini-3.5-flash"})

    def test_checkpoint_is_explicitly_unpriced_and_does_not_count_as_missing_price(self):
        table = pricing.load_prices()
        self.assertTrue(any(e["provider"] == "google" and e["model"] == "antigravity-checkpoint" for e in table.get("unpriced_models", ())))
        res = pricing.price_observation(ag_req(1, 0, fresh=41, model="antigravity-checkpoint", output=0), table)
        self.assertEqual(res["status"], "unpriced")
        self.assertTrue(res.get("explicit_unpriced"))
        self.assertIsNone(res["cost"])


class AntigravityOverheadFollowUpTests(unittest.TestCase):
    """TOKEN-236 (untruncated skill sizes + per-tool context) and TOKEN-239 (resilient floor pricing, static overhead items)."""

    SKILL = "/Users/dev/.agents/skills/native_swarm/SKILL.md"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.work = self.home / "work" / "app"
        self.work.mkdir(parents=True)
        self.app = self.home / ".gemini" / "antigravity"
        self.state = self.base / "state"

    def cli(self, *args):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.home), "USERPROFILE": str(self.home),
               "XDG_STATE_HOME": str(self.state)}
        proc = subprocess.run([sys.executable, "-m", "tokenatlas", *args], cwd=ROOT, env=env, capture_output=True, text=True)
        return proc.returncode, proc.stdout, proc.stderr

    def conversation(self, cid, *, checkpoint=False, only_checkpoint=False, model="gemini-4-neon"):
        calls = [] if only_checkpoint else [
            _pb_usage(fresh_input=19_000, cache_read=0, output=100, response_id=f"{cid[:8]}-1"),
            _pb_usage(fresh_input=500, cache_read=19_000, output=100, response_id=f"{cid[:8]}-2"),
            _pb_usage(fresh_input=500, cache_read=19_500, output=100, response_id=f"{cid[:8]}-3"),
        ]
        gen_rows, steps = [], [(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="x"))]
        for i, u in enumerate(calls):
            gen_rows.append((i, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model=model)], step_indices=[i + 1], exec_id="x")))
            steps.append((i + 1, 15, 3, _pb_step_meta(completed_at=f"2026-09-03T10:00:{10 + i:02d}Z", usage=u, exec_id="x")))
        if checkpoint:
            cp = _pb_usage(model_enum=1050, fresh_input=41, output=0)
            steps.append((len(steps), 23, 3, _pb_step_meta(completed_at="2026-09-03T10:00:30Z", usage=cp, model_enum=1050, exec_id="x")))
        write_conv_db(
            self.app / "conversations" / f"{cid}.db", cascade_id=cid,
            meta_blob=_pb_trajectory_meta_blob(workspace_uri=self.work.as_uri(), started_at="2026-09-03T10:00:00Z"),
            gen_rows=gen_rows, step_rows=steps)

    def transcripts(self, cid, *, full_chars=22_775, truncated_chars=4_100, with_full=True, extra_rows=()):
        def rows(chars, truncated):
            result_row = {"step_index": 2, "source": "TOOL", "type": "TOOL_RESULT", "created_at": "2026-09-03T10:00:05Z", "content": "s" * chars}
            if truncated:
                result_row["truncated_fields"] = ["content"]
            return [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "go"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:04Z",
                 "tool_calls": [{"name": "read_file", "arguments": {"Path": self.SKILL}}]},
                result_row,
                {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:06Z",
                 "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "SECRET_COMMAND_TEXT"}}]},
                {"step_index": 4, "source": "TOOL", "type": "TOOL_RESULT", "created_at": "2026-09-03T10:00:07Z", "content": "o" * 300},
                *extra_rows,
            ]
        logs = self.app / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "transcript.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows(truncated_chars, True)), encoding="utf-8")
        if with_full:
            (logs / "transcript_full.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows(full_chars, False)), encoding="utf-8")

    def overhead(self):
        self.assertEqual(self.cli("refresh", "--harness", "antigravity")[0], 0)
        code, out, err = self.cli("overhead", "--refresh", "--harness", "antigravity", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)["harnesses"]["antigravity"]

    def test_skill_size_uses_the_untruncated_full_transcript(self):
        cid = "11110000-0000-4000-8000-000000000001"
        self.conversation(cid)
        self.transcripts(cid)
        ag = self.overhead()
        skill = {s["name"]: s for s in ag["skill_uses"]}["native_swarm"]
        self.assertEqual(skill["median_chars"], 22_775)  # not the ~4.1 KB truncated copy
        self.assertAlmostEqual(skill["estimated_tokens"], 22_775 / 4)
        self.assertEqual(skill["source"], "exact")

    def test_truncated_transcript_is_the_fallback_when_no_full_file_exists(self):
        cid = "11110000-0000-4000-8000-000000000002"
        self.conversation(cid)
        self.transcripts(cid, with_full=False)
        ag = self.overhead()
        self.assertEqual({s["name"]: s for s in ag["skill_uses"]}["native_swarm"]["median_chars"], 4_100)

    def test_overhead_scan_unit_prefers_full_transcript(self):
        cid = "11110000-0000-4000-8000-000000000003"
        self.conversation(cid)
        self.transcripts(cid)
        rows = overhead.scan("antigravity", self.app)
        sessions = {r["session"]: r for r in rows}
        self.assertEqual([u["chars"] for u in sessions[cid]["skill_uses"]], [22_775])

    def test_per_tool_context_is_aggregated_without_content_or_paths(self):
        cid = "11110000-0000-4000-8000-000000000004"
        self.conversation(cid)
        self.transcripts(cid)
        ag = self.overhead()
        tools = {t["tool"]: t for t in ag["tool_context"]}
        self.assertEqual(tools["read_file"]["calls"], 1)
        self.assertEqual(tools["read_file"]["total_chars"], 22_775)
        self.assertEqual(tools["run_command"]["calls"], 1)
        self.assertEqual(tools["run_command"]["total_chars"], 300)
        self.assertEqual(tools["read_file"]["label"], "estimate")
        blob = json.dumps(ag)
        for leak in ("SECRET_COMMAND_TEXT", "/Users/dev", str(self.home)):
            self.assertNotIn(leak, blob)
        # ordered by injected size
        self.assertEqual([t["tool"] for t in ag["tool_context"]][:2], ["read_file", "run_command"])

    def test_unsafe_tool_names_are_not_stored(self):
        cid = "11110000-0000-4000-8000-000000000005"
        self.conversation(cid)
        self.transcripts(cid, extra_rows=[
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:08Z",
             "tool_calls": [{"name": "rm -rf /home/secret/stuff", "arguments": {}}]},
            {"step_index": 6, "source": "TOOL", "type": "TOOL_RESULT", "created_at": "2026-09-03T10:00:09Z", "content": "y" * 10},
        ])
        ag = self.overhead()
        self.assertFalse(any("secret" in t["tool"] for t in ag["tool_context"]))

    def test_tool_context_table_is_additive_and_old_databases_still_summarize(self):
        import sqlite3 as _sqlite

        con = _sqlite.connect(":memory:")
        con.executescript(
            "CREATE TABLE overhead_sessions (harness TEXT, session TEXT, is_subagent INTEGER, first_ts TEXT, floor_tokens INTEGER,"
            " floor_input INTEGER, floor_cache_write INTEGER, floor_cache_read INTEGER, calls INTEGER);"
            "CREATE TABLE overhead_items (harness TEXT, session TEXT, kind TEXT, chars INTEGER);"
            "CREATE TABLE overhead_skill_uses (harness TEXT, session TEXT, name TEXT, chars INTEGER, ts TEXT, source TEXT);")
        con.execute("INSERT INTO overhead_sessions VALUES ('antigravity','s',0,'2026-09-03T10:00:00Z',100,10,0,90,2)")
        result = overhead.summarize(con)
        self.assertEqual(result["harnesses"]["antigravity"]["tool_context"], [])

    def test_text_render_lists_tool_context(self):
        cid = "11110000-0000-4000-8000-000000000006"
        self.conversation(cid)
        self.transcripts(cid)
        self.assertEqual(self.cli("refresh", "--harness", "antigravity")[0], 0)
        code, out, err = self.cli("overhead", "--refresh", "--harness", "antigravity")
        self.assertEqual(code, 0, err)
        self.assertIn("tool  read_file", out)

    def test_floor_pricing_survives_one_tiny_unpriced_checkpoint_call(self):
        cid = "22220000-0000-4000-8000-000000000001"
        self.conversation(cid, checkpoint=True)
        self.transcripts(cid)
        ag = self.overhead()
        cost = ag["recurring_cost"]
        self.assertEqual((cost["sessions_priced"], cost["sessions_unpriced"]), (1, 0))
        self.assertIsNotNone(cost["cost"])
        self.assertEqual(ag["floor"]["median"], 19_000)  # the checkpoint is neither the floor nor a call
        # 3 priced calls -> 2 re-reads of the 19k floor at neon cache-read $0.15/M
        self.assertAlmostEqual(cost["cost"]["USD"], 2 * 19_000 * 0.15 / 1e6, places=9)

    def test_session_with_only_an_unpriced_checkpoint_stays_cost_unknown(self):
        cid = "22220000-0000-4000-8000-000000000002"
        self.conversation(cid, checkpoint=True, only_checkpoint=True)
        self.transcripts(cid)
        code, out, err = self.cli("refresh", "--harness", "antigravity")
        self.assertEqual(code, 0, err)
        code, out, err = self.cli("overhead", "--refresh", "--harness", "antigravity", "--json")
        self.assertEqual(code, 0, err)
        ag = json.loads(out)["harnesses"]["antigravity"]
        self.assertEqual(ag["sessions"], 1)
        # one call re-reads nothing: no non-zero USD may be invented from an unpriced checkpoint
        self.assertEqual((ag["recurring_cost"]["cost"] or {}).get("USD", 0), 0)

    def test_truly_unknown_model_session_is_still_unpriced(self):
        cid = "22220000-0000-4000-8000-000000000003"
        self.conversation(cid, model="mystery-model")
        self.transcripts(cid)
        ag = self.overhead()
        self.assertEqual(ag["recurring_cost"]["sessions_priced"], 0)
        self.assertEqual(ag["recurring_cost"]["sessions_unpriced"], 1)

    def test_static_instruction_files_are_measured_with_hashed_names_and_no_content(self):
        cid = "33330000-0000-4000-8000-000000000001"
        (self.work / "GEMINI.md").write_text("G" * 1234 + "TOP_SECRET_RULES", encoding="utf-8")
        (self.work / "AGENTS.md").write_text("A" * 500, encoding="utf-8")
        self.conversation(cid)
        self.transcripts(cid, extra_rows=[
            {"step_index": 9, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "2026-09-03T10:00:01Z",
             "content": "intro <user_rules>RULES_BODY_SECRET</user_rules> and <skills>SKILLS_BODY_SECRET</skills> end"},
        ])
        ag = self.overhead()
        self.assertTrue(ag["components_available"])
        kinds = ag["components"]
        self.assertIn("instructions", kinds)
        self.assertEqual(kinds["instructions"]["n"], 1)                       # one session ...
        self.assertEqual(kinds["instructions"]["median_chars"], 1250 + 500)   # ... with GEMINI.md and AGENTS.md summed
        self.assertEqual(kinds["user_rules"]["median_chars"], len("<user_rules>RULES_BODY_SECRET</user_rules>"))
        self.assertEqual(kinds["skills_listing"]["median_chars"], len("<skills>SKILLS_BODY_SECRET</skills>"))
        self.assertEqual(kinds["instructions"]["label"], "estimate")
        blob = json.dumps(ag)
        for leak in ("TOP_SECRET_RULES", "RULES_BODY_SECRET", "SKILLS_BODY_SECRET", str(self.work)):
            self.assertNotIn(leak, blob)
        # stored names are basename + path hash, never a directory
        con = sqlite3.connect(self.state / "tokenatlas" / "history.sqlite3")
        try:
            names = [r[0] for r in con.execute("SELECT name FROM overhead_items WHERE kind='instructions'")] if \
                "name" in {c[1] for c in con.execute("PRAGMA table_info(overhead_items)")} else []
        finally:
            con.close()
        for name in names:
            self.assertRegex(name, r"^(GEMINI|AGENTS)\.md#[0-9a-f]{10}$")

    def test_no_instruction_files_means_no_instruction_component(self):
        cid = "33330000-0000-4000-8000-000000000002"
        self.conversation(cid)
        self.transcripts(cid)
        ag = self.overhead()
        self.assertNotIn("instructions", ag["components"])


class AntigravityTurnContextFollowUpTests(unittest.TestCase):
    """TOKEN-236 / TOKEN-238 in turn_context and TOKEN-239 in prompt_text."""

    P = "aaaaaaaa-0000-4000-8000-000000000001"
    C = "bbbbbbbb-0000-4000-8000-000000000001"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Path(self.tmp.name).resolve() / "antigravity"

    def swarm(self, *, child_start="2026-09-03T10:00:30Z", child_calls=3):
        u1 = _pb_usage(fresh_input=100, output=10, response_id="p1")
        u2 = _pb_usage(fresh_input=100, output=10, response_id="p2")
        write_conv_db(
            self.app / "conversations" / f"{self.P}.db", cascade_id=self.P,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u1, raw_model="gemini-4-neon")], step_indices=[1], exec_id="A")),
                      (1, _pb_gen_metadata([_pb_gen_msg(usage=u2, raw_model="gemini-4-neon")], step_indices=[3], exec_id="B"))],
            step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="A")),
                       (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=u1, exec_id="A")),
                       (2, 101, 3, _pb_step_meta(created_at="2026-09-03T11:00:00Z", exec_id="B")),
                       (3, 15, 3, _pb_step_meta(completed_at="2026-09-03T11:00:05Z", usage=u2, exec_id="B"))])
        write_transcript(self.app, self.P, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "first"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:05Z", "content": "ok",
             "tool_calls": [{"name": "invoke_subagent", "arguments": {}}, {"name": "read_file", "arguments": {"Path": "/x"}},
                            {"name": "read_file", "arguments": {"Path": "/y"}}, {"name": "grep_search", "arguments": {}}]},
            {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T11:00:00Z", "content": "second"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T11:00:05Z", "content": "done"}])
        uc = _pb_usage(fresh_input=100, output=10, response_id="c1")
        write_conv_db(
            self.app / "conversations" / f"{self.C}.db", cascade_id=self.C,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=uc, raw_model="gemini-4-neon", kv={"parent_cascade_id": self.P})], step_indices=[1], exec_id="CE"))],
            step_rows=[(0, 101, 3, _pb_step_meta(created_at=child_start, exec_id="CE")),
                       (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:40Z", usage=uc, exec_id="CE"))])
        write_transcript(self.app, self.C, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": child_start, "content": "@x do"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:40Z",
             "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "ls"}}] * child_calls
                           + [{"name": "edit_file", "arguments": {}}, {"name": "search_web", "arguments": {}}]}])
        return [str(self.app / "conversations" / f"{self.P}.db"), str(self.app / "conversations" / f"{self.C}.db")]

    def test_parent_activity_stays_parent_only_and_children_are_additive(self):
        srcs = self.swarm()
        ctx = turn_context.turn_context("antigravity", srcs, self.P, "A")
        self.assertEqual(set(ctx["activity"]), {"shell", "edits", "web", "subagents"})
        self.assertEqual(ctx["activity"], {"shell": 0, "edits": 0, "web": 0, "subagents": 1})
        self.assertEqual(ctx["subagent_activity"], {"shell": 3, "edits": 1, "web": 1, "subagents": 0})

    def test_subagent_activity_is_omitted_when_no_child_files_are_present(self):
        srcs = self.swarm()
        ctx = turn_context.turn_context("antigravity", srcs[:1], self.P, "A")
        self.assertNotIn("subagent_activity", ctx)
        self.assertEqual(ctx["activity"]["subagents"], 1)

    def test_subagent_activity_belongs_only_to_the_turn_that_spawned_the_child(self):
        srcs = self.swarm()  # the child starts 30 s into turn A; turn B (11:00) spawned nothing
        ctx_b = turn_context.turn_context("antigravity", srcs, self.P, "B")
        sub = ctx_b.get("subagent_activity")
        self.assertFalse(sub and any(sub.values()), f"turn B must not inherit turn A's children: {sub}")

    def test_per_tool_counts_are_additive_safe_and_sorted(self):
        srcs = self.swarm()
        ctx = turn_context.turn_context("antigravity", srcs, self.P, "A")
        self.assertEqual(ctx["tool_counts"], {"read_file": 2, "grep_search": 1, "invoke_subagent": 1})
        self.assertEqual(list(ctx["tool_counts"])[0], "read_file")
        self.assertNotIn("tool_counts", turn_context.turn_context("antigravity", srcs, self.P, "B") or {})

    def test_hostile_tool_names_never_reach_tool_counts(self):
        srcs = self.swarm()
        write_transcript(self.app, self.P, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "first"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:05Z",
             "tool_calls": [{"name": "cat /etc/passwd; SECRET", "arguments": {}}, {"name": "read_file", "arguments": {}}]}])
        ctx = turn_context.turn_context("antigravity", srcs, self.P, "A")
        self.assertEqual(ctx["tool_counts"], {"read_file": 1})
        self.assertNotIn("SECRET", json.dumps(ctx))

    def test_prompt_text_resolves_app_2_0_step_101_with_an_offset_between_db_and_transcript(self):
        # the .db counts the user turn at step 0 and 4, the transcript numbers those same prompts 1 and 5
        u = _pb_usage(fresh_input=10, output=5, response_id="o1")
        u2 = _pb_usage(fresh_input=10, output=5, response_id="o2")
        cid = "cdcdcdcd-0000-4000-8000-000000000001"
        write_conv_db(
            self.app / "conversations" / f"{cid}.db", cascade_id=cid,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[2], exec_id="E1")),
                      (1, _pb_gen_metadata([_pb_gen_msg(usage=u2, raw_model="gemini-4-neon")], step_indices=[6], exec_id="E2"))],
            step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="E1")),
                       (2, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=u, exec_id="E1")),
                       (4, 101, 3, _pb_step_meta(created_at="2026-09-03T11:00:00Z", exec_id="E2")),
                       (6, 15, 3, _pb_step_meta(completed_at="2026-09-03T11:00:05Z", usage=u2, exec_id="E2"))])
        write_transcript(self.app, cid, [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:01Z", "content": "<USER_REQUEST>alpha prompt</USER_REQUEST>"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:05Z", "content": "a"},
            {"step_index": 5, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T11:00:01Z", "content": "<USER_REQUEST>beta prompt</USER_REQUEST>"},
            {"step_index": 7, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T11:00:05Z", "content": "b"}])
        db = str(self.app / "conversations" / f"{cid}.db")
        self.assertEqual(prompt_text.extract_prompt("antigravity", db, cid, "E1", limit=200), "alpha prompt")
        self.assertEqual(prompt_text.extract_prompt("antigravity", db, cid, "E2", limit=200), "beta prompt")
        ctx = turn_context.turn_context("antigravity", [db], cid, "E2")
        self.assertIsNotNone(ctx)

    def test_prompt_text_exact_step_match_and_unknown_turn(self):
        cid = "cdcdcdcd-0000-4000-8000-000000000002"
        u = _pb_usage(fresh_input=10, output=5, response_id="x1")
        write_conv_db(self.app / "conversations" / f"{cid}.db", cascade_id=cid,
                      gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[1], exec_id="E1"))],
                      step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="E1")),
                                 (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=u, exec_id="E1"))])
        write_transcript(self.app, cid, [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "exact one"}])
        db = str(self.app / "conversations" / f"{cid}.db")
        self.assertEqual(prompt_text.extract_prompt("antigravity", db, cid, "E1", limit=200), "exact one")
        self.assertIsNone(prompt_text.extract_prompt("antigravity", db, cid, "no-such-exec", limit=200))


class AntigravityReviewFindingsTests(unittest.TestCase):
    """Regressions found by the headless Claude CLI review of the branch (each reproduced before being routed)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Path(self.tmp.name).resolve() / "antigravity"

    def test_two_messages_in_one_gen_metadata_row_are_both_counted(self):
        cid = "12345678-0000-4000-8000-000000000001"
        a = _pb_usage(fresh_input=100, output=10, response_id="A")
        b = _pb_usage(fresh_input=200, output=20, response_id="B")
        row = _pb_gen_metadata([_pb_gen_msg(usage=a, raw_model="gemini-4-neon"), _pb_gen_msg(usage=b, raw_model="gemini-4-neon")],
                               step_indices=[1], exec_id="x")
        write_conv_db(self.app / "conversations" / f"{cid}.db", cascade_id=cid, gen_rows=[(0, row)],
                      step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="x")),
                                 (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=a, exec_id="x"))])
        recs = why.collect_antigravity(self.app, START, END)
        self.assertEqual(sorted(r.call_id for r in recs), ["A", "B"])
        self.assertEqual(sum(r.fresh_input for r in recs), 300)

    def test_step_usage_with_an_unknown_response_id_does_not_adopt_another_calls_metadata(self):
        cid = "12345678-0000-4000-8000-000000000002"
        b = _pb_usage(fresh_input=200, output=20, response_id="B")
        c = _pb_usage(fresh_input=300, output=30, response_id="C")
        row = _pb_gen_metadata([_pb_gen_msg(usage=b, raw_model="gemini-4-hydrogen")], step_indices=[1], exec_id="x")
        write_conv_db(self.app / "conversations" / f"{cid}.db", cascade_id=cid, gen_rows=[(0, row)],
                      step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="x")),
                                 (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=c, exec_id="x"))])
        recs = {r.call_id: r for r in why.collect_antigravity(self.app, START, END)}
        self.assertEqual(set(recs), {"B", "C"})                       # B is a billed call too: it must not be swallowed
        self.assertNotEqual(recs["C"].model, "gemini-4-hydrogen")      # C must not inherit B's model
        self.assertEqual(recs["B"].model, "gemini-4-hydrogen")

    def test_unrelated_conversation_without_a_parent_link_is_not_a_subagent_of_the_turn(self):
        P, C, X = "aaaaaaaa-0000-4000-8000-0000000000aa", "bbbbbbbb-0000-4000-8000-0000000000bb", "cccccccc-0000-4000-8000-0000000000cc"
        u = _pb_usage(fresh_input=10, output=5, response_id="p")
        write_conv_db(self.app / "conversations" / f"{P}.db", cascade_id=P,
                      gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[1], exec_id="A"))],
                      step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="A")),
                                 (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=u, exec_id="A"))])
        write_transcript(self.app, P, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "go"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:05Z", "content": "ok"}])
        for cid, parent in ((B := C, P), (X, None)):   # a real child, and an unrelated main conversation that merely overlaps in time
            uc = _pb_usage(fresh_input=10, output=5, response_id=f"r-{cid[:4]}")
            kv = {"parent_cascade_id": parent} if parent else {}
            write_conv_db(self.app / "conversations" / f"{cid}.db", cascade_id=cid,
                          gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=uc, raw_model="gemini-4-neon", kv=kv)], step_indices=[1], exec_id=f"e-{cid[:4]}"))],
                          step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:30Z", exec_id=f"e-{cid[:4]}")),
                                     (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:40Z", usage=uc, exec_id=f"e-{cid[:4]}"))])
            write_transcript(self.app, cid, [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:30Z", "content": "x"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:40Z",
                 "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "ls"}}] * (2 if parent else 7)}])
        srcs = [str(self.app / "conversations" / f"{c}.db") for c in (P, C, X)]
        ctx = turn_context.turn_context("antigravity", srcs, P, "A")
        self.assertEqual(ctx["subagent_activity"]["shell"], 2)  # only the real child's two commands, not the stranger's seven

    def test_overhead_pricing_dominant_model_change_is_limited_to_the_checkpoint(self):
        table = pricing.load_prices()

        def rec(model, provider="anthropic", harness="claude", session="s"):
            return {"harness": harness, "session": session, "provider": provider, "model": model, "tariff": None}

        # a Claude session whose main model has no price used to be unpriced; it must not be repriced at a minority model's rates
        records = [rec("mystery-model")] * 3 + [rec("claude-sonnet-5")]
        self.assertEqual(overhead._dominant(records, table)[("claude", "s")], ("anthropic", "mystery-model"))
        # the checkpoint never wins over real models, even when it is the most frequent
        cps = [rec("antigravity-checkpoint", "google", "antigravity", "g")] * 3 + [rec("gemini-4-neon", "google", "antigravity", "g")]
        self.assertEqual(overhead._dominant(cps, table)[("antigravity", "g")], ("google", "gemini-4-neon"))

    def test_overhead_cost_skips_only_the_antigravity_checkpoint_not_other_explicit_unpriced_models(self):
        table = pricing.load_prices()
        base = {"harness": "codex", "session": "s", "provider": "openai", "tariff": None, "warnings": [],
                "tokens": {"fresh_input": 1_000, "cache_read": 0, "cache_write": 0, "output": 10, "reasoning": 0}}
        priced_model = next(e["model"] for e in table["models"] if e["provider"] == "openai" and not e["free"] and e.get("input"))
        joined = overhead._joined([dict(base, model=priced_model), dict(base, model="codex-auto-review")], table)
        self.assertIsNone(joined[("codex", "s")]["cost"], "an unpriced Codex Auto-review call must keep the session cost unknown")
        ag = dict(base, harness="antigravity", provider="google")
        joined = overhead._joined([dict(ag, model="gemini-4-neon"), dict(ag, model="antigravity-checkpoint")], table)
        self.assertIsNotNone(joined[("antigravity", "s")]["cost"])

    def test_plan_set_only_offers_harnesses_whose_manual_plan_is_used(self):
        proc = subprocess.run([sys.executable, "-m", "tokenatlas", "plan", "set", "--help"], cwd=ROOT, capture_output=True, text=True)
        self.assertIn("antigravity", proc.stdout)
        self.assertNotIn("codex", proc.stdout.split("--harness", 1)[1].split("}", 1)[0])  # codex plans come from snapshots only

    def test_transcript_full_jsonl_resolves_its_app_dir_for_titles_and_summaries(self):
        cid = "99999999-0000-4000-8000-000000000001"
        logs = self.app / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        (logs / "transcript_full.jsonl").write_text("", encoding="utf-8")
        self.assertEqual(why._antigravity_app_dir(logs / "transcript_full.jsonl"), self.app.resolve())


class AntigravityReviewRound2Tests(unittest.TestCase):
    """Findings of the second headless Claude CLI review round."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.app = self.base / "home" / ".gemini" / "antigravity"

    def test_step_and_gen_metadata_based_call_ids_are_stable_not_synthetic(self):
        cid = "56565656-0000-4000-8000-000000000001"
        no_id = _pb_usage(fresh_input=100, cache_read=10, output=5)                 # no response id anywhere
        write_conv_db(
            self.app / "conversations" / f"{cid}.db", cascade_id=cid,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=_pb_usage(fresh_input=50, output=5), raw_model="gemini-4-neon")], step_indices=[9]))],
            step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="x")),
                       (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=no_id, exec_id="x"))])
        recs = why.collect_antigravity(self.app, START, END)
        self.assertEqual(len(recs), 2)
        self.assertEqual({r.call_id.split(":")[1] for r in recs}, {"step", "gm"})
        self.assertFalse(any(r.id_synthetic for r in recs), "deterministic ids must count in insights/cache/reasoning totals")

    def test_one_gen_metadata_entry_covering_several_steps_does_not_drop_later_steps(self):
        cid = "56565656-0000-4000-8000-000000000002"
        s1, s2 = _pb_usage(fresh_input=100, output=10), _pb_usage(fresh_input=200, output=20)   # per-step usage without response ids
        entry = _pb_usage(fresh_input=100, output=10, response_id="G")
        write_conv_db(
            self.app / "conversations" / f"{cid}.db", cascade_id=cid,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=entry, raw_model="gemini-4-neon")], step_indices=[1, 2], exec_id="x"))],
            step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="x")),
                       (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=s1, exec_id="x")),
                       (2, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:09Z", usage=s2, exec_id="x"))])
        recs = why.collect_antigravity(self.app, START, END)
        self.assertEqual(sorted(r.fresh_input for r in recs), [100, 200])
        self.assertEqual(len({r.call_id for r in recs}), 2)

    def test_effort_suffix_is_not_stripped_from_models_that_are_priced_with_that_suffix(self):
        table = pricing.load_prices()
        self.assertTrue(any(e["model"] == "gpt-5.1-codex-max" for e in table["models"]), "fixture assumes a separately priced -max model")
        self.assertEqual(why._antigravity_model_and_effort("gpt-5.1-codex-max"), ("gpt-5.1-codex-max", "unknown"))
        self.assertEqual(why._antigravity_model_and_effort("gemini-4-neon-high"), ("gemini-4-neon", "high"))
        self.assertEqual(why._antigravity_model_and_effort("gemini-4-hydrogen-tiered-high"), ("gemini-4-hydrogen", "high"))
        self.assertEqual(why._antigravity_model_and_effort("claude-opus-5-5-medium"), ("claude-opus-5-5", "medium"))

    def test_prompt_store_round_trips_tool_counts_and_subagent_activity(self):
        from tokenatlas import prompt_store

        ctx = {"title": "t", "activity": {"shell": 1, "edits": 0, "web": 0, "subagents": 2},
               "subagent_activity": {"shell": 3, "edits": 1, "web": 0, "subagents": 0},
               "tool_counts": {"read_file": 4, "grep_search": 1, "cat /etc/passwd; SECRET": 9, "x" * 200: 1}}
        norm = prompt_store._norm_context(ctx)
        self.assertEqual(norm["subagent_activity"], {"shell": 3, "edits": 1, "web": 0, "subagents": 0})
        self.assertEqual(norm["tool_counts"], {"read_file": 4, "grep_search": 1})   # allowlisted names only
        self.assertNotIn("subagent_activity", prompt_store._norm_context({"title": "t"}) or {})  # still additive

    def test_top_keep_text_with_text_exposes_subagent_activity_and_tool_counts_end_to_end(self):
        P, C = "aaaaaaaa-0000-4000-8000-0000000000a1", "bbbbbbbb-0000-4000-8000-0000000000b1"
        u = _pb_usage(fresh_input=1_000, cache_read=500, output=50, response_id="p-1")
        uc = _pb_usage(fresh_input=1_000, cache_read=500, output=50, response_id="c-1")
        write_conv_db(
            self.app / "conversations" / f"{P}.db", cascade_id=P,
            meta_blob=_pb_trajectory_meta_blob(workspace_uri=(self.base / "w").as_uri(), started_at="2026-09-03T10:00:00Z"),
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=u, raw_model="gemini-4-neon")], step_indices=[1], exec_id="A"))],
            step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:00Z", exec_id="A")),
                       (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:05Z", usage=u, exec_id="A"))])
        write_transcript(self.app, P, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:00Z", "content": "<USER_REQUEST>do the swarm thing</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:05Z", "content": "ok",
             "tool_calls": [{"name": "invoke_subagent", "arguments": {}}, {"name": "read_file", "arguments": {"Path": "/x"}}]}])
        write_conv_db(
            self.app / "conversations" / f"{C}.db", cascade_id=C,
            gen_rows=[(0, _pb_gen_metadata([_pb_gen_msg(usage=uc, raw_model="gemini-4-neon", kv={"parent_cascade_id": P})], step_indices=[1], exec_id="CE"))],
            step_rows=[(0, 101, 3, _pb_step_meta(created_at="2026-09-03T10:00:30Z", exec_id="CE")),
                       (1, 15, 3, _pb_step_meta(completed_at="2026-09-03T10:00:40Z", usage=uc, exec_id="CE"))])
        write_transcript(self.app, C, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-09-03T10:00:30Z", "content": "@x go"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-09-03T10:00:40Z",
             "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "ls"}}] * 3}])
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.base / "home"), "USERPROFILE": str(self.base / "home"),
               "XDG_STATE_HOME": str(self.base / "state")}
        run = lambda *a: subprocess.run([sys.executable, "-m", "tokenatlas", *a], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(run("refresh", "--harness", "antigravity").returncode, 0)
        proc = run("top", "--harness", "antigravity", "--start", "2026-01-01", "--end", "2027-01-01", "--keep-text", "--with-text", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        prompt = json.loads(proc.stdout)["prompts"][0]
        self.assertEqual(prompt["subagents"], 1)
        ctx = prompt["context"]
        self.assertEqual(ctx["activity"]["subagents"], 1)
        self.assertEqual(ctx["activity"]["shell"], 0)
        self.assertEqual(ctx.get("subagent_activity"), {"shell": 3, "edits": 0, "web": 0, "subagents": 0})
        self.assertEqual(ctx.get("tool_counts"), {"invoke_subagent": 1, "read_file": 1})

    def test_mixed_claude_and_gemini_conversation_keeps_per_call_provider_and_5h_reset(self):
        cid = "d8367e8b-2ce4-44ab-ab12-007fa4686597"
        u_gem = _pb_usage(fresh_input=460000, cache_read=0, output=430, reasoning=310, response_id="resp-gem-1")
        u_cl = _pb_usage(fresh_input=900, cache_read=456000, output=500, response_id="req_vrtx_011")
        err_429 = (
            "transport error (ResourceExhausted, HTTP 429): 5-hour third-party usage limit reached. "
            "Switch to Gemini models or wait for your limit to reset. Resets in 4h4m50s."
        )
        db = write_conv_db(
            self.app / "conversations" / f"{cid}.db",
            cascade_id=cid,
            gen_rows=[
                (0, _pb_gen_metadata([_pb_gen_msg(
                    usage=u_gem, raw_model="gemini-4-neon", display_model="Gemini 4 Neon (High)",
                    kv={"used_claude": "true", "used_non_gemini_model": "true"},
                )], step_indices=[1], exec_id="T1")),
                (1, _pb_gen_metadata([_pb_gen_msg(
                    usage=u_cl, raw_model="claude-sonnet-5-5-high", display_model="Claude Sonnet 5.5 (High)",
                    kv={"used_claude": "true", "used_non_gemini_model": "true"},
                )], step_indices=[2], exec_id="T1")),
                (2, _pb_gen_metadata([_pb_gen_msg(
                    raw_model="", display_model="Claude Sonnet 5.5 (High)",
                    errors=[err_429],
                    kv={"used_claude": "true", "used_non_gemini_model": "true"},
                )], step_indices=[3], exec_id="T1")),
            ],
            step_rows=[
                (0, 101, 3, _pb_step_meta(created_at="2026-12-12T21:00:00Z", exec_id="T1")),
                (1, 15, 3, _pb_step_meta(completed_at="2026-12-12T21:01:00Z", usage=u_gem, exec_id="T1")),
                (2, 15, 3, _pb_step_meta(completed_at="2026-12-12T21:02:00Z", usage=u_cl, exec_id="T1")),
                (3, 15, 3, _pb_step_meta(completed_at="2026-12-12T21:18:55Z", exec_id="T1")),
            ],
            wal=True,
            checkpoint=True,
        )
        records = why.collect_antigravity(self.app, START, END, paths=[db])
        by_id = {r.call_id: r for r in records}
        self.assertEqual(by_id["resp-gem-1"].provider, "google")
        self.assertEqual(by_id["resp-gem-1"].model, "gemini-4-neon")
        self.assertEqual(by_id["req_vrtx_011"].provider, "anthropic")
        self.assertEqual(by_id["req_vrtx_011"].model, "claude-sonnet-5-5")
        lim = [r for r in records if r.quota][0]
        self.assertEqual(lim.provider, "anthropic")
        self.assertEqual(lim.model, "claude-sonnet-5-5")
        self.assertEqual(lim.quota["reached"], "five_hour")
        self.assertEqual(lim.quota["limit_id"], "third_party")
        self.assertEqual(lim.quota["resets_at"], "2026-12-13T01:23:45+00:00")
        self.assertEqual(lim.quota["windows"], [{
            "slot": "five_hour", "minutes": 300, "used_percent": 100, "resets_at": "2026-12-13T01:23:45+00:00",
        }])
        # Removing empty sidecars then reading must not recreate -wal or -shm
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        records_again = why.collect_antigravity(self.app, START, END, paths=[db])
        self.assertEqual(len(records_again), len(records))
        self.assertFalse(Path(str(db) + "-wal").exists())
        self.assertFalse(Path(str(db) + "-shm").exists())

        # Verify Gemini limit_id patterns and weekly/individual precedence
        for msg in (
            "Gemini 3.5 Flash quota exceeded",
            "gemini-4-neon quota exceeded",
            "quota exceeded for Gemini models",
            "Gemini Pro quota exceeded",
        ):
            q = why._antigravity_limit_quota(msg)
            self.assertIsNotNone(q, msg)
            self.assertEqual(q["limit_id"], "gemini", msg)
        q_sw = why._antigravity_limit_quota("5-hour usage limit reached. Switch to Gemini models.")
        self.assertEqual(q_sw["reached"], "five_hour")
        self.assertIsNone(q_sw["limit_id"])
        q_ind_wk = why._antigravity_limit_quota("individual weekly quota reached")
        self.assertEqual(q_ind_wk["reached"], "weekly")
        self.assertEqual(q_ind_wk["windows"][0]["minutes"], 10080)

    def test_antigravity_buckets_post_reset_and_future_reset_window_math(self):
        from tokenatlas import pricing, usage

        table = pricing.load_prices()
        now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

        def ag_rec(i, ts, provider="google", model="gemini-4-neon", fresh_input=1000, output=100):
            return dict(
                id=f"ag-{i}", ts=ts, harness="antigravity", provider=provider, model=model,
                project_id="/work/p", project_label="p", session="s1", parent_session=None,
                turn_id=f"t{i}", turn_confidence="observed", effort="medium", thread_kind="main",
                agent="a", origin="antigravity-app",
                tokens=dict(fresh_input=fresh_input, cache_read=0, cache_write=0, output=output, reasoning=0),
                complete=True, id_synthetic=False, warnings=[], raw_usage={}, machine="m",
            )

        def ag_reset(i, ts, resets_at, limit_id="gemini", reached="weekly", minutes=10080):
            return dict(
                id=f"ev-{i}", ts=ts, harness="antigravity", provider="google" if limit_id == "gemini" else "anthropic",
                model="gemini-4-neon" if limit_id == "gemini" else "claude-sonnet-5-5",
                quota=dict(status="rejected", limit_id=limit_id, reached=reached, resets_at=resets_at,
                           windows=[dict(minutes=minutes, used_percent=100.0, resets_at=resets_at)]),
            )

        # Case 1: past reset inside last 7d -> lo = latest_reset_at (excludes pre-reset traffic)
        recs = [
            ag_rec(1, "2026-12-15T10:00:00+00:00", fresh_input=9000),  # before reset on Dec 18
            ag_rec(2, "2026-12-19T10:00:00+00:00", fresh_input=1500),  # after reset on Dec 18
            # Third-party: future 5h reset at 16:30 (NOW=12:00) -> rolling trailing lo = 07:00
            ag_rec(3, "2026-12-20T06:00:00+00:00", provider="anthropic", model="claude-sonnet-5-5", fresh_input=5000),
            ag_rec(4, "2026-12-20T10:00:00+00:00", provider="anthropic", model="claude-sonnet-5-5", fresh_input=700),
        ]
        events = [
            ag_reset(1, "2026-12-17T10:00:00+00:00", "2026-12-18T12:00:00+00:00", limit_id="gemini", reached="weekly", minutes=10080),
            ag_reset(2, "2026-12-20T11:30:00+00:00", "2026-12-20T16:30:00+00:00", limit_id="third_party", reached="five_hour", minutes=300),
        ]
        ag = usage.antigravity_buckets(recs, table, now=now, quota_events=events)
        g7 = ag["7d"]["gemini"]
        self.assertEqual(g7["requests"], 1)
        self.assertEqual(g7["total_tokens"], 1600)
        self.assertTrue(g7["anchored_to_reset"])
        self.assertEqual(g7["window_start"], "2026-12-18T12:00:00+00:00")

        # Future reset 16:30 at NOW=12:00 uses rolling now - 5h (includes 10:00 request, excludes 06:00)
        tp5 = ag["5h"]["third_party"]
        self.assertEqual(tp5["requests"], 1)
        self.assertEqual(tp5["total_tokens"], 800)
        self.assertFalse(tp5["anchored_to_reset"])
        self.assertEqual(tp5["window_start"], "2026-12-20T07:00:00+00:00")

        # Far-future reset (> now + 5h) still uses trailing now - 5h, never lo > now
        far_ev = [ag_reset(4, "2026-12-20T11:50:00+00:00", "2026-12-21T02:00:00+00:00", limit_id="third_party", reached="five_hour", minutes=300)]
        ag_far = usage.antigravity_buckets(recs, table, now=now, quota_events=far_ev)
        self.assertFalse(ag_far["5h"]["third_party"]["anchored_to_reset"])
        self.assertEqual(ag_far["5h"]["third_party"]["window_start"], "2026-12-20T07:00:00+00:00")
        self.assertEqual(ag_far["5h"]["third_party"]["requests"], 1)

        # Bucket without reset falls back to trailing rolling window (anchored_to_reset=False)
        g5 = ag["5h"]["gemini"]
        self.assertFalse(g5["anchored_to_reset"])
        self.assertEqual(g5["window_start"], "2026-12-20T07:00:00+00:00")

        # Past reset older than span falls back to now - span
        old_ev = [ag_reset(3, "2026-12-01T10:00:00+00:00", "2026-12-02T10:00:00+00:00", limit_id="gemini", reached="weekly", minutes=10080)]
        ag_old = usage.antigravity_buckets(recs[:2], table, now=now, quota_events=old_ev)
        self.assertFalse(ag_old["7d"]["gemini"]["anchored_to_reset"])
        self.assertEqual(ag_old["7d"]["gemini"]["window_start"], "2026-12-13T12:00:00+00:00")
        self.assertEqual(ag_old["7d"]["gemini"]["requests"], 2)

        # Text rendering distinguishes post-reset vs active future reset
        built = usage.build(recs, table, now=now, quota_events=events)
        text = usage.render_text(built, tz=timezone.utc)
        self.assertIn("[since reset ", text)
        self.assertIn("[reset ", text)


if __name__ == "__main__":
    unittest.main()
