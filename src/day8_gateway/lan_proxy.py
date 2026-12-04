"""Opt-in LAN access to the existing macOS routing core; no upstream secrets."""
import ipaddress
import json
import os
import subprocess
from collections import Counter

PRIVATE = tuple(ipaddress.ip_network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def network(value):
    if not isinstance(value, str):
        raise ValueError('Specify one private IPv4 LAN subnet.')
    subnet = ipaddress.ip_network(value)
    if (subnet.version != 4 or subnet.prefixlen < 16
            or not any(subnet.subnet_of(parent) for parent in PRIVATE)):
        raise ValueError('LAN access requires a private IPv4 subnet with prefix /16 or narrower.')
    return str(subnet)


def load(path):
    if not path.is_file():
        return None
    return network(json.loads(path.read_text())['network'])


def fields(value):
    return {'allow-lan': value is not None,
            'bind-address': '0.0.0.0' if value is not None else '127.0.0.1',
            'lan-allowed-ips': ['127.0.0.0/8'] + ([network(value)] if value is not None else []),
            'lan-disallowed-ips': []}


def save(path, value):
    if value is None:
        path.unlink(missing_ok=True)
        return
    data = json.dumps({'network': network(value)}).encode()
    temporary = path.with_suffix('.tmp')
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def status(cfg):
    return {'ok': True, 'enabled': cfg['allow-lan'], 'port': cfg['mixed-port'],
            'allowedNetworks': cfg.get('lan-allowed-ips', ['127.0.0.0/8'])}


def clients(port, networks):
    """Count established peers on the mixed listener. None means inspection failed."""
    try:
        listing = subprocess.check_output(
            ['/usr/sbin/lsof', '-nP', '-a', '-c', 'mihomo', f'-iTCP:{port}',
             '-sTCP:LISTEN,ESTABLISHED', '-Fn'], text=True, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    sockets = [line[1:] for line in listing.splitlines() if line.startswith('n')]
    if f'*:{port}' not in sockets and f'0.0.0.0:{port}' not in sockets:
        return None
    allowed = [ipaddress.ip_network(value) for value in networks]
    counts = Counter()
    for entry in sockets:
        local, arrow, peer = entry.partition('->')
        address, _, local_port = local.rpartition(':')
        if not arrow or local_port != str(port):
            continue
        try:
            source = ipaddress.ip_address(peer.rpartition(':')[0].strip('[]'))
            target = ipaddress.ip_address(address.strip('[]'))
        except ValueError:
            continue
        if isinstance(source, ipaddress.IPv6Address):
            source = source.ipv4_mapped
        if isinstance(target, ipaddress.IPv6Address):
            target = target.ipv4_mapped
        if source and source != target and not source.is_loopback and any(source in subnet for subnet in allowed):
            counts[source] += 1
    return [{'ip': str(ip), 'connections': counts[ip]} for ip in sorted(counts)]
