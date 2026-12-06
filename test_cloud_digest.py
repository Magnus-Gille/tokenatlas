import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "scripts"))
import cloud_digest  # noqa: E402
from tokenatlas import why  # noqa: E402

USAGE = {"input_tokens": 2, "output_tokens": 50, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 300,
         "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 200},
         "iterations": [{"input_tokens": 2}], "server_tool_use": {"web_search_requests": 0}}


def user(uuid, ts, text):
    return {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": "s1", "cwd": "/home/user/repo",
            "message": {"role": "user", "content": text}}


def assistant(uuid, ts, req):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts, "sessionId": "s1", "cwd": "/home/user/repo",
            "requestId": req, "entrypoint": "remote_projects", "version": "2.1.329",
            "message": {"id": "m" + req, "role": "assistant", "model": "claude-sonnet-5-5", "usage": USAGE,
                        "stop_reason": "end_turn", "content": [{"type": "text", "text": "SECRET ANSWER"}]}}


ROWS = [
    user("u1", "2026-11-20T10:00:00Z", "SECRET PROMPT"),
    assistant("a1", "2026-11-20T10:00:05Z", "req1"),
    {"type": "user", "uuid": "t1", "timestamp": "2026-11-20T10:00:06Z", "sessionId": "s1",
     "message": {"role": "user", "content": [{"type": "tool_result", "content": "SECRET TOOL"}]}},
    assistant("a2", "2026-11-20T10:00:09Z", "req2"),
    {"type": "attachment", "uuid": "x", "timestamp": "2026-11-20T10:00:10Z"},
]


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


class CloudDigestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.transcript = self.tmp / "s1.jsonl"
        self.state = self.tmp / "state"
        self.tmp = self.tmp / "p"
        self.tmp.mkdir()
        self.transcript = self.tmp / "s1.jsonl"
        self.payload = {"transcript_path": str(self.transcript), "session_id": "s1"}

    def spool(self):
        return (self.state / "projects" / self.tmp.name / "s1.jsonl").read_text()

    def test_digest_drops_text_and_keeps_usage(self):
        write(self.transcript, ROWS)
        self.assertEqual(cloud_digest.run(self.payload, self.state), 3)  # one prompt, two requests
        text = self.spool()
        for secret in ("SECRET", "server_tool_use"):
            self.assertNotIn(secret, text)
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(rows[1]["message"]["usage"]["cache_creation"]["ephemeral_1h_input_tokens"], 200)
        self.assertEqual(rows[1]["entrypoint"], "remote_projects")

    def test_offset_tailing_sends_each_line_once(self):
        write(self.transcript, ROWS[:2])
        self.assertEqual(cloud_digest.run(self.payload, self.state), 2)
        self.assertEqual(cloud_digest.run(self.payload, self.state), 0)
        with self.transcript.open("a") as fh:
            fh.write(json.dumps(ROWS[3]) + "\n" + '{"type": "assist')  # a half-written last line
        self.assertEqual(cloud_digest.run(self.payload, self.state), 1)
        self.assertEqual(len(self.spool().splitlines()), 3)

    def test_collector_reads_the_digest_like_the_transcript(self):
        write(self.transcript, ROWS)
        cloud_digest.run(self.payload, self.state)
        start, end = datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc)

        def read(file):
            root = Path(tempfile.mkdtemp()) / "projects"
            (root / "-home-user-repo").mkdir(parents=True)
            (root / "-home-user-repo" / "s1.jsonl").write_bytes(file.read_bytes())
            return sorted((r.call_id, r.model, r.fresh_input, r.cache_read, r.cache_write, r.output, r.project)
                          for r in why.collect_claude(root, start, end))

        original, digest = read(self.transcript), read(self.state / "projects" / self.tmp.name / "s1.jsonl")
        self.assertEqual(len(original), 2)
        self.assertEqual(original, digest)


    def test_only_numeric_counters_survive(self):
        row = assistant("a9", "2026-11-20T10:00:05Z", "req9")
        row["message"]["usage"] = dict(USAGE, prompt="SECRET PROMPT", service_tier="standard",
                                       cache_creation={"ephemeral_1h_input_tokens": 200, "note": "SECRET NOTE"},
                                       iterations=[{"input_tokens": 2, "output_tokens": 3, "text": "SECRET ITER"}])
        write(self.transcript, [row])
        cloud_digest.run(self.payload, self.state)
        text = (self.state / "projects" / self.transcript.parent.name / "s1.jsonl").read_text()
        self.assertNotIn("SECRET", text)
        usage = json.loads(text)["message"]["usage"]
        self.assertEqual(usage["iterations"], [{"input_tokens": 2, "output_tokens": 3}])
        self.assertEqual(usage["service_tier"], "standard")

    def test_turn_boundaries_follow_the_collector(self):
        rows = [{"type": "user", "uuid": "i", "timestamp": "2026-11-20T10:00:00Z", "sessionId": "s1",
                 "message": {"role": "user", "content": [{"type": "image"}]}},
                {"type": "user", "uuid": "m", "timestamp": "2026-11-20T10:00:01Z", "sessionId": "s1",
                 "message": {"role": "user", "content": [{"type": "tool_result"}, {"type": "text", "text": "go on"}]}},
                {"type": "user", "uuid": "r", "timestamp": "2026-11-20T10:00:02Z", "sessionId": "s1",
                 "message": {"role": "user", "content": "<system-reminder>x</system-reminder>"}}]
        write(self.transcript, rows)
        self.assertEqual(cloud_digest.run(self.payload, self.state), 2)  # the image prompt and the mixed row, not the reminder

    def test_a_non_object_line_does_not_stall_the_hook(self):
        self.transcript.write_text("null\n[1]\n" + json.dumps(ROWS[1]) + "\n")
        self.assertEqual(cloud_digest.run(self.payload, self.state), 1)
        self.assertEqual(cloud_digest.run(self.payload, self.state), 0)

    def test_a_rewritten_larger_transcript_starts_over(self):
        write(self.transcript, ROWS[:2])
        cloud_digest.run(self.payload, self.state)
        write(self.transcript, [user("u9", "2026-11-20T11:00:00Z", "different history")] + ROWS[1:4] * 3)
        self.assertGreater(cloud_digest.run(self.payload, self.state), 0)

    def test_subagent_transcripts_are_shipped_in_the_same_layout(self):
        write(self.transcript, ROWS[:2])
        sub = self.tmp / "s1" / "subagents"
        sub.mkdir(parents=True)
        write(sub / "agent-x.jsonl", [assistant("s1", "2026-11-20T10:00:07Z", "reqsub")])
        self.assertEqual(cloud_digest.run(self.payload, self.state), 3)
        root = self.state / "projects" / self.tmp.name
        self.assertTrue((root / "s1.jsonl").exists())
        self.assertTrue((root / "s1" / "subagents" / "agent-x.jsonl").exists())

    def test_redirects_and_plain_http_are_refused(self):
        import http.server
        import os
        import threading

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))  # drain the body so the client sees the reply on every platform
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.handle_request, daemon=True).start()
        self.assertFalse(cloud_digest._post(f"http://127.0.0.1:{server.server_port}/ingest", "t", b"{}\n"))
        self.assertFalse(cloud_digest._post("http://example.com/ingest", "t", b"{}\n"))  # a bearer token is never sent in clear text
        server.server_close()

    def test_failures_never_raise(self):
        self.assertEqual(cloud_digest.run({"transcript_path": str(self.tmp / "missing.jsonl")}, self.state), 0)
        write(self.transcript, ROWS)
        import os
        os.environ["TOKENATLAS_CLOUD_URL"] = "http://127.0.0.1:9/ingest"  # nothing listens
        try:
            self.assertEqual(cloud_digest.run(self.payload, self.state), 3)
        finally:
            del os.environ["TOKENATLAS_CLOUD_URL"]
        self.assertTrue((self.state / "s1.pending.jsonl").read_text())  # stays queued for the next Stop


