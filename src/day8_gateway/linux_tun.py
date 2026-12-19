"""DNS interception and a public-UDP guard in a dedicated Linux container namespace."""
import ipaddress
import os
from pathlib import Path
import socket
import subprocess
import sys

from . import config

TUN_DEVICE = 'day8tun0'


def configure(cfg):
    cfg['tun'].update(enable=True, device=TUN_DEVICE, mtu=1350)
    cfg['dns']['listen'] = '127.0.0.1:1053'
    cfg['rule-providers']['cn-networks'] = config.mainland_provider()
    cfg['rules'][-2:-2] = config.mainland_rules('DIRECT')


def execute(command, **kwargs):
    result = subprocess.run(command, capture_output=True, text=True, **kwargs)
    if result.returncode:
        raise RuntimeError('Container firewall setup failed.')


def ensure_rule(table, rule):
    command = ['iptables', '-w', '5', '-t', table]
    result = subprocess.run(command + ['-C', 'OUTPUT'] + rule, capture_output=True)
    if result.returncode:
        execute(command + ['-I', 'OUTPUT', '1'] + rule)


def resolve_udp_allow(day8):
    """Return validated (ipv4, port) endpoints allowed to leave the uplink for Muon UDP."""
    port = day8['port']
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Invalid Day8 UDP port.')
    host = day8['server']
    try:
        ip = ipaddress.ip_address(host)
        if ip.version != 4:
            raise ValueError('Linux container TUN disables IPv6; Day8 UDP server must be IPv4.')
        return [(str(ip), port)]
    except ValueError:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
        ips = sorted({info[4][0] for info in infos})
        if not ips:
            raise ValueError('Could not resolve IPv4 address for Day8 UDP server.')
        return [(ip, port) for ip in ips]


def prepare(day8_udp=None):
    if sys.platform != 'linux' or os.geteuid() != 0 or not Path('/.dockerenv').is_file():
        raise RuntimeError('Container TUN requires a dedicated root Docker container on Linux.')
    if not Path('/dev/net/tun').is_char_device():
        raise RuntimeError('Container TUN device is missing.')
    if Path('/proc/sys/net/ipv6/conf/all/disable_ipv6').read_text().strip() != '1':
        raise RuntimeError('Disable IPv6 in this container namespace before starting container TUN.')

    # Restore only our chain atomically. Keep Docker's DNS and unrelated firewall rules.
    rules = ['*filter', ':DAY8_UDP - [0:0]', '-F DAY8_UDP', '-A DAY8_UDP -o lo -j RETURN']
    local = [net for net in config.LOCAL_NETS if ':' not in net]
    for subnet in [*local, '224.0.0.0/4', '255.255.255.255/32']:
        rules.append(f'-A DAY8_UDP -d {subnet} -j RETURN')
    if day8_udp:
        # Allow app UDP into the Mihomo TUN device and encrypted Muon UDP only to the Day8 server.
        rules.append(f'-A DAY8_UDP -o {TUN_DEVICE} -j RETURN')
        for host, port in day8_udp:
            ip = ipaddress.IPv4Address(host)
            rules.append(f'-A DAY8_UDP -d {ip}/32 -p udp --dport {int(port)} -j RETURN')
    rules.extend(['-A DAY8_UDP -j REJECT --reject-with icmp-port-unreachable', 'COMMIT', ''])
    execute(['iptables-restore', '-w', '5', '--noflush'], input='\n'.join(rules))
    ensure_rule('filter', ['-p', 'udp', '-j', 'DAY8_UDP'])
    for protocol in ('udp', 'tcp'):
        ensure_rule('nat', ['-p', protocol, '--dport', '53', '-j', 'REDIRECT', '--to-ports', '1053'])
