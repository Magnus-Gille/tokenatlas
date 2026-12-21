import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from tokenatlas import cloud_sync, why
from tokenatlas.history import History

ROOT = Path(__file__).resolve().parent
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = datetime(2027, 1, 1, tzinfo=timezone.utc)

sys.path.insert(0, str(ROOT / "scripts"))
import antigravity_cloud_digest as ag_digest  # noqa: E402


class GeminiCliCollectorTests(unittest.TestCase):
    def test_discovers_gemini_cli_and_excludes_antigravity(self):
        with tempfile.TemporaryDirectory() as tmp:
            gemini_home = Path(tmp) / ".gemini"
            cli_session = gemini_home / "tmp" / "projhash1" / "chats" / "session-2026-12-20.json"
            cli_session.parent.mkdir(parents=True)
            cli_session.write_text(json.dumps({"sessionId": "g-1", "messages": []}), encoding="utf-8")

            for ag_dir in ("antigravity", "antigravity-cli", "antigravity-ide"):
                fake = gemini_home / ag_dir / "tmp" / "p" / "chats" / "session-should-ignore.json"
                fake.parent.mkdir(parents=True)
                fake.write_text(json.dumps({"sessionId": "ag-bad", "messages": []}), encoding="utf-8")

            found = why.gemini_sources(gemini_home)
            self.assertEqual(found, [cli_session])
            self.assertEqual(why.gemini_sources(gemini_home / "antigravity"), [])

    def test_normalizes_gemini_api_and_cli_token_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tmp"
            sf = root / "proj123" / "chats" / "session-1.json"
            sf.parent.mkdir(parents=True)
            sf.write_text(json.dumps({
                "sessionId": "gem-sess-1",
                "projectHash": "projhash-abc",
                "startTime": "2026-12-20T10:00:00Z",
                "messages": [
                    {"id": "u1", "type": "user", "timestamp": "2026-12-20T10:00:01Z", "content": "hi"},
                    {
                        "id": "m1",
                        "type": "gemini",
                        "timestamp": "2026-12-20T10:00:05Z",
                        "model": "gemini-2.5-pro",
                        # CLI shape: input=1000 includes cached=600 -> fresh=400; thoughts=120 folded into output=80+120=200
                        "tokens": {"input": 1000, "cached": 600, "output": 80, "thoughts": 120, "total": 1200},
                    },
                    {
                        "id": "m2",
                        "type": "gemini",
                        "timestamp": "2026-12-20T10:00:10Z",
                        "model": "gemini-2.5-flash",
                        # API usageMetadata shape
                        "usageMetadata": {
                            "promptTokenCount": 500,
                            "cachedContentTokenCount": 100,
                            "candidatesTokenCount": 40,
                            "thoughtsTokenCount": 10,
                            "totalTokenCount": 550,
                        },
                    },
                ],
            }), encoding="utf-8")

            records = why.collect_gemini(root, START, END)
            self.assertEqual(len(records), 2)
            r1, r2 = records
            self.assertEqual((r1.harness, r1.provider, r1.entrypoint), ("gemini", "google", "gemini-cli"))
            self.assertEqual((r1.fresh_input, r1.cache_read, r1.cache_write, r1.output, r1.reasoning), (400, 600, 0, 200, 120))
            self.assertEqual(r1.total_tokens, 1200)
            self.assertEqual(r1.turn_id, "u1")

            self.assertEqual((r2.fresh_input, r2.cache_read, r2.cache_write, r2.output, r2.reasoning), (400, 100, 0, 50, 10))
            self.assertEqual(r2.total_tokens, 550)

            db = Path(tmp) / "history.sqlite3"
            with History(db) as hist:
                res = hist.refresh("gemini", root)
                self.assertEqual(res["status"], "ok")
                self.assertEqual(res["observations_seen"], 2)
                obs = hist.records(harness="gemini")
                self.assertEqual(len(obs), 2)
                self.assertEqual(obs[0]["tokens"]["fresh_input"], 400)
                self.assertEqual(obs[0]["tokens"]["output"], 200)
                self.assertEqual(obs[0]["tokens"]["reasoning"], 120)

    def test_history_normalize_flags_cache_exceeds_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sf = root / "session-bad.json"
            sf.write_text(json.dumps({
                "sessionId": "gem-bad",
                "messages": [{
                    "id": "m1",
                    "type": "gemini",
                    "timestamp": "2026-12-20T10:00:05Z",
                    "model": "gemini-2.5-pro",
                    "usageMetadata": {"promptTokenCount": 50, "cachedContentTokenCount": 100, "candidatesTokenCount": 10},
                }],
            }), encoding="utf-8")
            db = root / "history.sqlite3"
            with History(db) as hist:
                hist.refresh("gemini", root)
                obs = hist.records(harness="gemini")
                self.assertEqual(len(obs), 1)
                self.assertIn("cache_exceeds_input", obs[0]["warnings"])


