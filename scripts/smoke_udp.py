"""End-to-end two-hop Muon + SOCKS5 UDP smoke test with a real Mihomo core."""
import argparse
import asyncio
import contextlib
import json
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from blake3 import blake3
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]
from day8_gateway import adapter, config, controller
from test_vault_config import fixture


def _ecb_encrypt(key, block):
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(block) + enc.finalize()


def _ecb_decrypt(key, block):
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return dec.update(block) + dec.finalize()


class SyntheticResidentialSocks5:
    """Second-hop SOCKS5 TCP + UDP server requiring user/pass auth."""

    def __init__(self, username, password, target_port):
        self.username = username.encode()
        self.password = password.encode()
        self.target_port = target_port
        self.down = False
        self.udp_packets = 0
        self.tcp_server = None
        self.relays = set()
        self.port = 0

    async def start(self):
        self.tcp_server = await asyncio.start_server(self._handle_client, '127.0.0.1', 0)
        self.port = self.tcp_server.sockets[0].getsockname()[1]

    async def close(self):
        for t in list(self.relays):
            t.close()
        self.relays.clear()
        if self.tcp_server:
            self.tcp_server.close()
            await self.tcp_server.wait_closed()

    async def _handle_client(self, reader, writer):
        relay_transport = None
        try:
            ver, nmethods = await asyncio.wait_for(reader.readexactly(2), 5)
            methods = await reader.readexactly(nmethods)
            if ver != 5 or 2 not in methods:
                writer.write(b'\x05\xff')
                await writer.drain()
                return
            writer.write(b'\x05\x02')
            await writer.drain()
            aver, ulen = await reader.readexactly(2)
            user = await reader.readexactly(ulen)
            plen = (await reader.readexactly(1))[0]
            pw = await reader.readexactly(plen)
            if aver != 1 or user != self.username or pw != self.password:
                writer.write(b'\x01\x01')
                await writer.drain()
                return
            writer.write(b'\x01\x00')
            await writer.drain()
            ver, cmd, rsv, atyp = await reader.readexactly(4)
            host, port = await adapter.socks_address(reader, atyp)
            if self.down:
                writer.write(b'\x05\x04\x00\x01' + b'\x00' * 6)
                await writer.drain()
                return
            if cmd == 1:
                writer.write(b'\x05\x00\x00\x01' + b'\x00' * 6)
                await writer.drain()
                if await reader.read(1) == b'?':
                    writer.write(f'two {host}\n'.encode())
                    await writer.drain()
                return
            if cmd != 3:
                writer.write(b'\x05\x07\x00\x01' + b'\x00' * 6)
                await writer.drain()
                return

            parent = self

            class Relay(asyncio.DatagramProtocol):
                def connection_made(self, transport):
                    self.transport = transport

                def datagram_received(self, data, addr):
                    if parent.down:
                        return
                    try:
                        dhost, dport, payload = adapter.parse_socks5_udp_header(data)
                    except ValueError:
                        return
                    parent.udp_packets += 1
                    reply_payload = f'two {dhost}:{dport} '.encode() + payload
                    self.transport.sendto(adapter.build_socks5_udp_header(dhost, dport, reply_payload), addr)

            loop = asyncio.get_running_loop()
            relay_transport, _ = await loop.create_datagram_endpoint(Relay, local_addr=('127.0.0.1', 0))
            self.relays.add(relay_transport)
            rhost, rport = relay_transport.get_extra_info('sockname')
            writer.write(b'\x05\x00\x00' + adapter.address(rhost, rport))
            await writer.drain()
            while await reader.read(64):
                pass
        except (asyncio.IncompleteReadError, OSError, ValueError):
            pass
        finally:
            if relay_transport is not None:
                self.relays.discard(relay_transport)
                relay_transport.close()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


