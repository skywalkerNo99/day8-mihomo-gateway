"""Health of two explicit outbounds and bounded, credential-free connection logs."""
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from fnmatch import translate
from time import time
import re
from urllib.parse import urlencode

from . import config, controller

PROBE = 'https://www.gstatic.com/generate_204'
LOG_TIMEZONE = timezone(timedelta(hours=8))
HEALTH_INTERVAL = 30
RETRY_INTERVAL = 5
DEGRADED_INTERVAL = 15
FAILURE_THRESHOLD = 2


def snapshot(url, secret, *, probe_routes=True):
    def probe(name):
        try:
            query = urlencode({'url': PROBE, 'timeout': 5000})
            result = controller.request(url, secret, f'/proxies/{name}/delay?{query}')
            delay = result['delay']
            if type(delay) is int and delay >= 0:
                return {'online': True, 'ms': delay}
        except (OSError, ValueError, KeyError):
            pass
        return {'online': False, 'ms': None}

    names = [config.TRANSPORT, config.EGRESS]
    nodes = {}
    if probe_routes:
        with ThreadPoolExecutor(max_workers=2) as pool:
            nodes = dict(zip(names, pool.map(probe, names)))
    table = controller.request(url, secret, '/connections')
    return {'ok': True, 'nodes': nodes, 'connections': len(table.get('connections') or []),
            'upload': table.get('uploadTotal', 0), 'download': table.get('downloadTotal', 0)}


class HealthMonitor:
    """Background outbound health probe with debounced degradation reporting."""

    def __init__(self, endpoint_fn, *, interval=HEALTH_INTERVAL, retry_interval=RETRY_INTERVAL,
                 degraded_interval=DEGRADED_INTERVAL, failure_threshold=FAILURE_THRESHOLD):
        self.endpoint_fn = endpoint_fn
        self.interval = interval
        self.retry_interval = retry_interval
        self.degraded_interval = degraded_interval
        self.failure_threshold = failure_threshold
        self.paused = False
        self.nodes = {}
        self.checked_at = None
        self.degraded_since = None
        self.connections = 0
        self.upload = 0
        self.download = 0
        self.wakeup = asyncio.Event()
        self._probe_lock = asyncio.Lock()

    def status(self, routing_mode):
        degraded_nodes = ([] if routing_mode == 'direct' else
                          [name for name in (config.TRANSPORT, config.EGRESS)
                           if self.nodes.get(name, {}).get('failures', 0) >= self.failure_threshold])
        return {
            'ok': True,
            'routingMode': routing_mode,
            'nodes': {} if routing_mode == 'direct' else {
                name: dict(entry) for name, entry in self.nodes.items()
            },
            'connections': self.connections,
            'upload': self.upload,
            'download': self.download,
            'checkedAt': self.checked_at,
            'degraded': bool(degraded_nodes),
            'degradedNodes': degraded_nodes,
            'degradedSince': self.degraded_since if degraded_nodes else None,
        }

    def _record(self, result, *, probe_routes):
        self.connections = result.get('connections', 0)
        self.upload = result.get('upload', 0)
        self.download = result.get('download', 0)
        self.checked_at = time()
        if not probe_routes:
            self.nodes = {}
            self.degraded_since = None
            return
        for name in (config.TRANSPORT, config.EGRESS):
            sample = (result.get('nodes') or {}).get(name) or {'online': False, 'ms': None}
            if sample.get('online'):
                failures = 0
            else:
                failures = self.nodes.get(name, {}).get('failures', 0) + 1
            self.nodes[name] = {'online': bool(sample.get('online')), 'ms': sample.get('ms'), 'failures': failures}
        if any(entry['failures'] >= self.failure_threshold for entry in self.nodes.values()):
            self.degraded_since = self.degraded_since or self.checked_at
        else:
            self.degraded_since = None

    async def probe_now(self, routing_mode):
        async with self._probe_lock:
            url, secret = self.endpoint_fn()
            probe_routes = routing_mode == 'day8'
            result = await asyncio.to_thread(snapshot, url, secret, probe_routes=probe_routes)
            self._record(result, probe_routes=probe_routes)
            return self.status(routing_mode)

    async def pause(self, paused):
        self.paused = bool(paused)
        if self.paused:
            self.nodes = {}
            self.degraded_since = None
        self.wakeup.set()

    def trigger(self):
        self.wakeup.set()

    async def run(self, routing_mode_fn):
        while True:
            self.wakeup.clear()
            mode = routing_mode_fn()
            if not self.paused and mode == 'day8':
                with suppress(OSError, ValueError, KeyError):
                    await self.probe_now(mode)
            if self.paused or mode != 'day8':
                delay = self.interval
            elif any(0 < entry['failures'] < self.failure_threshold for entry in self.nodes.values()):
                delay = self.retry_interval
            elif any(entry['failures'] >= self.failure_threshold for entry in self.nodes.values()):
                delay = self.degraded_interval
            else:
                delay = self.interval
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wakeup.wait(), delay)


