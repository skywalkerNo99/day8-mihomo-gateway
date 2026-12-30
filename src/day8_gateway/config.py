"""Build native Mihomo configs from an unlocked profile, entirely in memory."""
import ipaddress
import json
from pathlib import Path
import secrets
import yaml

TRANSPORT='Day8-native'
EGRESS='Residual-egress'
PHYSICAL_DIRECT = 'Physical-direct'
DIRECT_DNS = 'https://223.5.5.5/dns-query'
APPLE_IPS=['17.0.0.0/8','2403:300::/32','2620:149::/32','2a01:b740::/32']
GOOGLE_RTC_IPS=['74.125.0.0/16','142.250.82.0/24','2001:4860:4864::/48']

def validate(payload):
    if not isinstance(payload,dict)or payload.get('schema')!=1:raise ValueError('Unsupported deployment profile schema.')
    day8=payload['day8'];res=payload['residual']
    if not isinstance(day8,dict)or not isinstance(res,dict):raise ValueError('Invalid deployment profile sections.')
    if day8['cipher']not in ['aes-128-gcm','aes-256-gcm']:raise ValueError('Unsupported Muon cipher.')
    for section,fields in [(day8,['server','server_password','user_password']),(res,['server','username','password'])]:
        for field in fields:
            if not isinstance(section.get(field),str)or not section[field]:raise ValueError('Missing deployment credential field.')
        if type(section.get('port'))is not int or not 1<=section['port']<=65535:raise ValueError('Invalid server port.')
    if not isinstance(payload.get('expected_exit_ip'),str):raise ValueError('expected_exit_ip is required.')
    ipaddress.ip_address(payload['expected_exit_ip'])
    if type(day8.get('max_padding',1024))is not int or not 0<=day8.get('max_padding',1024)<=4096:raise ValueError('Invalid padding limit.')
    return payload

def import_legacy(directory):
    directory=Path(directory)
    day8=json.loads((directory/'muon.json').read_text())
    cfg=json.loads((directory/'mihomo.json').read_text())
    res=next(p for p in cfg['proxies']if p.get('dialer-proxy')and p['type']=='socks5')
    return validate({'schema':1,'day8':{k:day8[k]for k in ['server','port','cipher','server_password','user_password','max_padding']if k in day8},
                     'residual':{k:res[k]for k in ['server','port','username','password']},'expected_exit_ip':res['server']})

RULES_DIR = Path(__file__).resolve().parents[2] / 'rules'
LOCAL_NETS = ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
              '169.254.0.0/16', '::1/128', 'fc00::/7', 'fe80::/10')
LOOPBACK_NETS = ('127.0.0.0/8', '::1/128')
LAN_NETS = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
            '169.254.0.0/16', 'fc00::/7', 'fe80::/10')


def local_rules(outbound):
    rules = []
    for subnet in LOOPBACK_NETS:
        kind = 'IP-CIDR6' if ':' in subnet else 'IP-CIDR'
        rules.append(f'{kind},{subnet},DIRECT,no-resolve')
    for subnet in LAN_NETS:
        kind = 'IP-CIDR6' if ':' in subnet else 'IP-CIDR'
        rules.append(f'{kind},{subnet},{outbound},no-resolve')
    return rules


def mainland_provider():
    return {'type': 'inline', 'behavior': 'ipcidr',
            'payload': (RULES_DIR / 'cn-networks.txt').read_text('ascii').splitlines()}


def mainland_rules(outbound):
    return [f'DOMAIN-SUFFIX,cn,{outbound}', f'RULE-SET,cn-networks,{outbound}']


def direct_only(cfg, *, physical):
    """Keep the TUN and UDP guards while bypassing both VPN hops and VPN DNS."""
    proxies = [p for p in cfg['proxies'] if p['name'] == PHYSICAL_DIRECT]
    outbound = (PHYSICAL_DIRECT if proxies else 'REJECT') if physical else 'DIRECT'
    if 'NETWORK,UDP,REJECT' in cfg['rules']:
        guard = cfg['rules'].index('NETWORK,UDP,REJECT')
        rules = cfg['rules'][:guard + 1]
    else:
        rules = [r for r in cfg['rules'] if r.endswith(',DIRECT') or r.endswith(',DIRECT,no-resolve')]
    if outbound != 'REJECT':
        rules.append(f'MATCH,{outbound}')
    nameservers = [f'{DIRECT_DNS}#{outbound}' if outbound != 'REJECT' else 'rcode://server_failure']
    dns = {**cfg['dns'], 'nameserver': nameservers, 'direct-nameserver': nameservers}
    return {**cfg, 'proxies': proxies, 'rules': [*rules, 'MATCH,REJECT'], 'dns': dns}


def bootstrap(payload, network='TCP'):
    day8 = payload['day8']
    try:
        ip = ipaddress.ip_address(day8['server'])
        target = f"IP-CIDR{'6' if ip.version == 6 else ''},{ip}/{ip.max_prefixlen},no-resolve"
    except ValueError:
        target = f"DOMAIN,{day8['server']}"
    return f"AND,((NETWORK,{network}),(DST-PORT,{day8['port']}),({target})),DIRECT"


