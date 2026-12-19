"""Standalone Muon (Day8 1.1.0) TCP and UDP to SOCKS5 adapter.

No Day8 executable, host proxy, or macOS API is used at runtime.
"""
import asyncio
from collections import OrderedDict
import contextlib
import ipaddress
import json
import logging
import os
import secrets
import signal
import struct
import time
from pathlib import Path

from blake3 import blake3
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

LOG = logging.getLogger("muon")
UDP_REPLAY_WINDOW = 2048
UDP_MAX_SERVER_SESSIONS = 4


def derive(context, material, size=16):
    return blake3(material, derive_key_context=context).digest(length=size)


def _aes_ecb_encrypt(key, block):
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(block) + enc.finalize()


def _aes_ecb_decrypt(key, block):
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return dec.update(block) + dec.finalize()


class StreamCipher:
    def __init__(self, psk, salt):
        self.cipher = AESGCM(derive("shadowsocks 2022 session subkey", psk + salt, len(psk)))
        self.counter = 0

    def seal(self, data):
        out = self.cipher.encrypt(self.counter.to_bytes(12, "little"), data, None)
        self.counter += 1
        return out

    def open(self, data):
        out = self.cipher.decrypt(self.counter.to_bytes(12, "little"), data, None)
        self.counter += 1
        return out


def address(host, port):
    try:
        ip = ipaddress.ip_address(host)
        return bytes([1 if ip.version == 4 else 4]) + ip.packed + struct.pack("!H", port)
    except ValueError:
        name = host.encode("idna")
        if len(name) > 255:
            raise ValueError("destination name too long")
        return b"\x03" + bytes([len(name)]) + name + struct.pack("!H", port)


def parse_address(buf, offset=0):
    if offset >= len(buf):
        raise ValueError("truncated SOCKS address")
    atyp = buf[offset]
    offset += 1
    if atyp == 1:
        end = offset + 4
        if end + 2 > len(buf):
            raise ValueError("Buffer too short for IPv4")
        host = str(ipaddress.ip_address(buf[offset:end]))
    elif atyp == 4:
        end = offset + 16
        if end + 2 > len(buf):
            raise ValueError("Buffer too short for IPv6")
        host = str(ipaddress.ip_address(buf[offset:end]))
    elif atyp == 3:
        if offset >= len(buf):
            raise ValueError("Buffer too short for domain")
        length = buf[offset]
        offset += 1
        end = offset + length
        if end + 2 > len(buf):
            raise ValueError("Buffer too short for domain")
        host = buf[offset:end].decode("ascii")
    else:
        raise ValueError("invalid SOCKS address type")
    port = struct.unpack("!H", buf[end:end + 2])[0]
    return host, port, end + 2


def parse_socks5_udp_header(datagram):
    if len(datagram) < 4:
        raise ValueError("truncated SOCKS5 UDP header")
    if datagram[0] != 0 or datagram[1] != 0:
        raise ValueError("non-zero SOCKS5 UDP RSV")
    if datagram[2] != 0:
        raise ValueError("fragmented SOCKS5 UDP is unsupported")
    host, port, offset = parse_address(datagram, 3)
    return host, port, datagram[offset:]


def build_socks5_udp_header(host, port, payload):
    return b"\x00\x00\x00" + address(host, port) + payload


class _ReplayWindow:
    def __init__(self, size=UDP_REPLAY_WINDOW):
        self.size = size
        self.mask = (1 << size) - 1
        self.max_id = None
        self.bitmap = 0

    def accept(self, packet_id):
        if self.max_id is None:
            self.max_id = packet_id
            self.bitmap = 1
            return True
        if packet_id > self.max_id:
            shift = packet_id - self.max_id
            self.bitmap = 1 if shift >= self.size else ((self.bitmap << shift) | 1) & self.mask
            self.max_id = packet_id
            return True
        diff = self.max_id - packet_id
        if diff >= self.size or (self.bitmap >> diff) & 1:
            return False
        self.bitmap |= 1 << diff
        return True


