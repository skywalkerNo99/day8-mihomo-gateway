import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('tun_dns', Path(__file__).resolve().parents[1] / 'macos/tun/dns.py')
dns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dns)

NWI = '  en0 : flags : 0x5 (IPv4,DNS)\n  utun63 : flags : 0x1 (IPv4)'
ORDER = '(1) *Disabled\n(Hardware Port: Ethernet, Device: en9)\n(2) Wi-Fi\n(Hardware Port: Wi-Fi, Device: en0)'


class DNSRecoveryTests(unittest.TestCase):
    def test_only_active_physical_service_is_selected(self):
        self.assertEqual(dns.active_service(NWI, ORDER), 'Wi-Fi')
        with self.assertRaises(RuntimeError):
            dns.active_service('  utun63 : flags : 1', ORDER)

    def exercise_recovery(self, original):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            current = list(original)
            def command(*args):
                nonlocal current
                if args[-1] == '--nwi': return NWI
                if args[-1] == '-listnetworkserviceorder': return ORDER
                if '-getdnsservers' in args:
                    return '\n'.join(current) if current else "There aren't any DNS Servers set on Wi-Fi."
                if '-setdnsservers' in args:
                    # Even an interrupted change must have a durable restore record.
                    self.assertEqual(json.loads((base / 'dns-previous.json').read_text()), {'Wi-Fi': original})
                    current = [] if args[-1] == 'Empty' else [args[-1]]
                return ''
            with patch.object(dns, 'command', side_effect=command):
                dns.configure('apply', base)
                self.assertEqual(current, dns.DNS)
                dns.configure('apply', base)  # Restart preserves original settings.
                dns.configure('restore', base)
                self.assertEqual(current, original)
                self.assertFalse((base / 'dns-previous.json').exists())

    def test_restarts_then_rollback_restore_dhcp_and_manual_dns(self):
        for original in ([], ['192.0.2.53']):
            with self.subTest(original=original): self.exercise_recovery(original)

    def test_failed_change_retains_recovery_record(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            def command(*args):
                if args[-1] == '--nwi': return NWI
                if args[-1] == '-listnetworkserviceorder': return ORDER
                if '-getdnsservers' in args: return '192.0.2.53'
                if '-setdnsservers' in args: raise OSError('injected failure')
                return ''
            with patch.object(dns, 'command', side_effect=command), self.assertRaises(OSError):
                dns.configure('apply', base)
            self.assertEqual(json.loads((base / 'dns-previous.json').read_text()), {'Wi-Fi': ['192.0.2.53']})
