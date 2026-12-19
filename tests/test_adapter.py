import asyncio,contextlib,json,os,secrets,signal,struct,sys,tempfile,time,unittest
from pathlib import Path
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from blake3 import blake3
from day8_gateway.adapter import (
    Muon, MuonUdpCodec, StreamCipher, address, build_socks5_udp_header,
    derive, parse_address, parse_socks5_udp_header, serve as serve_adapter,
)

class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, ack_only, size=16, wrong_salt=False, corrupt_payload=False):
        cfg={'server':'127.0.0.1','port':0,'cipher':f'aes-{size*8}-gcm','server_password':'synthetic-server','user_password':'synthetic-user','max_padding':32}
        user=derive('nebrix-muon-user-psk',cfg['user_password'].encode(),size)
        seen=asyncio.get_running_loop().create_future()
        payload=secrets.token_bytes(140000)
        async def serve(reader,writer):
            try:
                salt=await reader.readexactly(size)
                identity=await reader.readexactly(16)
                # Verify the complete request, including identity and split frames.
                from blake3 import blake3
                from cryptography.hazmat.primitives.ciphers import Cipher,algorithms,modes
                server=derive('nebrix-muon-server-psk',cfg['server_password'].encode(),size)
                mask=derive('muon 2026 identity subkey',server+salt,size)
                dec=Cipher(algorithms.AES(mask),modes.ECB()).decryptor()
                self.assertEqual(dec.update(identity)+dec.finalize(),blake3(user).digest()[:16])
                rx=StreamCipher(user,salt);header=rx.open(await reader.readexactly(27))
                self.assertEqual(header[0],0)
                variable=rx.open(await reader.readexactly(int.from_bytes(header[-2:],'big')+16))
                self.assertTrue(variable.startswith(address('example.com',443)))
                received=b''
                while len(received)<len(payload):
                    n=int.from_bytes(rx.open(await reader.readexactly(18)),'big')
                    received+=rx.open(await reader.readexactly(n+16))
                self.assertEqual(received,payload)
                response_salt=secrets.token_bytes(size)
                tx=StreamCipher(user,response_salt)
                reply=b'response-body'
                fixed=b'\x01'+struct.pack('!Q',int(time.time()))+(b'!'*size if wrong_salt else salt)+struct.pack('!H',0 if ack_only else len(reply))
                writer.write(response_salt+tx.seal(fixed))
                if ack_only:writer.write(tx.seal(struct.pack('!H',len(reply))))
                data=tx.seal(reply)
                if corrupt_payload:data=data[:-1]+bytes([data[-1]^1])
                # Deliberately fragment the encrypted payload across TCP writes.
                writer.write(data[:3]);await writer.drain();await asyncio.sleep(.01)
                writer.write(data[3:]);await writer.drain()
                seen.set_result(True)
            except Exception as e:
                if not seen.done():seen.set_exception(e)
            finally:
                writer.close();await writer.wait_closed()
        server=await asyncio.start_server(serve,'127.0.0.1',0)
        cfg['port']=server.sockets[0].getsockname()[1]
        stream=await Muon(cfg).connect('example.com',443)
        try:
            await stream.send(payload)
            if wrong_salt:
                with self.assertRaisesRegex(ValueError,'salt mismatch'):await asyncio.wait_for(stream.receive(),3)
            elif corrupt_payload:
                with self.assertRaises(InvalidTag):await asyncio.wait_for(stream.receive(),3)
            else:self.assertEqual(await asyncio.wait_for(stream.receive(),3),b'response-body')
            await asyncio.wait_for(seen,3)
        finally:
            await stream.close();server.close();await server.wait_closed()

    async def test_empty_ack_and_fragmented_response(self):await self.exchange(True)
    async def test_payload_in_initial_header(self):await self.exchange(False)
    async def test_aes256_wire_format(self):await self.exchange(True,32)
    async def test_wrong_request_salt_rejected(self):await self.exchange(True,wrong_salt=True)
    async def test_corrupt_tag_rejected(self):await self.exchange(True,corrupt_payload=True)