class MuonUdpCodec:
    """Stateless-datagram AEAD codec for Muon UDP (Shadowsocks-2022 EIH variant)."""

    def __init__(self, server_psk, user_psk, session_id=None):
        if len(server_psk) != len(user_psk) or len(user_psk) not in (16, 32):
            raise ValueError("invalid Muon PSK length")
        self.server_psk = server_psk
        self.user_psk = user_psk
        self.size = len(user_psk)
        self.session_id = secrets.token_bytes(8) if session_id is None else bytes(session_id)
        if len(self.session_id) != 8:
            raise ValueError("Muon UDP session_id must be 8 bytes")
        self.packet_id = 0
        self.user_identity_hash = blake3(user_psk).digest()[:16]
        self.tx_cipher = AESGCM(derive("shadowsocks 2022 session subkey", user_psk + self.session_id, self.size))
        self._rx_sessions = OrderedDict()

    def seal(self, dst_host, dst_port, payload, padding=b"", now=None):
        if self.packet_id >= (1 << 64):
            raise OverflowError("Muon UDP packet_id exhausted")
        if len(padding) > 65535:
            raise ValueError("Muon UDP padding too long")
        pid = self.packet_id
        self.packet_id += 1
        sep_plain = self.session_id + struct.pack("!Q", pid)
        sep_enc = _aes_ecb_encrypt(self.server_psk, sep_plain)
        eih_plain = bytes(a ^ b for a, b in zip(self.user_identity_hash, sep_plain))
        eih_enc = _aes_ecb_encrypt(self.server_psk, eih_plain)
        nonce = sep_plain[4:16]
        timestamp = int(time.time() if now is None else now)
        body = b"\x00" + struct.pack("!QH", timestamp, len(padding)) + padding + address(dst_host, dst_port) + payload
        return sep_enc + eih_enc + self.tx_cipher.encrypt(nonce, body, None)

    def _server_session(self, server_session_id):
        entry = self._rx_sessions.get(server_session_id)
        if entry is not None:
            self._rx_sessions.move_to_end(server_session_id)
            return entry
        cipher = AESGCM(derive("shadowsocks 2022 session subkey", self.user_psk + server_session_id, self.size))
        entry = (cipher, _ReplayWindow())
        self._rx_sessions[server_session_id] = entry
        while len(self._rx_sessions) > UDP_MAX_SERVER_SESSIONS:
            self._rx_sessions.popitem(last=False)
        return entry

    def open(self, datagram, now=None):
        if len(datagram) < 32:
            raise ValueError("UDP packet too short")
        sep_plain = _aes_ecb_decrypt(self.user_psk, datagram[:16])
        server_session_id = sep_plain[:8]
        server_packet_id = struct.unpack("!Q", sep_plain[8:16])[0]
        cipher, window = self._server_session(server_session_id)
        body = cipher.decrypt(sep_plain[4:16], datagram[16:], None)
        if len(body) < 19:
            raise ValueError("incomplete UDP server header")
        if body[0] != 1:
            raise ValueError("unexpected UDP header type")
        timestamp = struct.unpack("!Q", body[1:9])[0]
        current = time.time() if now is None else now
        if abs(current - timestamp) > 900:
            raise ValueError("timestamp out of range")
        if not secrets.compare_digest(body[9:17], self.session_id):
            raise ValueError("UDP response client_session_id mismatch")
        padding_len = struct.unpack("!H", body[17:19])[0]
        addr_offset = 19 + padding_len
        if addr_offset > len(body):
            raise ValueError("incomplete UDP server padding")
        src_host, src_port, payload_offset = parse_address(body, addr_offset)
        if not window.accept(server_packet_id):
            raise ValueError("replayed UDP packet")
        return src_host, src_port, body[payload_offset:]


class _MuonUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, codec, on_datagram, usage=None):
        self.codec = codec
        self.on_datagram = on_datagram
        self.usage = usage
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        try:
            src_host, src_port, payload = self.codec.open(data)
        except Exception as exc:
            LOG.debug("dropped invalid Muon UDP datagram error=%s", type(exc).__name__)
            return
        if self.usage is not None:
            self.usage(0, len(payload))
        self.on_datagram(src_host, src_port, payload)

    def error_received(self, exc):
        LOG.debug("Muon UDP transport error=%s", type(exc).__name__)


class MuonUdpSession:
    def __init__(self, transport, codec, usage=None):
        self.transport = transport
        self.codec = codec
        self.usage = usage
        self._closed = False

    def send(self, dst_host, dst_port, payload):
        if self._closed or self.transport.is_closing():
            return
        datagram = self.codec.seal(dst_host, dst_port, payload)
        self.transport.sendto(datagram)
        if self.usage is not None:
            self.usage(len(payload), 0)

    def close(self):
        if not self._closed:
            self._closed = True
            self.transport.close()


