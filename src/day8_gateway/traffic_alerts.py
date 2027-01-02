"""Background traffic alert evaluation, configurable rules, and event persistence."""
import asyncio
from contextlib import closing
import fnmatch
import ipaddress
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import uuid

LOG = logging.getLogger(__name__)

MB = 1_000_000
MAX_RULES = 50
MAX_EVENTS = 500
EVENT_RETENTION_SECONDS = 31 * 24 * 3600
VALID_WINDOWS = ('1h', '24h')
VALID_DIRECTIONS = ('upload', 'download', 'total')
VALID_ROUTES = ('all', 'Residual-egress', 'Day8-native')
VALID_TARGET_MODES = ('aggregate', 'per_target')
LEVEL_RANK = {'warning': 1, 'critical': 2}

DEFAULT_RULES = [
    {
        'id': 'builtin-residual-1h-upload',
        'builtin': True,
        'name': '单小时住宅上传突增',
        'enabled': True,
        'window': '1h',
        'direction': 'upload',
        'route': 'Residual-egress',
        'targetMode': 'aggregate',
        'targetPattern': '',
        'warnBytes': 150 * MB,
        'critBytes': 400 * MB,
        'cooldownMinutes': 60,
    },
    {
        'id': 'builtin-total-1h-upload',
        'builtin': True,
        'name': '单小时总上传突增',
        'enabled': True,
        'window': '1h',
        'direction': 'upload',
        'route': 'all',
        'targetMode': 'aggregate',
        'targetPattern': '',
        'warnBytes': 200 * MB,
        'critBytes': 500 * MB,
        'cooldownMinutes': 60,
    },
    {
        'id': 'builtin-target-1h-upload',
        'builtin': True,
        'name': '单目标单小时上传异常',
        'enabled': True,
        'window': '1h',
        'direction': 'upload',
        'route': 'all',
        'targetMode': 'per_target',
        'targetPattern': '',
        'warnBytes': 100 * MB,
        'critBytes': 300 * MB,
        'cooldownMinutes': 60,
    },
    {
        'id': 'builtin-total-24h-upload',
        'builtin': True,
        'name': '24 小时滚动上传配额预警',
        'enabled': True,
        'window': '24h',
        'direction': 'upload',
        'route': 'all',
        'targetMode': 'aggregate',
        'targetPattern': '',
        'warnBytes': 1500 * MB,
        'critBytes': 3000 * MB,
        'cooldownMinutes': 180,
    },
]

BUILTIN_IDS = {r['id'] for r in DEFAULT_RULES}


def _atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _match_pattern(destination, pattern):
    text = (pattern or '').strip().lower()
    if not text:
        return True
    dest = (destination or '').lower()
    if '/' in text:
        try:
            net = ipaddress.ip_network(text, strict=False)
            return ipaddress.ip_address(dest) in net
        except ValueError:
            return False
    if '*' in text or '?' in text:
        return fnmatch.fnmatchcase(dest, text) or fnmatch.fnmatchcase(dest, f'*{text}*')
    return text in dest