class OtelMergePrecedenceTests(unittest.TestCase):
    def test_local_transcript_wins_over_claude_otel_on_request_id_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            otel_row = {
                "type": "assistant",
                "uuid": "otel_abc",
                "requestId": "req-shared-1",
                "sessionId": "s1",
                "entrypoint": "claude-otel",
                "timestamp": "2026-12-20T12:00:10Z",  # slightly later timestamp
                "message": {
                    "id": "req-shared-1",
                    "model": "claude-sonnet-5-5",
                    "role": "assistant",
                    "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 5},
                },
            }
            local_row = {
                "type": "assistant",
                "uuid": "loc_1",
                "requestId": "req-shared-1",
                "sessionId": "s1",
                "cwd": "/repo/tokenatlas",
                "entrypoint": "cli",
                "timestamp": "2026-12-20T12:00:05Z",
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-5-5",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 25, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 5},
                },
            }
            (root / "a_local.jsonl").write_text(json.dumps(local_row) + "\n", encoding="utf-8")
            (root / "z_otel.jsonl").write_text(json.dumps(otel_row) + "\n", encoding="utf-8")
            recs = why.collect_claude(root, START, END)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].entrypoint, "cli")
            self.assertEqual(recs[0].cwd, "/repo/tokenatlas")
            self.assertEqual(recs[0].output, 25)
            self.assertTrue(recs[0].output_final)

    def test_local_row_with_none_entrypoint_not_overwritten_by_claude_otel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_no_ep = {
                "type": "assistant",
                "uuid": "loc_none",
                "requestId": "req-none-ep",
                "sessionId": "s1",
                "cwd": "/repo/local",
                "timestamp": "2026-12-20T12:00:05Z",
                "message": {
                    "id": "msg_none",
                    "model": "claude-sonnet-5-5",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 25, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                },
            }
            otel_row = {
                "type": "assistant",
                "uuid": "otel_none",
                "requestId": "req-none-ep",
                "sessionId": "s1",
                "entrypoint": "claude-otel",
                "timestamp": "2026-12-20T12:00:10Z",
                "message": {
                    "id": "req-none-ep",
                    "model": "claude-opus-5-5",
                    "role": "assistant",
                    "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                },
            }
            (root / "a_local.jsonl").write_text(json.dumps(local_no_ep) + "\n", encoding="utf-8")
            (root / "z_otel.jsonl").write_text(json.dumps(otel_row) + "\n", encoding="utf-8")
            recs = why.collect_claude(root, START, END)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].entrypoint, "unknown")  # not clobbered to claude-otel
            self.assertEqual(recs[0].model, "claude-sonnet-5-5")
            self.assertEqual(recs[0].cwd, "/repo/local")


