"""Remote sync back-off state is visible in doctor and in the report (TOKEN-198)."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tokenatlas import remote_state
from tokenatlas.history import History
from tokenatlas.report import build_report, coverage_key

NOW = 1795300000


def seed(home, tag, text):
    path = remote_state.remote_dir(home) / f'{tag}.sync-state'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class RemoteStateTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())

    def test_read_reports_failures_backoff_and_last_success(self):
        seed(self.home, 'pi', f'fails=4\nlast_ok=1795000000\nlast_try={NOW - 60}\nnext_try={NOW + 3600}\n')
        seed(self.home, 'm5', 'fails=0\nlast_ok=1795299000\nlast_try=1795299000\nnext_try=0\n')
        by_host = {e['host']: e for e in remote_state.read(self.home, now=NOW)}
        pi = by_host['pi']
        self.assertEqual((pi['consecutive_failures'], pi['backing_off']), (4, True))
        self.assertEqual(pi['last_success'], '2026-11-18T11:06:40Z')
        self.assertTrue(pi['next_attempt'].endswith('Z'))
        self.assertEqual((by_host['m5']['consecutive_failures'], by_host['m5']['backing_off'], by_host['m5']['next_attempt']), (0, False, None))

    def test_never_succeeded_host_is_listed(self):
        seed(self.home, 'new', f'fails=1\nlast_ok=\nlast_try={NOW}\nnext_try=0\n')
        entry = remote_state.read(self.home, now=NOW)[0]
        self.assertEqual((entry['host'], entry['consecutive_failures'], entry['last_success']), ('new', 1, None))

    def test_shared_report_omits_host_tags(self):
        seed(self.home, 'pi', f'fails=3\nlast_ok=0\nlast_try={NOW}\nnext_try=0\n')
        with mock.patch.object(Path, 'home', return_value=self.home), tempfile.TemporaryDirectory() as tmp:
            with History(Path(tmp) / 'h.sqlite3') as history:
                status = history.doctor()
            self.assertEqual(build_report([], status, redact=True)['coverage']['remote_sync'], [])

    def test_unreadable_or_odd_files_are_ignored(self):
        seed(self.home, 'bad', 'fails=many\n')
        seed(self.home, 'we ird', 'fails=1\n')
        self.assertEqual(remote_state.read(self.home, now=NOW), [])
        self.assertEqual(remote_state.read(self.home / 'nope', now=NOW), [])

    def test_failing_keeps_only_stable_fields_of_failing_hosts(self):
        entries = remote_state.read(self.home, now=NOW)
        self.assertEqual(remote_state.failing(entries), [])
        seed(self.home, 'pi', f'fails=2\nlast_ok=0\nlast_try={NOW}\nnext_try={NOW + 99}\n')
        seed(self.home, 'm5', 'fails=0\nlast_ok=5\nlast_try=5\nnext_try=0\n')
        failing = remote_state.failing(remote_state.read(self.home, now=NOW))
        self.assertEqual(failing, [dict(host='pi', consecutive_failures=2, last_success=None)])

    def test_doctor_and_report_carry_the_failing_host(self):
        soon = int(time.time()) + 3600
        seed(self.home, 'pi', f'fails=3\nlast_ok=1795000000\nlast_try={NOW}\nnext_try={soon}\n')
        with mock.patch.object(Path, 'home', return_value=self.home), tempfile.TemporaryDirectory() as tmp:
            with History(Path(tmp) / 'h.sqlite3') as history:
                status = history.doctor()
            self.assertEqual(status['remote_sync'][0]['host'], 'pi')
            self.assertTrue(status['remote_sync'][0]['backing_off'])
            payload = build_report([], status, redact=False)
            self.assertEqual(payload['coverage']['remote_sync'], [dict(host='pi', consecutive_failures=3, last_success='2026-11-18T11:06:40Z')])
            key_failing = coverage_key(status)
            seed(self.home, 'pi', f'fails=3\nlast_ok=1795000000\nlast_try={NOW + 999}\nnext_try={soon + 100}\n')
            with History(Path(tmp) / 'h.sqlite3') as history:
                self.assertEqual(coverage_key(history.doctor()), key_failing)  # a retry that changes only timestamps does not rebuild the report
            seed(self.home, 'pi', 'fails=0\nlast_ok=1795400000\nlast_try=1795400000\nnext_try=0\n')
            with History(Path(tmp) / 'h.sqlite3') as history:
                self.assertNotEqual(coverage_key(history.doctor()), key_failing)

    def test_out_of_range_timestamp_skips_only_that_host(self):
        seed(self.home, 'bad', f'fails=1\nlast_ok=0\nlast_try={NOW}\nnext_try=253402300800\n')
        seed(self.home, 'huge', f'fails=1\nlast_ok=99999999999999999999\nlast_try={NOW}\nnext_try=0\n')
        seed(self.home, 'good', f'fails=2\nlast_ok=0\nlast_try={NOW}\nnext_try=0\n')
        self.assertEqual([e['host'] for e in remote_state.read(self.home, now=NOW)], ['good'])

    def test_backing_off_only_within_the_configured_maximum(self):
        seed(self.home, 'long', f'fails=3\nlast_ok=0\nlast_try={NOW}\nnext_try={NOW + 3600}\n')
        seed(self.home, 'short', f'fails=3\nlast_ok=0\nlast_try={NOW}\nnext_try={NOW + 2100}\n')
        by = lambda **kw: {e['host']: e for e in remote_state.read(self.home, now=NOW, **kw)}
        self.assertEqual((by()['long']['backing_off'], by()['short']['backing_off']), (True, True))
        with mock.patch.dict('os.environ', {'TOKENATLAS_BACKOFF_MAX': '3000'}):
            got = by()
        self.assertEqual((got['long']['backing_off'], got['long']['next_attempt'], got['short']['backing_off']), (False, None, True))

    def test_state_is_read_for_its_own_database(self):
        seed(self.home, 'a', f'fails=3\nlast_ok=0\nlast_try={NOW}\nnext_try=0\ndb=/x/one.sqlite3\nhost=h\n')
        seed(self.home, 'b', f'fails=3\nlast_ok=0\nlast_try={NOW}\nnext_try=0\ndb=/x/two.sqlite3\nhost=h\n')
        seed(self.home, 'legacy', f'fails=1\nlast_ok=0\nlast_try={NOW}\nnext_try=0\n')
        got = lambda db: sorted(e['host'] for e in remote_state.read(self.home, now=NOW, db=Path(db)))
        self.assertEqual(got('/x/one.sqlite3'), ['a', 'legacy'])
        self.assertEqual(got('/x/two.sqlite3'), ['b', 'legacy'])

    def test_per_database_files_are_read_and_win_over_legacy(self):
        seed(self.home, 'a', f'fails=1\nlast_ok=0\nlast_try={NOW}\nnext_try=0\ndb=/x/one.sqlite3\nhost=h\n')
        seed(self.home, 'a.0123456789ab', f'fails=4\nlast_ok=0\nlast_try={NOW}\nnext_try=0\ndb=/x/one.sqlite3\nhost=h\n')
        seed(self.home, 'a.ba9876543210', f'fails=7\nlast_ok=0\nlast_try={NOW}\nnext_try=0\ndb=/x/two.sqlite3\nhost=h\n')
        one = remote_state.read(self.home, now=NOW, db=Path('/x/one.sqlite3'))
        two = remote_state.read(self.home, now=NOW, db=Path('/x/two.sqlite3'))
        self.assertEqual([(e['host'], e['consecutive_failures']) for e in one], [('a', 4)])
        self.assertEqual([(e['host'], e['consecutive_failures']) for e in two], [('a', 7)])

    def test_shared_report_key_ignores_host_failures(self):
        seed(self.home, 'pi', f'fails=3\nlast_ok=0\nlast_try={NOW}\nnext_try=0\n')
        with mock.patch.object(Path, 'home', return_value=self.home), tempfile.TemporaryDirectory() as tmp:
            with History(Path(tmp) / 'h.sqlite3') as history:
                before = history.doctor()
            seed(self.home, 'pi', 'fails=0\nlast_ok=1\nlast_try=1\nnext_try=0\n')
            with History(Path(tmp) / 'h.sqlite3') as history:
                after = history.doctor()
        self.assertEqual(coverage_key(before, redact=True), coverage_key(after, redact=True))
        self.assertNotEqual(coverage_key(before), coverage_key(after))


if __name__ == '__main__':
    unittest.main()
