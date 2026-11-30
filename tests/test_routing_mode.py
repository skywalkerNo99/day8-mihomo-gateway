import asyncio
from contextlib import ExitStack
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from day8_gateway import config, controller, runtime
from test_vault_config import fixture


class RoutingModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_switch_closes_old_connections_and_persists(self):
        core = Path(__file__).resolve().parents[1] / '.tools/mihomo'
        if not core.exists():
            self.skipTest('Local mihomo bootstrap required for live reload test')

        async def echo(reader, writer):
            try:
                while data := await reader.read(1024):
                    writer.write(data)
                    await writer.drain()
            finally:
                writer.close()

        with TemporaryDirectory(dir='/tmp') as tmp, ExitStack() as stack:
            root = Path(tmp)
            with ExitStack() as ports:
                sockets = [ports.enter_context(socket.socket()) for _ in range(3)]
                for sock in sockets:
                    sock.bind(('127.0.0.1', 0))
                mixed, adapter, api = [sock.getsockname()[1] for sock in sockets]
            payload = fixture()
            args = SimpleNamespace(root=root, port=mixed, adapter_port=adapter, controller_port=api, mihomo=core)
            server = await asyncio.start_server(echo, '127.0.0.1', 0)
            stack.callback(server.close)
            target = server.sockets[0].getsockname()[1]

            async def call(cmd, **kwargs):
                return await asyncio.to_thread(runtime.control, root, cmd, **kwargs)

            async def ready(task):
                async with asyncio.timeout(10):
                    while not (root / '.local/control.sock').exists():
                        if task.done():
                            await task
                            self.fail('Routing core exited before startup')
                        await asyncio.sleep(.05)

            async def stop(task):
                if not task.done() and (root / '.local/control.sock').exists():
                    await call('stop')
                await asyncio.wait_for(task, 10)

            cfg = config.native(payload, mixed, adapter, api)
            task = asyncio.create_task(runtime.serve(payload, cfg, args))
            try:
                await ready(task)
                self.assertEqual((await call('routing-mode'))['routingMode'], 'day8')
                self.assertTrue((await call('set-routing-mode', mode='direct'))['ok'])
                self.assertEqual((await call('health'))['nodes'], {})
                self.assertEqual((await call('traffic'))['transport'], {'upload': 0, 'download': 0})
                self.assertFalse((await call('verify'))['ok'])
                reader, writer = await asyncio.open_connection('127.0.0.1', mixed)
                try:
                    request = f'CONNECT 127.0.0.1:{target} HTTP/1.1\r\nHost: 127.0.0.1:{target}\r\n\r\n'
                    writer.write(request.encode())
                    self.assertIn(b'200', await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 3))
                    writer.write(b'direct')
                    self.assertEqual(await asyncio.wait_for(reader.readexactly(6), 3), b'direct')
                    self.assertTrue((await call('set-routing-mode', mode='day8'))['ok'])
                    self.assertEqual(await asyncio.wait_for(reader.read(), 3), b'')
                finally:
                    writer.close()
                    await writer.wait_closed()
                self.assertTrue((await call('set-routing-mode', mode='direct'))['ok'])
            finally:
                await stop(task)

            cfg = config.native(payload, mixed, adapter, api)
            task = asyncio.create_task(runtime.serve(payload, cfg, args))
            try:
                await ready(task)
                self.assertEqual((await call('status'))['routingMode'], 'direct')
                rules = await asyncio.to_thread(controller.request, f'http://127.0.0.1:{api}', cfg['secret'], '/rules')
                self.assertEqual([rule['proxy'] for rule in rules['rules']], ['REJECT', 'DIRECT', 'REJECT'])
            finally:
                await stop(task)