class CodexCloudDigestTests(unittest.TestCase):
    def test_text_free_allowlist_and_idempotent_dedupe_key(self):
        raw = {
            "session_id": "cx-task-1",
            "turn_id": "turn-1",
            "request_id": "req-1",
            "timestamp": "2026-12-20T11:00:00Z",
            "model": "gpt-5.4",
            "effort": "high",
            "cwd": "/home/user/myrepo",
            "input_tokens": 1000,
            "cached_input_tokens": 400,
            "cache_write_input_tokens": 0,
            "output_tokens": 200,
            "reasoning_output_tokens": 50,
            "prompt": "SECRET PROMPT",
            "diff": "SECRET DIFF",
        }
        d1 = why.codex_cloud_digest_row(raw)
        d2 = why.codex_cloud_digest_row(dict(raw, prompt="DIFFERENT SECRET"))
        self.assertIsNotNone(d1)
        self.assertEqual(d1["origin"], "codex-cloud")
        self.assertEqual(d1["cwd"], "cloud:myrepo")
        self.assertEqual(d1["dedupe_key"], d2["dedupe_key"])
        self.assertNotIn("SECRET", json.dumps(d1))

        recs = why.collect_codex_cloud_digest([raw, raw])
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r.harness, r.provider, r.entrypoint), ("codex", "openai", "codex-cloud"))
        self.assertEqual((r.fresh_input, r.cache_read, r.cache_write, r.output, r.reasoning), (600, 400, 0, 200, 50))


