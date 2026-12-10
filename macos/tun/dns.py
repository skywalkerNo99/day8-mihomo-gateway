"""Route the active network service's DNS into TUN; restore it on rollback."""
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

BASE = Path('/Library/PrivilegedHelperTools/io.day8gateway.tun')
DNS = ['198.18.0.2']


def command(*args):
    return subprocess.check_output(list(args), text=True)


def active_service(nwi, order):
    interfaces = re.findall(r'^\s*((?:en|bridge|pdp_ip)[0-9]+) : flags', nwi, re.MULTILINE)
    services = {}
    service = None
    for line in order.splitlines():
        match = re.match(r'^\(\d+\) (.+)$', line)
        if match:
            service = match[1]
        device = re.search(r'Device: ([^,)]+)', line)
        if device and service and not service.startswith('*'):
            services[device[1]] = service
    for interface in interfaces:
        if interface in services:
            return services[interface]
    raise RuntimeError('Active network service unavailable.')


def addresses(text):
    if "aren't any DNS Servers set" in text:
        return []
    rows = text.strip().splitlines()
    if not rows:
        raise ValueError('DNS settings unavailable.')
    for row in rows:
        ipaddress.ip_address(row.split('%')[0])
    return rows


def save(path, state):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def configure(action, base=BASE):
    state_file = base / 'dns-previous.json'
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    if action == 'apply':
        service = active_service(command('/usr/sbin/scutil', '--nwi'),
                                 command('/usr/sbin/networksetup', '-listnetworkserviceorder'))
        current = addresses(command('/usr/sbin/networksetup', '-getdnsservers', service))
        if service not in state:
            if current == DNS:
                raise RuntimeError('TUN DNS exists without a recovery record.')
            state[service] = current
            save(state_file, state)  # Persist recovery before changing DNS.
        if current != DNS:
            command('/usr/sbin/networksetup', '-setdnsservers', service, *DNS)
    elif action == 'restore':
        for service, previous in state.items():
            command('/usr/sbin/networksetup', '-setdnsservers', service, *(previous or ['Empty']))
        state_file.unlink(missing_ok=True)
    else:
        raise ValueError('Unknown DNS operation.')
    command('/usr/bin/dscacheutil', '-flushcache')
    command('/usr/bin/killall', '-HUP', 'mDNSResponder')


if __name__ == '__main__':
    if os.geteuid() != 0 or sys.argv[1:] not in (['apply'], ['restore']):
        sys.exit('Administrator DNS operation required.')
    try:
        configure(sys.argv[1])
    except Exception:
        sys.exit('DNS operation failed; recovery settings retained.')
