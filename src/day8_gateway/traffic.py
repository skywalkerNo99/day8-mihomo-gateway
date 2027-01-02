"""Local byte accounting. Only Day8 payload and sampled proxy routes are retained."""
import asyncio
import ipaddress
import logging
import os
import re
import sqlite3
import time

from . import config, controller

HOURS = 31 * 24
MINUTES = 48 * 60
LOG = logging.getLogger(__name__)
LABEL = re.compile(r'[a-zA-Z0-9._-]{1,253}')


def ip_label(value):
    try:
        return str(ipaddress.ip_address(value)) if isinstance(value, str) else ''
    except ValueError:
        return ''


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        os.chmod(path, 0o600)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS usage (
                hour INTEGER, route TEXT, source TEXT, process TEXT, destination TEXT,
                upload INTEGER, download INTEGER,
                PRIMARY KEY (hour, route, source, process, destination)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS usage_minute (
                minute INTEGER, route TEXT, source TEXT, process TEXT, destination TEXT,
                upload INTEGER, download INTEGER,
                PRIMARY KEY (minute, route, source, process, destination)
            ) WITHOUT ROWID;
        """)
        self.previous = {}
        self.pending = {}
        self.pending_minute = {}
        self.last_sample = None
        self.pruned_hour = None
        self.pruned_minute = None

    def transferred(self, upload, download):
        self.record(int(time.time()), 'transport', '', '', '', upload, download)

    def record(self, now, route, source, process, destination, upload, download):
        if upload or download:
            key = (now // 3600, route, source, process, destination)
            previous_upload, previous_download = self.pending.get(key, (0, 0))
            self.pending[key] = (previous_upload + upload, previous_download + download)
            mkey = (now // 60, route, source, process, destination)
            prev_mu, prev_md = self.pending_minute.get(mkey, (0, 0))
            self.pending_minute[mkey] = (prev_mu + upload, prev_md + download)

    def sample(self, connections, hidden, now):
        current = {}
        for row in connections:
            chains = row.get('chains', ())
            route = next((name for name in (config.EGRESS, config.TRANSPORT) if name in chains), None)
            if not route:
                continue
            identifier = row['id']
            upload, download = row.get('upload', 0), row.get('download', 0)
            old_upload, old_download = self.previous.get(identifier, (0, 0))
            current[identifier] = (upload, download)
            meta = row.get('metadata') or {}
            host = str(meta.get('host') or '').lower().rstrip('.')
            address = ip_label(meta.get('destinationIP'))
            destination = (host if LABEL.fullmatch(host) else address) or '(unknown)'
            if destination in hidden:
                # Mihomo can track the residential request and its internal Day8 dial.
                continue
            source = ip_label(meta.get('sourceIP')) or '(unknown)'
            if meta.get('inboundName') == 'system-tun':
                source = 'mac-tun'
            elif str(meta.get('type')).lower() == 'tun':
                source = 'linux-tun'
            process = str(meta.get('process') or meta.get('processPath') or '').replace('\\', '/').rsplit('/', 1)[-1]
            process = process if LABEL.fullmatch(process) else ''
            self.record(now, route, source, process, destination, max(0, upload - old_upload),
                        max(0, download - old_download))
        self.previous = current
        self.last_sample = now

    def flush(self, now):
        hour = now // 3600
        minute = now // 60
        if (not self.pending and not self.pending_minute
                and self.pruned_hour == hour and self.pruned_minute == minute):
            return
        rows = [(*key, *counts) for key, counts in self.pending.items()]
        minute_rows = [(*key, *counts) for key, counts in self.pending_minute.items()]
        with self.db:
            if rows:
                self.db.executemany("""
                    INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO UPDATE SET upload=upload+excluded.upload, download=download+excluded.download
                """, rows)
            if minute_rows:
                self.db.executemany("""
                    INSERT INTO usage_minute VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO UPDATE SET upload=upload+excluded.upload, download=download+excluded.download
                """, minute_rows)
            if self.pruned_hour != hour:
                self.db.execute('DELETE FROM usage WHERE hour < ?', (hour - HOURS + 1,))
            if self.pruned_minute != minute:
                self.db.execute('DELETE FROM usage_minute WHERE minute < ?', (minute - MINUTES + 1,))
        self.pruned_hour = hour
        self.pruned_minute = minute
        self.pending.clear()
        self.pending_minute.clear()

    def report(self, hours, now=None):
        if type(hours) is not int or not 1 <= hours <= HOURS:
            raise ValueError('Invalid traffic reporting period.')
        now = int(time.time()) if now is None else now
        self.flush(now)
        first_hour = now // 3600 - hours + 1
        totals = self.db.execute("""
            SELECT route = 'transport', SUM(upload), SUM(download)
            FROM usage WHERE hour >= ? AND destination != '(upstream)' GROUP BY route = 'transport'
        """, (first_hour,))
        usage = {('transport' if exact else 'sampled'): {'upload': up, 'download': down}
                 for exact, up, down in totals}
        for kind in ('transport', 'sampled'):
            usage.setdefault(kind, {'upload': 0, 'download': 0})
        top = self.db.execute("""
            SELECT route, source, process, destination, SUM(upload), SUM(download)
            FROM usage WHERE hour >= ? AND route != 'transport' AND destination != '(upstream)'
            GROUP BY route, source, process, destination
            ORDER BY SUM(upload) + SUM(download) DESC LIMIT 25
        """, (first_hour,))
        fields = ('route', 'source', 'process', 'destination', 'upload', 'download')
        return {'ok': True, 'from': first_hour * 3600, 'lastSampleAt': self.last_sample,
                **usage,
                'top': [dict(zip(fields, row)) for row in top]}

    async def run(self, url, secret, hidden):
        failed = False
        next_flush = 0
        while True:
            try:
                try:
                    data = await asyncio.to_thread(controller.request, url, secret, '/connections')
                    self.sample(data.get('connections') or [], {h.lower().rstrip('.') for h in hidden}, int(time.time()))
                finally:
                    if time.monotonic() >= next_flush:
                        self.flush(int(time.time()))
                        next_flush = time.monotonic() + 5
                failed = False
            except (OSError, ValueError, KeyError, sqlite3.Error):
                if not failed:
                    LOG.warning('Traffic accounting could not record a sample.')
                failed = True
            await asyncio.sleep(1)

    def close(self):
        try:
            self.flush(int(time.time()))
        finally:
            self.db.close()