class AntigravityCloudDigestShippingTests(unittest.TestCase):
    def test_refuses_symlinks_and_main_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target_dir = base / "real_dir"
            target_dir.mkdir()
            secret_file = base / "secret.txt"
            secret_file.write_text("KEEP", encoding="utf-8")

            tr = base / "transcript.jsonl"
            tr.write_text(json.dumps({
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T12:00:00Z",
                "model": "gemini-4-neon",
                "input_tokens": 100,
                "output_tokens": 20,
            }) + "\n", encoding="utf-8")

            # Symlinked state directory must be refused without writing into target_dir.
            sym_state = base / "sym_state"
            sym_state.symlink_to(target_dir)
            self.assertEqual(ag_digest.run({"conversationId": "c1", "transcriptPath": str(tr)}, state=sym_state), 0)
            self.assertEqual(list(target_dir.iterdir()), [])

            # Symlinked pending/spool/offset/lock files must be refused.
            state = base / "state"
            state.mkdir(mode=0o700)
            (state / "c2.pending.jsonl").symlink_to(secret_file)
            (state / "c2.offset").symlink_to(secret_file)
            self.assertEqual(ag_digest.run({"conversationId": "c2", "transcriptPath": str(tr)}, state=state), 0)
            self.assertEqual(secret_file.read_text(encoding="utf-8"), "KEEP")

            import io
            with mock.patch.dict(os.environ, {"TOKENATLAS_ANTIGRAVITY_CLOUD_STATE": str(sym_state)}), \
                 mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"conversationId": "c3", "transcriptPath": str(tr)}))):
                self.assertEqual(ag_digest.main(), 0)

    def test_ships_batches_handles_413_429_and_401(self):
        responses = []
        received_batches = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                lines = [l for l in body.splitlines() if l.strip()]
                received_batches.append(lines)
                status, headers, payload = responses.pop(0)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state"
                tr = Path(tmp) / "transcript.jsonl"
                rows = [
                    {
                        "step_index": i,
                        "type": "PLANNER_RESPONSE",
                        "created_at": f"2026-12-20T12:00:0{i}Z",
                        "model": "gemini-4-neon",
                        "input_tokens": 100 + i,
                        "output_tokens": 20,
                        "response_id": f"resp-{i}",
                        "content": "SECRET TEXT",
                    }
                    for i in range(2)
                ]
                tr.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

                url = f"http://127.0.0.1:{port}/v1/ingest"
                # Proxy 413 (no X-TokenAtlas-Api header) must back off without halving/quarantining.
                responses.append((413, {"Content-Type": "text/html"}, b"<html>proxy too large</html>"))
                with mock.patch.dict(os.environ, {"TOKENATLAS_CLOUD_URL": url, "TOKENATLAS_CLOUD_TOKEN": "tka_ingest_test"}):
                    count = ag_digest.run({"conversationId": "conv-1", "transcriptPath": str(tr)}, state=state)
                self.assertEqual(count, 2)
                self.assertEqual(len(received_batches[0]), 2)
                send_state = json.loads((state / "send-state.json").read_text(encoding="utf-8"))
                self.assertGreater(send_state["backoff_until"], 0)
                self.assertEqual(send_state.get("quarantined", 0), 0)
                # Clear backoff for worker 413 halving check.
                send_state.pop("backoff_until", None)
                (state / "send-state.json").write_text(json.dumps(send_state), encoding="utf-8")
                received_batches.clear()

                # Worker 413 (with X-TokenAtlas-Api header) -> halves batch from 2 to 1; next 2 calls return 200 accepted
                responses.extend([
                    (413, {"Content-Type": "application/json", "X-TokenAtlas-Api": "1"}, b'{"error":{"code":"payload_too_large","message":"too big"}}'),
                    (200, {"Content-Type": "application/json", "X-TokenAtlas-Api": "1"}, b'{"results":[{"line":1,"status":"accepted"}]}'),
                    (200, {"Content-Type": "application/json", "X-TokenAtlas-Api": "1"}, b'{"results":[{"line":1,"status":"accepted"}]}'),
                ])
                with mock.patch.dict(os.environ, {"TOKENATLAS_CLOUD_URL": url, "TOKENATLAS_CLOUD_TOKEN": "tka_ingest_test"}):
                    ag_digest.run({"conversationId": "conv-1", "transcriptPath": str(tr)}, state=state)
                self.assertEqual(len(received_batches[0]), 2)
                self.assertEqual(len(received_batches[1]), 1)
                self.assertEqual(len(received_batches[2]), 1)
                self.assertNotIn(b"SECRET TEXT", b"".join(b"".join(b) for b in received_batches))
                self.assertEqual((state / "conv-1.pending.jsonl").read_bytes(), b"")

                # Append 1 more row; test 429 Retry-After keeps row queued and sets retry_until
                with tr.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-20T12:00:03Z",
                        "model": "gemini-4-neon",
                        "input_tokens": 300,
                        "output_tokens": 30,
                    }) + "\n")
                responses.append((429, {"Retry-After": "120", "X-TokenAtlas-Api": "1"}, b'{"error":{"code":"rate_limited","message":"wait"}}'))
                with mock.patch.dict(os.environ, {"TOKENATLAS_CLOUD_URL": url, "TOKENATLAS_CLOUD_TOKEN": "tka_ingest_test"}):
                    ag_digest.run({"conversationId": "conv-1", "transcriptPath": str(tr)}, state=state)
                send_state = json.loads((state / "send-state.json").read_text(encoding="utf-8"))
                self.assertGreater(send_state["retry_until"], 0)
                self.assertTrue((state / "conv-1.pending.jsonl").read_bytes().strip())

                # Reset retry_until and test 401 circuit breaker from Worker
                send_state["retry_until"] = 0
                (state / "send-state.json").write_text(json.dumps(send_state), encoding="utf-8")
                responses.append((401, {"Content-Type": "application/json", "X-TokenAtlas-Api": "1"}, b'{"error":{"code":"unauthorized","message":"bad token"}}'))
                with mock.patch.dict(os.environ, {"TOKENATLAS_CLOUD_URL": url, "TOKENATLAS_CLOUD_TOKEN": "tka_ingest_bad"}):
                    ag_digest.run({"conversationId": "conv-1", "transcriptPath": str(tr)}, state=state)
                send_state = json.loads((state / "send-state.json").read_text(encoding="utf-8"))
                self.assertEqual(send_state["disabled_for"], hashlib.sha256(b"tka_ingest_bad").hexdigest()[:16])
                self.assertTrue((state / "WARNING.txt").is_file())
        finally:
            server.shutdown()
            server.server_close()


