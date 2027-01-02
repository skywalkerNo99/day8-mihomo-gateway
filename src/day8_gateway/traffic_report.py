"""Read the installed gateway's hourly Day8 ledger without waking the service."""
import argparse
from contextlib import closing
import fnmatch
import ipaddress
import json
from pathlib import Path
import sqlite3
import sys
import time

MAX_HOURS = 31 * 24
SAMPLED_ROUTES = ('Day8-native', 'Residual-egress')
PRESET_HOURS = {'1h': 1, '6h': 6, '24h': 24, '7d': 7 * 24, '30d': 30 * 24}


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


def _resolve_hours(params, now):
    current = now // 3600
    preset = str(params.get('preset') or '24h')
    include_current = bool(params.get('includeCurrent', False))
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
        return preset, start_h, end_h, include_current
    if preset not in PRESET_HOURS:
        preset = '24h'
    span = PRESET_HOURS[preset]
    end_h = current if include_current else current - 1
    start_h = end_h - span + 1
    return preset, start_h, end_h, include_current


def _bucket_size(span_hours):
    if span_hours <= 48:
        return 1
    if span_hours <= 168:
        return 6
    return 24


def _build_buckets(start_h, end_h, bucket_hours, hour_totals):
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
        buckets.append({
            'start': h * 3600,
            'end': (b_end + 1) * 3600,
            'hours': b_end - h + 1,
            'upload': up,
            'download': down,
            'total': up + down,
            'recorded': recorded,
        })
        h = b_end + 1
    return buckets


def _sort_key(item, sort_by):
    if sort_by == 'download':
        return (-item['download'], -item['upload'], item['name'])
    if sort_by == 'total':
        return (-item['total'], -item['upload'], item['name'])
    return (-item['upload'], -item['download'], item['name'])


