from pathlib import Path
import tempfile
import unittest

from day8_gateway.traffic import Ledger
from day8_gateway.traffic_alerts import AlertEngine, DEFAULT_RULES, MAX_EVENTS, MB, validate_rule


class TrafficAlertValidationTests(unittest.TestCase):
    def test_validate_rule_accepts_valid_and_rejects_invalid(self):
        base = {
            'name': '测试上传规则',
            'enabled': True,
            'window': '1h',
            'direction': 'upload',
            'route': 'Residual-egress',
            'targetMode': 'per_target',
            'targetPattern': '198.51.100.0/24',
            'warnBytes': 10 * MB,
            'critBytes': 20 * MB,
            'cooldownMinutes': 30,
        }
        valid = validate_rule(base)
        self.assertFalse(valid['builtin'])
        self.assertTrue(valid['id'].startswith('custom-'))

        invalid_cases = [
            {**base, 'name': ''},
            {**base, 'window': '6h'},
            {**base, 'direction': 'packets'},
            {**base, 'route': 'DIRECT'},
            {**base, 'targetMode': 'group'},
            {**base, 'targetPattern': 'not-a-cidr/99'},
            {**base, 'warnBytes': MB - 1},
            {**base, 'critBytes': 5 * MB},
            {**base, 'cooldownMinutes': 0},
            {**base, 'cooldownMinutes': 1441},
        ]
        for case in invalid_cases:
            with self.assertRaises(ValueError, msg=f'Should reject {case}'):
                validate_rule(case)


