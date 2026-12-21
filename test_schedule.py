"""Scheduler plans use fake homes and fake scheduler commands only."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tokenatlas import schedule


class ScheduleTest(unittest.TestCase):
    def test_remove_checks_cron_before_removing_launchd(self):
        path, _ = schedule._mac_paths()
        path.parent.mkdir(parents=True)
        path.write_bytes(schedule._plist(1800, [], self.root / 'log'))
        with patch.object(schedule, '_crontab', side_effect=schedule.ScheduleError('read denied')), patch.object(schedule, '_checked') as checked:
            with self.assertRaisesRegex(schedule.ScheduleError, 'read denied'):
                schedule._remove('darwin', False)
        checked.assert_not_called()
        self.assertTrue(path.exists())

    def test_windows_xml_ownership_and_failed_delete(self):
        import xml.etree.ElementTree as ET
        script, log = schedule._windows_paths()
        script.parent.mkdir(parents=True)
        script.write_text(schedule._windows_script([], log))
        root = ET.Element('Task', xmlns='http://schemas.microsoft.com/windows/2004/02/mit/task')
        action = ET.SubElement(ET.SubElement(root, 'Actions'), 'Exec')
        ET.SubElement(action, 'Command').text = schedule._windows_action(script)[0]
        ET.SubElement(action, 'Arguments').text = subprocess.list2cmdline([str(script)])
        xml = ET.tostring(root, encoding='unicode')
        def fake(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, xml, '') if '/Query' in command else subprocess.CompletedProcess(command, 1, '', 'denied')
        with patch.object(schedule, '_run', side_effect=fake):
            self.assertEqual(schedule._task_state(script), 'owned')
            with self.assertRaises(schedule.ScheduleError):
                schedule._remove('windows', False)
        self.assertTrue(script.exists())

    def test_windows_minute_limit_checked(self):
        with patch.object(schedule, '_task_state', return_value='absent'):
            with self.assertRaises(schedule.ScheduleError):
                schedule._install(1440 * 60, [], 'schtasks', 'windows', True)

    def test_crontab_error_does_not_mean_empty(self):
        with patch.object(schedule, '_run', return_value=subprocess.CompletedProcess([], 2, '', '')):
            with self.assertRaises(schedule.ScheduleError):
                schedule._crontab()

    def test_loaded_foreign_launchd_service_is_never_stopped(self):
        with patch.object(schedule, '_launch_inspect', return_value=('foreign', False)), patch.object(schedule, '_run') as run:
            with self.assertRaises(schedule.ScheduleError):
                schedule._install(1800, [], 'launchd', 'darwin', False)
        run.assert_not_called()

    def test_systemd_failed_disable_keeps_both_units(self):
        service, timer, _ = schedule._systemd_paths()
        service.parent.mkdir(parents=True)
        service.write_text('# Managed by tokenatlas schedule\n')
        timer.write_text('# Managed by tokenatlas schedule\n')
        with patch.object(schedule, '_check_systemd_paths'), patch.object(schedule, '_run', return_value=subprocess.CompletedProcess([], 1, '', 'denied')):
            with self.assertRaises(schedule.ScheduleError):
                schedule._remove('linux', False)
        self.assertTrue(service.exists())
        self.assertTrue(timer.exists())

    def test_failed_remove_preserves_files(self):
        path, _ = schedule._mac_paths()
        path.parent.mkdir(parents=True)
        path.write_bytes(schedule._plist(1800, [], self.root / 'log'))
        with patch.object(schedule, '_run', return_value=subprocess.CompletedProcess([], 1, '', 'denied')):
            with self.assertRaises(schedule.ScheduleError):
                schedule._remove('darwin', False)
        self.assertTrue(path.exists())

    def test_systemd_environment_dollar_is_literal_but_exec_dollar_is_escaped(self):
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root / 'cash$HOME%')}):
            service, _ = schedule._units(1800, [], self.root / 'log', self.root / 'cash$HOME.sqlite3')
        env = next(line for line in service.splitlines() if 'CODEX_HOME=' in line)
        self.assertIn('cash$HOME%%', env)
        self.assertNotIn('$$', env)
        self.assertIn('cash$$HOME.sqlite3', service)

    def test_cron_environment_percent_is_escaped_and_log_directory_created(self):
        log = self.root / 'new-log-dir' / 'collect.log'
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root / 'percent%dir')}):
            line = schedule._cron_line(1800, [], log)
        self.assertIn(r'percent\%dir', line)
        with patch.object(schedule, '_crontab', return_value=('', False)), patch.object(schedule, '_run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            schedule._cron_install(1800, [], log, False)
        self.assertTrue(log.parent.is_dir())

    @unittest.skipIf(os.name == "nt", "symlink creation requires Windows privileges")
    def test_virtualenv_interpreter_path_not_resolved(self):
        real = self.root / 'python-real'; real.write_text('')
        link = self.root / 'venv' / 'python'; link.parent.mkdir(); link.symlink_to(real)
        with patch.object(schedule.sys, 'argv', ['-m']), patch.object(schedule.sys, 'executable', str(link)):
            self.assertEqual(schedule._executable()[0], str(link))

    def test_windows_launcher_executes_literal_argv_without_shell(self):
        command = [str(self.root / 'python'), '-m', 'tokenatlas']
        db = self.root / 'cash%&!^$.sqlite3'
        with patch.object(schedule, '_executable', return_value=command):
            code = schedule._windows_script([], self.root / 'collect.log', db)
        calls = []
        with patch('subprocess.run', side_effect=lambda argv, **kw: calls.append((argv, kw)) or subprocess.CompletedProcess(argv, 0)), self.assertRaises(SystemExit) as done:
            exec(compile(code, '<generated-runner>', 'exec'), {'__name__': '__main__'})
        self.assertEqual(done.exception.code, 0)
        self.assertEqual(calls[0][0], command + ['--db', str(db), 'collect'])
        self.assertFalse(calls[0][1].get('shell', False))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home with spaces"
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home), "PATH": "/usr/bin:/bin", "LOCALAPPDATA":str(self.home / "AppData"), "XDG_CONFIG_HOME":str(self.home / ".config"), "XDG_STATE_HOME":str(self.home / ".local/state"), "TOKENATLAS_DB":"", **{key:"" for key in schedule.HARNESS_VARS}}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self._orig_launch_inspect = schedule._launch_inspect
        owner = patch.object(schedule, '_launch_inspect', side_effect=lambda path: ('owned', False) if path.exists() and schedule._owned(path) else ('absent', False))
        owner.start(); self.addCleanup(owner.stop)
        sleeper = patch.object(schedule, '_sleep', lambda *_args, **_kw: None)
        sleeper.start(); self.addCleanup(sleeper.stop)

    def args(self, **values):
        defaults = dict(every="30m", remote=[], dry_run=False, status=False, remove=False)
        defaults.update(values)
        return type("Args", (), defaults)()

    def test_backend_switch_refuses_duplicate_owned_jobs(self):
        with patch.object(schedule, '_platform', return_value='linux'), patch.object(schedule, '_backend', return_value='systemd'), patch.object(schedule, '_crontab', return_value=('*/30 * * * * tokenatlas collect # tokenatlas schedule\n', True)), patch.object(schedule, '_install') as install:
            with self.assertRaisesRegex(schedule.ScheduleError, 'remove'):
                schedule.run(self.args(dry_run=True))
        install.assert_not_called()
        service, timer, _ = schedule._systemd_paths()
        service.parent.mkdir(parents=True)
        service.write_text('# Managed by tokenatlas schedule\n')
        timer.write_text('# Managed by tokenatlas schedule\n')
        with patch.object(schedule, '_platform', return_value='linux'), patch.object(schedule, '_backend', return_value='cron'), patch.object(schedule, '_install') as install:
            with self.assertRaisesRegex(schedule.ScheduleError, 'remove'):
                schedule.run(self.args(dry_run=True))
        install.assert_not_called()

    def test_systemd_log_path_is_unquoted_and_literal(self):
        service, _ = schedule._units(1800, [], self.home / 'måns % logs' / 'collect.log')
        self.assertIn('StandardOutput=append:' + str(self.home / 'måns %% logs' / 'collect.log'), service)
        self.assertNotIn('StandardOutput="', service)

    def test_cron_status_recovers_the_complete_argv(self):
        with patch.object(schedule, '_executable', return_value=[str(self.home / 'bin' / 'python'), '-m', 'tokenatlas']):
            expected = schedule._argv(['pi:host'], self.home / 'database file')
            line = schedule._cron_line(1800, ['pi:host'], self.home / 'log', self.home / 'database file')
        self.assertEqual(schedule._shell_target(line), expected)

    def test_cron_refuses_truncated_or_ambiguous_command(self):
        with patch.object(schedule, '_harness_environment', return_value={'PATH':'/' + 'a'*1000}):
            with self.assertRaisesRegex(schedule.ScheduleError, '999'):
                schedule._cron_line(1800, [], self.home / 'log')
        with self.assertRaisesRegex(schedule.ScheduleError, 'backslash'):
            schedule._cron_line(1800, [], self.home / r'back\%slash')

    def test_cron_preserves_nonstandard_line_endings_without_echoing_them(self):
        current = '1 * * * * echo unrelated\r\n# arbitrary\u2028text\n'
        calls = []
        with patch.object(schedule, '_crontab', return_value=(current, True)), patch.object(schedule, '_run', side_effect=lambda command, **kw: calls.append(kw.get('input_text')) or subprocess.CompletedProcess(command, 0, '', '')):
            installed = schedule._cron_install(1800, [], self.home / 'log', False)
            planned = schedule._cron_install(1800, [], self.home / 'log', True)
        self.assertTrue(calls[0].startswith(current))
        self.assertNotIn('stdin', installed)
        self.assertEqual(planned['stdin'], calls[0])

    def test_removal_reports_unreadable_schedulers(self):
        with patch.object(schedule, '_crontab', side_effect=schedule.ScheduleError('denied')):
            with self.assertRaisesRegex(schedule.ScheduleError, 'denied'):
                schedule._remove('linux', False)
        script, log = schedule._windows_paths(); script.parent.mkdir(parents=True)
        script.write_text(schedule._windows_script([], log))
        with patch.object(schedule, '_task_state', return_value='error'):
            with self.assertRaisesRegex(schedule.ScheduleError, 'ownership'):
                schedule._remove('windows', False)
        self.assertTrue(script.exists())

    def test_status_query_failure_is_unknown_with_diagnostic(self):
        with patch.object(schedule, '_crontab', side_effect=schedule.ScheduleError('denied')):
            result = schedule.status('linux')
        self.assertIsNone(result['installed'])
        self.assertIn('denied', result['errors'])

    def test_default_db_resolves_relative_state_like_cli_without_creating_it(self):
        with patch.dict(os.environ, {'XDG_STATE_HOME':'relative-state'}):
            self.assertEqual(schedule._resolved_db(), (Path('relative-state')/'tokenatlas/history.sqlite3').absolute())

    def test_backend_check_does_not_treat_cron_read_errors_as_absence(self):
        with patch.object(schedule, '_platform', return_value='linux'), patch.object(schedule, '_backend', return_value='systemd'), patch.object(schedule, '_crontab', side_effect=schedule.ScheduleError('denied')), patch.object(schedule, '_install') as install:
            with self.assertRaisesRegex(schedule.ScheduleError, 'denied'):
                schedule.run(self.args(dry_run=True))
        install.assert_not_called()

    def test_remove_crlf_owned_cron_keeps_other_bytes_on_both_unix_platforms(self):
        other='1 * * * * echo untouched\r\n'
        current=other+'*/30 * * * * tokenatlas collect # tokenatlas schedule\r\n'
        for platform in ('linux','darwin'):
            writes=[]
            with patch.object(schedule, '_crontab', return_value=(current, True)), patch.object(schedule, '_run', side_effect=lambda cmd, **kw: writes.append(kw.get('input_text')) or subprocess.CompletedProcess(cmd,0,'','')):
                result=schedule._remove(platform,False)
            self.assertEqual(writes,[other])
            self.assertIn('crontab',result['removed'])

    def test_fresh_systemd_rollback_disables_before_removing_units(self):
        service,timer,_=schedule._systemd_paths()
        calls=[]
        def command(argv, **kwargs):
            calls.append(argv)
            if 'disable' in argv:
                self.assertTrue(timer.exists(), 'disable requires the installed unit to exist')
            return subprocess.CompletedProcess(argv,1 if 'restart' in argv else 0,'','restart failure')
        with patch.object(schedule,'_check_systemd_paths'),patch.object(schedule,'_run',side_effect=command):
            with self.assertRaisesRegex(schedule.ScheduleError,'restart'):
                schedule._install(1800,[],'systemd','linux',False)
        self.assertTrue(any('disable' in c for c in calls))
        self.assertFalse(service.exists());self.assertFalse(timer.exists())

    def test_parse_and_reject_remote(self):
        self.assertEqual(schedule.parse_every("30m"), 1800)
        self.assertEqual(schedule.parse_every("1h"), 3600)
        with self.assertRaises(schedule.ScheduleError):
            schedule.parse_every("0m")
        with self.assertRaises(schedule.ScheduleError):
            schedule._remote_pairs(["pi:host;touch"])

    def test_dry_run_has_no_files_and_contains_absolute_argv(self):
        with patch.object(schedule, "_platform", return_value="darwin"), patch.object(schedule, "_executable", return_value=[str(self.root / "bin dir" / "tokenatlas")]):
            result = schedule._install(1800, ["pi:host.example"], "launchd", "darwin", True)
        self.assertEqual(result["writes"], [])
        self.assertIn("RunAtLoad", result["content"])
        self.assertIn(str(self.root / "bin dir" / "tokenatlas"), result["content"])
        self.assertFalse((self.home / "Library").exists())

    def test_launchd_install_status_and_owned_remove(self):
        calls = []
        fake_run = lambda command, **kwargs: (calls.append(command) or subprocess.CompletedProcess(command, 0, "", ""))
        with patch.object(schedule, "_run", side_effect=fake_run), patch.object(schedule, "_executable", return_value=[str(self.root / "bin" / "tokenatlas")]), patch.object(schedule, "_platform", return_value="darwin"):
            installed = schedule._install(1800, ["pi:host.example"], "launchd", "darwin", False)
            current = schedule.status("darwin")
            removed = schedule._remove("darwin", False)
        self.assertEqual(installed["backend"], "launchd")
        self.assertEqual(current["schedules"][0]["argv"][2:], ["--remote", "pi:host.example"])
        self.assertEqual(removed["removed"], [str(self.home / "Library/LaunchAgents/com.tokenatlas.collect.plist")])
        self.assertTrue(any(command[:2] == ["launchctl", "bootstrap"] for command in calls))
        self.assertFalse((self.home / "Library/LaunchAgents/com.tokenatlas.collect.plist").exists())

    def test_cron_replaces_only_owned_line(self):
        old = "17 * * * * echo unrelated\n*/15 * * * * tokenatlas collect # hand written\n"
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs.get("input_text")))
            if command[-1] == "-l":
                return subprocess.CompletedProcess(command, 0, old, "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(schedule, "_run", side_effect=fake_run), patch.object(schedule.shutil, "which", return_value="/fake/crontab"), patch.object(schedule, "_executable", return_value=[str(self.root / "tokenatlas")]):
            result = schedule._install(1800, ["tag:host.example"], "cron", "linux", False)
        entry = [text for command, text in calls if command[-1] == "-" and text][0]
        self.assertIn("echo unrelated", entry)
        self.assertIn("# hand written", entry)
        self.assertEqual(entry.count("# tokenatlas schedule"), 1)
        self.assertTrue(result["warnings"])

    def test_systemd_and_windows_are_rendered_without_shell_interpolation(self):
        with patch.object(schedule, "_executable", return_value=[str(self.root / "bin dir" / "tokenatlas")]):
            service, timer = schedule._units(1800, ["tag:host.example"], self.root / "logs" / "collect.log")
            script = schedule._windows_script(["tag:host.example"], self.root / "logs" / "collect.log")
        self.assertIn("ExecStart=", service)
        self.assertIn('ExecStart="', service)
        self.assertIn("OnUnitActiveSec=1800s", timer)
        self.assertIn("Managed by tokenatlas schedule", script)
        self.assertIn("collect.log", script)

    def test_unowned_scheduler_file_is_preserved(self):
        path, _ = schedule._mac_paths()
        path.parent.mkdir(parents=True)
        path.write_text("user-owned plist")
        with self.assertRaises(schedule.ScheduleError):
            schedule._install(1800, [], "launchd", "darwin", False)
        self.assertEqual(path.read_text(), "user-owned plist")

    def test_db_and_harness_environment_are_carried_into_every_backend(self):
        db = self.root / "state with spaces" / "history.sqlite3"
        env = {"CLAUDE_CONFIG_DIR": str(self.root / "claude dir"), "CODEX_HOME": str(self.root / "codex%$dir")}
        with patch.dict(os.environ, env, clear=False), patch.object(schedule, "_executable", return_value=[str(self.root / "bin dir" / "tokenatlas")]):
            plist = schedule._plist(1800, [], self.root / "log", db)
            service, _ = schedule._units(1800, [], self.root / "log %$", db)
            cron = schedule._cron_line(1800, [], self.root / "log%", db)
        self.assertIn(str(db), plist.decode())
        self.assertIn('Environment="CLAUDE_CONFIG_DIR=', service)
        self.assertIn('Environment="CODEX_HOME=', service)
        self.assertNotIn("$$", service)  # Environment/Output paths do not perform dollar expansion
        self.assertIn("%%", service)
        self.assertIn("--db", cron)
        self.assertIn(r"\%", cron)

    def test_reinstall_updates_owned_launchd_interval_and_restores_on_failure(self):
        path, _ = schedule._mac_paths()
        is_update = False
        booted_out = False
        old = b""
        failed_update_bootstraps = 0
        restoration_bootstraps = 0

        def fake_run(command, **kwargs):
            nonlocal booted_out, failed_update_bootstraps, restoration_bootstraps
            if command[:2] == ["launchctl", "print"]:
                if not is_update:
                    return subprocess.CompletedProcess(command, 113, "", "")
                if booted_out:
                    return subprocess.CompletedProcess(command, 113, "", "")
                return subprocess.CompletedProcess(command, 0, f"\tpath = {path}\n", "")
            if command[:2] == ["launchctl", "bootout"]:
                booted_out = True
                return subprocess.CompletedProcess(command, 0, "", "")
            if command[:2] == ["launchctl", "bootstrap"]:
                if not is_update:
                    return subprocess.CompletedProcess(command, 0, "", "")
                if path.read_bytes() != old:
                    failed_update_bootstraps += 1
                    return subprocess.CompletedProcess(command, 5, "", "Input/output error")
                restoration_bootstraps += 1
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        orig_inspect = self._orig_launch_inspect
        with patch.object(schedule, "_launch_inspect", orig_inspect), patch.object(schedule, "_run", side_effect=fake_run):
            schedule._install(1800, [], "launchd", "darwin", False)
            old = path.read_bytes()
            is_update = True
            with self.assertRaisesRegex(schedule.ScheduleError, "when no collect is running"):
                schedule._install(3600, [], "launchd", "darwin", False)
            self.assertEqual(path.read_bytes(), old)
        self.assertEqual(failed_update_bootstraps, 5)
        self.assertEqual(restoration_bootstraps, 1)

    def test_launchd_reinstall_waits_for_bootout_and_retries_bootstrap(self):
        import contextlib
        import io
        import plistlib
        path, _ = schedule._mac_paths()
        events = []
        sleeps = []
        print_calls_after_bootout = 0
        booted_out = False
        bootstrap_calls = 0

        def fake_run(command, **kwargs):
            nonlocal print_calls_after_bootout, booted_out, bootstrap_calls
            if command[:2] == ["launchctl", "print"]:
                if not booted_out:
                    return subprocess.CompletedProcess(command, 0, f"\tpath = {path}\n\tstate = running\n", "")
                print_calls_after_bootout += 1
                events.append("print-after-bootout")
                return subprocess.CompletedProcess(command, 113 if print_calls_after_bootout >= 3 else 0, "", "")
            if command[:2] == ["launchctl", "bootout"]:
                booted_out = True
                events.append("bootout")
                return subprocess.CompletedProcess(command, 0, "", "")
            if command[:2] == ["launchctl", "bootstrap"]:
                if plistlib.loads(path.read_bytes())["StartInterval"] != 3600:
                    return subprocess.CompletedProcess(command, 0, "", "")
                bootstrap_calls += 1
                events.append("bootstrap")
                rc = 5 if bootstrap_calls == 1 else 37 if bootstrap_calls == 2 else 0
                return subprocess.CompletedProcess(command, rc, "", f"Bootstrap failed: {rc}")
            return subprocess.CompletedProcess(command, 0, "", "")

        stderr = io.StringIO()
        with patch.object(schedule, "_sleep", side_effect=sleeps.append), patch.object(schedule, "_run", side_effect=fake_run), contextlib.redirect_stderr(stderr):
            schedule._install(1800, [], "launchd", "darwin", False)
            # Switch to real _launch_inspect for the update so state=running comes from print output.
            with patch.object(schedule, "_launch_inspect", self._orig_launch_inspect):
                result = schedule._install(3600, [], "launchd", "darwin", False)
        self.assertEqual(print_calls_after_bootout, 3)
        self.assertEqual(bootstrap_calls, 3)
        self.assertEqual(events, ["bootout", "print-after-bootout", "print-after-bootout", "print-after-bootout", "bootstrap", "bootstrap", "bootstrap"])
        self.assertEqual(sleeps, [0.5, 0.5, 0.5, 1.0])
        self.assertEqual(result["writes"], [str(path)])
        self.assertTrue(any("running collect was stopped" in w for w in result["warnings"]))
        self.assertIn("running collect was stopped", stderr.getvalue())

    def test_launchd_wait_unloaded_timeout_and_fail_fast_errors(self):
        path, _ = schedule._mac_paths()
        print_calls = 0
        bootstrap_calls = 0

        def fake_run(command, **kwargs):
            nonlocal print_calls, bootstrap_calls
            if command[:2] == ["launchctl", "print"]:
                print_calls += 1
                return subprocess.CompletedProcess(command, 0, f"\tpath = {path}\n", "")
            if command[:2] == ["launchctl", "bootout"]:
                return subprocess.CompletedProcess(command, 0, "", "")
            if command[:2] == ["launchctl", "bootstrap"]:
                bootstrap_calls += 1
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(schedule, "_run", side_effect=fake_run), patch.object(schedule, "_launch_inspect", self._orig_launch_inspect):
            self.assertFalse(schedule._wait_unloaded(501, attempts=4, delay=0.01))
            self.assertEqual(print_calls, 4)
            print_calls = 0
            bootstrap_calls = 0
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(schedule._plist(1800, [], self.root / "log"))
            result = schedule._install(3600, [], "launchd", "darwin", False)
        self.assertEqual(result["writes"], [str(path)])
        self.assertEqual(bootstrap_calls, 1)
        # 1 print in _launch_inspect + 60 in _wait_unloaded
        self.assertEqual(print_calls, 61)

        # Probe error (rc=127 timeout) fails fast instead of looping 60x.
        probe_calls = 0
        def probe_timeout(command, **kwargs):
            nonlocal probe_calls
            probe_calls += 1
            return subprocess.CompletedProcess(command, 127, "", "timed out")
        with patch.object(schedule, "_run", side_effect=probe_timeout):
            self.assertFalse(schedule._wait_unloaded(501, attempts=60, delay=0.5))
        self.assertEqual(probe_calls, 1)

        # Non-transient bootstrap error (rc=127 / rc=1) fails fast on 1 attempt and reports double failure cleanly.
        bs_calls = 0
        def double_fail(command, **kwargs):
            nonlocal bs_calls
            if command[:2] == ["launchctl", "print"]:
                return subprocess.CompletedProcess(command, 113, "", "")
            if command[:2] == ["launchctl", "bootout"]:
                return subprocess.CompletedProcess(command, 3, "", "No such process")
            if command[:2] == ["launchctl", "bootstrap"]:
                bs_calls += 1
                return subprocess.CompletedProcess(command, 127, "", "timed out")
            return subprocess.CompletedProcess(command, 0, "", "")
        with patch.object(schedule, "_run", side_effect=double_fail):
            with self.assertRaisesRegex(schedule.ScheduleError, "previous file restored but restart failed"):
                schedule._install(3600, [], "launchd", "darwin", False)
        self.assertEqual(bs_calls, 2)  # 1 install + 1 rollback, no retries on rc=127

        # _launch_loaded treats ESRCH (rc=3) as unloaded.
        with patch.object(schedule, "_run", return_value=subprocess.CompletedProcess([], 3, "", "No such process")):
            self.assertIs(schedule._launch_loaded(501), False)

        # Fresh install failure unlinks the newly written plist.
        fresh_path, _ = schedule._mac_paths()
        fresh_path.unlink(missing_ok=True)
        with patch.object(schedule, "_run", return_value=subprocess.CompletedProcess([], 5, "", "Input/output error")):
            with self.assertRaisesRegex(schedule.ScheduleError, "inspect launchd status"):
                schedule._install(1800, [], "launchd", "darwin", False)
        self.assertFalse(fresh_path.exists())

    def test_windows_task_must_point_at_our_wrapper_before_force_replace_or_remove(self):
        script, _ = schedule._windows_paths()
        script.parent.mkdir(parents=True)
        script.write_text("rem Managed by tokenatlas schedule\n")

        def foreign(command, **kwargs):
            if command[:2] == ["schtasks", "/Query"]:
                return subprocess.CompletedProcess(command, 0, "Task To Run: C:\\other\\job.cmd\n", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(schedule, "_run", side_effect=foreign):
            with self.assertRaises(schedule.ScheduleError):
                schedule._install(1800, [], "schtasks", "windows", False)
            removed = schedule._remove("windows", False)
        self.assertEqual(removed["removed"], [])
        self.assertTrue(script.exists())

    def test_systemd_probe_controls_dry_run_and_install_backend(self):
        with patch.object(schedule.shutil, "which", return_value="/fake/systemctl"), patch.object(schedule, "_run", return_value=subprocess.CompletedProcess([], 1, "", "not running")):
            self.assertEqual(schedule._backend("linux", True), "cron")
            self.assertEqual(schedule._backend("linux", False), "cron")

    def test_status_reports_loaded_and_enabled_state(self):
        service, timer, _ = schedule._systemd_paths()
        service.parent.mkdir(parents=True)
        service.write_text("# Managed by tokenatlas schedule\nExecStart=/bin/tokenatlas collect\n")
        timer.write_text("# Managed by tokenatlas schedule\n")

        def state(command, **kwargs):
            output = "inactive\n" if "is-active" in command else "disabled\n"
            return subprocess.CompletedProcess(command, 1, output, "")

        with patch.object(schedule, "_run", side_effect=state):
            result = schedule.status("linux")
        self.assertEqual(result["schedules"][0]["enabled"], "disabled")
        self.assertEqual(result["schedules"][0]["active"], "inactive")

    def test_cloud_env_preserved_for_valid_urls_and_tokens_across_backends(self):
        import plistlib
        import stat
        url = "https://tokenatlas-ingest.example.workers.dev/v1/events"
        ingest_url = "https://tokenatlas-ingest.example.workers.dev/v1/ingest"
        token = "tka_read_abc123_XYZ_secret_value"
        env = {
            "TOKENATLAS_CLOUD_URL": ingest_url,
            "TOKENATLAS_CLOUD_PULL_URL": url,
            "TOKENATLAS_CLOUD_READ_TOKEN": token,
            "CODEX_HOME": "relative/path",  # must still be dropped
        }
        with patch.dict(os.environ, env, clear=False), patch.object(schedule, "_executable", return_value=[str(self.root / "bin" / "tokenatlas")]):
            plist_bytes = schedule._plist(1800, [], self.root / "log")
            doc = plistlib.loads(plist_bytes)
            self.assertEqual(doc["EnvironmentVariables"]["TOKENATLAS_CLOUD_URL"], ingest_url)
            self.assertEqual(doc["EnvironmentVariables"]["TOKENATLAS_CLOUD_PULL_URL"], url)
            self.assertEqual(doc["EnvironmentVariables"]["TOKENATLAS_CLOUD_READ_TOKEN"], token)
            self.assertNotIn("CODEX_HOME", doc["EnvironmentVariables"])

            service, _ = schedule._units(1800, [], self.root / "log")
            self.assertIn(f"TOKENATLAS_CLOUD_PULL_URL={url}", service)
            self.assertIn(f"TOKENATLAS_CLOUD_READ_TOKEN={token}", service)

            script = schedule._windows_script([], self.root / "log")
            self.assertIn(url, script)
            self.assertIn(token, script)

            # Dry-run redacts the token on launchd, systemd, schtasks, and cron
            dry_mac = schedule._install(1800, [], "launchd", "darwin", True)
            self.assertNotIn(token, dry_mac["content"])
            self.assertIn("tka_read_<redacted>", dry_mac["content"])

            with patch.object(schedule, "_check_systemd_paths"):
                dry_sys = schedule._install(1800, [], "systemd", "linux", True)
            service_path = str(schedule._systemd_paths()[0])
            self.assertNotIn(token, dry_sys["content"][service_path])
            self.assertIn("tka_read_<redacted>", dry_sys["content"][service_path])

            with patch.object(schedule, "_task_state", return_value="absent"):
                dry_win = schedule._install(1800, [], "schtasks", "windows", True)
            self.assertNotIn(token, dry_win["content"])
            self.assertIn("tka_read_<redacted>", dry_win["content"])

            cron_line = schedule._cron_line(1800, [], self.home / "log")
            with patch.object(schedule, "_crontab", return_value=(cron_line + "\n", True)), patch.object(schedule, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                dry_cron = schedule._cron_install(1800, [], self.home / "log", True)
                cron_status = schedule.status("linux")
            self.assertNotIn(token, dry_cron["entry"])
            self.assertNotIn(token, dry_cron["stdin"])
            self.assertIn("tka_read_<redacted>", dry_cron["entry"])
            self.assertNotIn(token, cron_status["schedules"][0]["entry"])
            self.assertIn("tka_read_<redacted>", cron_status["schedules"][0]["entry"])

            if os.name != "nt":
                with patch.object(schedule, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                    schedule._install(1800, [], "launchd", "darwin", False)
                plist_path, _ = schedule._mac_paths()
                self.assertEqual(stat.S_IMODE(plist_path.stat().st_mode), 0o600)

    def test_cloud_env_accepts_loopback_and_warns_on_invalid_values(self):
        import contextlib
        import io
        for loopback in (
            "http://127.0.0.1:8787/v1/events",
            "http://localhost/v1/events",
            "http://[::1]:8787/v1/events",
        ):
            with patch.dict(os.environ, {"TOKENATLAS_CLOUD_PULL_URL": loopback, "TOKENATLAS_CLOUD_READ_TOKEN": "tka_read_ok"}, clear=False):
                env = schedule._harness_environment()
                self.assertEqual(env["TOKENATLAS_CLOUD_PULL_URL"], loopback)
                self.assertEqual(env["TOKENATLAS_CLOUD_READ_TOKEN"], "tka_read_ok")

        stderr = io.StringIO()
        with patch.dict(os.environ, {"TOKENATLAS_CLOUD_PULL_URL": "http://evil.example/v1/events", "TOKENATLAS_CLOUD_READ_TOKEN": "tka_read_bad token"}, clear=False), contextlib.redirect_stderr(stderr):
            env = schedule._harness_environment()
        self.assertNotIn("TOKENATLAS_CLOUD_PULL_URL", env)
        self.assertNotIn("TOKENATLAS_CLOUD_READ_TOKEN", env)
        err = stderr.getvalue()
        self.assertIn("TOKENATLAS_CLOUD_PULL_URL", err)
        self.assertIn("TOKENATLAS_CLOUD_READ_TOKEN", err)

    def test_schedule_warns_when_cloud_state_exists_without_cloud_env(self):
        import contextlib
        import io
        db = self.home / ".local" / "state" / "tokenatlas" / "history.sqlite3"
        (db.parent / "cloud").mkdir(parents=True)
        stderr = io.StringIO()
        with patch.object(schedule, "_platform", return_value="darwin"), patch.object(schedule, "_backend", return_value="launchd"), patch.object(schedule, "_crontab", return_value=("", False)), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            schedule.run(self.args(dry_run=True))
        self.assertIn("TOKENATLAS_CLOUD", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
