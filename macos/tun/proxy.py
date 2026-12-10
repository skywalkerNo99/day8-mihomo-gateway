"""Explicit legacy proxy cutover with durable recovery; never stores passwords."""
import json
import os
from pathlib import Path
import subprocess
import sys

from dns import BASE, active_service, command, save

KINDS = {'web': 'webproxy', 'secureweb': 'securewebproxy', 'socksfirewall': 'socksfirewallproxy'}


def settings(service, kind):
    fields = dict(line.split(': ', 1) for line in command(
        '/usr/sbin/networksetup', '-get' + KINDS[kind], service).splitlines() if ': ' in line)
    if fields.get('Authenticated Proxy Enabled', '0') != '0':
        raise RuntimeError('Authenticated system proxies require manual recovery.')
    return {'enabled': fields['Enabled'] == 'Yes', 'server': fields['Server'], 'port': fields['Port']}


def apply(service, kind, value):
    if value['server'] and value['port'] != '0':
        command('/usr/sbin/networksetup', '-set' + KINDS[kind], service, value['server'], value['port'])
    command('/usr/sbin/networksetup', '-set' + KINDS[kind] + 'state', service,
            'on' if value['enabled'] else 'off')


def configure(action, base=BASE):
    path = base / 'proxy-previous.json'
    state = json.loads(path.read_text()) if path.exists() else {}
    if action == 'restore':
        for service, kinds in state.items():
            for kind, value in kinds.items(): apply(service, kind, value)
        path.unlink(missing_ok=True)
        return
    if action != 'apply': raise ValueError('Unknown proxy operation.')
    service = active_service(command('/usr/sbin/scutil', '--nwi'),
                             command('/usr/sbin/networksetup', '-listnetworkserviceorder'))
    current = {kind: settings(service, kind) for kind in KINDS}
    for value in current.values():
        if value['enabled'] and (value['server'] not in ('127.0.0.1', 'localhost', '::1')
                                 or value['port'] not in ('7890', '7891')):
            raise RuntimeError('Unrelated system proxy is active.')
    if service not in state:
        state[service] = current
        save(path, state)
    try:
        for kind in KINDS:
            apply(service, kind, {'enabled': True, 'server': '127.0.0.1', 'port': '7890'})
    except BaseException:
        for kind, value in current.items(): apply(service, kind, value)
        raise


if __name__ == '__main__':
    if os.geteuid() != 0 or sys.argv[1:] not in (['apply'], ['restore']):
        sys.exit('Administrator proxy operation required.')
    try:
        configure(sys.argv[1])
    except Exception:
        sys.exit('System proxy operation failed; recovery settings retained.')