def node_update(cfg, payload, node):
    """Keep both bootstrap targets reachable while verifying a TUN node change."""
    if not (cfg.get('tun') or {}).get('enable'):
        return cfg, cfg
    rules = list(cfg['rules'])
    staged_rules = list(cfg['rules'])
    changed = False
    for network in ('TCP', 'UDP'):
        previous = bootstrap(payload, network)
        replacement = bootstrap({**payload, 'day8': node}, network)
        if previous == replacement or previous not in rules:
            continue
        changed = True
        pos = rules.index(previous)
        rules[pos] = replacement
        spos = staged_rules.index(previous)
        staged_rules[spos:spos + 1] = [previous, replacement]
    if not changed:
        return cfg, cfg
    updated = {**cfg, 'rules': rules}
    staged = {**cfg, 'rules': staged_rules}
    return updated, staged


def nodes(payload, adapter_port, udp=False):
    res = payload['residual']
    udp_enabled = bool(udp)
    return [
        {'name': TRANSPORT, 'type': 'socks5', 'server': '127.0.0.1', 'port': adapter_port, 'udp': udp_enabled},
        {'name': EGRESS, 'type': 'socks5', **{k: res[k] for k in ('server', 'port', 'username', 'password')},
         'udp': udp_enabled, 'dialer-proxy': TRANSPORT},
    ]


def apply_routes(cfg, payload, adapter_port, rules_dir, udp=False):
    has_tun = (cfg.get('tun') or {}).get('enable')
    udp_enabled = bool(udp)
    rules = []
    if has_tun:
        if not udp_enabled:
            # A protected hostname can resolve to a private IP (split DNS or hosts).
            # Reject its UDP before a TUN-local DIRECT exception can match.
            rules.append('AND,((NETWORK,UDP),(RULE-SET,residential-domains)),REJECT')
        rules.append(bootstrap(payload, 'TCP'))
        if udp_enabled:
            rules.append(bootstrap(payload, 'UDP'))
        for subnet in LOCAL_NETS:
            kind = 'IP-CIDR6' if ':' in subnet else 'IP-CIDR'
            rules.append(f'{kind},{subnet},DIRECT,no-resolve')

    cfg['proxies'] = nodes(payload, adapter_port, udp=udp_enabled)
    for key in ('proxy-providers', 'proxy-groups', 'sub-rules', 'listeners', 'tunnels'):
        cfg.pop(key, None)
    day8_domains = yaml.safe_load((Path(rules_dir) / 'day8-domains.yaml').read_text()).get('payload') or []
    domains = yaml.safe_load((Path(rules_dir) / 'residential-domains.yaml').read_text())['payload']
    cfg['rule-providers'] = {}
    if day8_domains:
        cfg['rule-providers']['day8-domains'] = {'type': 'inline', 'behavior': 'domain', 'payload': day8_domains}
    cfg['rule-providers'].update({
        'residential-domains': {'type': 'inline', 'behavior': 'domain', 'payload': domains},
        'apple-ips': {'type': 'inline', 'behavior': 'ipcidr', 'payload': APPLE_IPS},
        'google-rtc-ips': {'type': 'inline', 'behavior': 'ipcidr', 'payload': GOOGLE_RTC_IPS},
    })
    if not udp_enabled:
        rules.append('NETWORK,UDP,REJECT')
    else:
        # Block HTTP/3 QUIC (UDP 443) so browsers stay on TCP HTTP/2 instead of
        # opening bursts of two-hop UDP associations while keeping WebRTC/STUN/TURN UDP open.
        rules.append('AND,((NETWORK,UDP),(DST-PORT,443)),REJECT')
    if day8_domains:
        rules.extend(f'RULE-SET,day8-domains,{out}' for out in (TRANSPORT, 'REJECT'))
    for name in ('residential-domains', 'apple-ips', 'google-rtc-ips'):
        suffix = ',no-resolve' if name != 'residential-domains' else ''
        rules.extend(f'RULE-SET,{name},{out}{suffix}' for out in (EGRESS, 'REJECT'))
    cfg['rules'] = [*rules, f'MATCH,{TRANSPORT}', 'MATCH,REJECT']
    cfg['mode'] = 'rule'
    # Keep explicit DNS listener settings when constructing a native config.
    dns = cfg.get('dns') or {}
    cfg['dns'] = {k: dns[k] for k in ('listen', 'fake-ip-range') if k in dns}
    cfg['dns'].update({'enable': True, 'enhanced-mode': 'fake-ip', 'ipv6': False,
                       'default-nameserver': ['1.1.1.1'],
                       'nameserver': [f'https://1.1.1.1/dns-query#{TRANSPORT}']})
    cfg['sniffer'] = {'enable': True, 'parse-pure-ip': True, 'sniff': {
        'TLS': {'ports': [443, 8443]}, 'HTTP': {'ports': [80, '8080-8880']},
        'QUIC': {'ports': [443, 8443]}}}
    return cfg


def native(payload, port=17890, adapter_port=17889, controller_port=17891, tun=False, bind='127.0.0.1', udp=False):
    validate(payload)
    cfg = {'mixed-port': port, 'allow-lan': bind != '127.0.0.1', 'bind-address': bind,
           'log-level': 'warning', 'ipv6': False, 'external-controller': f'127.0.0.1:{controller_port}',
           'secret': secrets.token_hex(24), 'tun': {'enable': tun, 'stack': 'system', 'auto-route': True,
           'auto-detect-interface': True, 'dns-hijack': ['any:53', 'tcp://any:53']}}
    return apply_routes(cfg, payload, adapter_port, RULES_DIR, udp=udp)