class CloudSyncMultiHarnessTests(unittest.TestCase):
    def test_reconstructs_antigravity_and_codex_cloud_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.sqlite3"
            ag_line = json.dumps({
                "seq": 1,
                "dedupe_key": "a" * 64,
                "session_id": "conv-web-1",
                "rel_path": "",
                "source": "web",
                "token_id": "t1",
                "received_at": "2026-12-20T12:00:00Z",
                "row": {
                    "harness": "antigravity",
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-20T12:00:00Z",
                    "model": "gemini-4-neon",
                    "input_tokens": 120,
                    "cache_read_tokens": 30,
                    "output_tokens": 40,
                    "reasoning_tokens": 10,
                    "response_id": "resp-web-1",
                    "cwd": "/home/user/webproj",
                },
            }).encode()
            cx_line = json.dumps({
                "seq": 2,
                "dedupe_key": "b" * 64,
                "session_id": "codex-web-1",
                "rel_path": "",
                "source": "codex-cloud",
                "token_id": "t1",
                "received_at": "2026-12-20T12:01:00Z",
                "row": {
                    "harness": "codex",
                    "origin": "codex-cloud",
                    "timestamp": "2026-12-20T12:01:00Z",
                    "model": "gpt-5.4",
                    "input_tokens": 500,
                    "cached_input_tokens": 100,
                    "output_tokens": 60,
                    "reasoning_output_tokens": 15,
                    "cwd": "/home/user/cxproj",
                },
            }).encode()

            import base64
            cursor = base64.urlsafe_b64encode(json.dumps({"t": "t1", "g": 1, "s": 2, "d": 0}).encode()).decode().rstrip("=")
            pages = [
                (200, {"X-Next-Cursor": cursor}, ag_line + b"\n" + cx_line + b"\n"),
                (200, {"X-Next-Cursor": cursor}, b""),
            ]

            with mock.patch.dict(os.environ, {
                "TOKENATLAS_CLOUD_URL": "https://example.invalid/v1/ingest",
                "TOKENATLAS_CLOUD_READ_TOKEN": "tka_read_test",
            }), mock.patch.object(cloud_sync, "_get", side_effect=lambda *_: pages.pop(0)):
                res = cloud_sync.pull(db)

            self.assertEqual(res["events_new"], 2)
            ag_root = Path(res["antigravity_root"])
            cx_root = Path(res["codex_root"])
            ag_tf = ag_root / "brain" / "conv-web-1" / ".system_generated" / "logs" / "transcript.jsonl"
            cx_tf = cx_root / "rollout-codex-web-1.jsonl"
            self.assertTrue(ag_tf.is_file())
            self.assertTrue(cx_tf.is_file())

            with History(db) as hist:
                ag_res = hist.refresh("antigravity", ag_root)
                self.assertEqual(ag_res["status"], "ok")
                ag_obs = hist.records(harness="antigravity")
                self.assertEqual(len(ag_obs), 1)
                self.assertEqual(ag_obs[0]["origin"], "antigravity-web")
                self.assertEqual(ag_obs[0]["cwd"], "cloud:webproj")

                cx_res = hist.refresh("codex", cx_root)
                self.assertEqual(cx_res["status"], "ok")
                cx_obs = hist.records(harness="codex")
                self.assertEqual(len(cx_obs), 1)
                self.assertEqual(cx_obs[0]["origin"], "codex-cloud")
                self.assertEqual(cx_obs[0]["cwd"], "cloud:cxproj")
                self.assertEqual(cx_obs[0]["tokens"]["fresh_input"], 400)


if __name__ == "__main__":
    unittest.main()
