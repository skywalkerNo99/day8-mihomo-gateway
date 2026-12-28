import asyncio
from datetime import datetime, timedelta
import os
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

from day8_gateway import desktop, macos_service, monitor, node_updates, official
from test_vault_config import fixture


class ConsoleTests(unittest.TestCase):
    def test_update_preserves_residential_and_binds_to_vault(self):
        base = fixture()
        key = bytes(range(32))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / 'base'
            profile.write_text('synthetic vault A')
            node = dict(base['day8'], port=5555)
            packet = node_updates.seal(profile, key, base, node)
            node_updates.save(root / '.local/node.enc', packet)
            node_updates.load_saved(root, profile, key, base)
            self.assertEqual(base['day8'], node)
            self.assertEqual(base['residual'], fixture()['residual'])
            self.assertEqual((root / '.local/node.enc').stat().st_mode & 0o777, 0o600)
            profile.write_text('synthetic vault B')
            with self.assertRaises(InvalidTag):
                node_updates.load_saved(root, profile, key, base)
            with self.assertRaises(ValueError):
                node_updates.seal(profile, key, base, {**node, 'residual': {}})

    def test_official_update_requires_unambiguous_outbound(self):
        node = fixture()['day8']
        outbound = {**node, 'label': 'first', 'protocol': 'muon'}
        self.assertEqual(official.selected({'outbounds': [outbound]}), node)
        self.assertIsNone(official.selected({'outbounds': [outbound, outbound]}))
        self.assertIsNone(official.selected({'router': {}}))

    def test_login_service_accepts_no_legacy_clash_arguments(self):
        import io
        from contextlib import redirect_stderr
        with (patch('sys.argv', ['service', '--root', '/synthetic', '--profile', '/synthetic/clash.yaml']),
              patch.object(macos_service.macos_keychain, 'unlock') as unlock,
              redirect_stderr(io.StringIO()), self.assertRaises(SystemExit)):
            macos_service.main()
        unlock.assert_not_called()

    def test_probe_failures_independent(self):
        def reply(url, secret, path):
            if path.startswith('/proxies/Residual-egress/'):
                raise OSError('synthetic failure')
            return {} if path == '/connections' else {'delay': 123}
        with patch.object(monitor.controller, 'request', side_effect=reply):
            result = monitor.snapshot('http://127.0.0.1', '')
        self.assertTrue(result['nodes']['Day8-native']['online'])
        self.assertFalse(result['nodes']['Residual-egress']['online'])

    def test_connection_logs_only_return_sanitized_fields(self):
        line = '[TCP] local:12 --> 192.0.2.1:99 match Match using Day8-native private'
        self.assertEqual(monitor.connection_line(line, ['192.0.2.1']), '[TCP] <upstream> via Day8-native')
        self.assertIsNone(monitor.connection_line('parse error password=secret', []))

    def test_connection_stdout_has_timestamp_timezone_and_redaction(self):
        line = '[TCP] local:12 --> example.com:443 match Match using Day8-native private'
        record = monitor.timestamped_connection_line(line, ['192.0.2.1'])
        stamp, message = record.split(' ', 1)
        self.assertIsNotNone(datetime.fromisoformat(stamp).utcoffset())
        self.assertEqual(message, '[TCP] example.com:443 via Day8-native')
        self.assertNotIn('private', record)
        hidden = '[TCP] local:12 --> 192.0.2.1:443 match Match using DIRECT'
        self.assertIsNone(monitor.timestamped_connection_line(hidden, ['192.0.2.1']))
        self.assertIsNone(monitor.timestamped_connection_line('parse error password=secret', []))

    def test_connection_timestamps_use_utc8_in_a_utc_container(self):
        try:
            with patch.dict(os.environ, {'TZ': 'UTC'}):
                time.tzset()
                record = monitor.timestamped_connection_line(
                    '[TCP] local:12 --> example.com:443 match Match using Day8-native', [])
        finally:
            time.tzset()
        stamp = record.split(' ', 1)[0]
        self.assertEqual(datetime.fromisoformat(stamp).utcoffset(), timedelta(hours=8))

    def test_remote_update_requires_managed_linux_container(self):
        with patch.object(desktop, 'docker', return_value='abc something-else linux') as docker:
            with self.assertRaises(ValueError):
                desktop.send_packet('default', 'other', 'test')
            self.assertEqual(docker.call_count, 1)

    def test_desktop_health_status_includes_system_tunnel(self):
        with (patch.object(desktop.runtime, 'control', return_value={'ok': True, 'degraded': False}) as control,
              patch('day8_gateway.tun_verify.interface', return_value='utun63')):
            result = desktop.main(['health-status'])
        control.assert_called_once_with(desktop.ROOT, 'health-status')
        self.assertEqual(result['systemTunnel'], 'utun63')


class HealthMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_debounce_degradation_and_recovery(self):
        responses = [
            {'ok': True, 'nodes': {'Day8-native': {'online': True, 'ms': 120}, 'Residual-egress': {'online': False, 'ms': None}}, 'connections': 5, 'upload': 10, 'download': 20},
            {'ok': True, 'nodes': {'Day8-native': {'online': True, 'ms': 130}, 'Residual-egress': {'online': False, 'ms': None}}, 'connections': 6, 'upload': 12, 'download': 24},
            {'ok': True, 'nodes': {'Day8-native': {'online': True, 'ms': 110}, 'Residual-egress': {'online': True, 'ms': 450}}, 'connections': 4, 'upload': 15, 'download': 30},
        ]
        hm = monitor.HealthMonitor(lambda: ('http://127.0.0.1:17891', 'secret'))
        with patch.object(monitor, 'snapshot', side_effect=responses):
            first = await hm.probe_now('day8')
            self.assertFalse(first['degraded'])
            self.assertEqual(first['degradedNodes'], [])
            self.assertIsNone(first['degradedSince'])
            self.assertEqual(first['nodes']['Residual-egress']['failures'], 1)

            second = await hm.probe_now('day8')
            self.assertTrue(second['degraded'])
            self.assertEqual(second['degradedNodes'], ['Residual-egress'])
            self.assertIsNotNone(second['degradedSince'])
            self.assertEqual(second['nodes']['Residual-egress']['failures'], 2)

            third = await hm.probe_now('day8')
            self.assertFalse(third['degraded'])
            self.assertEqual(third['degradedNodes'], [])
            self.assertIsNone(third['degradedSince'])
            self.assertEqual(third['nodes']['Residual-egress']['failures'], 0)
            self.assertEqual(third['nodes']['Residual-egress']['ms'], 450)

    async def test_pause_clears_degraded_state_and_skips_probes(self):
        hm = monitor.HealthMonitor(lambda: ('http://127.0.0.1:17891', 'secret'), interval=0.05)
        with patch.object(monitor, 'snapshot', return_value={
            'ok': True,
            'nodes': {'Day8-native': {'online': True, 'ms': 100}, 'Residual-egress': {'online': False, 'ms': None}},
            'connections': 1, 'upload': 0, 'download': 0,
        }) as snap:
            await hm.probe_now('day8')
            await hm.probe_now('day8')
            self.assertTrue(hm.status('day8')['degraded'])
            await hm.pause(True)
            paused = hm.status('direct')
            self.assertFalse(paused['degraded'])
            self.assertEqual(paused['nodes'], {})
            self.assertIsNone(paused['degradedSince'])
            before = snap.call_count
            task = asyncio.create_task(hm.run(lambda: 'direct'))
            await asyncio.sleep(0.08)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(snap.call_count, before)

    async def test_run_uses_retry_interval_after_first_failure(self):
        hm = monitor.HealthMonitor(
            lambda: ('http://127.0.0.1:17891', 'secret'),
            interval=10, retry_interval=0.05, degraded_interval=10,
        )
        calls = 0

        def fake_snapshot(url, secret, *, probe_routes=True):
            nonlocal calls
            calls += 1
            return {
                'ok': True,
                'nodes': {'Day8-native': {'online': True, 'ms': 100}, 'Residual-egress': {'online': False, 'ms': None}},
                'connections': 1, 'upload': 0, 'download': 0,
            }

        with patch.object(monitor, 'snapshot', side_effect=fake_snapshot):
            task = asyncio.create_task(hm.run(lambda: 'day8'))
            try:
                async with asyncio.timeout(2):
                    while calls < 2:
                        await asyncio.sleep(0.01)
                self.assertTrue(hm.status('day8')['degraded'])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