def query(path, params=None, now=None):
    params = dict(params or {})
    now = int(time.time()) if now is None else int(now)
    current = now // 3600
    preset, start_h, end_h, include_current = _resolve_hours(params, now)
    span_hours = end_h - start_h + 1
    bucket_hours = _bucket_size(span_hours)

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
    locked_hour = None
    locked_start_h = None
    locked_end_h = None
    if params.get('lockedHour') is not None:
        try:
            lh = int(params['lockedHour']) // 3600
            if start_h <= lh <= end_h:
                locked_hour = lh
                bucket_offset = (locked_hour - start_h) // bucket_hours
                locked_start_h = start_h + bucket_offset * bucket_hours
                locked_end_h = min(end_h, locked_start_h + bucket_hours - 1)
        except (TypeError, ValueError):
            locked_hour = None
    drilldown_target = str(params.get('drilldownTarget') or '').strip()

    matcher = _compile_matcher(query_str)
    has_filter = bool(query_str or target_kind != 'all' or route_filter != 'all' or source_filter != 'all')

    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        transport_rows = db.execute("""
            SELECT hour, SUM(upload), SUM(download) FROM usage
            WHERE route = 'transport' AND hour BETWEEN ? AND ?
            GROUP BY hour
        """, (min(start_h, current - 24), current)).fetchall()
        transport_by_hour = {hour: {'upload': up, 'download': down} for hour, up, down in transport_rows}

        available_sources = [
            row[0] for row in db.execute("""
                SELECT source FROM usage
                WHERE route IN ('Day8-native', 'Residual-egress') AND source != ''
                GROUP BY source ORDER BY SUM(upload + download) DESC, source
            """)
        ]

        sampled_rows = db.execute("""
            SELECT hour, route, source, destination, upload, download FROM usage
            WHERE hour BETWEEN ? AND ? AND route IN ('Day8-native', 'Residual-egress')
                AND destination != '(upstream)'
        """, (start_h, end_h)).fetchall()

    filtered_hour_totals = {}
    targets_map = {}
    routes_map = {}
    residual_up = 0
    residual_down = 0
    drill_hour_totals = {}
    drill_routes = {}
    drill_sources = {}
    drill_up = 0
    drill_down = 0

    for hour, route, source, dest, up, down in sampled_rows:
        if drilldown_target and dest == drilldown_target:
            dh = drill_hour_totals.setdefault(hour, {'upload': 0, 'download': 0})
            dh['upload'] += up
            dh['download'] += down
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

        fh = filtered_hour_totals.setdefault(hour, {'upload': 0, 'download': 0})
        fh['upload'] += up
        fh['download'] += down

        if locked_start_h is not None and not (locked_start_h <= hour <= locked_end_h):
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

    trend_source = filtered_hour_totals if has_filter else {
        h: transport_by_hour[h] for h in range(start_h, end_h + 1) if h in transport_by_hour
    }
    buckets = _build_buckets(start_h, end_h, bucket_hours, trend_source)

    if has_filter:
        totals_source = 'filtered'
        if locked_start_h is not None:
            locked_range = range(locked_start_h, locked_end_h + 1)
            total_up = sum(filtered_hour_totals[h]['upload'] for h in locked_range if h in filtered_hour_totals)
            total_down = sum(filtered_hour_totals[h]['download'] for h in locked_range if h in filtered_hour_totals)
            recorded_hours = sum(1 for h in locked_range if h in filtered_hour_totals)
        else:
            total_up = sum(v['upload'] for v in filtered_hour_totals.values())
            total_down = sum(v['download'] for v in filtered_hour_totals.values())
            recorded_hours = len(filtered_hour_totals)
    else:
        totals_source = 'transport'
        if locked_start_h is not None:
            locked_range = range(locked_start_h, locked_end_h + 1)
            total_up = sum(transport_by_hour[h]['upload'] for h in locked_range if h in transport_by_hour)
            total_down = sum(transport_by_hour[h]['download'] for h in locked_range if h in transport_by_hour)
            recorded_hours = sum(1 for h in locked_range if h in transport_by_hour)
        else:
            total_up = sum(transport_by_hour[h]['upload'] for h in range(start_h, end_h + 1) if h in transport_by_hour)
            total_down = sum(transport_by_hour[h]['download'] for h in range(start_h, end_h + 1) if h in transport_by_hour)
            recorded_hours = sum(1 for h in range(start_h, end_h + 1) if h in transport_by_hour)

    targets = []
    for item in targets_map.values():
        targets.append({
            'name': item['name'],
            'kind': item['kind'],
            'routes': sorted(item['routes']),
            'sources': sorted(item['sources']),
            'upload': item['upload'],
            'download': item['download'],
            'total': item['upload'] + item['download'],
        })
    targets.sort(key=lambda it: _sort_key(it, sort_by))
    total_targets = len(targets)
    targets = targets[:limit]

    routes = sorted(routes_map.values(), key=lambda r: -(r['upload'] + r['download']))

    rolling = None
    if preset == '24h' and not has_filter:
        full24_start = current - 24
        full24_total = sum(
            transport_by_hour[h]['upload'] + transport_by_hour[h]['download']
            for h in range(full24_start, current) if h in transport_by_hour
        )
        cur_entry = transport_by_hour.get(current)
        cur_total = (cur_entry['upload'] + cur_entry['download']) if cur_entry else 0
        oldest_entry = transport_by_hour.get(full24_start)
        oldest_total = (oldest_entry['upload'] + oldest_entry['download']) if oldest_entry else 0
        if now == current * 3600:
            rolling = {'lower': full24_total, 'upper': full24_total}
        else:
            upper = full24_total + cur_total
            rolling = {'lower': max(0, upper - oldest_total), 'upper': upper}

    drilldown = None
    if drilldown_target:
        d_buckets = _build_buckets(start_h, end_h, bucket_hours, drill_hour_totals)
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
        'start': start_h * 3600,
        'end': (end_h + 1) * 3600,
        'asOf': now,
        'includeCurrent': include_current,
        'bucketHours': bucket_hours,
        'spanHours': span_hours,
        'lockedHour': locked_start_h * 3600 if locked_start_h is not None else None,
        'lockedEnd': (locked_end_h + 1) * 3600 if locked_end_h is not None else None,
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
        'current': transport_by_hour.get(current),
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
