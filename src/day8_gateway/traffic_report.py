"""Read the installed gateway's hourly and minute Day8 ledger without waking the service."""
import argparse
from contextlib import closing
import fnmatch
import ipaddress
import json
import math
from pathlib import Path
import sqlite3
import sys
import time

MAX_HOURS = 31 * 24
MAX_BUCKETS = 180
MINUTE_RETENTION_HOURS = 48
SAMPLED_ROUTES = ('Day8-native', 'Residual-egress')
VALID_BUCKET_MINUTES = (1, 5, 15, 30, 60, 360, 1440)
PRESET_HOURS = {'1h': 1, '6h': 6, '24h': 24, '7d': 7 * 24, '30d': 30 * 24}
PRESET_MINUTES = {
    '15m': 15,
    '1h': 60,
    '6h': 360,
    '24h': 1440,
    '7d': 7 * 1440,
    '30d': 30 * 1440,
}
PRESET_AUTO_BUCKET_MINUTES = {
    '15m': 1,
    '1h': 1,
    '6h': 15,
    '24h': 30,
    '7d': 360,
    '30d': 1440,
}
PRESET_AVAILABLE_BUCKETS = {
    '15m': [1, 5],
    '1h': [1, 5, 15, 60],
    '6h': [5, 15, 30, 60],
    '24h': [15, 30, 60],
    '7d': [60, 360, 1440],
    '30d': [360, 1440],
}