class SyntheticMuonServer:
    """First-hop Muon TCP + UDP server implementing the verified Day8 wire format."""

    def __init__(self, cfg, residential_port):
        size = {'aes-128-gcm': 16, 'aes-256-gcm': 32}[cfg['cipher']]
        self.size = size
        self.server_psk = adapter.derive('nebrix-muon-server-psk', cfg['server_password'].encode(), size)
        self.user_psk = adapter.derive('nebrix-muon-user-psk', cfg['user_password'].encode(), size)
        self.user_hash = blake3(self.user_psk).digest()[:16]
        self.residential_port = residential_port
        self.server_sid = secrets.token_bytes(8)
        self.server_pid = 0
        self.down = False
        self.udp_packets = 0
        self.udp_to_residential = 0
        self.tcp_server = None
        self.udp_transport = None
        self.port = 0

    async def start(self):
        self.tcp_server = await asyncio.start_server(self._handle_tcp, '127.0.0.1', 0)
        self.port = self.tcp_server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        self.udp_transport, _ = await loop.create_datagram_endpoint(
            lambda: _MuonUdpServerProtocol(self), local_addr=('127.0.0.1', self.port))

    async def close(self):
        if self.udp_transport:
            self.udp_transport.close()
        if self.tcp_server:
            self.tcp_server.close()
            await self.tcp_server.wait_closed()

    async def _handle_tcp(self, reader, writer):
        upstream_writer = None
        tasks = []
        try:
            salt = await reader.readexactly(self.size)
            identity = await reader.readexactly(16)
            mask = adapter.derive('muon 2026 identity subkey', self.server_psk + salt, self.size)
            if not secrets.compare_digest(_ecb_decrypt(mask, identity), self.user_hash):
                return
            rx = adapter.StreamCipher(self.user_psk, salt)
            fixed = rx.open(await reader.readexactly(27))
            if fixed[0] != 0:
                return
            var_len = struct.unpack('!H', fixed[-2:])[0]
            variable = rx.open(await reader.readexactly(var_len + 16))
            dhost, dport, _ = adapter.parse_address(variable, 0)
            if self.down:
                return
            resp_salt = secrets.token_bytes(self.size)
            tx = adapter.StreamCipher(self.user_psk, resp_salt)
            resp_fixed = b'\x01' + struct.pack('!Q', int(time.time())) + salt + struct.pack('!H', 0)
            writer.write(resp_salt + tx.seal(resp_fixed))
            await writer.drain()

            if dhost == '127.0.0.1' and dport == self.residential_port:
                up_reader, upstream_writer = await asyncio.open_connection('127.0.0.1', self.residential_port)

                async def c2u():
                    while True:
                        raw_len = await reader.readexactly(18)
                        n = struct.unpack('!H', rx.open(raw_len))[0]
                        data = rx.open(await reader.readexactly(n + 16))
                        upstream_writer.write(data)
                        await upstream_writer.drain()

                async def u2c():
                    while data := await up_reader.read(65535):
                        writer.write(tx.seal(struct.pack('!H', len(data))) + tx.seal(data))
                        await writer.drain()

                tasks = [asyncio.create_task(c2u()), asyncio.create_task(u2c())]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            else:
                raw_len = await reader.readexactly(18)
                n = struct.unpack('!H', rx.open(raw_len))[0]
                data = rx.open(await reader.readexactly(n + 16))
                if data.startswith(b'?'):
                    reply = f'one {dhost}\n'.encode()
                    writer.write(tx.seal(struct.pack('!H', len(reply))) + tx.seal(reply))
                    await writer.drain()
        except (asyncio.IncompleteReadError, OSError, ValueError):
            pass
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if upstream_writer:
                upstream_writer.close()
                with contextlib.suppress(Exception):
                    await upstream_writer.wait_closed()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def seal_udp_reply(self, client_sid, src_host, src_port, payload):
        pid = self.server_pid
        self.server_pid += 1
        sep_plain = self.server_sid + struct.pack('!Q', pid)
        sep_enc = _ecb_encrypt(self.user_psk, sep_plain)
        rx_key = adapter.derive('shadowsocks 2022 session subkey', self.user_psk + self.server_sid, self.size)
        body = (b'\x01' + struct.pack('!Q', int(time.time())) + client_sid +
                struct.pack('!H', 0) + adapter.address(src_host, src_port) + payload)
        return sep_enc + AESGCM(rx_key).encrypt(sep_plain[4:16], body, None)