class _Socks5UdpRelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, peer_ip, session):
        self.peer_ip = peer_ip
        self.session = session
        self.transport = None
        self.client_addr = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.peer_ip and addr[0] != self.peer_ip:
            return
        try:
            dst_host, dst_port, payload = parse_socks5_udp_header(data)
        except ValueError:
            return
        self.client_addr = addr
        try:
            self.session.send(dst_host, dst_port, payload)
        except Exception as exc:
            LOG.debug("Muon UDP send failed error=%s", type(exc).__name__)

    def deliver(self, src_host, src_port, payload):
        if self.client_addr is None or self.transport is None or self.transport.is_closing():
            return
        try:
            packet = build_socks5_udp_header(src_host, src_port, payload)
            self.transport.sendto(packet, self.client_addr)
        except (OSError, ValueError):
            return


class Muon:
    def __init__(self, config, dial=None, udp_dial=None):
        self.dial = dial or asyncio.open_connection
        self.udp_dial = udp_dial
        self.config = config
        size = {"aes-128-gcm": 16, "aes-256-gcm": 32}[config["cipher"]]
        self.server_psk = derive("nebrix-muon-server-psk", config["server_password"].encode(), size)
        self.user_psk = derive("nebrix-muon-user-psk", config["user_password"].encode(), size)
        self.size = size

    async def connect(self, host, port):
        reader, writer = await asyncio.wait_for(self.dial(self.config["server"], self.config["port"]), 10)
        salt = secrets.token_bytes(self.size)
        identity_key = derive("muon 2026 identity subkey", self.server_psk + salt, self.size)
        identity = _aes_ecb_encrypt(identity_key, blake3(self.user_psk).digest()[:16])
        tx = StreamCipher(self.user_psk, salt)
        max_padding = self.config.get("max_padding", 1024)
        padding = secrets.token_bytes(1 + secrets.randbelow(max_padding)) if max_padding else b""
        variable = address(host, port) + struct.pack("!H", len(padding)) + padding
        fixed = b"\x00" + struct.pack("!QH", int(time.time()), len(variable))
        writer.write(salt + identity + tx.seal(fixed) + tx.seal(variable))
        await writer.drain()
        return MuonStream(reader, writer, tx, self.user_psk, salt)

    async def open_udp(self, on_datagram, usage=None):
        codec = MuonUdpCodec(self.server_psk, self.user_psk)
        factory = lambda: _MuonUdpProtocol(codec, on_datagram, usage=usage)
        if self.udp_dial is not None:
            transport, _ = await asyncio.wait_for(
                self.udp_dial(self.config["server"], self.config["port"], factory), 10)
        else:
            loop = asyncio.get_running_loop()
            transport, _ = await asyncio.wait_for(
                loop.create_datagram_endpoint(factory, remote_addr=(self.config["server"], self.config["port"])), 10)
        return MuonUdpSession(transport, codec, usage=usage)


class MuonStream:
    def __init__(self, reader, writer, tx, psk, request_salt):
        self.reader, self.writer, self.tx = reader, writer, tx
        self.psk, self.request_salt = psk, request_salt
        self.rx = None
        self.pending_length = None

    async def receive(self):
        if self.rx is None:
            salt = await self.reader.readexactly(len(self.psk))
            self.rx = StreamCipher(self.psk, salt)
            header = self.rx.open(await self.reader.readexactly(11 + len(self.psk) + 16))
            if header[0] != 1:
                raise ValueError("invalid Muon response type")
            timestamp = struct.unpack("!Q", header[1:9])[0]
            if abs(time.time() - timestamp) > 900:
                raise ValueError("stale Muon response")
            if not secrets.compare_digest(header[9:9+len(self.psk)], self.request_salt):
                raise ValueError("Muon response request salt mismatch")
            self.pending_length = struct.unpack("!H", header[-2:])[0]
            # Muon may acknowledge the handshake without attaching a payload.
            # A zero-length header has no payload AEAD tag; the next bytes are
            # the first regular length chunk, using the next nonce.
            if self.pending_length == 0:
                self.pending_length = None
            LOG.info("authenticated Muon response")
        while True:
            if self.pending_length is None:
                raw = await self.reader.readexactly(18)
                self.pending_length = struct.unpack("!H", self.rx.open(raw))[0]
            n, self.pending_length = self.pending_length, None
            if n == 0:
                raise ValueError("invalid empty Muon data frame")
            data = self.rx.open(await self.reader.readexactly(n + 16))
            if data:
                return data

    async def send(self, data):
        for offset in range(0, len(data), 65535):
            chunk = data[offset:offset+65535]
            self.writer.write(self.tx.seal(struct.pack("!H", len(chunk))) + self.tx.seal(chunk))
        await self.writer.drain()

    async def close(self):
        self.writer.close()
        with contextlib.suppress(Exception):
            await self.writer.wait_closed()


