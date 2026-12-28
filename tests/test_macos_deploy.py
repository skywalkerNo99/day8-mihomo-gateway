from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from day8_gateway import cli

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import macos_persistent as install


class MacDeployTests(unittest.TestCase):
    def test_legacy_temporary_deploy_is_rejected_before_unlock_or_mutation(self):
        argv = ['gateway', 'macos', 'deploy', '--profile', '/synthetic/profile',
                '--core-config', '/synthetic/core', '--block-public-udp', '--apply']
        with (patch('sys.argv', argv), patch.object(cli, 'password') as password,
              patch.object(cli.runtime, 'start') as start, redirect_stderr(io.StringIO())):
            with self.assertRaises(SystemExit) as exc:
                cli.main()
        self.assertEqual(exc.exception.code, 2)
        password.assert_not_called()
        start.assert_not_called()

    def test_macos_install_needs_no_clash_profile(self):
        with (patch('sys.argv', ['gateway', 'macos', 'install']),
              patch.object(cli.subprocess, 'run') as run, redirect_stdout(io.StringIO())):
            run.return_value.returncode = 0
            self.assertEqual(cli.main(), 0)
        self.assertEqual(run.call_args.args[0][-2:], ['scripts/macos_persistent.py', 'install'])

    def test_login_job_has_no_clash_configuration_dependency(self):
        job = install.agent_job(17899)
        self.assertNotIn('--profile', job['ProgramArguments'])
        self.assertNotIn('--core-config', job['ProgramArguments'])
        self.assertTrue(job['KeepAlive'] and job['RunAtLoad'])

    def test_console_job_runs_silently_at_login(self):
        job = install.console_job(Path('/synthetic/Day8Console'))
        self.assertEqual(job['Label'], 'io.day8gateway.console')
        self.assertEqual(job['ProgramArguments'], ['/synthetic/Day8Console', '--background'])
        self.assertTrue(job['RunAtLoad'])
        self.assertFalse(job['KeepAlive'])
        self.assertEqual(job['LimitLoadToSessionType'], 'Aqua')

    def test_remove_cleans_up_console_agent(self):
        with tempfile.TemporaryDirectory() as directory:
            support = Path(directory) / 'support'
            support.mkdir()
            (support / '.local').mkdir()
            state = support / 'installation.json'
            state.write_text(json.dumps({'schema': 2, 'mode': 'single-app'}))
            job = Path(directory) / 'io.day8gateway.macos.plist'
            job.write_text('agent')
            console_plist = Path(directory) / 'io.day8gateway.console.plist'
            console_plist.write_text('console')
            import macos_takeover as takeover
            with (patch.object(takeover, 'STATE', support / 'missing-migration.json'),
                  patch.object(install, 'SUPPORT', support),
                  patch.object(install, 'STATE', state),
                  patch.object(install, 'JOB', job),
                  patch.object(install, 'CONSOLE_JOB', console_plist),
                  patch.object(install, 'stop_agent'),
                  patch.object(install, 'ctl') as ctl):
                install.remove(None)
            self.assertFalse(console_plist.exists())
            self.assertFalse(job.exists())
            ctl.assert_any_call('bootout', install.CONSOLE_TARGET, check=False)