def validate_rule(raw, existing_id=None):
    if not isinstance(raw, dict):
        raise ValueError('规则格式无效。')
    rule_id = str(raw.get('id') or existing_id or f'custom-{uuid.uuid4().hex[:10]}').strip()
    if not rule_id or len(rule_id) > 64:
        raise ValueError('规则 ID 无效。')
    builtin = rule_id in BUILTIN_IDS
    name = str(raw.get('name') or '').strip()
    if not name or len(name) > 80:
        raise ValueError('规则名称不能为空且不超过 80 个字符。')
    enabled = bool(raw.get('enabled', True))
    window = str(raw.get('window') or '1h')
    if window not in VALID_WINDOWS:
        raise ValueError('统计窗口仅支持 1h 或 24h。')
    direction = str(raw.get('direction') or 'upload')
    if direction not in VALID_DIRECTIONS:
        raise ValueError('统计方向仅支持 upload / download / total。')
    route = str(raw.get('route') or 'all')
    if route not in VALID_ROUTES:
        raise ValueError('监控链路仅支持 all / Residual-egress / Day8-native。')
    target_mode = str(raw.get('targetMode') or 'aggregate')
    if target_mode not in VALID_TARGET_MODES:
        raise ValueError('目标模式仅支持 aggregate 或 per_target。')
    target_pattern = str(raw.get('targetPattern') or '').strip()
    if len(target_pattern) > 253:
        raise ValueError('目标过滤模式最长 253 个字符。')
    if '/' in target_pattern:
        try:
            ipaddress.ip_network(target_pattern, strict=False)
        except ValueError as exc:
            raise ValueError('CIDR 网段格式无效，例如 74.125.0.0/16。') from exc
    try:
        warn_bytes = int(raw['warnBytes'])
        crit_bytes = int(raw['critBytes'])
        cooldown = int(raw.get('cooldownMinutes', 60))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('阈值与冷却时间必须为整数。') from exc
    if warn_bytes < MB:
        raise ValueError('预警阈值不能小于 1 MB。')
    if crit_bytes < warn_bytes:
        raise ValueError('严重阈值不能小于预警阈值。')
    if not 1 <= cooldown <= 1440:
        raise ValueError('冷却时间须在 1 到 1440 分钟之间。')
    return {
        'id': rule_id,
        'builtin': builtin,
        'name': name,
        'enabled': enabled,
        'window': window,
        'direction': direction,
        'route': route,
        'targetMode': target_mode,
        'targetPattern': target_pattern,
        'warnBytes': warn_bytes,
        'critBytes': crit_bytes,
        'cooldownMinutes': cooldown,
    }


def _metric_value(upload, download, direction):
    if direction == 'upload':
        return upload
    if direction == 'download':
        return download
    return upload + download


