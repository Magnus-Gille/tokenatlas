import base64
import hashlib
import http.server
import io
import json
import os
import subprocess
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tokenatlas import cloud_sync

FIXTURE = Path(__file__).parent / "cloud-ingest" / "fixtures" / "digest-valid.ndjson"


def cursor(seq, generation=1):
    raw = json.dumps({"t": "t1", "g": generation, "s": seq}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def envelopes():
    out = []
    for i, line in enumerate(FIXTURE.read_text().splitlines(), start=1):
        wire = json.loads(line)
        session, path = wire.pop("session"), wire.pop("_path", "")
        key = hashlib.sha256(json.dumps(["t1", "claude", session, path, wire["uuid"]]).encode()).hexdigest()
        out.append({"seq": i * 2, "dedupe_key": key, "source": "claude", "token_id": "tk1", "session_id": session,
                    "rel_path": path, "received_at": f"2026-11-21T22:0{i}:00Z", "row": wire})
    return out


class Service:
    """Serves envelopes after a cursor like the real Worker: opaque cursor, ascending seq, 410 on a stale generation."""

    def __init__(self, events, generation=1, page=1000):
        self.events, self.generation, self.page, self.requests = events, generation, page, []
        self.truncate = None  # None, or a function body -> the prefix that is actually sent under the full Content-Length
        self.cursor_override = None
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append(self.path)
                if self.headers["Authorization"] != "Bearer tka_r":
                    body = json.dumps({"error": {"code": "unauthorized", "message": "x"}}).encode()
                    self.send_response(401)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                query = dict(p.split("=", 1) for p in self.path.split("?", 1)[1].split("&"))
                after = 0
                if "after" in query:
                    c = json.loads(base64.urlsafe_b64decode(query["after"] + "=" * (-len(query["after"]) % 4)))
                    if c["g"] != outer.generation:
                        body = json.dumps({"error": {"code": "cursor_reset", "message": "x"}}).encode()
                        self.send_response(410)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    after = c["s"]
                rows = [e for e in outer.events if e["seq"] > after][: outer.page]
                last = rows[-1]["seq"] if rows else after
                body = "".join(json.dumps(e) + "\n" for e in rows).encode()
                self.send_response(200)
                self.send_header("X-Next-Cursor", outer.cursor_override or cursor(last, outer.generation))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if outer.truncate and body:
                    self.wfile.write(outer.truncate(body))
                    self.close_connection = True
                    return
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/events"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class CloudSyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.db = self.tmp / "history.sqlite3"
        self.events = envelopes()
        env = {"TOKENATLAS_CLOUD_READ_TOKEN": "tka_r"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, **kw):
        self.service = Service(self.events, **kw)
        self.addCleanup(self.service.close)
        os.environ["TOKENATLAS_CLOUD_PULL_URL"] = self.service.url

    def test_clean_row_agrees_with_the_hook_on_every_fixture_row(self):
        for line in FIXTURE.read_text().splitlines():
            wire = json.loads(line)
            wire.pop("session"), wire.pop("_path", None)
            self.assertEqual(cloud_sync.clean_row(wire), wire)

    def test_untrusted_rows_are_reduced_and_bad_ones_refused(self):
        row = {"type": "assistant", "uuid": "u", "message": {"model": "m", "content": "SECRET", "usage": {"input_tokens": 5, "prompt": "SECRET", "iterations": "x"}}, "extra": "SECRET"}
        out = cloud_sync.clean_row(row)
        self.assertNotIn("SECRET", json.dumps(out))
        self.assertEqual(out["message"]["usage"], {"input_tokens": 5})
        self.assertIsNone(cloud_sync.clean_row({"type": "assistant", "message": {}}))
        good = self.events[1]
        for patch in ({"session_id": "../x"}, {"rel_path": "../../etc/passwd"}, {"dedupe_key": "zz"}, {"seq": -1}, {"rel_path": "subagents/agent-a.jsonl/../x"}):
            self.assertIsNone(cloud_sync.clean_envelope(json.dumps({**good, **patch})), patch)
        self.assertIsNone(cloud_sync.clean_envelope("not json"))
        self.assertIsNotNone(cloud_sync.clean_envelope(json.dumps(good)))

    def test_pull_stores_once_builds_the_root_and_a_replay_adds_nothing(self):
        self.serve(page=2)
        first = cloud_sync.pull(self.db)
        self.assertEqual((first["events_new"], first["rejected"], first["events"]), (len(self.events), 0, len(self.events)))
        self.assertGreater(first["pages"], 2)  # paged
        main = Path(first["root"]) / "cloud" / f"{self.events[0]['session_id']}.jsonl"
        self.assertTrue(main.is_file())
        second = cloud_sync.pull(self.db)
        self.assertEqual(second["events_new"], 0)
        self.assertEqual(second["events_seen"], 0)  # resumed from the cursor
        status = cloud_sync.status(self.db)
        self.assertEqual(status["events"], len(self.events))
        self.assertTrue(status["last_pull_at"])

    def test_a_stale_cursor_repulls_from_zero_and_dedupe_absorbs_the_overlap(self):
        self.serve()
        cloud_sync.pull(self.db)
        self.service.generation = 2  # storage was reset
        again = cloud_sync.pull(self.db)
        self.assertTrue(again["reset"])
        self.assertEqual(again["events_new"], 0)
        self.assertEqual(again["events"], len(self.events))

    def test_rejected_envelopes_are_counted_and_not_stored(self):
        self.events.append({**self.events[0], "seq": 99, "dedupe_key": "f" * 64, "session_id": "bad/id"})
        self.serve()
        result = cloud_sync.pull(self.db)
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(result["events"], len(self.events) - 1)

    def test_configuration_and_transport_are_checked(self):
        os.environ.pop("TOKENATLAS_CLOUD_PULL_URL", None)
        os.environ.pop("TOKENATLAS_CLOUD_URL", None)
        with self.assertRaises(cloud_sync.CloudSyncError):
            cloud_sync.pull(self.db)
        os.environ["TOKENATLAS_CLOUD_URL"] = "http://example.com/v1/ingest"
        with self.assertRaisesRegex(cloud_sync.CloudSyncError, "https"):
            cloud_sync.pull(self.db)
        os.environ["TOKENATLAS_CLOUD_URL"] = "https://ingest.example.com/v1/ingest"
        self.assertEqual(cloud_sync.endpoint()[0], "https://ingest.example.com/v1/events")

    def test_a_refused_token_is_an_actionable_error(self):
        os.environ["TOKENATLAS_CLOUD_READ_TOKEN"] = "tka_wrong"
        self.serve()
        with self.assertRaisesRegex(cloud_sync.CloudSyncError, "refused the read token"):
            cloud_sync.pull(self.db)

    def test_cli_imports_the_cloud_root_into_the_history(self):
        self.serve()
        env = {**os.environ, "TOKENATLAS_NO_BROWSER": "1"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "tokenatlas", "--db", str(self.db), *a], capture_output=True, text=True, env=env,
                                        cwd=Path(__file__).parent)
        out = run("sync-cloud", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual(data["schema"], "tokenatlas.sync-cloud/1")
        self.assertEqual(data["events_new"], len(self.events))
        top = run("report", "--harness", "claude", "--json")
        self.assertEqual(top.returncode, 0, top.stderr)
        totals = json.loads(top.stdout)["totals"]
        self.assertTrue(any(v for v in totals.values() if isinstance(v, (int, float))), totals)

    def test_refresh_all_cloud_reports_an_unreachable_service_without_failing(self):
        env = {**os.environ, "TOKENATLAS_CLOUD_PULL_URL": "http://127.0.0.1:9/v1/events", "HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "s"),
               "TOKENATLAS_NO_BROWSER": "1"}
        out = subprocess.run([sys.executable, "-m", "tokenatlas", "--db", str(self.db), "refresh", "--all", "--cloud", "--json"],
                             capture_output=True, text=True, env=env, cwd=Path(__file__).parent)
        self.assertIn(out.returncode, (0, 3), out.stderr)
        self.assertEqual(json.loads(out.stdout)["cloud"]["status"], "error")

    def test_freshness_reaches_the_report_coverage_and_its_reuse_key(self):
        from tokenatlas.report import build_report, coverage_key
        self.serve()
        cloud_sync.pull(self.db)
        status = {"cloud": cloud_sync.status(self.db)}
        self.assertEqual(build_report([], status)["coverage"]["cloud"]["sessions"], status["cloud"]["sessions"])
        key = coverage_key(status)["cloud"]
        self.assertIn("last_pull_at", key)
        self.assertIsNone(coverage_key({})["cloud"])

    def test_an_interrupted_pull_still_builds_the_root_for_committed_pages(self):
        self.serve(page=2)
        real = cloud_sync._get
        calls = []

        def flaky(url, token):
            calls.append(url)
            if len(calls) == 2:
                raise cloud_sync.CloudSyncError("timeout")
            return real(url, token)

        with mock.patch.object(cloud_sync, "_get", flaky):
            with self.assertRaises(cloud_sync.CloudSyncError):
                cloud_sync.pull(self.db)
        files = list((cloud_sync.directory(self.db) / "projects" / "cloud").rglob("*.jsonl"))
        self.assertTrue(files)  # page 1 reached the root even though the pull failed
        # a deleted root is rebuilt from the stored events without any new row
        import shutil
        shutil.rmtree(cloud_sync.directory(self.db) / "projects")
        again = cloud_sync.pull(self.db)
        self.assertEqual(again["events_new"], len(self.events) - 2)
        self.assertGreaterEqual(len(list((cloud_sync.directory(self.db) / "projects" / "cloud").rglob("*.jsonl"))), len(files))

    def test_token_with_line_ending_is_cleaned_or_refused_without_echoing_it(self):
        self.serve()
        os.environ["TOKENATLAS_CLOUD_READ_TOKEN"] = "tka_r\r\n"
        self.assertEqual(cloud_sync.pull(self.db)["events_new"], len(self.events))
        os.environ["TOKENATLAS_CLOUD_READ_TOKEN"] = "tka r"
        with self.assertRaises(cloud_sync.CloudSyncError) as ctx:
            cloud_sync.endpoint()
        self.assertNotIn("tka", str(ctx.exception))

    def test_a_bad_retention_setting_does_not_break_anything(self):
        os.environ["TOKENATLAS_CLOUD_RETENTION_DAYS"] = "90d"
        self.assertEqual(cloud_sync._retention_days(), 90)
        os.environ["TOKENATLAS_CLOUD_RETENTION_DAYS"] = ""
        self.assertEqual(cloud_sync._retention_days(), 90)

    def test_cloud_cwd_becomes_a_label_that_never_looks_like_a_local_path(self):
        env, row = cloud_sync.clean_envelope(json.dumps(self.events[1]))
        self.assertTrue(row["cwd"].startswith("cloud:"))
        self.assertFalse(row["cwd"].startswith("/"))

    def test_a_damaged_store_hides_the_cloud_line_and_the_next_pull_reports_it(self):
        folder = cloud_sync.directory(self.db)
        folder.mkdir(parents=True)
        (folder / "events.sqlite3").write_bytes(b"not a database" * 100)
        self.assertIsNone(cloud_sync.status(self.db))
        self.serve()
        with self.assertRaises(cloud_sync.CloudSyncError) as ctx:
            cloud_sync.pull(self.db)
        self.assertIn("damaged", str(ctx.exception))
        self.assertNotRegex(str(ctx.exception), r"(?i)\bdelete\b|\brm\b")  # raw events may no longer exist upstream

    def test_a_page_with_rows_but_no_cursor_is_an_error_not_a_loop(self):
        self.serve()
        real = cloud_sync._get
        status, headers, body = real(self.service.url + "?limit=1000", "tka_r")
        with mock.patch.object(cloud_sync, "_get", lambda url, token: (200, {}, body)):
            with self.assertRaisesRegex(cloud_sync.CloudSyncError, "cursor"):
                cloud_sync.pull(self.db)

    def state(self, key):
        c = sqlite3.connect(cloud_sync.directory(self.db) / "events.sqlite3")
        try:
            r = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
            return r[0] if r else None
        finally:
            c.close()

    def test_a_truncated_http_body_is_an_error_and_never_advances_the_cursor(self):
        self.serve()
        for name, cut in (("mid-row", lambda b: b[: b.index(b"\n") // 2]), ("between rows", lambda b: b[: b.index(b"\n") + 1])):
            self.service.truncate = cut
            with self.assertRaises(cloud_sync.CloudSyncError, msg=name):
                cloud_sync.pull(self.db)
            self.assertIsNone(self.state("cursor"), name)
            self.assertEqual((cloud_sync.status(self.db) or {}).get("events", 0), 0, name)
        self.service.truncate = None
        self.assertEqual(cloud_sync.pull(self.db)["events_new"], len(self.events))  # nothing was skipped

    def test_the_cloud_store_is_private_and_a_symlinked_directory_is_refused(self):
        self.serve()
        old = os.umask(0o022)
        try:
            result = cloud_sync.pull(self.db)
        finally:
            os.umask(old)
        folder = cloud_sync.directory(self.db)
        mode = lambda p: p.stat().st_mode & 0o777
        self.assertTrue((folder / "events.sqlite3").is_file())
        transcripts = list(Path(result["root"]).rglob("*.jsonl"))
        self.assertTrue(transcripts)
        if os.name != "nt":  # Windows has no POSIX mode bits
            self.assertEqual(mode(folder), 0o700)
            self.assertEqual(mode(folder / "events.sqlite3"), 0o600)
            self.assertEqual(mode(Path(result["root"])), 0o700)
            for t in transcripts:
                self.assertEqual(mode(t), 0o600, t)
                self.assertEqual(mode(t.parent), 0o700, t.parent)
        if os.name == "nt":
            return
        import shutil
        shutil.rmtree(folder)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        folder.symlink_to(elsewhere)
        with self.assertRaises(cloud_sync.CloudSyncError):
            cloud_sync.pull(self.db)
        self.assertEqual(list(elsewhere.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_symlinked_database_file_is_refused_by_pull_and_status(self):
        self.serve()
        cloud_sync.pull(self.db)
        folder = cloud_sync.directory(self.db)
        real = self.tmp / "real.sqlite3"
        (folder / "events.sqlite3").rename(real)
        (folder / "events.sqlite3").symlink_to(real)
        self.assertIsNone(cloud_sync.status(self.db))
        with self.assertRaises(cloud_sync.CloudSyncError):
            cloud_sync.pull(self.db)

    def test_a_cursor_with_nan_or_infinity_is_refused(self):
        self.serve()
        cloud_sync.pull(self.db)
        good = self.state("cursor")
        self.events.append({**self.events[1], "seq": 5000, "dedupe_key": "c" * 64})
        for raw in (b'{"t":"t1","g":1,"s":1,"extra":NaN}', b'{"t":"t1","g":1,"s":1,"extra":Infinity}', b'{"t":"t1","g":1,"s":1,"extra":-Infinity}'):
            self.service.cursor_override = base64.urlsafe_b64encode(raw).decode().rstrip("=")
            with self.assertRaisesRegex(cloud_sync.CloudSyncError, "cursor", msg=raw):
                cloud_sync.pull(self.db)
            self.assertEqual(self.state("cursor"), good, raw)

    def rival_moves_the_cursor(self, to):
        """A `_get` that answers like the service and then lets another puller advance the stored cursor first."""
        real = cloud_sync._get

        def get(url, token):
            answer = real(url, token)
            other = cloud_sync._open(cloud_sync.directory(self.db))
            with other:
                cloud_sync._set(other, "cursor", to)
            other.close()
            return answer

        return get

    def test_a_page_is_discarded_when_another_puller_moved_the_cursor_meanwhile(self):
        self.serve()
        rival = cursor(1)
        with mock.patch.object(cloud_sync, "_get", self.rival_moves_the_cursor(rival)):
            result = cloud_sync.pull(self.db)
        self.assertEqual(result["events_new"], 0)
        self.assertEqual(result["pages"], 0)
        self.assertEqual(self.state("cursor"), rival)
        self.assertEqual(self.state("caught_up"), None)
        self.assertEqual(cloud_sync.pull(self.db)["events_new"], len([e for e in self.events if e["seq"] > 1]))  # the next pull continues from it

    def test_a_cursor_reset_is_discarded_when_another_puller_moved_the_cursor_meanwhile(self):
        self.serve()
        cloud_sync.pull(self.db)
        self.service.generation = 2
        rival = cursor(1, 2)
        with mock.patch.object(cloud_sync, "_get", self.rival_moves_the_cursor(rival)):
            cloud_sync.pull(self.db)
        self.assertEqual(self.state("cursor"), rival)  # the 410 did not wipe the cursor the other puller stored

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_planted_symlink_at_the_old_temp_name_is_not_followed(self):
        self.serve()
        cloud_sync.pull(self.db)
        victim = self.tmp / "victim"
        victim.write_text("keep")
        main = next(Path(cloud_sync.directory(self.db) / "projects" / "cloud").glob("*.jsonl"))
        main.with_name(main.name + ".tmp").symlink_to(victim)
        c = cloud_sync._open(cloud_sync.directory(self.db))
        try:
            with c:
                c.execute("INSERT INTO dirty (session_id) VALUES (?)", (main.stem,))
            cloud_sync._flush(c, cloud_sync.directory(self.db))
        finally:
            c.close()
        self.assertEqual(victim.read_text(), "keep")

    def test_a_failed_rebuild_is_an_error_and_keeps_the_dirty_markers(self):
        self.serve()
        cloud_sync.pull(self.db)  # a valid root exists now
        self.events.append({**self.events[1], "seq": 999, "dedupe_key": "e" * 64})
        with mock.patch.object(cloud_sync.os, "replace", side_effect=OSError(28, "No space left")):
            with self.assertRaisesRegex(cloud_sync.CloudSyncError, "rebuild"):
                cloud_sync.pull(self.db)
        c = sqlite3.connect(cloud_sync.directory(self.db) / "events.sqlite3")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM dirty").fetchone()[0], 1)
        c.close()
        self.assertEqual(cloud_sync.pull(self.db)["sessions_rebuilt"], 1)  # retried by the next pull

    def test_an_older_rebuild_cannot_publish_over_a_newer_one(self):
        self.serve()
        cloud_sync.pull(self.db)
        folder = cloud_sync.directory(self.db)
        session = self.events[1]["session_id"]
        late = {**self.events[1], "seq": 998, "dedupe_key": "d" * 64}
        env, row = cloud_sync.clean_envelope(json.dumps(late))
        first = cloud_sync._open(folder)
        with first:
            first.execute("INSERT OR REPLACE INTO dirty (session_id) VALUES (?)", (session,))
        real = os.replace
        fired = []

        def newer():  # a second puller stores a newer event and rebuilds, all while the first rebuild sits before its replace
            c = cloud_sync._open(folder)
            with c:
                cloud_sync._store_event(c, env, row, 1)
            cloud_sync._flush(c, folder)
            c.close()

        threads = []

        def replace(a, b):
            if not fired:
                fired.append(1)
                t = threading.Thread(target=newer)
                threads.append(t)
                t.start()
                t.join(1.5)  # serialized publication keeps it waiting; unserialized it finishes (and publishes) first
            return real(a, b)

        with mock.patch.object(cloud_sync.os, "replace", replace):
            cloud_sync._flush(first, folder)
        threads[0].join(30)
        self.assertFalse(threads[0].is_alive())
        first.close()
        self.assertEqual(cloud_sync.status(self.db)["events"], len(self.events) + 1)
        text = (folder / "projects" / "cloud" / f"{session}.jsonl").read_text()
        self.assertEqual(len(text.splitlines()), sum(1 for e in self.events if e["session_id"] == session and not e["rel_path"]) + 1)
        c = sqlite3.connect(folder / "events.sqlite3")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM dirty").fetchone()[0], 0)
        c.close()

    def test_the_store_works_where_fchmod_does_not_exist(self):
        self.serve()
        saved = getattr(os, "fchmod", None)
        if saved is not None:
            delattr(os, "fchmod")  # native Windows Python before 3.13 has none
        try:
            self.assertEqual(cloud_sync.pull(self.db)["events_new"], len(self.events))
        finally:
            if saved is not None:
                os.fchmod = saved

    def test_databases_in_one_directory_share_one_store(self):
        self.assertEqual(cloud_sync.directory(self.tmp / "a.db"), cloud_sync.directory(self.tmp / "history.sqlite3"))
        self.assertEqual(cloud_sync.directory(self.tmp / "a.db").name, "cloud")

    def test_report_redaction_covers_every_cloud_directory_name(self):
        err = ["/x/cloud/projects/cloud/secret-id.jsonl: boom"]
        for root in ("/x/cloud/projects", "/x/cloud-0123456789abcdef01234567/projects", "/x/cloud-demo_one.db/projects",
                     "/x/cloud/projects/cloud", "/x/cloud-demo_one.db/projects/cloud/sub"):
            out = cloud_sync.redact_imports([{"root": root, "errors": list(err)}])
            self.assertNotIn("secret-id", json.dumps(out), root)
        for root in ("/home/me/.claude/projects", "/work/cloud-team/local-logs", "/work/cloudflare/projects/x", "/work/cloud-team/local-logs/projects/y"):
            local = [{"root": root, "errors": list(err)}]
            self.assertEqual(cloud_sync.redact_imports(local), local, root)

    def test_a_windows_reparse_point_is_refused_like_a_symlink(self):
        import types
        junction = types.SimpleNamespace(st_mode=0o40700, st_uid=getattr(os, "geteuid", lambda: 0)(), st_file_attributes=0x400)
        with mock.patch.object(cloud_sync.os, "lstat", return_value=junction):
            with self.assertRaises(PermissionError):
                cloud_sync._private_dir(self.tmp / "junction")

    def test_concurrent_empty_pulls_never_move_the_timestamps_back(self):
        self.serve()
        cloud_sync.pull(self.db, now=5000)  # the later-started pull commits first
        self.assertEqual((self.state("last_pull_at"), self.state("caught_up_at")), ("5000", "5000"))
        cloud_sync.pull(self.db, now=1000)  # an earlier-started one commits afterwards
        self.assertEqual((self.state("last_pull_at"), self.state("caught_up_at")), ("5000", "5000"))

    def test_flush_counts_only_what_it_published(self):
        self.serve()
        cloud_sync.pull(self.db)
        folder = cloud_sync.directory(self.db)
        c = cloud_sync._open(folder)
        with c:
            c.execute("INSERT OR REPLACE INTO dirty (session_id) VALUES (?)", (self.events[1]["session_id"],))
        real = cloud_sync._write_root

        def other_got_there_first(conn, fld, sessions):
            rival = cloud_sync._open(fld)
            with rival:
                rival.execute("DELETE FROM dirty")
            rival.close()
            return real(conn, fld, sessions)

        with mock.patch.object(cloud_sync, "_write_root", other_got_there_first):
            self.assertEqual(cloud_sync._flush(c, folder), 0)
        c.close()

    def test_a_cursor_the_worker_would_reject_is_refused_and_the_old_cursor_survives(self):
        self.serve()
        cloud_sync.pull(self.db)
        good = self.state("cursor")
        enc = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
        self.events.append({**self.events[1], "seq": 5000, "dedupe_key": "c" * 64})
        for raw in (b"{}", b'{"g":1,"s":"bad"}', b'{"t":"t1","g":0,"s":1}', b'{"t":"t1","g":1,"s":-1}', b'{"t":"t1","g":1,"s":1,"d":"x"}', b'{"t":5,"g":1,"s":1}',
                    '{"t":"t1","g":1,"s":1}'.encode("utf-16"), '{"t":"t1","g":1,"s":1}'.encode("utf-16-le"), b'\xef\xbb\xbf{"t":"t1","g":1,"s":1}'):
            self.service.cursor_override = enc(raw)
            with self.assertRaisesRegex(cloud_sync.CloudSyncError, "cursor", msg=raw):
                cloud_sync.pull(self.db)
            self.assertEqual(self.state("cursor"), good, raw)
        self.service.cursor_override = enc(b'{"t":"t1","g":1,"s":5000,"d":0}')
        cloud_sync.pull(self.db)  # a cursor with the optional d is fine

    def test_report_json_import_diagnostics_do_not_name_cloud_sessions(self):
        self.serve()
        env = {**os.environ, "TOKENATLAS_NO_BROWSER": "1"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "tokenatlas", "--db", str(self.db), *a], capture_output=True, text=True, env=env,
                                        cwd=Path(__file__).parent)
        self.assertEqual(run("sync-cloud", "--json").returncode, 0)
        secret = "recognizable-import-error-session"
        c = sqlite3.connect(self.db)
        root = str(cloud_sync.directory(self.db) / "projects")
        row = c.execute("SELECT harness, root, data FROM imports WHERE root=?", (root,)).fetchone()
        self.assertIsNotNone(row)
        data = json.loads(row[2])
        data["errors"] = [f"{root}/cloud/{secret}.jsonl: ValueError: boom"]
        c.execute("UPDATE imports SET data=? WHERE root=?", (json.dumps(data), root))
        c.commit()
        c.close()
        report = run("report", "--json")
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertNotIn(secret, report.stdout)
        self.assertIn(secret, run("doctor", "--json").stdout)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_private_dir_rechecks_after_losing_the_creation_race(self):
        target = self.tmp / "race"
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()

        def lose(path, mode=0o777):
            os.symlink(elsewhere, path)  # someone else won the race with a symlink
            raise FileExistsError(17, "exists", str(path))

        with mock.patch.object(cloud_sync.os, "mkdir", lose):
            with self.assertRaises(PermissionError):
                cloud_sync._private_dir(target)

    def test_recovery_messages_do_not_advise_deleting_the_store(self):
        self.serve()
        cases = (sqlite3.OperationalError("database is locked"), sqlite3.OperationalError("database or disk is full"),
                 PermissionError(13, "denied"), sqlite3.DatabaseError("file is not a database"))
        for exc in cases:
            with mock.patch.object(cloud_sync, "_open", side_effect=exc):
                with self.assertRaises(cloud_sync.CloudSyncError) as ctx:
                    cloud_sync.pull(self.db)
            self.assertNotRegex(str(ctx.exception), r"(?i)\bdelete\b|\brm\b", exc)
        with mock.patch.object(cloud_sync, "_open", side_effect=cases[0]):
            with self.assertRaisesRegex(cloud_sync.CloudSyncError, "busy|locked"):
                cloud_sync.pull(self.db)

    def test_malformed_seq_and_cursor_are_refused_not_crashes(self):
        good = self.events[1]
        for seq in (2 ** 70, 2 ** 63, 2 ** 53):
            self.assertIsNone(cloud_sync.clean_envelope(json.dumps({**good, "seq": seq})), seq)
        self.serve()
        enc = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
        for raw in (b"[1,2]", b'"x"', b'{"g": 1e400}', b'{"g": 18446744073709551616}', b"\xff\xfe"):
            self.service.cursor_override = enc(raw)
            with self.assertRaisesRegex(cloud_sync.CloudSyncError, "cursor", msg=raw):
                cloud_sync.pull(self.db)
            self.assertEqual((cloud_sync.status(self.db) or {}).get("events", 0), 0)

    def test_refresh_all_cloud_survives_a_malformed_cursor(self):
        self.serve()
        self.service.cursor_override = base64.urlsafe_b64encode(b"[1]").decode().rstrip("=")
        env = {**os.environ, "HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "s"), "TOKENATLAS_NO_BROWSER": "1"}
        out = subprocess.run([sys.executable, "-m", "tokenatlas", "--db", str(self.db), "refresh", "--all", "--cloud", "--json"],
                             capture_output=True, text=True, env=env, cwd=Path(__file__).parent)
        self.assertNotIn("Traceback", out.stderr)
        self.assertEqual(json.loads(out.stdout)["cloud"]["status"], "error")

    def test_sync_cloud_exits_nonzero_when_the_import_is_partial_or_missing(self):
        from tokenatlas import __main__ as cli
        for status in ("partial", "missing"):
            fake = {"status": status, "root": str(self.tmp / "nowhere"), "events_new": 0, "refresh": {"status": status, "errors": ["x"]}}
            with mock.patch.object(cli, "_sync_cloud", return_value=fake), redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                self.assertNotEqual(cli.main(["--db", str(self.db), "sync-cloud", "--json"]), 0, status)

    def test_a_partial_pull_clears_caught_up_and_only_the_terminal_page_sets_it(self):
        self.serve(page=2)
        cloud_sync.pull(self.db)
        self.assertEqual(self.state("caught_up"), "1")
        self.assertTrue(self.state("caught_up_at"))
        self.events.extend({**self.events[1], "seq": 1000 + i, "dedupe_key": f"{i + 1:064x}"} for i in range(5))
        real, calls = cloud_sync._get, []

        def flaky(url, token):
            calls.append(url)
            if len(calls) == 2:
                raise cloud_sync.CloudSyncError("timeout")
            return real(url, token)

        with mock.patch.object(cloud_sync, "_get", flaky):
            with self.assertRaises(cloud_sync.CloudSyncError):
                cloud_sync.pull(self.db)
        self.assertEqual(self.state("caught_up"), "0")  # committed rows, but the tail may still be on the server
        self.assertEqual(cloud_sync.status(self.db)["incomplete"], 0)
        cloud_sync.pull(self.db)
        self.assertEqual(self.state("caught_up"), "1")

    def test_a_cursor_reset_clears_caught_up_until_the_terminal_page(self):
        self.serve()
        cloud_sync.pull(self.db)
        self.service.generation = 2
        real, calls = cloud_sync._get, []

        def flaky(url, token):
            calls.append(url)
            if len(calls) == 2:  # the 410 was answered; the re-pull then dies
                raise cloud_sync.CloudSyncError("timeout")
            return real(url, token)

        with mock.patch.object(cloud_sync, "_get", flaky):
            with self.assertRaises(cloud_sync.CloudSyncError):
                cloud_sync.pull(self.db)
        self.assertEqual(self.state("caught_up"), "0")

    def test_report_json_carries_no_session_ids_but_doctor_json_does(self):
        self.serve()
        env = {**os.environ, "TOKENATLAS_NO_BROWSER": "1"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "tokenatlas", "--db", str(self.db), *a], capture_output=True, text=True, env=env,
                                        cwd=Path(__file__).parent)
        self.assertEqual(run("sync-cloud", "--json").returncode, 0)
        c = cloud_sync._open(cloud_sync.directory(self.db))
        with c:
            c.execute("INSERT INTO events (dedupe_key, generation, seq, session_id, rel_path, received_at, row) VALUES (?,?,?,?,?,?,?)",
                      ("a" * 64, 1, 5000, "recognizable-session-id", "", "2020-01-01T00:00:00Z", json.dumps({"type": "user", "uuid": "z", "message": {"role": "user"}})))
        c.close()
        report = run("report", "--json")
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertNotIn("recognizable-session-id", report.stdout)
        self.assertEqual(json.loads(report.stdout)["source_status"]["cloud"]["incomplete"], 2)  # the fixture ends one session on a prompt too
        doctor = run("doctor", "--json")
        self.assertIn("recognizable-session-id", doctor.stdout)

    def test_collect_runs_sync_cloud_when_configured_and_tolerates_unreachable(self):
        self.serve()
        env = {**os.environ, "HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "s"), "TOKENATLAS_NO_BROWSER": "1"}
        run = lambda *a: subprocess.run([sys.executable, "-m", "tokenatlas", "--db", str(self.db), *a], capture_output=True, text=True, env=env,
                                        cwd=Path(__file__).parent)
        out = run("collect", "--no-report", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        steps = {s["name"]: s for s in json.loads(out.stdout)["steps"]}
        self.assertIn("sync-cloud", steps)
        self.assertTrue(steps["sync-cloud"]["ok"])
        self.assertGreater(cloud_sync.status(self.db)["events"], 0)

        # --no-cloud skips it
        out_no = run("collect", "--no-report", "--no-cloud", "--json")
        self.assertEqual(out_no.returncode, 0, out_no.stderr)
        self.assertNotIn("sync-cloud", {s["name"] for s in json.loads(out_no.stdout)["steps"]})

        # Unreachable cloud service is reported without failing local collect
        env["TOKENATLAS_CLOUD_PULL_URL"] = "http://127.0.0.1:1/v1/events"
        out_down = subprocess.run([sys.executable, "-m", "tokenatlas", "--db", str(self.db), "collect", "--no-report", "--json"],
                                  capture_output=True, text=True, env=env, cwd=Path(__file__).parent)
        self.assertEqual(out_down.returncode, 0, out_down.stderr)
        steps_down = {s["name"]: s for s in json.loads(out_down.stdout)["steps"]}
        self.assertEqual(steps_down["sync-cloud"].get("skipped"), "unreachable")


class SessionGapTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)  # registered first, so it runs after the connection is closed
        self.tmp = Path(tmp.name)
        self.db = self.tmp / "history.sqlite3"
        self.c = cloud_sync._open(cloud_sync.directory(self.db))
        self.addCleanup(self.c.close)
        self.n = 0
        cloud_sync._set(self.c, "caught_up", 1)
        cloud_sync._set(self.c, "caught_up_at", int(self.NOW))  # the pull that reached the end of the server's rows

    def add(self, session, kind, stop=None, received="2026-11-21T10:00:00Z", rel=""):
        self.n += 1
        row = {"type": kind, "uuid": f"u{self.n}", "message": {"stop_reason": stop} if stop else {}}
        with self.c:
            self.c.execute("INSERT INTO events (dedupe_key, generation, seq, session_id, rel_path, received_at, row) VALUES (?,?,?,?,?,?,?)",
                           (f"{self.n:064x}", 1, self.n, session, rel, received, json.dumps(row)))

    NOW = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc).timestamp()  # a day after the rows below, far past the quiet window

    def test_a_session_that_ends_mid_turn_is_listed_and_a_finished_one_is_not(self):
        self.add("done", "user"); self.add("done", "assistant", "end_turn")
        self.add("cut-prompt", "assistant", "end_turn"); self.add("cut-prompt", "user")
        self.add("cut-tool", "user"); self.add("cut-tool", "assistant", "tool_use")
        self.assertEqual(sorted(cloud_sync.session_gaps(self.c, self.NOW)), ["cut-prompt", "cut-tool"])
        self.assertEqual(cloud_sync.freshness(self.c, self.NOW)["incomplete"], 2)

    def test_a_session_quiet_for_less_than_two_hours_may_still_be_running(self):
        self.add("live", "user", received="2026-11-22T08:30:00Z")
        self.assertEqual(cloud_sync.session_gaps(self.c, self.NOW), [])  # 10 minutes after the last row

    def test_only_the_main_transcript_decides_and_the_last_row_is_by_delivery_order(self):
        self.add("s", "user"); self.add("s", "assistant", "end_turn")
        self.add("s", "assistant", "tool_use", rel="subagents/agent-a.jsonl")  # a subagent ending mid-tool does not count
        self.assertEqual(cloud_sync.session_gaps(self.c, self.NOW), [])

    def test_nothing_is_counted_until_the_pull_has_caught_up_and_recent_ones_come_first(self):
        self.add("old", "user", received="2026-11-20T10:00:00Z"); self.add("new", "user", received="2026-11-21T10:00:00Z")
        self.assertEqual(cloud_sync.session_gaps(self.c, self.NOW), ["new", "old"])
        cloud_sync._set(self.c, "caught_up", 0)
        self.assertEqual(cloud_sync.session_gaps(self.c, self.NOW), [])

    def test_the_quiet_window_is_measured_at_the_last_terminal_pull_not_at_the_clock(self):
        self.add("s", "user", received="2026-11-22T09:59:00Z")  # one minute before the pull that caught up
        # the real clock is years later; reopening a report must not turn the session into a gap
        self.assertEqual(cloud_sync.session_gaps(self.c), [])
        self.assertEqual(cloud_sync.freshness(self.c)["incomplete"], 0)

    def test_the_two_hour_window_compares_millisecond_timestamps_numerically(self):
        for name, received in (("below", "2026-11-22T08:00:00.900Z"), ("exact", "2026-11-22T08:00:00.000Z"), ("above", "2026-11-22T07:59:59.900Z")):
            self.add(name, "user", received=received)
        self.assertEqual(sorted(cloud_sync.session_gaps(self.c)), ["above", "exact"])

    def test_the_report_gets_the_count_but_never_the_ids(self):
        from tokenatlas.report import build_report
        self.add("secret-session", "user")
        cloud = cloud_sync.freshness(self.c, self.NOW)
        coverage = build_report([], {"cloud": cloud})["coverage"]["cloud"]
        self.assertEqual(coverage["incomplete"], 1)
        self.assertNotIn("secret-session", json.dumps(coverage))

    def test_a_legacy_store_without_caught_up_at_reports_nothing(self):
        self.add("s", "user", received="2020-01-01T00:00:00Z")
        self.c.execute("DELETE FROM state WHERE key='caught_up_at'")
        cloud_sync._set(self.c, "last_pull_at", int(self.NOW))
        self.assertEqual(cloud_sync.session_gaps(self.c), [])

    def test_a_store_without_a_terminal_pull_time_counts_nothing(self):
        self.add("s", "user")
        self.c.execute("DELETE FROM state WHERE key IN ('caught_up_at', 'last_pull_at')")
        self.assertEqual(cloud_sync.session_gaps(self.c), [])


class OtelAndDigestDedupeTest(unittest.TestCase):
    def test_digest_and_otel_rows_with_same_request_id_import_as_one_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.sqlite3"
            events = []
            seq = 0
            # Order 1: remote_desktop digest first, then claude-otel
            # Order 2: claude-otel first, then remote_desktop digest
            cases = [
                ("sess-order-1", "req-dedupe-1", ("remote_desktop", "claude-otel")),
                ("sess-order-2", "req-dedupe-2", ("claude-otel", "remote_desktop")),
            ]
            for session, req_id, order in cases:
                for idx, ep in enumerate(order):
                    seq += 1
                    row = {
                        "type": "assistant",
                        "uuid": f"{req_id}-{ep}",
                        "requestId": req_id,
                        "timestamp": f"2026-12-21T16:0{idx}:00.000Z",
                        "sessionId": session,
                        "cwd": "/workspace/demo",
                        "entrypoint": ep,
                        "message": {
                            "id": f"msg-{req_id}",
                            "model": "claude-sonnet-5-5",
                            "role": "assistant",
                            "stop_reason": "end_turn",
                            "usage": {
                                "input_tokens": 100,
                                "cache_read_input_tokens": 20,
                                "output_tokens": 30,
                            },
                        },
                    }
                    key = hashlib.sha256(f"{session}:{ep}:{req_id}".encode()).hexdigest()
                    events.append({
                        "seq": seq,
                        "dedupe_key": key,
                        "source": "claude-cloud" if ep == "claude-otel" else "cloud",
                        "token_id": "tk-otel" if ep == "claude-otel" else "tk-hook",
                        "session_id": session,
                        "rel_path": "",
                        "received_at": f"2026-12-21T16:0{idx}:01.000Z",
                        "row": row,
                    })

            svc = Service(events)
            self.addCleanup(svc.close)
            env = {
                **os.environ,
                "TOKENATLAS_CLOUD_PULL_URL": svc.url,
                "TOKENATLAS_CLOUD_READ_TOKEN": "tka_r",
                "TOKENATLAS_NO_BROWSER": "1",
            }
            out = subprocess.run(
                [sys.executable, "-m", "tokenatlas", "--db", str(db), "sync-cloud", "--json"],
                capture_output=True, text=True, env=env, cwd=Path(__file__).parent,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            from tokenatlas.history import History
            with History(db) as hist:
                recs = sorted(
                    (
                        (r.get("id"), r.get("origin"), (r.get("tokens") or {}).get("fresh_input"))
                        for r in hist.records()
                        if r.get("id") in ("req-dedupe-1", "req-dedupe-2")
                    ),
                    key=lambda item: item[0],
                )
            self.assertEqual(recs, [("req-dedupe-1", "remote_desktop", 100), ("req-dedupe-2", "remote_desktop", 100)])


class RetryAndSchemaRaceTest(unittest.TestCase):
    def test_schema_ignores_duplicate_column_race_on_dirty_rev(self):
        class RacingConn:
            def __init__(self, real):
                self._real = real
                self.saw_table_info = False

            def execute(self, sql, *args, **kwargs):
                if "PRAGMA table_info(dirty)" in sql and not self.saw_table_info:
                    self.saw_table_info = True
                    # Pretend another process added `rev` between PRAGMA and ALTER.
                    self._real.execute("ALTER TABLE dirty ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
                    return [("session_id", "session_id")]
                return self._real.execute(sql, *args, **kwargs)

            def executescript(self, sql):
                return self._real.executescript(sql)

            def __enter__(self):
                self._real.__enter__()
                return self

            def __exit__(self, *args):
                return self._real.__exit__(*args)

        real = sqlite3.connect(":memory:")
        self.addCleanup(real.close)
        real.execute("CREATE TABLE dirty (session_id TEXT PRIMARY KEY)")
        cloud_sync._schema(RacingConn(real))
        cols = [r[1] for r in real.execute("PRAGMA table_info(dirty)")]
        self.assertIn("rev", cols)

    def test_schema_reraises_non_duplicate_operational_error(self):
        class FailingConn:
            def execute(self, sql, *args, **kwargs):
                if "PRAGMA table_info(dirty)" in sql:
                    return [("session_id", "session_id")]
                if "ALTER TABLE dirty" in sql:
                    raise sqlite3.OperationalError("disk I/O error")
                return None

            def executescript(self, sql):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with self.assertRaisesRegex(sqlite3.OperationalError, "disk I/O error"):
            cloud_sync._schema(FailingConn())

    def test_retry_delay_edge_cases(self):
        cases = [
            (None, cloud_sync.RETRY_DELAY),
            ({}, cloud_sync.RETRY_DELAY),
            ({"Retry-After": ""}, cloud_sync.RETRY_DELAY),
            ({"Retry-After": "not-a-number"}, cloud_sync.RETRY_DELAY),
            ({"Retry-After": "-1"}, cloud_sync.RETRY_DELAY),
            ({"Retry-After": "NaN"}, cloud_sync.RETRY_DELAY),
            ({"Retry-After": "inf"}, cloud_sync.RETRY_DELAY),
            ({"Retry-After": "-inf"}, cloud_sync.RETRY_DELAY),
            ({"Retry-After": "0"}, 0.0),
            ({"Retry-After": "2.5"}, 2.5),
            ({"Retry-After": "99"}, cloud_sync.MAX_RETRY_DELAY),
        ]
        for headers, expected in cases:
            with self.subTest(headers=headers):
                self.assertEqual(cloud_sync._retry_delay(headers), expected)

    def test_get_retries_once_on_503_and_succeeds(self):
        import urllib.error

        class TrackingHTTPError(urllib.error.HTTPError):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.closed = False

            def close(self):
                self.closed = True
                super().close()

        class FakeResp:
            status = 200
            headers = {"Content-Length": "2"}
            def __init__(self):
                self._chunks = [b"ok", b""]
            def read(self, _n):
                return self._chunks.pop(0)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        for code in (502, 503, 504):
            with self.subTest(status=code):
                calls = []
                errors = []
                class FakeOpener:
                    def open(self, req, timeout=None):
                        calls.append(req.full_url)
                        if len(calls) == 1:
                            err = TrackingHTTPError(req.full_url, code, "Transient", {"Retry-After": "1"}, None)
                            errors.append(err)
                            raise err
                        return FakeResp()

                with mock.patch("urllib.request.build_opener", return_value=FakeOpener()), \
                     mock.patch("tokenatlas.cloud_sync.time.sleep") as sleep_mock:
                    status, _headers, body = cloud_sync._get("https://example.invalid/v1/events", "tok")
                self.assertEqual((status, body), (200, b"ok"))
                self.assertEqual(len(calls), 2)
                self.assertTrue(errors[0].closed)
                sleep_mock.assert_called_once_with(1.0)

    def test_get_retries_only_once_on_persistent_503(self):
        import urllib.error

        class TrackingHTTPError(urllib.error.HTTPError):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.closed = False

            def close(self):
                self.closed = True
                super().close()

        calls = []
        errors = []
        class FakeOpener:
            def open(self, req, timeout=None):
                calls.append(req.full_url)
                err = TrackingHTTPError(req.full_url, 503, "Service Unavailable", {"Retry-After": "99"}, None)
                errors.append(err)
                raise err

        with mock.patch("urllib.request.build_opener", return_value=FakeOpener()), \
             mock.patch("tokenatlas.cloud_sync.time.sleep") as sleep_mock:
            status, _headers, _body = cloud_sync._get("https://example.invalid/v1/events", "tok")
        self.assertEqual(status, 503)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(e.closed for e in errors))
        sleep_mock.assert_called_once_with(cloud_sync.MAX_RETRY_DELAY)

    def test_get_does_not_retry_non_transient_status(self):
        import urllib.error

        class TrackingHTTPError(urllib.error.HTTPError):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.closed = False

            def close(self):
                self.closed = True
                super().close()

        for code in (404, 500):
            with self.subTest(status=code):
                calls = []
                errors = []
                class FakeOpener:
                    def open(self, req, timeout=None):
                        calls.append(req.full_url)
                        err = TrackingHTTPError(req.full_url, code, "Error", {}, None)
                        errors.append(err)
                        raise err

                with mock.patch("urllib.request.build_opener", return_value=FakeOpener()), \
                     mock.patch("tokenatlas.cloud_sync.time.sleep") as sleep_mock:
                    status, _headers, _body = cloud_sync._get("https://example.invalid/v1/events", "tok")
                self.assertEqual(status, code)
                self.assertEqual(len(calls), 1)
                self.assertTrue(errors[0].closed)
                sleep_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
