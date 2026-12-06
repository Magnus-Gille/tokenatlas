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
        self.assertEqual(mode(folder), 0o700)
        self.assertEqual(mode(folder / "events.sqlite3"), 0o600)
        self.assertEqual(mode(Path(result["root"])), 0o700)
        transcripts = list(Path(result["root"]).rglob("*.jsonl"))
        self.assertTrue(transcripts)
        for t in transcripts:
            self.assertEqual(mode(t), 0o600, t)
            self.assertEqual(mode(t.parent), 0o700, t.parent)
        import shutil
        shutil.rmtree(folder)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        folder.symlink_to(elsewhere)
        with self.assertRaises(cloud_sync.CloudSyncError):
            cloud_sync.pull(self.db)
        self.assertEqual(list(elsewhere.iterdir()), [])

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

    def test_store_directories_do_not_collide_for_similar_database_names(self):
        a, b = self.tmp / "demo one.db", self.tmp / "demo_one.db"
        self.assertNotEqual(cloud_sync.directory(a), cloud_sync.directory(b))
        self.assertEqual(cloud_sync.directory(self.tmp / "history.sqlite3").name, "cloud")

    def test_the_store_works_where_fchmod_does_not_exist(self):
        self.serve()
        saved = os.fchmod
        del os.fchmod  # native Windows Python before 3.13
        try:
            self.assertEqual(cloud_sync.pull(self.db)["events_new"], len(self.events))
        finally:
            os.fchmod = saved

    def seed_legacy(self):
        """A store as the previous release wrote it: <dir>/cloud/, whatever the database file was called."""
        self.serve()
        cloud_sync.pull(self.tmp / "history.sqlite3")
        self.total = len(self.events)
        self.service.events.clear()  # everything expired upstream

    def test_a_legacy_store_is_adopted_by_the_only_custom_database(self):
        custom = self.tmp / "work.db"
        self.seed_legacy()
        self.assertEqual(cloud_sync.status(custom)["events"], self.total)  # visible before the next pull
        result = cloud_sync.pull(custom)
        self.assertEqual(result["events"], self.total)  # the expired events survive the move
        self.assertFalse((self.tmp / "cloud").exists())
        self.assertTrue(cloud_sync.directory(custom).is_dir())

    def test_an_ambiguous_legacy_store_is_left_alone_and_reported(self):
        custom = self.tmp / "work.db"
        self.seed_legacy()
        (self.tmp / "history.sqlite3").write_bytes(b"")  # the default database also lives here and keeps cloud/
        self.assertIsNone(cloud_sync.status(custom))
        self.assertIn("cloud", cloud_sync.legacy_note(custom))
        cloud_sync.pull(custom)
        self.assertTrue((self.tmp / "cloud").is_dir())
        self.assertEqual(cloud_sync.status(self.tmp / "history.sqlite3")["events"], self.total)

    def test_a_cursor_the_worker_would_reject_is_refused_and_the_old_cursor_survives(self):
        self.serve()
        cloud_sync.pull(self.db)
        good = self.state("cursor")
        enc = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
        self.events.append({**self.events[1], "seq": 5000, "dedupe_key": "c" * 64})
        for raw in (b"{}", b'{"g":1,"s":"bad"}', b'{"t":"t1","g":0,"s":1}', b'{"t":"t1","g":1,"s":-1}', b'{"t":"t1","g":1,"s":1,"d":"x"}', b'{"t":5,"g":1,"s":1}'):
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

    def test_two_history_databases_in_one_directory_keep_separate_cloud_stores(self):
        self.serve()
        other = self.tmp / "other.sqlite3"
        self.db.write_bytes(b"")  # the default database exists beside it, as it does once any command has run
        cloud_sync.pull(self.db)
        self.assertEqual(cloud_sync.directory(self.db).name, "cloud")  # the default database keeps its existing store
        self.assertNotEqual(cloud_sync.directory(other), cloud_sync.directory(self.db))
        self.assertIsNone(cloud_sync.status(other))
        self.assertEqual(cloud_sync.pull(other)["events_new"], len(self.events))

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


if __name__ == "__main__":
    unittest.main()