class AlertEngineTests(unittest.TestCase):
    def _make_env(self, temp, hidden=None):
        state_dir = Path(temp) / 'state'
        state_dir.mkdir(parents=True, exist_ok=True)
        ledger_path = state_dir / 'traffic.sqlite3'
        ledger = Ledger(ledger_path)
        engine = AlertEngine(
            ledger_path,
            state_dir,
            flush_ledger=ledger.flush,
            hidden_upstreams=set(hidden or ()),
        )
        return ledger, engine, state_dir

    def test_initializes_defaults_with_private_permissions_and_persists(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger, engine, state_dir = self._make_env(temp)
            try:
                self.assertEqual(len(engine.rules), len(DEFAULT_RULES))
                self.assertEqual((state_dir / 'traffic-alerts.json').stat().st_mode & 0o777, 0o600)
                self.assertEqual((state_dir / 'traffic-alerts.sqlite3').stat().st_mode & 0o777, 0o600)
                saved = engine.save_rules({
                    'op': 'upsert',
                    'rule': {
                        'name': '自定义规则',
                        'enabled': True,
                        'window': '1h',
                        'direction': 'download',
                        'route': 'Day8-native',
                        'targetMode': 'aggregate',
                        'targetPattern': '*.example',
                        'warnBytes': 50 * MB,
                        'critBytes': 100 * MB,
                        'cooldownMinutes': 15,
                    },
                })
                custom_id = next(r['id'] for r in saved['trafficAlerts']['rules'] if not r['builtin'])
            finally:
                engine.close()
                ledger.close()

            reopened = AlertEngine(state_dir / 'traffic.sqlite3', state_dir)
            try:
                ids = {r['id'] for r in reopened.rules}
                self.assertIn(custom_id, ids)
                self.assertEqual(len(reopened.rules), len(DEFAULT_RULES) + 1)
            finally:
                reopened.close()

    def test_aggregate_per_target_upgrade_dedup_and_hidden_upstreams(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger, engine, _ = self._make_env(temp, hidden={'192.0.2.99'})
            now = 200 * 3600 + 600
            prev_h = 199 * 3600
            cur_h = 200 * 3600
            try:
                # Transport total crosses warning (200 MB) but below critical (500 MB)
                ledger.record(cur_h, 'transport', '', '', '', 220 * MB, 0)
                # Hidden upstream should never be surfaced as culprit or trigger per-target rule
                ledger.record(cur_h, 'Residual-egress', 'mac-tun', '', '192.0.2.99', 400 * MB, 0)
                # Real culprit triggers residual 1h aggregate warning (150 MB) and per-target warning (100 MB)
                ledger.record(cur_h, 'Residual-egress', 'mac-tun', '', 'api.openai.com', 160 * MB, 0)
                # Previous hour triggers backfill evaluation
                ledger.record(prev_h, 'transport', '', '', '', 210 * MB, 0)

                fired = engine.evaluate(now)
                self.assertTrue(fired)
                targets = {e['topTarget'] for e in fired}
                self.assertNotIn('192.0.2.99', targets)
                self.assertIn('api.openai.com', targets)

                # Repeating evaluation at the same level should not duplicate 1h events
                self.assertEqual(engine.evaluate(now + 30), [])

                # Crossing critical threshold in the same hour upgrades existing rule
                ledger.record(cur_h, 'Residual-egress', 'mac-tun', '', 'api.openai.com', 260 * MB, 0)
                upgraded = engine.evaluate(now + 60)
                upgraded_keys = {(e['ruleId'], e['level']) for e in upgraded}
                self.assertIn(('builtin-residual-1h-upload', 'critical'), upgraded_keys)
                self.assertIn(('builtin-target-1h-upload', 'critical'), upgraded_keys)
                self.assertEqual(engine.evaluate(now + 90), [])
            finally:
                engine.close()
                ledger.close()

    def test_24h_cooldown_and_pattern_matching_and_mute_actions(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger, engine, _ = self._make_env(temp)
            now = 300 * 3600 + 30
            try:
                engine.save_rules({
                    'op': 'replace-all',
                    'rules': [
                        {
                            'id': 'custom-cidr',
                            'name': 'CIDR 上传监控',
                            'enabled': True,
                            'window': '1h',
                            'direction': 'upload',
                            'route': 'all',
                            'targetMode': 'per_target',
                            'targetPattern': '198.51.100.0/24',
                            'warnBytes': 10 * MB,
                            'critBytes': 50 * MB,
                            'cooldownMinutes': 60,
                        },
                        {
                            'id': 'builtin-total-24h-upload',
                            'name': '24 小时滚动上传配额预警',
                            'enabled': True,
                            'window': '24h',
                            'direction': 'upload',
                            'route': 'all',
                            'targetMode': 'aggregate',
                            'targetPattern': '',
                            'warnBytes': 100 * MB,
                            'critBytes': 500 * MB,
                            'cooldownMinutes': 120,
                        },
                    ],
                }, now=now)
                ledger.record(300 * 3600, 'Day8-native', 'mac-tun', '', '198.51.100.42', 15 * MB, 0)
                ledger.record(300 * 3600, 'Day8-native', 'mac-tun', '', '203.0.113.5', 90 * MB, 0)
                ledger.record(290 * 3600, 'transport', '', '', '', 120 * MB, 0)
                fired = engine.evaluate(now)
                by_rule = {e['ruleId']: e for e in fired}
                self.assertIn('custom-cidr', by_rule)
                self.assertEqual(by_rule['custom-cidr']['topTarget'], '198.51.100.42')
                self.assertIn('builtin-total-24h-upload', by_rule)

                # Within cooldown, 24h warning should not re-fire
                self.assertEqual(engine.evaluate(now + 60), [])
                # After cooldown expires, 24h warning can fire again
                refired = engine.evaluate(now + 121 * 60)
                self.assertIn('builtin-total-24h-upload', {e['ruleId'] for e in refired})

                # Mute specific rule and confirm remaining unread ack
                st = engine.apply_action({'action': 'mute', 'ruleId': 'custom-cidr', 'minutes': 60}, now=now)
                self.assertIn('custom-cidr', st['trafficAlerts']['ruleMutedUntil'])
                st = engine.apply_action({'action': 'mute', 'minutes': 60}, now=now)
                self.assertIsNotNone(st['trafficAlerts']['mutedUntil'])
                self.assertEqual(st['trafficAlerts']['unreadCount'], 0)

                # New event while globally muted is persisted with status='muted'
                ledger.record(301 * 3600, 'Day8-native', 'mac-tun', '', '198.51.100.42', 20 * MB, 0)
                muted_fired = engine.evaluate(301 * 3600 + 10)
                self.assertTrue(any(e['status'] == 'muted' for e in muted_fired))

                # Unmute clears global and per-rule mute
                st = engine.apply_action({'action': 'unmute'}, now=301 * 3600 + 20)
                self.assertIsNone(st['trafficAlerts']['mutedUntil'])
                self.assertEqual(st['trafficAlerts']['ruleMutedUntil'], {})

                # Ack single event and ack-all
                ledger.record(302 * 3600, 'Day8-native', 'mac-tun', '', '198.51.100.42', 20 * MB, 0)
                ev = engine.evaluate(302 * 3600 + 10)[0]
                st = engine.apply_action({'action': 'ack', 'eventId': ev['id']}, now=302 * 3600 + 20)
                matched = next(e for e in st['trafficAlerts']['events'] if e['id'] == ev['id'])
                self.assertEqual(matched['status'], 'ack')
                st = engine.apply_action({'action': 'ack-all'}, now=302 * 3600 + 30)
                self.assertEqual(st['trafficAlerts']['unreadCount'], 0)
            finally:
                engine.close()
                ledger.close()

    def test_rule_management_protects_builtins_and_prunes_events(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger, engine, _ = self._make_env(temp)
            now = 400 * 3600 + 10
            try:
                with self.assertRaises(ValueError):
                    engine.save_rules({'op': 'delete', 'id': DEFAULT_RULES[0]['id']}, now=now)

                # Modify builtin rule then reset defaults while keeping custom rule
                mod = {**DEFAULT_RULES[0], 'warnBytes': 99 * MB}
                engine.save_rules({'op': 'upsert', 'rule': mod}, now=now)
                engine.save_rules({
                    'op': 'upsert',
                    'rule': {
                        'id': 'custom-keep',
                        'name': '保留的自定义规则',
                        'enabled': False,
                        'window': '1h',
                        'direction': 'upload',
                        'route': 'all',
                        'targetMode': 'aggregate',
                        'targetPattern': '',
                        'warnBytes': 5 * MB,
                        'critBytes': 10 * MB,
                        'cooldownMinutes': 10,
                    },
                }, now=now)
                st = engine.save_rules({'op': 'reset-defaults'}, now=now)
                rules_by_id = {r['id']: r for r in st['trafficAlerts']['rules']}
                self.assertEqual(rules_by_id[DEFAULT_RULES[0]['id']]['warnBytes'], DEFAULT_RULES[0]['warnBytes'])
                self.assertIn('custom-keep', rules_by_id)

                st = engine.save_rules({'op': 'delete', 'id': 'custom-keep'}, now=now)
                self.assertNotIn('custom-keep', {r['id'] for r in st['trafficAlerts']['rules']})

                # Verify pruning caps stored events at MAX_EVENTS
                with engine.db:
                    engine.db.executemany(
                        """
                        INSERT INTO alert_events (
                            created_at, rule_id, rule_name, level, window, bucket_hour,
                            actual_bytes, threshold_bytes, route, top_target, top_bytes, culprits_json, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (now - i, 'r', 'n', 'warning', '1h', 400, 10, 5, 'all', 'a.test', 10, '[]', 'ack')
                            for i in range(MAX_EVENTS + 40)
                        ],
                    )
                engine._prune(now)
                count = engine.db.execute('SELECT COUNT(*) FROM alert_events').fetchone()[0]
                self.assertEqual(count, MAX_EVENTS)
            finally:
                engine.close()
                ledger.close()