async def socks_address(reader, atyp):
    if atyp == 1:
        host = str(ipaddress.ip_address(await reader.readexactly(4)))
    elif atyp == 4:
        host = str(ipaddress.ip_address(await reader.readexactly(16)))
    elif atyp == 3:
        n = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(n)).decode("ascii")
    else:
        raise ValueError("invalid SOCKS address type")
    return host, struct.unpack("!H", await reader.readexactly(2))[0]


async def handle(reader, writer, muon, usage=None):
    stream = None
    udp_session = None
    relay_transport = None
    replied = False
    tasks = []
    try:
        version, count = await asyncio.wait_for(reader.readexactly(2), 10)
        methods = await reader.readexactly(count)
        if version != 5 or 0 not in methods:
            writer.write(b"\x05\xff")
            await writer.drain()
            return
        writer.write(b"\x05\x00")
        await writer.drain()
        version, command, reserved, atyp = await reader.readexactly(4)
        if version != 5 or command not in (1, 3) or reserved != 0:
            writer.write(b"\x05\x07\x00\x01" + b"\x00" * 6)
            await writer.drain()
            return
        host, port = await socks_address(reader, atyp)
        if command == 3:
            sockname = writer.get_extra_info("sockname")
            peername = writer.get_extra_info("peername")
            bind_host = sockname[0] if sockname else "127.0.0.1"
            peer_ip = peername[0] if peername else None
            relay_holder = {}

            def on_datagram(src_host, src_port, payload):
                relay = relay_holder.get("protocol")
                if relay is not None:
                    relay.deliver(src_host, src_port, payload)

            udp_session = await muon.open_udp(on_datagram, usage=usage)
            loop = asyncio.get_running_loop()
            relay_transport, relay_protocol = await loop.create_datagram_endpoint(
                lambda: _Socks5UdpRelayProtocol(peer_ip, udp_session),
                local_addr=(bind_host, 0),
            )
            relay_holder["protocol"] = relay_protocol
            relay_addr = relay_transport.get_extra_info("sockname")
            writer.write(b"\x05\x00\x00" + address(relay_addr[0], relay_addr[1]))
            await writer.drain()
            replied = True
            LOG.info("udp associate relay=%s:%d", relay_addr[0], relay_addr[1])
            while await reader.read(64):
                pass
            return

        stream = await muon.connect(host, port)
        writer.write(b"\x05\x00\x00\x01" + b"\x00" * 6)
        await writer.drain()
        replied = True
        LOG.info("tunnel requested destination=%s:%d", host, port)

        async def upload():
            while data := await reader.read(65535):
                await stream.send(data)
                if usage is not None:
                    usage(len(data), 0)

        async def download():
            while True:
                data = await stream.receive()
                if usage is not None:
                    usage(0, len(data))
                writer.write(data)
                await writer.drain()

        tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            LOG.warning("truncated encrypted stream bytes=%d", len(exc.partial))
    except Exception as exc:
        LOG.warning("tunnel failed error=%s", type(exc).__name__)
        if not replied:
            writer.write(b"\x05\x01\x00\x01" + b"\x00" * 6)
            with contextlib.suppress(Exception):
                await writer.drain()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if relay_transport is not None:
            relay_transport.close()
        if udp_session is not None:
            udp_session.close()
        if stream:
            await stream.close()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def serve(config, stopping, host="127.0.0.1", port=17889, ready=None, current=None, usage=None):
    """Serve native SOCKS5; the owner retains decrypted config only in memory."""
    muon = Muon(config)
    tasks = set()
    clients = set()

    def connected(reader, writer):
        clients.add(writer)
        task = asyncio.create_task(handle(reader, writer, current() if current else muon, usage))
        tasks.add(task)
        def finished(done):
            tasks.discard(done)
            clients.discard(writer)
        task.add_done_callback(finished)

    server = await asyncio.start_server(connected, host, port)
    if ready:
        ready.set()
    LOG.info("native Muon SOCKS5 listening port=%d", port)
    try:
        await stopping.wait()
    finally:
        # Close active clients before waiting on the listener, including idle
        # clients blocked halfway through SOCKS negotiation.
        LOG.info("stopping Muon adapter active_clients=%d", len(clients))
        server.close()
        for writer in list(clients):
            writer.close()
        pending = list(tasks)
        for task in pending:
            task.cancel()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 3)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(server.wait_closed(), 3)


async def main():
    """Development entry point for synthetic protocol tests only."""
    config = json.loads(Path(os.environ["MUON_CONFIG"]).read_text())
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    await serve(config, stopping, port=int(os.environ.get("MUON_PORT", "1080")))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
