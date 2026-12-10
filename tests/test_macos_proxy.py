import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / 'macos/tun'
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ASSETS / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
dns = load('gateway_dns', 'dns.py')
with patch.dict(sys.modules, {'dns': dns}):
    proxy = load('gateway_proxy', 'proxy.py')


class ProxyRecoveryTests(unittest.TestCase):
    def test_cutover_and_second_apply_keep_original_recovery_state(self):
        original = {'enabled': True, 'server': '127.0.0.1', 'port': '7891'}
        with tempfile.TemporaryDirectory() as folder, patch.object(proxy, 'active_service', return_value='Wi-Fi'), \
                patch.object(proxy, 'command', return_value=''), patch.object(proxy, 'settings', return_value=original), \
                patch.object(proxy, 'apply') as apply:
            base = Path(folder)
            proxy.configure('apply', base)
            state = json.loads((base / 'proxy-previous.json').read_text())
            self.assertEqual(state, {'Wi-Fi': {kind: original for kind in proxy.KINDS}})
            with patch.object(proxy, 'settings', return_value={'enabled': True, 'server': '127.0.0.1', 'port': '7890'}):
                proxy.configure('apply', base)
            self.assertEqual(json.loads((base / 'proxy-previous.json').read_text()), state)
            proxy.configure('restore', base)
            self.assertEqual([call.args[2] for call in apply.call_args_list[-3:]], [original] * 3)
            self.assertFalse((base / 'proxy-previous.json').exists())

    def test_partial_failure_restores_preoperation_state(self):
        original = {'enabled': True, 'server': '127.0.0.1', 'port': '7891'}
        with tempfile.TemporaryDirectory() as folder, patch.object(proxy, 'active_service', return_value='Wi-Fi'), \
                patch.object(proxy, 'command', return_value=''), patch.object(proxy, 'settings', return_value=original), \
                patch.object(proxy, 'apply', side_effect=[None, OSError('failure'), None, None, None]) as apply:
            with self.assertRaises(OSError): proxy.configure('apply', Path(folder))
            self.assertEqual([call.args[2] for call in apply.call_args_list[-3:]], [original] * 3)
            self.assertTrue((Path(folder) / 'proxy-previous.json').exists())

    def test_unrelated_and_authenticated_proxies_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(proxy, 'active_service', return_value='Wi-Fi'), \
                patch.object(proxy, 'command', return_value=''), patch.object(proxy, 'settings', return_value={
                    'enabled': True, 'server': '192.0.2.10', 'port': '8080'}), patch.object(proxy, 'apply') as apply:
            with self.assertRaises(RuntimeError): proxy.configure('apply', Path(folder))
            apply.assert_not_called()
        with patch.object(proxy, 'command', return_value='Enabled: Yes\nServer: 127.0.0.1\nPort: 7891\nAuthenticated Proxy Enabled: 1'):
            with self.assertRaises(RuntimeError): proxy.settings('Wi-Fi', 'web')