def connection_line(line, hidden):
    match = re.search(r'\[(TCP|UDP)\]\s+\S+\s+-->\s+([a-zA-Z0-9.:_\[\]-]{1,270})\s+.*?\busing\s+(Day8-native|Residual-egress|REJECT|DIRECT|Physical-direct)\b', line)
    if match:
        network, target, route = match.groups()
        if any(host.lower() in target.lower() for host in hidden):
            target = '<upstream>'
        if route == 'Physical-direct':
            route = 'DIRECT'
        return f'[{network}] {target} via {route}'


def timestamped_connection_line(line, hidden):
    entry = connection_line(line, hidden)
    if entry and '<upstream>' not in entry:
        return f'{datetime.now(LOG_TIMEZONE).isoformat(timespec="milliseconds")} {entry}'


class DomainJournal:
    """Bounded in-memory stream of routing decisions. Store only allowlisted fields."""
    def __init__(self, capacity=1500):
        self.entries = deque(maxlen=capacity)
        self.sequence = 0

    def append(self, line, hidden):
        entry = connection_line(line, hidden)
        outcome = 'routed'
        if entry:
            if '<upstream>' in entry:
                return
            network, target, _, route = entry.split()
            matched = re.search(r'\bmatch ([\w.(),:+/ &|-]{1,300}) using ', line, re.IGNORECASE)
            rule_name = matched[1] if matched else None
        else:
            # Dial errors may contain proxy endpoints and diagnostics. Retain only safe fields.
            failure = re.search(r'\[(TCP|UDP)\] dial (Day8-native|Residual-egress|REJECT|Physical-direct) '
                                r'\(match ([\w.(),:+/ &|-]{1,300})\) \S+ --> ([a-zA-Z0-9.:_\[\]-]{1,270}) ', line)
            if not failure:
                return
            protocol, route, rule_name, target = failure.groups()
            if any(h.lower() in target.lower() for h in hidden):
                return
            if route == 'Physical-direct':
                route = 'DIRECT'
            network = '[' + protocol + ']'
            outcome = 'failed'
        host, sep, port = target.rpartition(':')
        if not sep or not port.isdigit():
            return
        host = host.strip('[]').lower()
        self.sequence += 1
        self.entries.append({'id': self.sequence, 'at': time(), 'host': host, 'port': int(port),
                             'network': network[1:-1], 'route': route, 'matched': rule_name,
                             'outcome': 'rejected' if route == 'REJECT' else outcome})

    def search(self, query):
        query = query.strip().lower()
        if len(query) > 253:
            raise ValueError('查询过长')
        # Literal substring by default. Only * and ? are special in wildcard mode.
        if '*' in query or '?' in query:
            pattern = re.compile(translate(query.replace('[', '[[]')))
            matches = pattern.fullmatch
        else:
            matches = lambda host: query in host
        return {'ok': True, 'events': [e for e in reversed(self.entries) if matches(e['host'])]}