WORKER_ERROR = {"error": {"code": "refused", "message": "x"}}


class FakeIngest:
    """A local HTTP server answering from a script: each item is (status, body dict | None, headers)."""

    def __init__(self, script):
        import http.server
        import threading
        self.script, self.requests = list(script), []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests.append((dict(self.headers), body))
                status, payload, headers = outer.script.pop(0) if outer.script else (200, "ok", {})
                if payload == "ok":
                    lines = [l for l in body.splitlines() if l]
                    payload = {"results": [{"line": i + 1, "status": "accepted"} for i, _ in enumerate(lines)]}
                out = json.dumps(payload or {}).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/ingest"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class CloudSendTest(unittest.TestCase):
    def setUp(self):
        import os
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state"
        self.proj = self.tmp / "p"
        self.proj.mkdir()
        self.transcript = self.proj / "s1.jsonl"
        write(self.transcript, ROWS)
        self.payload = {"transcript_path": str(self.transcript), "session_id": "s1", "hook_event_name": "Stop"}
        os.environ["TOKENATLAS_CATCHUP_SECONDS"] = "0"
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_z"
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("TOKENATLAS_CATCHUP_SECONDS", "TOKENATLAS_CLOUD_TOKEN", "TOKENATLAS_CLOUD_URL")])
        self.server = None

    def serve(self, script):
        import os
        self.server = FakeIngest(script)
        self.addCleanup(self.server.close)
        os.environ["TOKENATLAS_CLOUD_URL"] = self.server.url

    def queue(self):
        p = self.state / "s1.pending.jsonl"
        return [l for l in p.read_text().splitlines() if l] if p.exists() else []

    def send_state(self):
        return json.loads((self.state / "send-state.json").read_text())

    def retry_until(self, url=None, token="tka_x_y_z"):
        return self.send_state()["retry_until"][cloud_digest._dest_tag(url or self.server.url, token)]

    def test_accepted_rows_leave_the_queue_and_carry_session_and_path(self):
        self.serve([(200, "ok", {})])
        self.assertEqual(cloud_digest.run(self.payload, self.state), 3)
        self.assertEqual(self.queue(), [])
        headers, body = self.server.requests[0]
        self.assertEqual({k.lower(): v for k, v in headers.items()}["x-tokenatlas-client"], "2")
        row = json.loads(body.splitlines()[0])
        self.assertEqual((row["session"], row["_path"]), ("s1", ""))

    def test_per_line_receipts_keep_only_retryable_rows(self):
        results = [{"line": 1, "status": "accepted"}, {"line": 2, "status": "rejected", "code": "bad"}, {"line": 3, "status": "quota"}]
        self.serve([(200, {"results": results}, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.queue()), 1)  # quota stays, rejected is quarantined, accepted is gone
        self.assertEqual(self.send_state()["quarantined"], 1)
        self.assertIn('"rejected"', (self.state / "quarantine.jsonl").read_text())
        self.assertGreater(self.send_state()["backoff_until"], time.time())

    def test_a_short_receipt_keeps_the_whole_batch(self):
        self.serve([(200, {"results": [{"line": 1, "status": "accepted"}]}, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.queue()), 3)

    def test_413_halves_the_batch_until_it_fits(self):
        self.serve([(413, {}, {}), (200, "ok", {}), (200, "ok", {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(self.queue(), [])
        self.assertEqual([len(b.splitlines()) for _, b in self.server.requests], [3, 1, 1, 1])

    def test_401_turns_sending_off_until_the_token_changes(self):
        import os
        self.serve([(401, WORKER_ERROR, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.queue()), 3)
        self.assertTrue((self.state / "WARNING.txt").exists())
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.server.requests), 1)  # no second attempt
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_other"
        os.environ["TOKENATLAS_CLOUD_REBIND"] = "1"  # the backlog was bound to the rejected token: the owner moves it over
        self.addCleanup(os.environ.pop, "TOKENATLAS_CLOUD_REBIND", None)
        self.server.script.append((200, "ok", {}))
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(self.queue(), [])

    def test_426_turns_sending_off_and_keeps_the_queue(self):
        self.serve([(426, WORKER_ERROR, {})])
        cloud_digest.run(self.payload, self.state)
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(len(self.queue()), 3)

    def test_429_honours_retry_after(self):
        self.serve([(429, {}, {"Retry-After": "120"})])
        cloud_digest.run(self.payload, self.state)
        wait = self.retry_until() - time.time()
        self.assertTrue(100 < wait <= 120)
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.server.requests), 1)  # still backing off
        self.assertEqual(len(self.queue()), 3)

    def test_an_oversized_row_is_quarantined_without_blocking_the_rest(self):
        self.serve([(200, "ok", {})])
        write(self.transcript, ROWS[:2])
        cloud_digest.run({**self.payload, "hook_event_name": "SessionStart"}, self.state)  # digest + send once
        self.serve([(200, "ok", {})])
        pend = self.state / "s1.pending.jsonl"
        pend.write_bytes(b'{"x":"' + b"a" * (cloud_digest.MAX_ROW + 10) + b'"}\n' + b'{"ok":1}\n')
        cloud_digest._send_queue(pend, "s1", self.server.url, "tka_x_y_z", self.state, time.monotonic() + 4)
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.send_state()["quarantined"], 1)

    def test_workflow_subagents_are_found(self):
        wf = self.proj / "s1" / "subagents" / "workflows" / "wf_abc" 
        wf.mkdir(parents=True)
        write(wf / "agent-w1.jsonl", [assistant("w1", "2026-11-20T10:00:08Z", "reqw")])
        self.serve([(200, "ok", {})])
        self.assertEqual(cloud_digest.run(self.payload, self.state), 4)
        paths = {json.loads(l)["_path"] for _, b in self.server.requests for l in b.splitlines()}
        self.assertIn("subagents/workflows/wf_abc/agent-w1.jsonl", paths)

    def test_iteration_keeps_type_and_model(self):
        it = cloud_digest._iteration({"type": "message", "model": "claude-x", "input_tokens": 3, "text": "SECRET"})
        self.assertEqual(it.get("type"), "message")
        self.assertEqual(it.get("model"), "claude-x")
        self.assertNotIn("text", it)

    def test_session_start_flushes_queues_other_sessions_left(self):
        self.state.mkdir()
        (self.state / "old.pending.jsonl").write_text('{"uuid":"o1","session":"old","_path":""}\n')
        self.serve([(200, "ok", {})])
        (self.state / "old.dest").write_text(cloud_digest._dest_tag(self.server.url, "tka_x_y_z"))
        cloud_digest.run({"transcript_path": str(self.transcript), "session_id": "s1", "hook_event_name": "SessionStart"}, self.state)
        self.assertEqual((self.state / "old.pending.jsonl").read_text(), "")

    def test_an_edge_refusal_without_the_worker_error_body_only_backs_off(self):
        self.serve([(403, None, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertNotIn("disabled_for", self.send_state())
        self.assertGreater(self.send_state()["backoff_until"], time.time())

    def test_session_end_tries_even_during_back_off(self):
        self.serve([(503, None, {}), (200, "ok", {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.queue()), 3)
        cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        self.assertEqual(self.queue(), [])

    def test_a_garbage_response_is_a_failure_not_an_exception(self):
        import socket
        import threading
        import os
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)

        def answer():
            conn, _ = srv.accept()
            conn.recv(65536)
            conn.sendall(b"garbage\r\n\r\n")
            conn.close()

        threading.Thread(target=answer, daemon=True).start()
        self.addCleanup(srv.close)
        os.environ["TOKENATLAS_CLOUD_URL"] = f"http://127.0.0.1:{srv.getsockname()[1]}/v1/ingest"
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.queue()), 3)
        self.assertGreater(self.send_state()["backoff_until"], time.time())

    def test_metadata_the_receiver_rejects_is_dropped_not_the_row(self):
        row = assistant("a9", "2026-11-20T10:00:05Z", "req9")
        row["cwd"] = "/x" * 300
        row["message"] = {**row["message"], "model": "<synthetic>"}
        out = cloud_digest.digest_row(row)
        self.assertNotIn("cwd", out)
        self.assertNotIn("model", out["message"])

    def test_send_state_merges_instead_of_overwriting(self):
        self.state.mkdir()
        before = {}
        mine = {"backoff_until": 5.0, "queued": {"a": 1}}
        cloud_digest._save_send_state(self.state, {"disabled_for": "tag", "queued": {"b": 2}}, before, "b")
        cloud_digest._save_send_state(self.state, mine, before, "a")
        merged = self.send_state()
        self.assertEqual((merged["disabled_for"], merged["backoff_until"], merged["queued"]), ("tag", 5.0, {"a": 1, "b": 2}))

    def seed(self, name, dest=None):
        self.state.mkdir(exist_ok=True)
        (self.state / f"{name}.pending.jsonl").write_text(json.dumps({"uuid": "o1", "session": name, "_path": ""}) + "\n")
        if dest:
            (self.state / f"{name}.dest").write_text(dest)

    def test_legacy_rows_without_session_get_it_from_the_queue_name(self):
        self.state.mkdir()
        (self.state / "s1.pending.jsonl").write_text('{"uuid":"o1","_path":""}\n{"uuid":"o2","_path":"subagents/agent-a.jsonl"}\n')
        self.serve([(200, "ok", {})])
        cloud_digest._send_queue(self.state / "s1.pending.jsonl", "s1", self.server.url, "tka_x_y_z", self.state, time.monotonic() + 4)
        sent = [json.loads(l) for _, b in self.server.requests for l in b.splitlines()]
        self.assertEqual([r["session"] for r in sent], ["s1", "s1"])

    def test_sweep_skips_queues_bound_to_another_destination(self):
        import os
        self.serve([(200, "ok", {})])
        self.seed("old", "someotherdest")
        self.seed("unk")  # destination unknown: needs explicit adoption
        start = self.start
        cloud_digest.run(start, self.state)
        self.assertEqual(len((self.state / "old.pending.jsonl").read_text().splitlines()), 1)
        self.assertEqual(len((self.state / "unk.pending.jsonl").read_text().splitlines()), 1)
        os.environ["TOKENATLAS_CLOUD_ADOPT_LEGACY"] = "1"
        self.addCleanup(os.environ.pop, "TOKENATLAS_CLOUD_ADOPT_LEGACY", None)
        cloud_digest.run(start, self.state)
        self.assertEqual((self.state / "unk.pending.jsonl").read_text(), "")
        self.assertEqual(len((self.state / "old.pending.jsonl").read_text().splitlines()), 1)

    def test_sweep_sends_queues_bound_to_the_same_destination(self):
        self.serve([(200, "ok", {})])
        self.seed("old", cloud_digest._dest_tag(self.server.url, "tka_x_y_z"))
        cloud_digest.run(self.start, self.state)
        self.assertEqual((self.state / "old.pending.jsonl").read_text(), "")

    def test_spooling_binds_the_queue_to_the_destination(self):
        self.serve([(503, None, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual((self.state / "s1.dest").read_text(), cloud_digest._dest_tag(self.server.url, "tka_x_y_z"))

    def test_a_final_hook_rescans_when_the_usage_row_lands_late(self):
        import os
        import threading
        os.environ["TOKENATLAS_CATCHUP_SECONDS"] = "1.5"
        self.serve([])
        write(self.transcript, [user("u1", "2026-11-20T10:00:00Z", "P" * 600)])  # only the prompt so far

        def late():
            time.sleep(0.4)
            with self.transcript.open("a") as fh:
                fh.write(json.dumps(ROWS[1]) + "\n")

        t = threading.Thread(target=late)
        t.start()
        total = cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        t.join()
        self.assertEqual(total, 2)

    def test_a_held_lock_does_not_outlive_the_budget(self):
        import fcntl
        self.state.mkdir()
        old = cloud_digest.BUDGET
        cloud_digest.BUDGET = 1.6  # the lock wait is budget - 1.0 s: long enough for the polling loop to run
        self.addCleanup(setattr, cloud_digest, "BUDGET", old)
        with (self.state / "s1.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            start = time.monotonic()
            self.assertEqual(cloud_digest.run(self.payload, self.state), 0)
        self.assertTrue(0.4 < time.monotonic() - start < 1.6)  # it polled, then gave up inside the budget
        self.assertFalse((self.state / "s1.pending.jsonl").exists())

    def test_a_lock_released_while_polling_is_taken(self):
        import fcntl
        import threading
        self.state.mkdir()
        old = cloud_digest.BUDGET
        cloud_digest.BUDGET = 3.0
        self.addCleanup(setattr, cloud_digest, "BUDGET", old)
        held = (self.state / "s1.lock").open("w")
        fcntl.flock(held, fcntl.LOCK_EX)
        threading.Timer(0.4, held.close).start()
        self.assertEqual(cloud_digest.run(self.payload, self.state), 3)

    def test_receipt_needs_exactly_one_result_per_line_number(self):
        accepted = lambda n: {"line": n, "status": "accepted"}  # noqa: E731
        for results in ([accepted(1), accepted(1), accepted(3)], [{"status": "accepted"}] * 3, [accepted(1), accepted(2), accepted(4)]):
            with self.subTest(results=results):
                import shutil
                shutil.rmtree(self.state, ignore_errors=True)
                self.serve([(200, {"results": results}, {})])
                cloud_digest.run(self.payload, self.state)
                self.assertEqual(len(self.queue()), 3)

    def test_out_of_order_results_are_matched_by_line_number(self):
        res = [{"line": 3, "status": "accepted"}, {"line": 1, "status": "quota"}, {"line": 2, "status": "accepted"}]
        self.serve([(200, {"results": res}, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual([json.loads(l)["uuid"] for l in self.queue()], ["u1"])

    def test_retry_after_longer_than_an_hour_is_honoured_across_session_end(self):
        self.serve([(429, {}, {"Retry-After": "7200"})])
        cloud_digest.run(self.payload, self.state)
        wait = self.retry_until() - time.time()
        self.assertTrue(7000 < wait <= 7200)
        cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        self.assertEqual(len(self.server.requests), 1)

    def test_retry_after_http_date_is_parsed(self):
        from email.utils import formatdate
        self.serve([(429, {}, {"Retry-After": formatdate(time.time() + 600, usegmt=True)})])
        cloud_digest.run(self.payload, self.state)
        wait = self.retry_until() - time.time()
        self.assertTrue(500 < wait <= 601)

    def test_labels_follow_the_receiver_rules(self):
        it = cloud_digest._iteration({"type": "advisor:message", "model": "claude-x:1[a]", "input_tokens": 3})
        self.assertNotIn("type", it)
        self.assertEqual((it["model"], it["input_tokens"]), ("claude-x:1[a]", 3))
        self.assertNotIn("model", cloud_digest._iteration({"model": "-bad"}))
        self.assertNotIn("model", cloud_digest._iteration({"model": "a" * 65}))

    def test_queue_count_is_recorded_while_backed_off(self):
        self.serve([(503, None, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(self.send_state()["queued"]["s1"], 3)
        write(self.transcript, ROWS + [assistant("a3", "2026-11-20T10:00:11Z", "req3")])
        cloud_digest.run(self.payload, self.state)  # backed off: no send
        self.assertEqual(self.send_state()["queued"]["s1"], 4)

    # --- second review round ---------------------------------------------------------------------------------------------

    @property
    def start(self):
        return {**self.payload, "transcript_path": str(self.tmp / "none.jsonl"), "hook_event_name": "SessionStart"}

    def dest(self, url=None, token="tka_x_y_z"):
        return cloud_digest._dest_tag(url or self.server.url, token)

    def test_a_resumed_session_never_relabels_an_old_backlog(self):
        import os
        self.serve([(429, {}, {"Retry-After": "600"})])
        cloud_digest.run(self.payload, self.state)  # three rows stay queued for destination A
        first = self.dest()
        self.assertEqual(len(self.queue()), 3)
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_rotated"
        self.serve([])
        write(self.transcript, ROWS + [assistant("a3", "2026-11-20T10:00:11Z", "req3")])
        cloud_digest.run(self.payload, self.state)
        sent = [json.loads(l)["uuid"] for _, b in self.server.requests for l in b.splitlines()]
        self.assertEqual(sent, ["a3"])  # only the new row went to B
        self.assertEqual(len(self.queue()), 3)  # the old backlog is untouched
        self.assertEqual((self.state / "s1.dest").read_text(), first)

    def test_the_sweep_rechecks_the_binding_under_the_lock(self):
        self.serve([(200, "ok", {})])
        self.seed("old", self.dest())
        real = cloud_digest._qlocked

        def swapped(state, name, until=None):
            lock = real(state, name, until)
            if name == "old":
                (state / "old.dest").write_text("changed-meanwhile")
            return lock

        cloud_digest._qlocked = swapped
        self.addCleanup(setattr, cloud_digest, "_qlocked", real)
        cloud_digest.run(self.start, self.state)
        self.assertEqual(len(self.server.requests), 0)
        self.assertEqual(len((self.state / "old.pending.jsonl").read_text().splitlines()), 1)

    def test_adopting_an_unbound_queue_persists_the_binding_before_sending(self):
        import os
        os.environ["TOKENATLAS_CLOUD_ADOPT_LEGACY"] = "1"
        self.addCleanup(os.environ.pop, "TOKENATLAS_CLOUD_ADOPT_LEGACY", None)
        self.serve([(200, "ok", {})])
        self.seed("unk")
        (self.state / "unk.dest").mkdir()  # the binding cannot be written: no send
        cloud_digest.run(self.start, self.state)
        self.assertEqual(len(self.server.requests), 0)
        (self.state / "unk.dest").rmdir()
        cloud_digest.run(self.start, self.state)
        self.assertEqual((self.state / "unk.dest").read_text(), self.dest())
        self.assertEqual((self.state / "unk.pending.jsonl").read_text(), "")

    def test_token_rotation_warns_counts_and_can_be_overridden(self):
        import os
        self.serve([(200, "ok", {})])
        self.seed("old", "tag-of-the-old-token")
        start = self.start
        cloud_digest.run(start, self.state)
        self.assertEqual(self.send_state()["stranded"], {"old": 1})
        self.assertIn("TOKENATLAS_CLOUD_REBIND", (self.state / "WARNING.txt").read_text())
        self.assertEqual(len(self.server.requests), 0)
        os.environ["TOKENATLAS_CLOUD_REBIND"] = "1"
        self.addCleanup(os.environ.pop, "TOKENATLAS_CLOUD_REBIND", None)
        cloud_digest.run(start, self.state)
        self.assertEqual((self.state / "old.pending.jsonl").read_text(), "")
        self.assertEqual((self.state / "old.dest").read_text(), self.dest())
        self.assertNotIn("old", self.send_state().get("stranded", {}))
        self.assertFalse((self.state / "WARNING.txt").exists())  # the resolved warning is cleared

    def test_non_ascii_labels_are_dropped(self):
        self.assertNotIn("service_tier", cloud_digest.safe_usage({"service_tier": "café"}))
        self.assertNotIn("type", cloud_digest._iteration({"type": "café"}))
        self.assertEqual(cloud_digest.safe_usage({"speed": "fast"})["speed"], "fast")

    def test_retry_until_is_per_destination(self):
        import os
        self.serve([(429, {}, {"Retry-After": "600"})])
        cloud_digest.run(self.payload, self.state)
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_other"  # another destination is not held back by A's 429
        self.server.script.append((200, "ok", {}))
        write(self.transcript, ROWS + [assistant("a3", "2026-11-20T10:00:11Z", "req3")])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.server.requests), 2)

    def test_retry_until_is_merged_with_max(self):
        self.state.mkdir()
        cloud_digest._save_send_state(self.state, {"retry_until": {"t": 100.0}}, {}, "a")
        cloud_digest._save_send_state(self.state, {"retry_until": {"t": 50.0}}, {}, "b")  # a concurrent, shorter deadline
        self.assertEqual(self.send_state()["retry_until"], {"t": 100.0})

    def test_retry_after_survives_a_broken_error_body(self):
        import os
        import socket
        import threading
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)

        def answer():
            conn, _ = srv.accept()
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 429 X\r\nRetry-After: 600\r\nContent-Length: 100\r\n\r\nab")
            conn.close()

        threading.Thread(target=answer, daemon=True).start()
        self.addCleanup(srv.close)
        url = f"http://127.0.0.1:{srv.getsockname()[1]}/v1/ingest"
        os.environ["TOKENATLAS_CLOUD_URL"] = url
        cloud_digest.run(self.payload, self.state)
        self.assertTrue(500 < self.retry_until(url) - time.time() <= 600)

    def test_503_with_retry_after_is_server_directed(self):
        self.serve([(503, None, {"Retry-After": "900"})])
        cloud_digest.run(self.payload, self.state)
        self.assertTrue(800 < self.retry_until() - time.time() <= 900)

    def test_retry_after_digits_must_be_ascii(self):
        self.assertIsNone(cloud_digest._retry_seconds("٣"))
        self.assertEqual(cloud_digest._retry_seconds("30"), 30)

    def test_a_stop_that_found_rows_does_not_pay_the_catch_up_wait(self):
        import os
        os.environ["TOKENATLAS_CATCHUP_SECONDS"] = "1.5"
        start = time.monotonic()
        self.assertEqual(cloud_digest.run(self.payload, self.state), 3)
        self.assertLess(time.monotonic() - start, 1.0)

    def test_session_end_catches_a_late_subagent_row(self):
        import os
        import threading
        os.environ["TOKENATLAS_CATCHUP_SECONDS"] = "1.5"

        def late():
            time.sleep(0.4)
            sub = self.proj / "s1" / "subagents"
            sub.mkdir(parents=True)
            write(sub / "agent-late.jsonl", [assistant("w1", "2026-11-20T10:00:08Z", "reqw")])

        t = threading.Thread(target=late)
        t.start()
        total = cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        t.join()
        self.assertEqual(total, 4)

    def test_a_backed_off_send_does_not_parse_the_queue(self):
        self.serve([(503, None, {})])
        cloud_digest.run(self.payload, self.state)
        calls = []
        real = cloud_digest._with_session
        cloud_digest._with_session = lambda *a: calls.append(a) or real(*a)
        self.addCleanup(setattr, cloud_digest, "_with_session", real)
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(calls, [])
        self.assertEqual(self.send_state()["queued"]["s1"], 3)

    def test_blank_lines_are_not_sent(self):
        self.serve([(200, "ok", {})])
        self.state.mkdir()
        pend = self.state / "s1.pending.jsonl"
        pend.write_text('\n{"uuid":"o1","session":"s1","_path":""}\n\n')
        cloud_digest._send_queue(pend, "s1", self.server.url, "tka_x_y_z", self.state, time.monotonic() + 4)
        self.assertEqual(self.server.requests[0][1].count(b"\n"), 1)

    def test_a_boolean_line_number_is_not_a_receipt(self):
        self.serve([(200, {"results": [{"line": True, "status": "accepted"}, {"line": 2, "status": "accepted"},
                                       {"line": 3, "status": "accepted"}]}, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(len(self.queue()), 3)

    def test_state_is_private(self):
        import stat
        self.state.mkdir()
        self.state.chmod(0o755)
        self.serve([(503, None, {})])
        cloud_digest.run(self.payload, self.state)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / "s1.pending.jsonl").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.state / "send-state.json").stat().st_mode), 0o600)

    # --- third review round ----------------------------------------------------------------------------------------------

    def test_the_selected_queue_is_locked_before_anything_is_appended(self):
        import fcntl
        import os
        self.serve([(429, {}, {"Retry-After": "600"})])
        cloud_digest.run(self.payload, self.state)
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_rotated"
        self.serve([])
        write(self.transcript, ROWS + [assistant("a3", "2026-11-20T10:00:11Z", "req3")])
        alt = f"s1_{self.dest(token='tka_x_y_rotated')[:8]}"
        old = cloud_digest.BUDGET
        cloud_digest.BUDGET = 1.5
        self.addCleanup(setattr, cloud_digest, "BUDGET", old)
        with (self.state / f"{alt}.qlock").open("w") as held:  # a sweep is working on that queue
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(cloud_digest.run(self.payload, self.state), 0)
        self.assertFalse((self.state / f"{alt}.pending.jsonl").exists())  # nothing appended, offsets unchanged
        cloud_digest.BUDGET = old
        self.assertEqual(cloud_digest.run(self.payload, self.state), 1)  # the next hook picks the row up
        self.assertEqual([json.loads(l)["uuid"] for l in (self.state / f"{alt}.pending.jsonl").read_text().splitlines()] + [], [])

    def test_unconfigured_rows_go_to_an_unbound_queue_that_needs_adoption(self):
        import os
        cloud_digest.run(self.payload, self.state)  # no URL yet: spool only
        self.assertFalse((self.state / "s1.pending.jsonl").exists())
        self.assertEqual(len((self.state / "s1_unbound.pending.jsonl").read_text().splitlines()), 3)
        self.serve([(200, "ok", {})])
        self.seed("s1", self.dest())  # a backlog bound to this destination
        write(self.transcript, ROWS + [assistant("a3", "2026-11-20T10:00:11Z", "req3")])
        cloud_digest.run({**self.payload, "hook_event_name": "SessionStart"}, self.state)
        sent = [json.loads(l)["uuid"] for _, b in self.server.requests for l in b.splitlines()]
        self.assertNotIn("u1", sent)  # the unconfigured rows were not sent
        self.assertEqual(len((self.state / "s1_unbound.pending.jsonl").read_text().splitlines()), 3)
        os.environ["TOKENATLAS_CLOUD_ADOPT_LEGACY"] = "1"
        self.addCleanup(os.environ.pop, "TOKENATLAS_CLOUD_ADOPT_LEGACY", None)
        cloud_digest.run({**self.payload, "hook_event_name": "SessionStart"}, self.state)
        self.assertEqual((self.state / "s1_unbound.pending.jsonl").read_text(), "")

    def test_an_unreadable_queue_is_not_taken_for_empty(self):
        self.serve([(200, "ok", {})])
        self.seed("old", "tag-of-the-old-token")
        path = self.state / "old.pending.jsonl"
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        cloud_digest.run(self.start, self.state)
        self.assertEqual((self.state / "old.dest").read_text(), "tag-of-the-old-token")
        self.assertEqual(len(self.server.requests), 0)

    def test_a_destination_change_after_a_short_first_transcript_requeues_nothing(self):
        import os
        write(self.transcript, [user("u1", "2026-11-20T10:00:00Z", "hi")])  # far below the 512 bytes the checkpoint hashes
        self.serve([(429, {}, {"Retry-After": "600"})])
        cloud_digest.run(self.payload, self.state)
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_rotated"
        self.serve([])
        with self.transcript.open("a") as fh:
            fh.write(json.dumps(user("u2", "2026-11-20T10:00:01Z", "again")) + "\n")
        cloud_digest.run(self.payload, self.state)
        sent = [json.loads(l)["uuid"] for _, b in self.server.requests for l in b.splitlines()]
        self.assertEqual(sent, ["u2"])

    def test_the_state_lock_does_not_alias_a_session_and_is_bounded(self):
        import fcntl
        import threading
        self.state.mkdir()
        with (self.state / "send-state.lock").open("w") as held:  # the lock of a session named "send-state"
            fcntl.flock(held, fcntl.LOCK_EX)
            t = threading.Thread(target=cloud_digest._save_send_state, args=(self.state, {"quarantined": 1}, {}, "x"), daemon=True)
            t.start()
            t.join(3)
            self.assertFalse(t.is_alive())
        with (self.state / ".state.lock").open("w") as held:  # a stuck holder must not hang the hook
            fcntl.flock(held, fcntl.LOCK_EX)
            t = threading.Thread(target=cloud_digest._save_send_state, args=(self.state, {"quarantined": 1}, {}, "x"), daemon=True)
            t.start()
            t.join(4)
            self.assertFalse(t.is_alive())

    def test_session_end_keeps_rescanning_through_the_settle_window(self):
        import os
        import threading
        os.environ["TOKENATLAS_CATCHUP_SECONDS"] = "1.5"
        write(self.transcript, [user("u1", "2026-11-20T10:00:00Z", "P" * 600)])
        line = json.dumps(ROWS[1])

        def late():
            time.sleep(0.3)
            with self.transcript.open("a") as fh:
                fh.write(line[:50])  # a half-written line ...
            time.sleep(0.5)
            with self.transcript.open("a") as fh:
                fh.write(line[50:] + "\n")  # ... completed later, inside the window

        t = threading.Thread(target=late)
        t.start()
        total = cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        t.join()
        self.assertEqual(total, 2)

    def test_a_legacy_scalar_retry_until_stays_a_floor(self):
        self.state.mkdir()
        (self.state / "send-state.json").write_text(json.dumps({"retry_until": time.time() + 600}))
        self.serve([])
        cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        self.assertEqual(len(self.server.requests), 0)

    # --- fourth review round ---------------------------------------------------------------------------------------------

    def test_an_unbound_row_never_inherits_a_binding(self):
        self.state.mkdir()
        (self.state / "s1_unbound.pending.jsonl").write_text("")  # an adopted queue, drained
        (self.state / "s1_unbound.dest").write_text("old-destination")
        cloud_digest.run(self.payload, self.state)  # no URL
        self.assertFalse((self.state / "s1_unbound.dest").exists())
        self.assertEqual(len((self.state / "s1_unbound.pending.jsonl").read_text().splitlines()), 3)

    def test_an_unbound_row_skips_a_bound_queue_that_still_has_a_backlog(self):
        self.seed("s1_unbound", "old-destination")
        cloud_digest.run(self.payload, self.state)
        self.assertEqual((self.state / "s1_unbound.dest").read_text(), "old-destination")
        self.assertEqual(len((self.state / "s1_unbound.pending.jsonl").read_text().splitlines()), 1)
        self.assertEqual(len((self.state / "s1_unbound2.pending.jsonl").read_text().splitlines()), 3)
        self.assertFalse((self.state / "s1_unbound2.dest").exists())

    def test_a_checkpoint_from_before_the_hashed_field_survives_the_upgrade(self):
        import hashlib
        import os
        write(self.transcript, [user("u1", "2026-11-20T10:00:00Z", "hi")])
        size = self.transcript.stat().st_size
        self.state.mkdir()
        name = f"s1.{hashlib.sha256(b'').hexdigest()[:8]}.offset"
        (self.state / name).write_text(json.dumps({"offset": size, "head": cloud_digest._head(self.transcript, min(size, 512))}))
        self.serve([(429, {}, {"Retry-After": "600"})])
        with self.transcript.open("a") as fh:
            fh.write(json.dumps(user("u2", "2026-11-20T10:00:01Z", "again")) + "\n")
        cloud_digest.run(self.payload, self.state)
        self.assertEqual([json.loads(l)["uuid"] for l in self.queue()], ["u2"])

    def test_a_deferred_range_is_not_read_for_another_destination(self):
        import fcntl
        import os
        self.serve([(429, {}, {"Retry-After": "600"})])
        cloud_digest.run(self.payload, self.state)  # destination A holds the first three rows
        write(self.transcript, ROWS + [assistant("a3", "2026-11-20T10:00:11Z", "req3")])
        old = cloud_digest.BUDGET
        cloud_digest.BUDGET = 1.5
        self.addCleanup(setattr, cloud_digest, "BUDGET", old)
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_b"
        self.serve([])
        alt_b = f"s1_{self.dest(token='tka_x_y_b')[:8]}"
        with (self.state / f"{alt_b}.qlock").open("w") as held:  # destination B's queue is busy: the range is deferred
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(cloud_digest.run(self.payload, self.state), 0)
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_c"  # then destination C must not take that range
        self.assertEqual(cloud_digest.run(self.payload, self.state), 0)
        self.assertFalse((self.state / f"s1_{self.dest(token='tka_x_y_c')[:8]}.pending.jsonl").exists())
        self.assertIn("deferred", (self.state / "WARNING.txt").read_text())
        os.environ["TOKENATLAS_CLOUD_TOKEN"] = "tka_x_y_b"  # B comes back and gets it
        self.assertEqual(cloud_digest.run(self.payload, self.state), 1)

    def test_the_checkpoint_comes_from_the_transcript_that_was_read(self):
        real = cloud_digest._head
        cloud_digest._head = lambda *a, **k: (_ for _ in ()).throw(AssertionError("the path was opened again"))
        self.addCleanup(setattr, cloud_digest, "_head", real)
        self.assertEqual(cloud_digest.run(self.payload, self.state), 3)

    def test_an_unchanged_empty_queue_does_not_rewrite_the_state(self):
        self.serve([])
        self.seed("old", self.dest())
        (self.state / "old.pending.jsonl").write_text("")
        (self.state / "send-state.json").write_text(json.dumps({"queued": {"old": 0}}))
        calls = []
        real = cloud_digest._save_send_state
        cloud_digest._save_send_state = lambda *a, **k: calls.append(a) or real(*a, **k)
        self.addCleanup(setattr, cloud_digest, "_save_send_state", real)
        cloud_digest.run(self.start, self.state)
        self.assertEqual(calls, [])

    def test_state_waits_stop_at_the_hook_deadline(self):
        import fcntl
        self.state.mkdir()
        cloud_digest._hook_deadline = time.monotonic() + 0.2
        self.addCleanup(setattr, cloud_digest, "_hook_deadline", None)
        with (self.state / ".state.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            start = time.monotonic()
            cloud_digest._save_send_state(self.state, {"quarantined": 1}, {}, "x")
        self.assertLess(time.monotonic() - start, 0.7)

    def test_a_failed_state_update_keeps_the_warning(self):
        import fcntl
        self.state.mkdir()
        (self.state / "WARNING.txt").write_text(cloud_digest.STRANDED_NOTE + ": 1 queue(s)\n")
        old = cloud_digest.STATE_LOCK_WAIT
        cloud_digest.STATE_LOCK_WAIT = 0.1
        self.addCleanup(setattr, cloud_digest, "STATE_LOCK_WAIT", old)
        with (self.state / ".state.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            cloud_digest._report_stranded(self.state, {}, ["x"])
        self.assertTrue((self.state / "WARNING.txt").exists())

    def test_retry_after_is_kept_per_destination_when_the_state_lock_is_busy(self):
        import fcntl
        old = cloud_digest.STATE_LOCK_WAIT
        cloud_digest.STATE_LOCK_WAIT = 0.1
        self.addCleanup(setattr, cloud_digest, "STATE_LOCK_WAIT", old)
        self.serve([(429, {}, {"Retry-After": "600"})])
        self.state.mkdir()
        with (self.state / ".state.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            cloud_digest.run(self.payload, self.state)
        self.assertTrue((self.state / f"retry_until.{self.dest()}").exists())
        cloud_digest.run({**self.payload, "hook_event_name": "SessionEnd"}, self.state)
        self.assertEqual(len(self.server.requests), 1)

    def test_stranded_queues_are_reported_in_one_state_update(self):
        self.seed("a", "other-1")
        self.seed("b", "other-2")
        self.serve([])
        cloud_digest.run(self.start, self.state)
        self.assertEqual(self.send_state()["stranded"], {"a": 1, "b": 1})
        self.assertIn("a", (self.state / "WARNING.txt").read_text())


if __name__ == "__main__":
    unittest.main()
