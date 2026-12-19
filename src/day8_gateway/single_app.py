"""User-side routing for the fixed macOS TUN capture service."""
import asyncio
import hashlib
import hmac
import ipaddress
import time

from . import catalog, config

PORT = 17890
CONTROLLER = 17891
HANDOFF = 17892
DNS_PORT = 17893


def link_key(key):
    return hmac.new(key, b'day8-macos-local-capture-v1', hashlib.sha256).hexdigest()


def routing(payload, key, adapter_port, udp=False):
    cfg = config.native(payload, PORT, adapter_port, CONTROLLER, udp=udp)
    # System TUN captures IPv6 traffic; allow IPv6 literal destinations (such as
    # mainland CDN servers selected directly by apps like WeChat) to dial out
    # while keeping dns.ipv6=False so domain lookups stay IPv4.
    cfg['ipv6'] = True
    # Own the single Fake-IP table in the user routing core so UDP handoff from
    # the root capture core preserves domain routing for non-443 ports (e.g. STUN).
    cfg['profile'] = {'store-fake-ip': True}
    cfg['dns'].update({'listen': f'127.0.0.1:{DNS_PORT}', 'fake-ip-range': '198.18.0.1/16'})
    # Use SNI/Host for policy without replacing an application's chosen CDN IP.
    cfg['sniffer']['override-destination'] = False
    cfg['log-level'] = 'info'
    cfg['rule-providers']['cn-networks'] = config.mainland_provider()
    cfg['listeners'] = [{'name': 'system-tun', 'type': 'shadowsocks',
                         'listen': '127.0.0.1', 'port': HANDOFF, 'udp': bool(udp),
                         'cipher': 'aes-128-gcm', 'password': link_key(key)}]
    return cfg


class Uplink:
    """Scope only the Muon transport to the physical uplink to avoid TUN recursion."""
    def __init__(self):
        self.index = None
        self.until = 0
        self.lock = asyncio.Lock()

    async def _resolve_index(self, host):
        ipaddress.ip_address(host)  # Do not send bootstrap DNS through this same tunnel.
        async with self.lock:
            if not self.index or time.monotonic() >= self.until:
                self.index = await asyncio.to_thread(catalog.uplink_index)
                self.until = time.monotonic() + 3
            index = self.index
        if not index:
            raise OSError('Physical uplink unavailable.')
        return index

    async def __call__(self, host, port):
        return await catalog.dial_probe(host, port, await self._resolve_index(host))

    async def open_udp(self, host, port, protocol_factory):
        return await catalog.dial_udp(host, port, await self._resolve_index(host), protocol_factory)