class AlertEngine:
    def __init__(self, ledger_path, state_dir, flush_ledger=None, hidden_upstreams=None, interval=15):
        self.ledger_path = Path(ledger_path)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config_path = self.state_dir / 'traffic-alerts.json'
        self.db_path = self.state_dir / 'traffic-alerts.sqlite3'
        self.flush_ledger = flush_ledger
        self.hidden_upstreams = hidden_upstreams if hidden_upstreams is not None else set()
        self.interval = interval
        self.last_evaluated_hour = None
        self.evaluated_at = None

        self.db = sqlite3.connect(self.db_path)
        os.chmod(self.db_path, 0o600)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS alert_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at INTEGER NOT NULL,
                rule_id TEXT NOT NULL,
                rule_name TEXT NOT NULL,
                level TEXT NOT NULL,
                window TEXT NOT NULL,
                bucket_hour INTEGER NOT NULL,
                actual_bytes INTEGER NOT NULL,
                threshold_bytes INTEGER NOT NULL,
                route TEXT NOT NULL,
                top_target TEXT NOT NULL,
                top_bytes INTEGER NOT NULL,
                culprits_json TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_alert_events_created ON alert_events (created_at DESC);
            CREATE TABLE IF NOT EXISTS alert_state (
                rule_id TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                level TEXT NOT NULL,
                fired_at INTEGER NOT NULL,
                PRIMARY KEY (rule_id, scope_key)
            ) WITHOUT ROWID;
        """)
        self.rules, self.muted_until, self.rule_muted_until = self._load_config()

    def _default_rules_copy(self):
        return [dict(r) for r in DEFAULT_RULES]

    def _load_config(self):
        if not self.config_path.exists():
            rules = self._default_rules_copy()
            self._persist_config(rules, None, {})
            return rules, None, {}
        try:
            doc = json.loads(self.config_path.read_text('utf-8'))
            raw_rules = doc.get('rules') or []
            seen = set()
            loaded = []
            for item in raw_rules:
                try:
                    rule = validate_rule(item)
                except ValueError:
                    continue
                if rule['id'] in seen:
                    continue
                seen.add(rule['id'])
                loaded.append(rule)
            for default in DEFAULT_RULES:
                if default['id'] not in seen:
                    loaded.append(dict(default))
            muted_until = doc.get('mutedUntil')
            muted_until = int(muted_until) if isinstance(muted_until, (int, float)) else None
            raw_rule_muted = doc.get('ruleMutedUntil') or {}
            rule_muted = {
                str(k): int(v) for k, v in raw_rule_muted.items()
                if isinstance(v, (int, float))
            }
            return loaded[:MAX_RULES], muted_until, rule_muted
        except (OSError, ValueError, TypeError):
            rules = self._default_rules_copy()
            return rules, None, {}

    def _persist_config(self, rules=None, muted_until='__keep__', rule_muted='__keep__'):
        if rules is None:
            rules = self.rules
        if muted_until == '__keep__':
            muted_until = self.muted_until
        if rule_muted == '__keep__':
            rule_muted = self.rule_muted_until
        _atomic_write_json(self.config_path, {
            'version': 1,
            'rules': rules,
            'mutedUntil': muted_until,
            'ruleMutedUntil': rule_muted,
        })

    def _is_muted(self, rule_id, now):
        if self.muted_until and self.muted_until > now:
            return True
        rule_exp = self.rule_muted_until.get(rule_id)
        return bool(rule_exp and rule_exp > now)

    def _hidden_set(self):
        return {str(h).lower().rstrip('.') for h in self.hidden_upstreams if h}

    def _read_window_data(self, db, start_h, end_h, hidden):
        transport = db.execute("""
            SELECT COALESCE(SUM(upload), 0), COALESCE(SUM(download), 0)
            FROM usage WHERE route = 'transport' AND hour BETWEEN ? AND ?
        """, (start_h, end_h)).fetchone()
        sampled = db.execute("""
            SELECT route, destination, SUM(upload), SUM(download)
            FROM usage
            WHERE hour BETWEEN ? AND ? AND route IN ('Day8-native', 'Residual-egress')
                AND destination != '(upstream)'
            GROUP BY route, destination
        """, (start_h, end_h)).fetchall()
        clean_sampled = [
            (route, dest, up, down)
            for route, dest, up, down in sampled
            if dest.lower().rstrip('.') not in hidden
        ]
        return (transport[0], transport[1]), clean_sampled

    def _evaluate_rule_window(self, rule, transport_totals, sampled_rows, bucket_hour, now):
        direction = rule['direction']
        route_filter = rule['route']
        pattern = rule['targetPattern']
        mode = rule['targetMode']

        matched = [
            (route, dest, up, down)
            for route, dest, up, down in sampled_rows
            if (route_filter == 'all' or route == route_filter)
            and _match_pattern(dest, pattern)
        ]

        per_dest = {}
        for route, dest, up, down in matched:
            cur = per_dest.get(dest)
            val = _metric_value(up, down, direction)
            if cur is None:
                per_dest[dest] = {'target': dest, 'bytes': val, 'upload': up, 'download': down, 'route': route}
            else:
                cur['bytes'] += val
                cur['upload'] += up
                cur['download'] += down
                if cur['route'] != route:
                    cur['route'] = 'mixed'

        ranked = sorted(per_dest.values(), key=lambda x: (-x['bytes'], x['target']))
        candidates = []

        if mode == 'per_target':
            for item in ranked:
                if item['bytes'] >= rule['warnBytes']:
                    candidates.append((
                        item['target'],
                        item['bytes'],
                        item['route'],
                        [{'target': item['target'], 'bytes': item['bytes'], 'route': item['route']}],
                    ))
        else:
            if route_filter == 'all' and not pattern:
                actual = _metric_value(transport_totals[0], transport_totals[1], direction)
            else:
                actual = sum(item['bytes'] for item in ranked)
            if actual >= rule['warnBytes']:
                culprits = [
                    {'target': c['target'], 'bytes': c['bytes'], 'route': c['route']}
                    for c in ranked[:3]
                ]
                candidates.append(('', actual, route_filter, culprits))

        fired = []
        for culprit_key, actual, actual_route, culprits in candidates:
            level = 'critical' if actual >= rule['critBytes'] else 'warning'
            threshold = rule['critBytes'] if level == 'critical' else rule['warnBytes']
            scope_key = f"{bucket_hour}:{culprit_key}" if rule['window'] == '1h' else f"24h:{culprit_key}"

            prev = self.db.execute(
                'SELECT level, fired_at FROM alert_state WHERE rule_id = ? AND scope_key = ?',
                (rule['id'], scope_key),
            ).fetchone()
            if prev is not None:
                prev_level, prev_at = prev
                upgraded = LEVEL_RANK[level] > LEVEL_RANK.get(prev_level, 0)
                if not upgraded:
                    if rule['window'] == '1h':
                        continue
                    if now - prev_at < rule['cooldownMinutes'] * 60:
                        continue

            muted = self._is_muted(rule['id'], now)
            status = 'muted' if muted else 'unread'
            top_target = culprits[0]['target'] if culprits else (culprit_key or '(unknown)')
            top_bytes = culprits[0]['bytes'] if culprits else actual

            with self.db:
                cur = self.db.execute("""
                    INSERT INTO alert_events (
                        created_at, rule_id, rule_name, level, window, bucket_hour,
                        actual_bytes, threshold_bytes, route, top_target, top_bytes, culprits_json, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    now, rule['id'], rule['name'], level, rule['window'], bucket_hour,
                    actual, threshold, actual_route, top_target, top_bytes,
                    json.dumps(culprits, ensure_ascii=False), status,
                ))
                self.db.execute("""
                    INSERT INTO alert_state (rule_id, scope_key, level, fired_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(rule_id, scope_key) DO UPDATE SET level=excluded.level, fired_at=excluded.fired_at
                """, (rule['id'], scope_key, level, now))
                fired.append({
                    'id': cur.lastrowid,
                    'createdAt': now,
                    'ruleId': rule['id'],
                    'ruleName': rule['name'],
                    'level': level,
                    'window': rule['window'],
                    'bucketHour': bucket_hour * 3600,
                    'actualBytes': actual,
                    'thresholdBytes': threshold,
                    'route': actual_route,
                    'topTarget': top_target,
                    'topBytes': top_bytes,
                    'culprits': culprits,
                    'status': status,
                })
        return fired

    def _prune(self, now):
        cutoff = now - EVENT_RETENTION_SECONDS
        with self.db:
            self.db.execute('DELETE FROM alert_events WHERE created_at < ?', (cutoff,))
            self.db.execute("""
                DELETE FROM alert_events WHERE id NOT IN (
                    SELECT id FROM alert_events ORDER BY id DESC LIMIT ?
                )
            """, (MAX_EVENTS,))
            self.db.execute('DELETE FROM alert_state WHERE fired_at < ?', (cutoff,))

    def evaluate(self, now=None):
        now = int(time.time()) if now is None else int(now)
        if self.flush_ledger is not None:
            try:
                self.flush_ledger(now)
            except (OSError, sqlite3.Error):
                LOG.warning('Traffic ledger flush failed prior to alert evaluation.')
        if not self.ledger_path.exists():
            self.evaluated_at = now
            return []

        current = now // 3600
        hours_1h = [current]
        if self.last_evaluated_hour is not None and self.last_evaluated_hour < current:
            hours_1h.insert(0, current - 1)
        elif self.last_evaluated_hour is None:
            hours_1h.insert(0, current - 1)

        hidden = self._hidden_set()
        enabled_rules = [r for r in self.rules if r.get('enabled')]
        if not enabled_rules:
            self.last_evaluated_hour = current
            self.evaluated_at = now
            return []

        fired = []
        with closing(sqlite3.connect(self.ledger_path.resolve().as_uri() + '?mode=ro', uri=True)) as ldb:
            ldb.execute('BEGIN')
            cache_1h = {h: self._read_window_data(ldb, h, h, hidden) for h in hours_1h}
            need_24h = any(r['window'] == '24h' for r in enabled_rules)
            data_24h = self._read_window_data(ldb, current - 23, current, hidden) if need_24h else None

        for rule in enabled_rules:
            if rule['window'] == '1h':
                for h in hours_1h:
                    transport_totals, sampled_rows = cache_1h[h]
                    fired.extend(self._evaluate_rule_window(rule, transport_totals, sampled_rows, h, now))
            elif data_24h is not None:
                transport_totals, sampled_rows = data_24h
                fired.extend(self._evaluate_rule_window(rule, transport_totals, sampled_rows, current, now))

        self._prune(now)
        self.last_evaluated_hour = current
        self.evaluated_at = now
        return fired

    def _quick_metrics(self, now):
        if not self.ledger_path.exists():
            return 0, 0, None
        current = now // 3600
        hidden = self._hidden_set()
        try:
            with closing(sqlite3.connect(self.ledger_path.resolve().as_uri() + '?mode=ro', uri=True)) as ldb:
                ldb.execute('BEGIN')
                cur_up = ldb.execute("""
                    SELECT COALESCE(SUM(upload), 0) FROM usage
                    WHERE route = 'transport' AND hour = ?
                """, (current,)).fetchone()[0]
                roll_up = ldb.execute("""
                    SELECT COALESCE(SUM(upload), 0) FROM usage
                    WHERE route = 'transport' AND hour BETWEEN ? AND ?
                """, (current - 23, current)).fetchone()[0]
                top_rows = ldb.execute("""
                    SELECT destination, SUM(upload) FROM usage
                    WHERE hour BETWEEN ? AND ? AND route IN ('Day8-native', 'Residual-egress')
                        AND destination != '(upstream)'
                    GROUP BY destination ORDER BY SUM(upload) DESC LIMIT 10
                """, (current - 23, current)).fetchall()
                top_culprit = next((d for d, up in top_rows if up > 0 and d.lower().rstrip('.') not in hidden), None)
                return cur_up, roll_up, top_culprit
        except sqlite3.Error:
            return 0, 0, None

    def _serialize_event(self, row):
        (eid, created_at, rule_id, rule_name, level, window, bucket_hour,
         actual_bytes, threshold_bytes, route, top_target, top_bytes, culprits_json, status) = row
        try:
            culprits = json.loads(culprits_json)
        except ValueError:
            culprits = []
        return {
            'id': eid,
            'createdAt': created_at,
            'ruleId': rule_id,
            'ruleName': rule_name,
            'level': level,
            'window': window,
            'bucketHour': bucket_hour * 3600,
            'actualBytes': actual_bytes,
            'thresholdBytes': threshold_bytes,
            'route': route,
            'topTarget': top_target,
            'topBytes': top_bytes,
            'culprits': culprits,
            'status': status,
        }

    def status(self, now=None):
        now = int(time.time()) if now is None else int(now)
        if self.muted_until and self.muted_until <= now:
            self.muted_until = None
        expired_rules = [k for k, v in self.rule_muted_until.items() if v <= now]
        for k in expired_rules:
            self.rule_muted_until.pop(k, None)

        rows = self.db.execute("""
            SELECT id, created_at, rule_id, rule_name, level, window, bucket_hour,
                   actual_bytes, threshold_bytes, route, top_target, top_bytes, culprits_json, status
            FROM alert_events ORDER BY id DESC LIMIT 100
        """).fetchall()
        events = [self._serialize_event(r) for r in rows]
        active = [e for e in events if e['status'] == 'unread']
        latest_id = events[0]['id'] if events else 0
        cur_up, roll_up, top_culprit = self._quick_metrics(now)
        return {
            'ok': True,
            'trafficAlerts': {
                'unreadCount': len(active),
                'activeAlerts': active[:10],
                'events': events,
                'rules': self.rules,
                'mutedUntil': self.muted_until,
                'ruleMutedUntil': self.rule_muted_until,
                'currentHourUpload': cur_up,
                'rolling24hUpload': roll_up,
                'topCulprit': top_culprit,
                'latestEventId': latest_id,
                'evaluatedAt': self.evaluated_at,
            },
        }

    def save_rules(self, payload, now=None):
        now = int(time.time()) if now is None else int(now)
        if not isinstance(payload, dict):
            raise ValueError('无效的规则请求。')
        op = str(payload.get('op') or 'upsert')
        if op == 'reset-defaults':
            custom = [r for r in self.rules if not r.get('builtin')]
            self.rules = self._default_rules_copy() + custom
            self._persist_config()
            self.evaluate(now)
            return self.status(now)
        if op == 'delete':
            rule_id = str(payload.get('id') or '').strip()
            if rule_id in BUILTIN_IDS:
                raise ValueError('内置规则不可删除，可将其停用或调整阈值。')
            before = len(self.rules)
            self.rules = [r for r in self.rules if r['id'] != rule_id]
            if len(self.rules) == before:
                raise ValueError('未找到要删除的规则。')
            self.rule_muted_until.pop(rule_id, None)
            self._persist_config()
            return self.status(now)
        if op == 'replace-all':
            raw_list = payload.get('rules')
            if not isinstance(raw_list, list) or len(raw_list) > MAX_RULES:
                raise ValueError(f'规则数量无效（最多 {MAX_RULES} 条）。')
            validated = []
            seen = set()
            for item in raw_list:
                rule = validate_rule(item)
                if rule['id'] in seen:
                    raise ValueError('存在重复的规则 ID。')
                seen.add(rule['id'])
                validated.append(rule)
            for default in DEFAULT_RULES:
                if default['id'] not in seen:
                    validated.append(dict(default))
            self.rules = validated
            self._persist_config()
            self.evaluate(now)
            return self.status(now)
        if op == 'upsert':
            raw_rule = payload.get('rule')
            rule = validate_rule(raw_rule)
            replaced = False
            updated = []
            for existing in self.rules:
                if existing['id'] == rule['id']:
                    updated.append(rule)
                    replaced = True
                else:
                    updated.append(existing)
            if not replaced:
                if len(updated) >= MAX_RULES:
                    raise ValueError(f'规则数量已达上限（{MAX_RULES} 条）。')
                updated.append(rule)
            self.rules = updated
            self._persist_config()
            self.evaluate(now)
            return self.status(now)
        raise ValueError('未知的规则操作。')

    def apply_action(self, payload, now=None):
        now = int(time.time()) if now is None else int(now)
        if not isinstance(payload, dict):
            raise ValueError('无效的告警操作。')
        action = str(payload.get('action') or '')
        if action == 'ack':
            event_id = int(payload['eventId'])
            with self.db:
                self.db.execute("UPDATE alert_events SET status = 'ack' WHERE id = ?", (event_id,))
        elif action == 'ack-all':
            with self.db:
                self.db.execute("UPDATE alert_events SET status = 'ack' WHERE status = 'unread'")
        elif action == 'mute':
            minutes = int(payload.get('minutes', 60))
            if not 1 <= minutes <= 7 * 24 * 60:
                raise ValueError('静音时长须在 1 分钟至 7 天之间。')
            until = now + minutes * 60
            rule_id = str(payload.get('ruleId') or '').strip()
            if rule_id:
                self.rule_muted_until[rule_id] = until
                with self.db:
                    self.db.execute(
                        "UPDATE alert_events SET status = 'muted' WHERE rule_id = ? AND status = 'unread'",
                        (rule_id,),
                    )
            else:
                self.muted_until = until
                with self.db:
                    self.db.execute("UPDATE alert_events SET status = 'muted' WHERE status = 'unread'")
            self._persist_config()
        elif action == 'unmute':
            rule_id = str(payload.get('ruleId') or '').strip()
            if rule_id:
                self.rule_muted_until.pop(rule_id, None)
            else:
                self.muted_until = None
                self.rule_muted_until.clear()
            self._persist_config()
        else:
            raise ValueError('未知的告警处置动作。')
        return self.status(now)

    async def run(self, stop_event):
        while not stop_event.is_set():
            try:
                self.evaluate()
            except (OSError, sqlite3.Error, ValueError):
                LOG.warning('Traffic alert evaluation failed.')
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                continue

    def close(self):
        self.db.close()
