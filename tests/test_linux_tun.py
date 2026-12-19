import unittest
from unittest.mock import patch, Mock
from day8_gateway import cli, config, linux_tun, single_app
from test_vault_config import fixture


class LinuxContainerTunTests(unittest.TestCase):
    def test_direct_mode_retains_tun_udp_guard_and_replaces_vpn_dns(self):
        cfg = config.native(fixture(), port=7890, tun=True)
        linux_tun.configure(cfg)
        direct = config.direct_only(cfg, physical=False)
        self.assertEqual(direct['rules'][-3:], ['NETWORK,UDP,REJECT', 'MATCH,DIRECT', 'MATCH,REJECT'])
        self.assertIn('IP-CIDR,10.0.0.0/8,DIRECT,no-resolve', direct['rules'])
        self.assertEqual(direct['dns']['listen'], '127.0.0.1:1053')
        self.assertNotIn('Day8-native', str(direct['dns']))
        self.assertEqual(cfg['rules'][-2], 'MATCH,Day8-native')

    def test_mac_direct_mode_requires_a_physical_interface(self):
        cfg = single_app.routing(fixture(), bytes(32), 17899)
        blocked = config.direct_only(cfg, physical=True)
        self.assertEqual(blocked['rules'], ['NETWORK,UDP,REJECT', 'MATCH,REJECT'])
        self.assertEqual(blocked['dns']['nameserver'], ['rcode://server_failure'])
        cfg['proxies'].append({'name': 'Physical-direct', 'interface-name': 'en0'})
        direct = config.direct_only(cfg, physical=True)
        self.assertIn('MATCH,Physical-direct', direct['rules'])
        self.assertTrue(direct['dns']['nameserver'][0].endswith('#Physical-direct'))
        self.assertEqual(direct['listeners'], cfg['listeners'])

    def test_container_entrypoint_unlocks_and_starts_the_complete_tun_stack(self):
        with patch.object(cli.sys, 'argv', ['gateway', 'run-container-tun']), \
             patch.object(cli.os, 'geteuid', return_value=0), \
             patch.object(cli.Path, 'is_file', return_value=True), \
             patch.object(cli.container_key, 'unlock', return_value=fixture()), \
             patch.object(cli.container_key, 'read_key', return_value=bytes(range(32))), \
             patch.object(cli.node_updates, 'load_saved'), \
             patch.object(linux_tun, 'prepare') as prepare, \
             patch.object(cli.runtime, 'start') as start:
            self.assertEqual(cli.main(), 0)
        prepare.assert_called_once()
        payload, cfg, args, detached = start.call_args.args
        self.assertFalse(detached)
        self.assertEqual(cfg['mixed-port'], 7890)
        self.assertTrue(cfg['tun']['enable'])
        self.assertEqual(cfg['dns']['listen'], '127.0.0.1:1053')
        self.assertTrue(args.auto_unlock)
        self.assertTrue(args.connection_logs)

    def test_shared_namespace_has_dns_listener_and_fixed_two_hop_policy(self):
        cfg = config.native(fixture(), port=7890, tun=True)
        linux_tun.configure(cfg)
        self.assertEqual(cfg['dns']['listen'], '127.0.0.1:1053')
        self.assertEqual(cfg['tun']['device'], 'day8tun0')
        self.assertEqual(cfg['rules'][-2:], ['MATCH,Day8-native', 'MATCH,REJECT'])
        self.assertEqual(cfg['proxies'][1]['dialer-proxy'], 'Day8-native')
        self.assertIn('NETWORK,UDP,REJECT', cfg['rules'])
        self.assertIn(config.bootstrap(fixture()), cfg['rules'])
        self.assertTrue(cfg['rule-providers']['cn-networks']['payload'])
        domain = cfg['rules'].index('DOMAIN-SUFFIX,cn,DIRECT')
        subnet = cfg['rules'].index('RULE-SET,cn-networks,DIRECT')
        self.assertLess(cfg['rules'].index('NETWORK,UDP,REJECT'), domain)
        for name in ('residential-domains', 'apple-ips', 'google-rtc-ips'):
            suffix = ',no-resolve' if name != 'residential-domains' else ''
            self.assertLess(cfg['rules'].index(f'RULE-SET,{name},REJECT{suffix}'), domain)
        self.assertLess(domain, subnet)
        self.assertLess(subnet, len(cfg['rules']) - 2)

    def test_kernel_guard_rejects_public_udp_without_flushing_other_rules(self):
        with patch.object(linux_tun.sys, 'platform', 'linux'), \
             patch.object(linux_tun.os, 'geteuid', return_value=0), \
             patch.object(linux_tun.Path, 'is_file', return_value=True), \
             patch.object(linux_tun.Path, 'is_char_device', return_value=True), \
             patch.object(linux_tun.Path, 'read_text', return_value='1\n'), \
             patch.object(linux_tun.subprocess, 'run', return_value=Mock(returncode=0)) as run:
            linux_tun.prepare()
        restore = next(call for call in run.call_args_list if call.args[0][0] == 'iptables-restore')
        self.assertIn('--noflush', restore.args[0])
        self.assertIn('-A DAY8_UDP -j REJECT --reject-with icmp-port-unreachable', restore.kwargs['input'])
        self.assertNotIn('-F OUTPUT', restore.kwargs['input'])
        calls = [c.args[0] for c in run.call_args_list]
        self.assertTrue(any('REDIRECT' in c and '1053' in c and 'tcp' in c for c in calls))
        self.assertTrue(any('REDIRECT' in c and '1053' in c and 'udp' in c for c in calls))

    def test_container_mode_refuses_other_platforms_without_changing_network(self):
        with patch.object(linux_tun.sys, 'platform', 'darwin'), patch.object(linux_tun.subprocess, 'run') as run:
            with self.assertRaises(RuntimeError):
                linux_tun.prepare()
        run.assert_not_called()

    def test_udp_mode_enables_two_hop_udp_and_updates_both_bootstrap_rules(self):
        base = fixture()
        cfg = config.native(base, port=7890, tun=True, udp=True)
        linux_tun.configure(cfg)
        self.assertTrue(all(p['udp'] for p in cfg['proxies']))
        self.assertNotIn('NETWORK,UDP,REJECT', cfg['rules'])
        self.assertIn('AND,((NETWORK,UDP),(DST-PORT,443)),REJECT', cfg['rules'])
        self.assertIn(config.bootstrap(base, 'TCP'), cfg['rules'])
        self.assertIn(config.bootstrap(base, 'UDP'), cfg['rules'])
        self.assertEqual(cfg['rules'][-2:], ['MATCH,Day8-native', 'MATCH,REJECT'])

        new_node = {**base['day8'], 'server': '198.51.100.42', 'port': 8443}
        updated, staged = config.node_update(cfg, base, new_node)
        for net in ('TCP', 'UDP'):
            old_rule = config.bootstrap(base, net)
            new_rule = config.bootstrap({**base, 'day8': new_node}, net)
            self.assertIn(old_rule, staged['rules'])
            self.assertIn(new_rule, staged['rules'])
            self.assertNotIn(old_rule, updated['rules'])
            self.assertIn(new_rule, updated['rules'])

        direct = config.direct_only(cfg, physical=False)
        self.assertEqual(direct['rules'][-2:], ['MATCH,DIRECT', 'MATCH,REJECT'])

    def test_kernel_guard_in_udp_mode_allows_only_tun_and_day8_server_udp(self):
        with patch.object(linux_tun.sys, 'platform', 'linux'), \
             patch.object(linux_tun.os, 'geteuid', return_value=0), \
             patch.object(linux_tun.Path, 'is_file', return_value=True), \
             patch.object(linux_tun.Path, 'is_char_device', return_value=True), \
             patch.object(linux_tun.Path, 'read_text', return_value='1\n'), \
             patch.object(linux_tun.subprocess, 'run', return_value=Mock(returncode=0)) as run:
            linux_tun.prepare(day8_udp=[('192.0.2.10', 443)])
        restore = next(call for call in run.call_args_list if call.args[0][0] == 'iptables-restore')
        body = restore.kwargs['input']
        self.assertIn('-A DAY8_UDP -o day8tun0 -j RETURN', body)
        self.assertIn('-A DAY8_UDP -d 192.0.2.10/32 -p udp --dport 443 -j RETURN', body)
        self.assertIn('-A DAY8_UDP -j REJECT --reject-with icmp-port-unreachable', body)

    def test_container_tun_cli_passes_udp_flag_and_day8_allowlist(self):
        base = fixture()
        with patch.object(cli.sys, 'argv', ['gateway', 'run-container-tun', '--udp']), \
             patch.object(cli.os, 'geteuid', return_value=0), \
             patch.object(cli.Path, 'is_file', return_value=True), \
             patch.object(cli.container_key, 'unlock', return_value=base), \
             patch.object(cli.container_key, 'read_key', return_value=bytes(range(32))), \
             patch.object(cli.node_updates, 'load_saved'), \
             patch.object(linux_tun, 'prepare') as prepare, \
             patch.object(cli.runtime, 'start') as start:
            self.assertEqual(cli.main(), 0)
        prepare.assert_called_once_with(day8_udp=[(base['day8']['server'], base['day8']['port'])])
        _, cfg, _, _ = start.call_args.args
        self.assertTrue(all(p['udp'] for p in cfg['proxies']))
        self.assertNotIn('NETWORK,UDP,REJECT', cfg['rules'])
        self.assertIn('AND,((NETWORK,UDP),(DST-PORT,443)),REJECT', cfg['rules'])

    def test_single_app_routing_udp_flag_enables_handoff_listener_udp(self):
        cfg = single_app.routing(fixture(), bytes(32), 17899, udp=True)
        self.assertTrue(cfg['listeners'][0]['udp'])
        self.assertTrue(all(p['udp'] for p in cfg['proxies']))