class _MuonUdpServerProtocol(asyncio.DatagramProtocol):
    def __init__(self, server):
        self.server = server
        self.transport = None
        self.forwarders = {}

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.server.down or len(data) < 48:
            return
        try:
            sep_plain = _ecb_decrypt(self.server.server_psk, data[:16])
            eih_plain = _ecb_decrypt(self.server.server_psk, data[16:32])
            expected = bytes(a ^ b for a, b in zip(self.server.user_hash, sep_plain))
            if not secrets.compare_digest(eih_plain, expected):
                return
            client_sid = sep_plain[:8]
            tx_key = adapter.derive('shadowsocks 2022 session subkey', self.server.user_psk + client_sid, self.server.size)
            body = AESGCM(tx_key).decrypt(sep_plain[4:16], data[32:], None)
            if len(body) < 11 or body[0] != 0:
                return
            _, pad_len = struct.unpack('!QH', body[1:11])
            dhost, dport, off = adapter.parse_address(body, 11 + pad_len)
            payload = body[off:]
        except Exception:
            return
        self.server.udp_packets += 1
        if dhost == '127.0.0.1' and dport != 53:
            # Forward to the local 2nd-hop residential UDP relay.
            self.server.udp_to_residential += 1
            asyncio.create_task(self._forward_to_local_udp(addr, client_sid, dhost, dport, payload))
        else:
            reply_payload = f'one {dhost}:{dport} '.encode() + payload
            self.transport.sendto(self.server.seal_udp_reply(client_sid, dhost, dport, reply_payload), addr)

    async def _forward_to_local_udp(self, client_addr, client_sid, dhost, dport, payload):
        received = asyncio.get_running_loop().create_future()

        class ForwardProto(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                if not received.done():
                    received.set_result((data, addr))

        loop = asyncio.get_running_loop()
        t, _ = await loop.create_datagram_endpoint(ForwardProto, remote_addr=(dhost, dport))
        try:
            t.sendto(payload)
            reply_data, _ = await asyncio.wait_for(received, 2)
            wire = self.server.seal_udp_reply(client_sid, dhost, dport, reply_data)
            self.transport.sendto(wire, client_addr)
        except (asyncio.TimeoutError, OSError):
            pass
        finally:
            t.close()


async def socks5_udp_probe(socks_port, target_host, target_port, token, timeout=2.0):
    reader, writer = await asyncio.open_connection('127.0.0.1', socks_port)
    udp_transport = None
    try:
        writer.write(b'\x05\x01\x00')
        await writer.drain()
        assert await reader.readexactly(2) == b'\x05\x00'
        writer.write(b'\x05\x03\x00\x01\x00\x00\x00\x00\x00\x00')
        await writer.drain()
        hdr = await reader.readexactly(4)
        assert hdr == b'\x05\x00\x00\x01', hdr
        relay_host = socket.inet_ntoa(await reader.readexactly(4))
        relay_port = struct.unpack('!H', await reader.readexactly(2))[0]
        if relay_host == '0.0.0.0':
            relay_host = '127.0.0.1'

        queue = asyncio.Queue()

        class ClientProto(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                queue.put_nowait(data)

        loop = asyncio.get_running_loop()
        udp_transport, _ = await loop.create_datagram_endpoint(ClientProto, local_addr=('127.0.0.1', 0))
        pkt = adapter.build_socks5_udp_header(target_host, target_port, token.encode())
        udp_transport.sendto(pkt, (relay_host, relay_port))
        raw = await asyncio.wait_for(queue.get(), timeout)
        _, _, payload = adapter.parse_socks5_udp_header(raw)
        return payload.decode()
    except asyncio.TimeoutError:
        return ''
    finally:
        if udp_transport:
            udp_transport.close()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def run(binary):
    profile = fixture()
    res_srv = SyntheticResidentialSocks5(profile['residual']['username'], profile['residual']['password'], 5353)
    await res_srv.start()
    profile['residual']['server'] = '127.0.0.1'
    profile['residual']['port'] = res_srv.port

    muon_srv = SyntheticMuonServer(profile['day8'], res_srv.port)
    await muon_srv.start()
    profile['day8']['server'] = '127.0.0.1'
    profile['day8']['port'] = muon_srv.port

    with contextlib.ExitStack() as ports:
        socks, api, adapter_sock = [ports.enter_context(socket.socket()) for _ in range(3)]
        for s in (socks, api, adapter_sock):
            s.bind(('127.0.0.1', 0))
        mixed_port = socks.getsockname()[1]
        api_port = api.getsockname()[1]
        adapter_port = adapter_sock.getsockname()[1]

    stopping = asyncio.Event()
    ready = asyncio.Event()
    adapter_task = asyncio.create_task(adapter.serve(profile['day8'], stopping, port=adapter_port, ready=ready))
    await asyncio.wait_for(ready.wait(), 3)

    cfg = config.native(profile, mixed_port, adapter_port, api_port, udp=True)
    cfg['log-level'] = 'info'
    cfg['dns']['enable'] = False
    cfg['sniffer']['enable'] = False
    ordinary_hosts = {
        'new.example.invalid': '198.51.100.11',
        'dl.google.com': '198.51.100.12',
        'github.com': '198.51.100.13',
    }
    residential_hosts = {
        'chatgpt.com': '198.51.100.21',
        'claude.ai': '198.51.100.22',
        'gemini.google.com': '198.51.100.23',
        'apple.com': '198.51.100.24',
    }
    cfg['hosts'] = {**ordinary_hosts, **residential_hosts}

    with tempfile.TemporaryDirectory() as tmp:
        core = subprocess.Popen(
            [str(binary), '-d', tmp, '-f', '/dev/stdin'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            core.stdin.write(json.dumps(cfg).encode())
            core.stdin.close()
            for _ in range(100):
                try:
                    providers = controller.request(f'http://127.0.0.1:{api_port}', cfg['secret'], '/providers/rules')
                    loaded = providers.get('providers') or {}
                    if all((loaded.get(name) or {}).get('ruleCount', 0) > 0 for name in cfg['rule-providers']):
                        break
                    await asyncio.sleep(.05)
                except OSError:
                    if core.poll() is not None:
                        raise RuntimeError('Core exited before becoming ready.')
                    await asyncio.sleep(.05)
            else:
                raise RuntimeError('Core rules did not become ready.')

            # 1. Single-hop ordinary UDP (Day8-native)
            for host, expected_ip in ordinary_hosts.items():
                got = await socks5_udp_probe(mixed_port, host, 53, f'tx-{host}')
                assert got == f'one {expected_ip}:53 tx-{host}', (host, got)

            # 2. Two-hop residential UDP (Day8-native Muon UDP -> Residual SOCKS5 UDP)
            for host, expected_ip in residential_hosts.items():
                got = await socks5_udp_probe(mixed_port, host, 19302, f'tx-{host}')
                assert got == f'two {expected_ip}:19302 tx-{host}', (host, got)

            assert muon_srv.udp_to_residential >= 4, 'Residential UDP did not traverse Day8 Muon UDP.'
            assert res_srv.udp_packets >= 4, 'Residential UDP did not reach 2nd-hop SOCKS5 UDP relay.'

            # 3. Fail-closed: 2nd hop down -> residential UDP must fail, ordinary Day8 UDP continues
            res_srv.down = True
            assert await socks5_udp_probe(mixed_port, 'chatgpt.com', 19302, 'down2', timeout=0.8) == ''
            assert await socks5_udp_probe(mixed_port, 'new.example.invalid', 53, 'still-ok') == 'one 198.51.100.11:53 still-ok'
            res_srv.down = False
            assert await socks5_udp_probe(mixed_port, 'chatgpt.com', 19302, 'rec2') == 'two 198.51.100.21:19302 rec2'

            # 4. Fail-closed: 1st hop down -> both ordinary and residential UDP must fail
            muon_srv.down = True
            assert await socks5_udp_probe(mixed_port, 'new.example.invalid', 53, 'down1', timeout=0.8) == ''
            assert await socks5_udp_probe(mixed_port, 'chatgpt.com', 19302, 'down1r', timeout=0.8) == ''
            muon_srv.down = False
            assert await socks5_udp_probe(mixed_port, 'new.example.invalid', 53, 'rec1') == 'one 198.51.100.11:53 rec1'
            assert await socks5_udp_probe(mixed_port, 'chatgpt.com', 19302, 'rec1r') == 'two 198.51.100.21:19302 rec1r'

            print('Two-hop Muon + SOCKS5 UDP smoke passed: 3 ordinary 1-hop, 4 residential 2-hop, both hop failures & recoveries.')
        except Exception:
            core.terminate()
            print(core.stdout.read().decode(errors='replace'), file=sys.stderr)
            raise
        finally:
            core.terminate()
            core.wait(timeout=5)
            stopping.set()
            await asyncio.wait_for(adapter_task, 3)
            await muon_srv.close()
            await res_srv.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--mihomo', type=Path, default=ROOT / '.tools/mihomo')
    asyncio.run(run(parser.parse_args().mihomo.resolve()))