class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def exits_with_open_client(self, sig):
        with tempfile.TemporaryDirectory() as tmp:
            config=Path(tmp)/'config.json'
            config.write_text(json.dumps({'server':'127.0.0.1','port':9,'cipher':'aes-128-gcm','server_password':'synthetic-server','user_password':'synthetic-user'}))
            env={**os.environ,'MUON_CONFIG':str(config)}
            p=await asyncio.create_subprocess_exec(sys.executable,'-m','day8_gateway.adapter',env=env,stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
            writer=None
            try:
                for _ in range(100):
                    try:
                        reader,writer=await asyncio.open_connection('127.0.0.1',1080)
                        break
                    except ConnectionRefusedError:await asyncio.sleep(.02)
                self.assertIsNotNone(writer,'adapter never listened')
                # Leave a client blocked halfway through SOCKS negotiation.
                writer.write(b'\x05\x02\x00');await writer.drain()
                p.send_signal(sig)
                await asyncio.wait_for(p.wait(),3)
                self.assertEqual(p.returncode,0)
                self.assertEqual(await asyncio.wait_for(reader.read(),1),b'')
            finally:
                if writer:
                    writer.close()
                    with contextlib.suppress(Exception):await writer.wait_closed()
                if p.returncode is None:
                    p.kill();await p.wait()

    async def test_sigint_exits_with_open_client(self):await self.exits_with_open_client(signal.SIGINT)
    async def test_sigterm_exits_with_open_client(self):await self.exits_with_open_client(signal.SIGTERM)


def _ecb_encrypt(key, block):
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(block) + enc.finalize()


def _ecb_decrypt(key, block):
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return dec.update(block) + dec.finalize()


def _muon_udp_server_open(datagram, server_psk, user_psk):
    sep_plain = _ecb_decrypt(server_psk, datagram[:16])
    eih_plain = _ecb_decrypt(server_psk, datagram[16:32])
    expected_eih = bytes(a ^ b for a, b in zip(blake3(user_psk).digest()[:16], sep_plain))
    assert secrets.compare_digest(eih_plain, expected_eih)
    client_session_id = sep_plain[:8]
    packet_id = struct.unpack('!Q', sep_plain[8:16])[0]
    tx_key = derive('shadowsocks 2022 session subkey', user_psk + client_session_id, len(user_psk))
    body = AESGCM(tx_key).decrypt(sep_plain[4:16], datagram[32:], None)
    assert body[0] == 0
    ts, pad_len = struct.unpack('!QH', body[1:11])
    dst_host, dst_port, payload_off = parse_address(body, 11 + pad_len)
    return client_session_id, packet_id, ts, dst_host, dst_port, body[payload_off:]


def _muon_udp_server_seal(user_psk, server_session_id, server_packet_id, client_session_id, src_host, src_port, payload, padding=b'', now=None, ptype=1):
    sep_plain = server_session_id + struct.pack('!Q', server_packet_id)
    sep_enc = _ecb_encrypt(user_psk, sep_plain)
    rx_key = derive('shadowsocks 2022 session subkey', user_psk + server_session_id, len(user_psk))
    ts = int(time.time() if now is None else now)
    body = bytes([ptype]) + struct.pack('!Q', ts) + client_session_id + struct.pack('!H', len(padding)) + padding + address(src_host, src_port) + payload
    return sep_enc + AESGCM(rx_key).encrypt(sep_plain[4:16], body, None)


class UdpProtocolTests(unittest.IsolatedAsyncioTestCase):
    def _codec_pair(self, size=16):
        server_psk = derive('nebrix-muon-server-psk', b'synthetic-server', size)
        user_psk = derive('nebrix-muon-user-psk', b'synthetic-user', size)
        return server_psk, user_psk, MuonUdpCodec(server_psk, user_psk)

    def test_udp_codec_aes128_and_aes256_roundtrip(self):
        for size in (16, 32):
            server_psk, user_psk, codec = self._codec_pair(size)
            server_sid = secrets.token_bytes(8)
            for idx, (host, port, pad) in enumerate([
                ('8.8.8.8', 53, b''),
                ('example.com', 443, b'pad-bytes'),
                ('2001:db8::1', 19302, b'x' * 17),
            ]):
                wire = codec.seal(host, port, f'ping-{idx}'.encode())
                csid, pid, _, dhost, dport, payload = _muon_udp_server_open(wire, server_psk, user_psk)
                self.assertEqual((csid, pid, dhost, dport, payload), (codec.session_id, idx, host, port, f'ping-{idx}'.encode()))
                reply_wire = _muon_udp_server_seal(user_psk, server_sid, idx, csid, host, port, f'pong-{idx}'.encode(), padding=pad)
                shost, sport, rpayload = codec.open(reply_wire)
                self.assertEqual((shost, sport, rpayload), (host, port, f'pong-{idx}'.encode()))

    def test_udp_codec_rejects_tampered_stale_mismatched_and_replayed_packets(self):
        _, user_psk, codec = self._codec_pair(16)
        server_sid = secrets.token_bytes(8)
        good = _muon_udp_server_seal(user_psk, server_sid, 0, codec.session_id, '1.1.1.1', 53, b'ok')
        self.assertEqual(codec.open(good), ('1.1.1.1', 53, b'ok'))
        with self.assertRaisesRegex(ValueError, 'replayed'):
            codec.open(good)
        corrupt = good[:-1] + bytes([good[-1] ^ 1])
        with self.assertRaises(InvalidTag):
            codec.open(corrupt)
        wrong_sid = _muon_udp_server_seal(user_psk, server_sid, 1, secrets.token_bytes(8), '1.1.1.1', 53, b'x')
        with self.assertRaisesRegex(ValueError, 'client_session_id mismatch'):
            codec.open(wrong_sid)
        stale = _muon_udp_server_seal(user_psk, server_sid, 2, codec.session_id, '1.1.1.1', 53, b'x', now=int(time.time()) - 1200)
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            codec.open(stale)
        bad_type = _muon_udp_server_seal(user_psk, server_sid, 3, codec.session_id, '1.1.1.1', 53, b'x', ptype=0)
        with self.assertRaisesRegex(ValueError, 'header type'):
            codec.open(bad_type)
        with self.assertRaisesRegex(ValueError, 'too short'):
            codec.open(b'\x00' * 16)

    async def test_socks5_udp_associate_end_to_end_and_clean_close(self):
        size = 16
        cfg = {'server': '127.0.0.1', 'port': 0, 'cipher': 'aes-128-gcm',
               'server_password': 'synthetic-server', 'user_password': 'synthetic-user', 'max_padding': 32}
        server_psk = derive('nebrix-muon-server-psk', cfg['server_password'].encode(), size)
        user_psk = derive('nebrix-muon-user-psk', cfg['user_password'].encode(), size)
        server_sid = secrets.token_bytes(8)
        counter = [0]

        class MockMuonUdpServer(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                csid, _, _, dhost, dport, payload = _muon_udp_server_open(data, server_psk, user_psk)
                reply = _muon_udp_server_seal(
                    user_psk, server_sid, counter[0], csid, dhost, dport, b'echo:' + payload, padding=b'ab')
                counter[0] += 1
                self.transport.sendto(reply, addr)

        loop = asyncio.get_running_loop()
        srv_transport, _ = await loop.create_datagram_endpoint(MockMuonUdpServer, local_addr=('127.0.0.1', 0))
        cfg['port'] = srv_transport.get_extra_info('sockname')[1]

        # Reserve an ephemeral port for the SOCKS5 adapter.
        import socket as std_socket
        with std_socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            socks_port = s.getsockname()[1]

        stopping = asyncio.Event()
        ready = asyncio.Event()
        totals = [0, 0]
        def usage(up, down):
            totals[0] += up
            totals[1] += down

        task = asyncio.create_task(serve_adapter(cfg, stopping, host='127.0.0.1', port=socks_port, ready=ready, usage=usage))
        await asyncio.wait_for(ready.wait(), 3)
        try:
            reader, writer = await asyncio.open_connection('127.0.0.1', socks_port)
            writer.write(b'\x05\x01\x00')
            await writer.drain()
            self.assertEqual(await reader.readexactly(2), b'\x05\x00')
            writer.write(b'\x05\x03\x00\x01\x00\x00\x00\x00\x00\x00')
            await writer.drain()
            hdr = await reader.readexactly(4)
            self.assertEqual(hdr, b'\x05\x00\x00\x01')
            relay_ip = str(std_socket.inet_ntoa(await reader.readexactly(4)))
            relay_port = struct.unpack('!H', await reader.readexactly(2))[0]

            received = asyncio.Queue()
            class ClientUdp(asyncio.DatagramProtocol):
                def datagram_received(self, data, addr):
                    received.put_nowait((data, addr))

            cli_transport, _ = await loop.create_datagram_endpoint(ClientUdp, local_addr=('127.0.0.1', 0))
            try:
                for host, port, msg in [('8.8.8.8', 53, b'dns-1'), ('example.com', 19302, b'stun-2')]:
                    cli_transport.sendto(build_socks5_udp_header(host, port, msg), (relay_ip, relay_port))
                    raw, _ = await asyncio.wait_for(received.get(), 3)
                    rhost, rport, rdata = parse_socks5_udp_header(raw)
                    self.assertEqual((rhost, rport, rdata), (host, port, b'echo:' + msg))
                self.assertGreater(totals[0], 0)
                self.assertGreater(totals[1], 0)
            finally:
                cli_transport.close()
                writer.close()
                await writer.wait_closed()
        finally:
            stopping.set()
            await asyncio.wait_for(task, 3)
            srv_transport.close()

if __name__=='__main__':unittest.main(verbosity=2)
