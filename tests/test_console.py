import asyncio
from datetime import datetime, timedelta
import io
import json
import os
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

from day8_gateway import desktop, macos_service, monitor, node_updates, official, runtime
from day8_gateway.traffic import Ledger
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

    def test_desktop_traffic_actions_and_offline_fallback(self):
        with patch.object(desktop.runtime, 'control', return_value={'ok': True, 'query': {'summary': {}}}) as control, \
             patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'{"preset":"6h"}'))):
            result = desktop.main(['traffic-query'])
        self.assertTrue(result['ok'])
        control.assert_called_once_with(desktop.ROOT, 'traffic-query', params={'preset': '6h'})

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            local = root / '.local'
            local.mkdir(mode=0o700)
            ledger = Ledger(local / 'traffic.sqlite3')
            now = int(time.time())
            ledger.record(now, 'Day8-native', 'mac-tun', '', 'offline.test', 42, 7)
            ledger.flush(now)
            ledger.close()
            with patch.object(desktop, 'ROOT', root), \
                 patch.object(desktop.runtime, 'control', side_effect=OSError('down')), \
                 patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'{"preset":"1h","includeCurrent":true}'))):
                offline = desktop.main(['traffic-query'])
            self.assertTrue(offline['ok'])
            self.assertEqual([t['name'] for t in offline['query']['targets']], ['offline.test'])

        with patch.object(desktop.runtime, 'control', return_value={'ok': True, 'trafficAlerts': {}}) as control:
            desktop.main(['traffic-alerts', '--evaluate'])
        control.assert_called_once_with(desktop.ROOT, 'traffic-alerts', evaluate=True)

        with patch.object(desktop.runtime, 'control', return_value={'ok': True, 'trafficAlerts': {}}) as control, \
             patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'{"op":"reset-defaults"}'))):
            desktop.main(['traffic-alerts-rules'])
        control.assert_called_once_with(desktop.ROOT, 'traffic-alerts-rules', payload={'op': 'reset-defaults'})

        with patch.object(desktop.runtime, 'control', return_value={'ok': True, 'trafficAlerts': {}}) as control, \
             patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'{"action":"ack-all"}'))):
            desktop.main(['traffic-alerts-action'])
        control.assert_called_once_with(desktop.ROOT, 'traffic-alerts-action', payload={'action': 'ack-all'})

        oversized = b'a' * (node_updates.LIMIT + 1)
        with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(oversized))):
            with self.assertRaises(ValueError):
                desktop.main(['traffic-alerts-rules'])


class RuntimeTrafficControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_serve_control_socket_handles_traffic_query_and_alerts(self):
        base = fixture()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            read_fd, write_fd = os.pipe()
            socks_closed = asyncio.Event()

            class FakeStdin:
                def write(self, _data):
                    pass

                async def drain(self):
                    pass

                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            class FakeProc:
                pid = 4242
                returncode = None
                stdin = FakeStdin()
                stdout = None

                async def wait(self):
                    await socks_closed.wait()
                    self.returncode = 0
                    return 0

                def terminate(self):
                    socks_closed.set()

                def kill(self):
                    socks_closed.set()

            class FakeReader:
                async def readexactly(self, _n):
                    return b'\x05\x00'

            class FakeWriter:
                def write(self, _data):
                    pass

                async def drain(self):
                    pass

                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            async def fake_adapter(_node, stop, **_kwargs):
                _kwargs['ready'].set()
                _kwargs['usage'](1200, 3400)
                await stop.wait()

            async def fake_exec(*_args, **_kwargs):
                return FakeProc()

            async def fake_open_connection(*_args, **_kwargs):
                return FakeReader(), FakeWriter()

            args = type('Args', (), {
                'root': root,
                'adapter_port': 0,
                'port': 19999,
                'controller_port': 19998,
                'mihomo': Path('mihomo-stub'),
                'connection_logs': False,
            })()
            cfg = {'secret': 'stub', 'proxies': []}

            with patch.object(runtime.adapter, 'serve', side_effect=fake_adapter), \
                 patch.object(runtime.controller, 'request', return_value={'connections': []}), \
                 patch.object(runtime.asyncio, 'create_subprocess_exec', side_effect=fake_exec), \
                 patch.object(runtime.asyncio, 'open_connection', side_effect=fake_open_connection):
                serve_task = asyncio.create_task(
                    runtime.serve(base, cfg, args, ready_fd=write_fd)
                )
                try:
                    ready = await asyncio.to_thread(os.read, read_fd, 16)
                    self.assertEqual(ready, b'OK\n')

                    res_q = await asyncio.to_thread(
                        runtime.control, root, 'traffic-query',
                        params={'preset': '1h', 'includeCurrent': True},
                    )
                    self.assertTrue(res_q['ok'])
                    self.assertEqual(res_q['query']['summary']['upload'], 1200)
                    self.assertEqual(res_q['query']['summary']['download'], 3400)

                    res_a = await asyncio.to_thread(runtime.control, root, 'traffic-alerts', evaluate=True)
                    self.assertTrue(res_a['ok'])
                    self.assertIn('rules', res_a['trafficAlerts'])

                    res_bad = await asyncio.to_thread(
                        runtime.control, root, 'traffic-alerts-rules',
                        payload={'op': 'delete', 'id': 'builtin-total-1h-upload'},
                    )
                    self.assertFalse(res_bad['ok'])

                    res_act = await asyncio.to_thread(
                        runtime.control, root, 'traffic-alerts-action',
                        payload={'action': 'mute', 'minutes': 30},
                    )
                    self.assertTrue(res_act['ok'])
                    self.assertIsNotNone(res_act['trafficAlerts']['mutedUntil'])

                    res_unmute = await asyncio.to_thread(
                        runtime.control, root, 'traffic-alerts-action',
                        payload={'action': 'unmute'},
                    )
                    self.assertTrue(res_unmute['ok'])
                    self.assertIsNone(res_unmute['trafficAlerts']['mutedUntil'])

                    res_stop = await asyncio.to_thread(runtime.control, root, 'stop')
                    self.assertTrue(res_stop['ok'])
                    await asyncio.wait_for(serve_task, timeout=5)
                finally:
                    if not serve_task.done():
                        serve_task.cancel()
                        await asyncio.gather(serve_task, return_exceptions=True)
                    os.close(read_fd)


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
