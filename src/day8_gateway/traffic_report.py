"""Read the installed gateway's hourly Day8 ledger without waking the service."""
import ipaddress
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import time


def report(path, now):
    current = now // 3600
    start = current - 24
    # One snapshot keeps the hour totals and destination ranking consistent.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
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
            try:
                ipaddress.ip_address(name)
            except ValueError:
                domains.append({'name': name, 'upload': up, 'download': down})
                if len(domains) == 10:
                    break
    return {
        'start': start * 3600, 'end': current * 3600, 'asOf': now,
        'hours': [{'start': hour * 3600, 'counts': hours.get(hour)} for hour in range(start, current)],
        'current': hours.get(current), 'routes': routes, 'domains': domains,
    }


if __name__ == '__main__':
    path = Path.home() / 'Library/Application Support/Day8Gateway/.local/traffic.sqlite3'
    try:
        print(json.dumps({'ok': True, 'traffic': report(path, int(time.time()))}))
    except sqlite3.Error:
        print(json.dumps({'ok': False, 'error': 'TrafficUnavailable'}))