def is_ip(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _compile_matcher(pattern):
    text = (pattern or '').strip().lower()
    if not text:
        return lambda _dest: True
    if '/' in text:
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError:
            return lambda _dest: False

        def match_cidr(dest):
            try:
                return ipaddress.ip_address(dest) in net
            except ValueError:
                return False

        return match_cidr
    if '*' in text or '?' in text:
        def match_glob(dest):
            low = dest.lower()
            return fnmatch.fnmatchcase(low, text) or fnmatch.fnmatchcase(low, f'*{text}*')

        return match_glob
    return lambda dest: text in dest.lower()


def match_target(destination, pattern):
    return _compile_matcher(pattern)(destination or '')


def report(path, now):
    current = now // 3600
    start = current - 24
    # One snapshot keeps the hour totals and destination ranking consistent.
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        rows = db.execute("""
            SELECT hour, upload, download FROM usage
            WHERE route = 'transport' AND hour BETWEEN ? AND ?
        """, (start, current))
        hours = {}
        for hour, upload, download in rows:
            entry = hours.setdefault(hour, {'upload': 0, 'download': 0})
            entry['upload'] += upload
            entry['download'] += download
        routes = [
            {'name': name, 'upload': up, 'download': down}
            for name, up, down in db.execute("""
                SELECT route, SUM(upload), SUM(download) FROM usage
                WHERE hour >= ? AND hour < ? AND route IN ('Day8-native', 'Residual-egress')
                    AND destination != '(upstream)'
                GROUP BY route ORDER BY SUM(upload + download) DESC
            """, (start, current))
        ]
        domains = []
        for name, up, down in db.execute("""
            SELECT destination, SUM(upload), SUM(download) FROM usage
            WHERE hour >= ? AND hour < ? AND route IN ('Day8-native', 'Residual-egress')
                AND destination LIKE '%.%'
            GROUP BY destination ORDER BY SUM(upload + download) DESC, destination
        """, (start, current)):
            if not is_ip(name):
                domains.append({'name': name, 'upload': up, 'download': down})
                if len(domains) == 10:
                    break
    return {
        'start': start * 3600, 'end': current * 3600, 'asOf': now,
        'hours': [{'start': hour * 3600, 'counts': hours.get(hour)} for hour in range(start, current)],
        'current': hours.get(current), 'routes': routes, 'domains': domains,
    }


def _hour_fallback(span_hours):
    if span_hours <= 48:
        return 60
    if span_hours <= 168:
        return 360
    return 1440


def _available_buckets(preset, span_minutes, within_minute_retention):
    if preset in PRESET_AVAILABLE_BUCKETS:
        opts = list(PRESET_AVAILABLE_BUCKETS[preset])
        if not within_minute_retention:
            opts = [m for m in opts if m >= 60]
        return opts or [60]
    opts = [
        m for m in VALID_BUCKET_MINUTES
        if m <= max(1, span_minutes)
        and 1 <= math.ceil(span_minutes / m) <= MAX_BUCKETS
        and (m >= 60 or within_minute_retention)
    ]
    if not opts:
        span_hours = max(1, math.ceil(span_minutes / 60))
        return [_hour_fallback(span_hours)]
    return opts


def _auto_bucket_minutes(preset, span_minutes, within_minute_retention):
    available = _available_buckets(preset, span_minutes, within_minute_retention)
    if preset in PRESET_AUTO_BUCKET_MINUTES:
        auto = PRESET_AUTO_BUCKET_MINUTES[preset]
        if auto in available:
            return auto
    for m in available:
        if math.ceil(span_minutes / m) <= 60:
            return m
    return available[-1]


def _resolve_bucket_minutes(raw_requested, auto_minutes, available):
    if raw_requested is None or raw_requested == '' or raw_requested == 'auto':
        return auto_minutes
    try:
        value = int(raw_requested)
    except (TypeError, ValueError):
        return auto_minutes
    if value <= 0:
        return auto_minutes
    if value in available:
        return value
    return auto_minutes


def _resolve_hours(params, now, include_current):
    current = now // 3600
    preset = str(params.get('preset') or '24h')
    if preset == 'custom':
        raw_start = params.get('start')
        raw_end = params.get('end')
        start_h = int(raw_start) // 3600 if raw_start is not None else current - 24
        end_h = int(raw_end) // 3600 if raw_end is not None else (current if include_current else current - 1)
        if start_h > end_h:
            start_h, end_h = end_h, start_h
        if end_h > current:
            end_h = current
        if end_h - start_h + 1 > MAX_HOURS:
            start_h = end_h - MAX_HOURS + 1
        return start_h, end_h
    if preset not in PRESET_HOURS:
        preset = '24h'
    span = PRESET_HOURS[preset]
    end_h = current if include_current else current - 1
    start_h = end_h - span + 1
    return start_h, end_h


def _resolve_minutes(params, now, preset, include_current):
    current_m = now // 60
    if preset == 'custom':
        raw_start = params.get('start')
        raw_end = params.get('end')
        start_m = int(raw_start) // 60 if raw_start is not None else current_m - 60
        end_m = int(raw_end) // 60 if raw_end is not None else (current_m if include_current else current_m - 1)
        if start_m > end_m:
            start_m, end_m = end_m, start_m
        if end_m > current_m:
            end_m = current_m
        if end_m - start_m + 1 > MAX_HOURS * 60:
            start_m = end_m - MAX_HOURS * 60 + 1
        return start_m, end_m
    span = PRESET_MINUTES.get(preset, 1440)
    if include_current:
        end_m = current_m
    elif preset == '15m':
        end_m = current_m - 1
    else:
        # Keep 1h/6h/24h totals consistent across minute and hour granularities when excluding the current hour.
        end_m = (now // 3600) * 60 - 1
    start_m = end_m - span + 1
    return start_m, end_m


def _build_hour_buckets(start_h, end_h, bucket_hours, hour_totals):
    buckets = []
    h = start_h
    while h <= end_h:
        b_end = min(end_h, h + bucket_hours - 1)
        up = 0
        down = 0
        recorded = False
        for hh in range(h, b_end + 1):
            entry = hour_totals.get(hh)
            if entry is not None:
                up += entry['upload']
                down += entry['download']
                recorded = True
        hours_count = b_end - h + 1
        buckets.append({
            'start': h * 3600,
            'end': (b_end + 1) * 3600,
            'hours': hours_count,
            'minutes': hours_count * 60,
            'upload': up,
            'download': down,
            'total': up + down,
            'recorded': recorded,
        })
        h = b_end + 1
    return buckets


def _build_minute_buckets(aligned_start_m, end_m, bucket_minutes, minute_totals):
    buckets = []
    m = aligned_start_m
    while m <= end_m:
        b_end = min(end_m, m + bucket_minutes - 1)
        up = 0
        down = 0
        recorded = False
        for mm in range(m, b_end + 1):
            entry = minute_totals.get(mm)
            if entry is not None:
                up += entry['upload']
                down += entry['download']
                recorded = True
        mins_count = b_end - m + 1
        buckets.append({
            'start': m * 60,
            'end': (b_end + 1) * 60,
            'hours': 0,
            'minutes': mins_count,
            'upload': up,
            'download': down,
            'total': up + down,
            'recorded': recorded,
        })
        m = b_end + 1
    return buckets


def _sort_key(item, sort_by):
    if sort_by == 'download':
        return (-item['download'], -item['upload'], item['name'])
    if sort_by == 'total':
        return (-item['total'], -item['upload'], item['name'])
    return (-item['upload'], -item['download'], item['name'])


def _parse_lock_ts(params):
    raw = params.get('lockedStart')
    if raw is None:
        raw = params.get('lockedHour')
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def query(path, params=None, now=None):
    params = dict(params or {})
    now = int(time.time()) if now is None else int(now)
    current_h = now // 3600
    current_m = now // 60

    raw_preset = str(params.get('preset') or '24h')
    preset = raw_preset if (raw_preset == 'custom' or raw_preset in PRESET_MINUTES) else '24h'
    include_current = bool(params.get('includeCurrent', preset == '15m'))

    start_m, end_m = _resolve_minutes(params, now, preset, include_current)
    span_minutes = end_m - start_m + 1
    span_hours_est = max(1, math.ceil(span_minutes / 60))
    within_minute_retention = start_m >= current_m - MINUTE_RETENTION_HOURS * 60

    available_buckets = _available_buckets(preset, span_minutes, within_minute_retention)
    auto_bucket_minutes = _auto_bucket_minutes(preset, span_minutes, within_minute_retention)
    bucket_minutes = _resolve_bucket_minutes(params.get('bucketMinutes'), auto_bucket_minutes, available_buckets)

    query_str = str(params.get('query') or '').strip()[:253]
    target_kind = str(params.get('targetKind') or 'all')
    if target_kind not in ('all', 'domain', 'ip'):
        target_kind = 'all'
    route_filter = str(params.get('route') or 'all')
    if route_filter not in ('all', *SAMPLED_ROUTES):
        route_filter = 'all'
    source_filter = str(params.get('source') or 'all').strip() or 'all'
    sort_by = str(params.get('sortBy') or 'upload')
    if sort_by not in ('upload', 'download', 'total'):
        sort_by = 'upload'
    try:
        limit = max(1, min(200, int(params.get('limit', 50))))
    except (TypeError, ValueError):
        limit = 50
    lock_ts = _parse_lock_ts(params)
    drilldown_target = str(params.get('drilldownTarget') or '').strip()

    matcher = _compile_matcher(query_str)
    has_filter = bool(query_str or target_kind != 'all' or route_filter != 'all' or source_filter != 'all')

    granularity_fallback = False
    granularity_reason = None
    minute_data_since = None
    use_minutes = bucket_minutes < 60

    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        has_minute_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_minute'"
        ).fetchone() is not None

        if use_minutes:
            if not has_minute_table:
                use_minutes = False
                granularity_fallback = True
                granularity_reason = 'minute_table_missing'
                bucket_minutes = _hour_fallback(span_hours_est)
            elif not within_minute_retention:
                use_minutes = False
                granularity_fallback = True
                granularity_reason = 'minute_retention_exceeded'
                bucket_minutes = _hour_fallback(span_hours_est)
            else:
                min_m_row = db.execute(
                    'SELECT MIN(minute) FROM usage_minute WHERE minute BETWEEN ? AND ?',
                    (start_m, end_m),
                ).fetchone()
                min_m = min_m_row[0] if min_m_row else None
                if min_m is None:
                    has_hour_data = db.execute(
                        'SELECT 1 FROM usage WHERE hour BETWEEN ? AND ? LIMIT 1',
                        (start_m // 60, end_m // 60),
                    ).fetchone() is not None
                    if has_hour_data:
                        use_minutes = False
                        granularity_fallback = True
                        granularity_reason = 'no_minute_data_yet'
                        bucket_minutes = 60
                else:
                    minute_data_since = min_m * 60

        available_sources = [
            row[0] for row in db.execute("""
                SELECT source FROM usage
                WHERE route IN ('Day8-native', 'Residual-egress') AND source != ''
                GROUP BY source ORDER BY SUM(upload + download) DESC, source
            """)
        ]

        # Always read hourly transport table for current-hour & rolling-24h bounds.
        rolling_start_h = current_h - 24
        if use_minutes:
            range_start_h = min(start_m // 60, rolling_start_h)
            aligned_start_m = (start_m // bucket_minutes) * bucket_minutes
            transport_unit_rows = db.execute("""
                SELECT minute, SUM(upload), SUM(download) FROM usage_minute
                WHERE route = 'transport' AND minute BETWEEN ? AND ?
                GROUP BY minute
            """, (aligned_start_m, end_m)).fetchall()
            sampled_rows = db.execute("""
                SELECT minute, route, source, destination, upload, download FROM usage_minute
                WHERE minute BETWEEN ? AND ? AND route IN ('Day8-native', 'Residual-egress')
                    AND destination != '(upstream)'
            """, (aligned_start_m, end_m)).fetchall()
            unit_start = aligned_start_m
            unit_end = end_m
            unit_seconds = 60
        else:
            start_h, end_h = _resolve_hours(params, now, include_current)
            range_start_h = min(start_h, rolling_start_h)
            transport_unit_rows = db.execute("""
                SELECT hour, SUM(upload), SUM(download) FROM usage
                WHERE route = 'transport' AND hour BETWEEN ? AND ?
                GROUP BY hour
            """, (start_h, end_h)).fetchall()
            sampled_rows = db.execute("""
                SELECT hour, route, source, destination, upload, download FROM usage
                WHERE hour BETWEEN ? AND ? AND route IN ('Day8-native', 'Residual-egress')
                    AND destination != '(upstream)'
            """, (start_h, end_h)).fetchall()
            unit_start = start_h
            unit_end = end_h
            unit_seconds = 3600

        hourly_transport_rows = db.execute("""
            SELECT hour, SUM(upload), SUM(download) FROM usage
            WHERE route = 'transport' AND hour BETWEEN ? AND ?
            GROUP BY hour
        """, (range_start_h, current_h)).fetchall()

    hourly_transport = {h: {'upload': up, 'download': down} for h, up, down in hourly_transport_rows}
    transport_by_unit = {u: {'upload': up, 'download': down} for u, up, down in transport_unit_rows}

    # Build base bucket slots first so locking works identically across minute and hour modes.
    if use_minutes:
        probe_buckets = _build_minute_buckets(unit_start, unit_end, bucket_minutes, {})
        bucket_hours_out = 0
        span_minutes_out = unit_end - unit_start + 1
        span_hours_out = max(1, math.ceil(span_minutes_out / 60))
        range_start_sec = unit_start * 60
        range_end_sec = (unit_end + 1) * 60
    else:
        bucket_hours_out = max(1, bucket_minutes // 60)
        probe_buckets = _build_hour_buckets(unit_start, unit_end, bucket_hours_out, {})
        span_hours_out = unit_end - unit_start + 1
        span_minutes_out = span_hours_out * 60
        range_start_sec = unit_start * 3600
        range_end_sec = (unit_end + 1) * 3600

    locked_start_sec = None
    locked_end_sec = None
    locked_unit_start = None
    locked_unit_end = None
    if lock_ts is not None:
        for b in probe_buckets:
            if b['start'] <= lock_ts < b['end']:
                locked_start_sec = b['start']
                locked_end_sec = b['end']
                locked_unit_start = locked_start_sec // unit_seconds
                locked_unit_end = (locked_end_sec // unit_seconds) - 1
                break

    filtered_unit_totals = {}
    targets_map = {}
    routes_map = {}
    residual_up = 0
    residual_down = 0
    drill_unit_totals = {}
    drill_routes = {}
    drill_sources = {}
    drill_up = 0
    drill_down = 0

    for unit, route, source, dest, up, down in sampled_rows:
        if drilldown_target and dest == drilldown_target:
            du = drill_unit_totals.setdefault(unit, {'upload': 0, 'download': 0})
            du['upload'] += up
            du['download'] += down
            dr = drill_routes.setdefault(route, {'name': route, 'upload': 0, 'download': 0})
            dr['upload'] += up
            dr['download'] += down
            src_key = source or '(unknown)'
            ds = drill_sources.setdefault(src_key, {'name': src_key, 'upload': 0, 'download': 0})
            ds['upload'] += up
            ds['download'] += down
            drill_up += up
            drill_down += down

        if route_filter != 'all' and route != route_filter:
            continue
        if source_filter != 'all' and source != source_filter:
            continue
        ip_flag = is_ip(dest)
        if target_kind == 'domain' and ip_flag:
            continue
        if target_kind == 'ip' and not ip_flag:
            continue
        if not matcher(dest):
            continue

        fu = filtered_unit_totals.setdefault(unit, {'upload': 0, 'download': 0})
        fu['upload'] += up
        fu['download'] += down

        if locked_unit_start is not None and not (locked_unit_start <= unit <= locked_unit_end):
            continue

        if route == 'Residual-egress':
            residual_up += up
            residual_down += down

        rm = routes_map.setdefault(route, {'name': route, 'upload': 0, 'download': 0})
        rm['upload'] += up
        rm['download'] += down

        tm = targets_map.get(dest)
        if tm is None:
            tm = {
                'name': dest,
                'kind': 'ip' if ip_flag else 'domain',
                'routes': set(),
                'sources': set(),
                'upload': 0,
                'download': 0,
            }
            targets_map[dest] = tm
        tm['upload'] += up
        tm['download'] += down
        tm['routes'].add(route)
        if source:
            tm['sources'].add(source)

    trend_source = filtered_unit_totals if has_filter else transport_by_unit
    if use_minutes:
        buckets = _build_minute_buckets(unit_start, unit_end, bucket_minutes, trend_source)
    else:
        buckets = _build_hour_buckets(unit_start, unit_end, bucket_hours_out, trend_source)

    totals_source = 'filtered' if has_filter else 'transport'
    summary_map = filtered_unit_totals if has_filter else transport_by_unit
    if locked_unit_start is not None:
        locked_range = range(locked_unit_start, locked_unit_end + 1)
        total_up = sum(summary_map[u]['upload'] for u in locked_range if u in summary_map)
        total_down = sum(summary_map[u]['download'] for u in locked_range if u in summary_map)
        recorded_units = sum(1 for u in locked_range if u in summary_map)
    else:
        total_up = sum(summary_map[u]['upload'] for u in range(unit_start, unit_end + 1) if u in summary_map)
        total_down = sum(summary_map[u]['download'] for u in range(unit_start, unit_end + 1) if u in summary_map)
        recorded_units = sum(1 for u in range(unit_start, unit_end + 1) if u in summary_map)
    recorded_hours = max(0, math.ceil(recorded_units / 60)) if use_minutes else recorded_units

    targets = [
        {
            'name': item['name'],
            'kind': item['kind'],
            'routes': sorted(item['routes']),
            'sources': sorted(item['sources']),
            'upload': item['upload'],
            'download': item['download'],
            'total': item['upload'] + item['download'],
        }
        for item in targets_map.values()
    ]
    targets.sort(key=lambda it: _sort_key(it, sort_by))
    total_targets = len(targets)
    targets = targets[:limit]

    routes = sorted(routes_map.values(), key=lambda r: -(r['upload'] + r['download']))

    rolling = None
    if preset == '24h' and not has_filter:
        full24_start = current_h - 24
        full24_total = sum(
            hourly_transport[h]['upload'] + hourly_transport[h]['download']
            for h in range(full24_start, current_h) if h in hourly_transport
        )
        cur_entry = hourly_transport.get(current_h)
        cur_total = (cur_entry['upload'] + cur_entry['download']) if cur_entry else 0
        oldest_entry = hourly_transport.get(full24_start)
        oldest_total = (oldest_entry['upload'] + oldest_entry['download']) if oldest_entry else 0
        if now == current_h * 3600:
            rolling = {'lower': full24_total, 'upper': full24_total}
        else:
            upper = full24_total + cur_total
            rolling = {'lower': max(0, upper - oldest_total), 'upper': upper}

    drilldown = None
    if drilldown_target:
        if use_minutes:
            d_buckets = _build_minute_buckets(unit_start, unit_end, bucket_minutes, drill_unit_totals)
        else:
            d_buckets = _build_hour_buckets(unit_start, unit_end, bucket_hours_out, drill_unit_totals)
        peak = max(d_buckets, key=lambda b: (b['upload'], b['total']), default=None)
        drilldown = {
            'target': drilldown_target,
            'kind': 'ip' if is_ip(drilldown_target) else 'domain',
            'upload': drill_up,
            'download': drill_down,
            'total': drill_up + drill_down,
            'peakBucket': peak if peak and peak['total'] > 0 else None,
            'routes': sorted(drill_routes.values(), key=lambda r: -(r['upload'] + r['download'])),
            'sources': sorted(drill_sources.values(), key=lambda s: -(s['upload'] + s['download'])),
            'buckets': d_buckets,
        }

    return {
        'preset': preset,
        'start': range_start_sec,
        'end': range_end_sec,
        'asOf': now,
        'includeCurrent': include_current,
        'bucketHours': bucket_hours_out,
        'bucketMinutes': bucket_minutes,
        'autoBucketMinutes': auto_bucket_minutes,
        'availableBuckets': available_buckets,
        'granularityFallback': granularity_fallback,
        'granularityReason': granularity_reason,
        'minuteDataSince': minute_data_since,
        'spanHours': span_hours_out,
        'spanMinutes': span_minutes_out,
        'lockedStart': locked_start_sec,
        'lockedHour': locked_start_sec,
        'lockedEnd': locked_end_sec,
        'totalsSource': totals_source,
        'summary': {
            'upload': total_up,
            'download': total_down,
            'total': total_up + total_down,
            'residualUpload': residual_up,
            'residualDownload': residual_down,
            'recordedHours': recorded_hours,
            'targetCount': total_targets,
        },
        'current': hourly_transport.get(current_h),
        'rolling': rolling,
        'buckets': buckets,
        'routes': routes,
        'targets': targets,
        'availableSources': available_sources,
        'drilldown': drilldown,
    }


def _default_ledger_path():
    return Path.home() / 'Library/Application Support/Day8Gateway/.local/traffic.sqlite3'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--query', action='store_true')
    parser.add_argument('--path', default=None)
    ns, _ = parser.parse_known_args()
    ledger_path = Path(ns.path) if ns.path else _default_ledger_path()
    try:
        if ns.query:
            raw = sys.stdin.read(1_000_000).strip()
            req = json.loads(raw) if raw else {}
            if not isinstance(req, dict):
                raise ValueError('Query payload must be a JSON object.')
            print(json.dumps({'ok': True, 'query': query(ledger_path, req, int(time.time()))}))
        else:
            print(json.dumps({'ok': True, 'traffic': report(ledger_path, int(time.time()))}))
    except (sqlite3.Error, ValueError, OSError):
        print(json.dumps({'ok': False, 'error': 'TrafficUnavailable'}))