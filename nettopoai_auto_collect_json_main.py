#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NetTopoAI collector primitives for EVE-NG and pfSense.

The dashboard uses these parsers and device collectors through
``monitoring/live_eve.py``.  Run ``python app.py`` for the unified service;
running ``main_auto`` at the same time would create a second EVE login and can
replace the dashboard session.
"""

import argparse
import getpass
import ipaddress
import json
import os
import re
import sys
import time
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, quote
import requests

# Python 3.13+ dùng bản tương thích vì telnetlib đã rời thư viện chuẩn.
if sys.version_info >= (3, 13):
    try:
        from telnetlib3.telnetlib import Telnet
    except ImportError:
        raise SystemExit(
            "Install Telnet support: python -m pip install -U telnetlib3"
        ) from None
else:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from telnetlib import Telnet

def _local_settings():
    """Read lab-specific connection details from the ignored local settings file."""
    try:
        return json.loads((Path(__file__).resolve().parent / "monitoring/live_settings.json")
                          .read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


LOCAL_SETTINGS = _local_settings()
_eve_host = os.getenv("NETTOPO_EVE_HOST", str(LOCAL_SETTINGS.get("eve_host") or ""))
HOST = urlparse(_eve_host).hostname if "://" in _eve_host else _eve_host
USER = os.getenv("NETTOPO_EVE_USER", str(LOCAL_SETTINGS.get("eve_user") or ""))
PASSWORD = os.getenv("NETTOPO_EVE_PASSWORD", str(LOCAL_SETTINGS.get("eve_password") or ""))
LAB_PATH = str(LOCAL_SETTINGS.get("lab") or "")

# Output follows the project directory by default, so the live monitor and
# dashboard always read/write the same JSON tree on any machine.
OUTPUT_DIR = Path(os.getenv("NETTOPO_OUTPUT_DIR", str(Path(__file__).resolve().parent / "json")))

PFSENSE_SSH = {
    name: (str(target["host"]), int(target["port"]))
    for name, target in (LOCAL_SETTINGS.get("pfsense_ssh") or {}).items()
    if isinstance(target, dict) and target.get("host") and target.get("port")
}
PFSENSE_USER = os.getenv("NETTOPO_PFSENSE_USER", str(LOCAL_SETTINGS.get("pfsense_user") or ""))
PFSENSE_PASSWORD = os.getenv("NETTOPO_PFSENSE_PASSWORD", str(LOCAL_SETTINGS.get("pfsense_password") or ""))
PFSENSE_KEY_FILE = None
SSH_KNOWN_HOSTS = None

NETWORK_SEGMENTS_PLAN = {
    "management_vmnet8": "192.168.30.0/24",
    "interconnect_subnet_pool": "172.16.20.0/24",
    "internal_ip_plan_summary": "10.100.0.0/16",
}

CANONICAL = {
    "fw_external": ("fw_external", "FW_external", "firewall"),
    "fw_internal": ("fw_internal", "FW_internal", "firewall"),
    "coreswitch": ("core_switch", "Core_Switch", "l3_switch"),
    "core_switch": ("core_switch", "Core_Switch", "l3_switch"),
    "router_center": ("router_center", "Router_Center", "router"),
    "bo1": ("bo1", "BO1", "router"),
    "bo2": ("bo2", "BO2", "router"),
    "bo3": ("bo3", "BO3", "router"),
    "hs": ("switch_hs", "HS", "l2_switch"),
    "sw1": ("sw1", "Sw1", "l2_switch"),
    "sw2": ("sw2", "Sw2", "l2_switch"),
    "sw3": ("sw3", "Sw3", "l2_switch"),
}
HOST_NAMES = {"it": "VPC_IT", "kt": "VPC_KT", "guess": "VPC_GUESS"}

# ================================================================

def payload_data(obj):
    if isinstance(obj, dict):
        if obj.get('status') == 'error':
            raise RuntimeError(str(obj.get('message', obj)))
        return obj.get('data', obj)
    return obj

def api(session, url):
    r = session.get(url, timeout=25)
    r.raise_for_status()
    return payload_data(r.json())

def login(base):
    s = requests.Session()
    r = s.post(base + '/api/auth/login', json={'username': USER, 'password': PASSWORD, 'html5': '-1'}, timeout=25)
    r.raise_for_status()
    resp = r.json()
    if resp.get('status') != 'success':
        raise RuntimeError('EVE login failed: ' + str(resp))
    return s

def keyed_items(raw):
    if isinstance(raw, list):
        return [(str(x.get('id', i)) if isinstance(x, dict) else str(i), x) for i, x in enumerate(raw)]
    if isinstance(raw, dict):
        return [(str(k), v) for k, v in raw.items()]
    return []

def endpoint(s, base, path, warnings_list):
    try:
        return api(s, base + path)
    except Exception as e:
        warnings_list.append(f'{path}: {e}')
        return None

def normalize_ports(node):
    res = []
    groups = node.get('_api_interfaces')
    if not isinstance(groups, (dict, list)):
        groups = {'ethernet': node.get('ethernet'), 'serial': node.get('serial')}
    if isinstance(groups, dict) and isinstance(groups.get('data'), (dict, list)):
        groups = groups['data']
    if isinstance(groups, dict) and 'interfaces' in groups:
        groups = groups['interfaces']
    if isinstance(groups, dict) and any(k in groups for k in ('ethernet', 'serial')):
        iterable = [(k, groups.get(k)) for k in ('ethernet', 'serial')]
    else:
        iterable = [('ethernet', groups)]
    for kind, group in iterable:
        for key, raw in keyed_items(group):
            if not isinstance(raw, dict):
                continue
            label = raw.get('name') or raw.get('interface') or raw.get('label') or str(key)
            net = raw.get('network_id', raw.get('network'))
            if isinstance(net, dict):
                net = net.get('id')
            if net in ('', 0, '0', None):
                net = None
            res.append({'id': str(key), 'name': str(label), 'kind': kind,
                        'network_id': str(net) if net is not None else None,
                        'connected': net is not None, 'raw': raw})
    return res

def telnet_port(node):
    for field in ('console', 'port', 'telnet_port'):
        v = node.get(field)
        if isinstance(v, int) and v > 1023:
            return v
        if isinstance(v, str) and v.isdecimal() and int(v) > 1023:
            return int(v)
    url = str(node.get('url') or '')
    try:
        parsed = urlparse(url)
        if parsed.scheme == 'telnet' and parsed.port:
            return parsed.port
    except ValueError:
        pass
    return None

def console_commands(host, port, command_runner=None):
    cmds = ['show ip interface brief', 'show running-config', 'show ip route',
            'show vlan brief', 'show interfaces trunk', 'show cdp neighbors detail',
            'show interfaces status', 'show interfaces', 'show ip ospf neighbor',
            'show ip ospf interface brief', 'show ip route ospf', 'show ip protocols']
    if command_runner is not None:
        result = {cmd: command_runner(cmd) for cmd in cmds}
        if not ('interface ' in result['show running-config'] or 'version ' in result['show running-config']):
            raise RuntimeError('No usable running-config returned from IOS')
        return result
    ansi = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
    def clean_ansi(s): return ansi.sub('', s).replace('\r', '')
    with Telnet(host, port, timeout=10) as tn:
        def read(seconds=2):
            return clean_ansi(tn.read_until(b'__NETTOPO_AI_UNLIKELY__', timeout=seconds).decode('utf-8', 'replace'))
        tn.write(b'\r\n')
        prompt_text = read(2)
        if re.search(r'(?:Username|Password|login):\s*$', prompt_text, re.I):
            raise RuntimeError('Console requires login; configure device credentials separately')
        if not re.search(r'[>#]\s*$', prompt_text):
            tn.write(b'\r\n'); prompt_text += read(1.5)
        if re.search(r'>\s*$', prompt_text):
            tn.write(b'enable\r\n'); prompt_text = read(1.5)
        if not re.search(r'#\s*$', prompt_text):
            raise RuntimeError('No IOS privileged (#) prompt; console may be busy, booting, or password protected')
        def command(cmd, duration=4):
            tn.write((cmd + '\r\n').encode('ascii'))
            out = read(duration)
            for _ in range(6):
                if re.search(r'(?:^|\n)[^\n\r]*#\s*$', out):
                    break
                out += read(1.2)
            lines = out.splitlines()
            lines = [v for v in lines if v.strip() != cmd]
            if lines and re.fullmatch(r'[^\s]+#\s*', lines[-1].strip()):
                lines.pop()
            return '\n'.join(lines).strip()
        command('terminal length 0', 1)
        # OSPF: thu thap bang chung ve Neighbor, Area va cac OSPF route.
        # Luu y: khong co output (do loi CLI) KHONG dong nghia Neighbor DOWN.
        result = {cmd: command(cmd, 6 if cmd == 'show interfaces' else 5 if cmd == 'show running-config' else 3) for cmd in cmds}
        rc = result['show running-config']
        if not ('interface ' in rc or 'version ' in rc):
            raise RuntimeError('No usable running-config returned from IOS')
        return result

# ======== MAC address utilities — only MAC actually observed via CLI ========
def normalize_mac(value):
    """Convert Cisco aabb.ccdd.eeff / aa-bb-cc-dd-ee-ff / aa:bb:... to aa:bb:..."""
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    if re.fullmatch(r"(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}", candidate):
        hexdigits = candidate.replace('.', '')
    elif re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", candidate):
        hexdigits = candidate.replace(':', '')
    elif re.fullmatch(r"(?:[0-9a-f]{2}-){5}[0-9a-f]{2}", candidate):
        hexdigits = candidate.replace('-', '')
    else:
        return None
    return ':'.join(hexdigits[i:i+2] for i in range(0, 12, 2))


def parse_cisco_interface_macs(raw):
    """Get each LOCAL interface MAC from Cisco 'show interfaces'.

    MACs from ARP/CDP tables are intentionally excluded (they belong to neighbors).
    """
    macs = {}
    current = None
    mac_token = r"((?:[0-9a-f]{4}\.){2}[0-9a-f]{4}|(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2})"
    for line in (raw or '').splitlines():
        header = re.match(r"^([A-Za-z][A-Za-z0-9./:-]+)\s+is\s+(?:up|down|administratively down|reset|testing|unknown)\b", line, re.I)
        if header:
            current = header.group(1)
        if not current:
            continue
        # IOS: 'Hardware is Ethernet, address is aabb.ccdd.eeff (bia ...)'
        match = re.search(r"\baddress\s+is\s+" + mac_token, line, re.I)
        if not match:
            match = re.search(r"\bMAC address\s*(?:is|:)\s*" + mac_token, line, re.I)
        if match:
            mac = normalize_mac(match.group(1))
            if mac:
                macs[key_name(current)] = mac
    return macs

def parse_ios_config(text):
    interfaces, vlans, static_routes = {}, {}, []
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r'^interface\s+(\S+)', line, re.I)
        if m:
            current = m.group(1)
            interfaces.setdefault(current, {'name': current, 'ip_addresses': [], 'shutdown_configured': False,
                                            'switchport_mode': None, 'access_vlan': None,
                                            'allowed_vlans': None, 'dot1q_vlan': None,
                                            'description': None, 'commands': []})
            continue
        if line == '!' or (raw and not raw[0].isspace()):
            current = None
        if current:
            iface = interfaces[current]
            iface['commands'].append(line)
            ip = re.match(r'^ip address\s+(\S+)\s+(\S+)', line, re.I)
            if ip: iface['ip_addresses'].append({'address': ip.group(1), 'mask': ip.group(2)})
            if line == 'shutdown': iface['shutdown_configured'] = True
            if line == 'no shutdown': iface['shutdown_configured'] = False
            mode = re.match(r'^switchport mode\s+(\S+)', line, re.I)
            if mode: iface['switchport_mode'] = mode.group(1)
            access = re.match(r'^switchport access vlan\s+(\d+)', line, re.I)
            if access: iface['access_vlan'] = int(access.group(1))
            allowed = re.match(r'^switchport trunk allowed vlan\s+(.+)$', line, re.I)
            if allowed: iface['allowed_vlans'] = allowed.group(1)
            tag = re.match(r'^encapsulation dot1[qQ]\s+(\d+)', line, re.I)
            if tag: iface['dot1q_vlan'] = int(tag.group(1))
            descr = re.match(r'^description\s+(.+)', line, re.I)
            if descr: iface['description'] = descr.group(1)
            continue
        vlan = re.match(r'^vlan\s+(\d+)$', line, re.I)
        if vlan: vlans[int(vlan.group(1))] = {'id': int(vlan.group(1))}
        route = re.match(r'^ip route\s+(.+)$', line, re.I)
        if route: static_routes.append(route.group(1))
    return {'interfaces': interfaces, 'vlans_defined': list(vlans.values()), 'static_routes': static_routes}

def parse_ip_brief(text):
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[0].lower() in ('interface', 'ip-interface'):
            continue
        if parts[2].upper() not in ('YES', 'NO'):
            continue
        name = parts[0]
        status = ' '.join(parts[4:-1]).lower()
        protocol = parts[-1].lower()
        result[name] = {'interface': name, 'ip': None if parts[1] == 'unassigned' else parts[1],
                        'oper_status': 'down' if 'down' in status else 'up' if status == 'up' else 'unknown',
                        'admin_status': 'down' if 'administratively' in status else 'up' if status in ('up', 'down') else 'unknown',
                        'protocol_status': protocol, 'raw_status': status}
    return result

def parse_vlan_brief(text):
    result = []
    for line in text.splitlines():
        m = re.match(r'^\s*(\d+)\s+(\S+)\s+(active|suspended|act/unsup|shutdown)\b\s*(.*)$', line, re.I)
        if m: result.append({'id': int(m.group(1)), 'name': m.group(2), 'status': m.group(3), 'ports': m.group(4).strip()})
    return result

def parse_vpc_show_ip(text):
    ips = []
    for line in text.splitlines():
        if re.search(r'IP/MASK|GATEWAY|DNS', line, re.I):
            ips.append(line.strip())
    return {'ip_lines': ips, 'raw_output': text}

def vpc_node_status(raw_status):
    state = str(raw_status).strip().lower()
    if state in ('2', 'running'):
        return 'up'
    if state in ('0', 'stopped'):
        return 'down'
    return 'not_observed'

def interface_runtime_state(raw):
    """Normalize any runtime/link state exposed by an EVE interface record."""
    if not isinstance(raw, dict):
        return 'unknown'
    for key in ('oper_status', 'link_status', 'status', 'state', 'runtime_status'):
        value = raw.get(key)
        if value is None:
            continue
        text = str(value).strip().lower()
        if text in ('1', '2', 'up', 'running', 'active', 'connected', 'on', 'yes'):
            return 'up'
        if text in ('0', 'down', 'stopped', 'inactive', 'disconnected', 'off', 'no'):
            return 'down'
    return 'unknown'

def classify_gateway_ping(output, target):
    address = re.escape(target)

    reply = re.search(
        rf'(?mi)^\s*(?:\d+ bytes from|reply from)\s+{address}\b', output
    )
    timeouts = re.findall(
        rf'(?mi)^\s*{address}\s+icmp_seq=(\d+)\s+timeout\s*$', output
    )
    arp_failure = re.search(
        rf'(?mi)^\s*(?:host \({address}\) not reachable|no route to host)\s*$', output
    )

    if reply:
        return 'reachable'
    if len(set(timeouts)) >= 2 or arp_failure:
        return 'unreachable'
    return 'unknown'

# VPCS redraws its prompt with an extra CR before the name (e.g.
# b'\r\n\rVPCS> '). Match raw Telnet bytes, before CR normalization.
VPCS_PROMPT = rb'(?m)^\r*[^\r\n>]+>[ \t]*\r?$'


def vpcs_gateway_ping_command(target):
    # Two packets, 1 s response budget each, 200 ms between packets.
    # Shared by live probes and full collection so their checks agree.
    return f'ping {target} -c 2 -w 1000 -i 200'


def vpc_commands(host, port, *, probe_gateway=False):
    with Telnet(host, port, timeout=10) as tn:
        def read(seconds):
            return (
                tn.read_until(b'__NETTOPO_UNLIKELY__', timeout=seconds)
                .decode('utf-8', 'replace')
                .replace('\r', '')
            )

        tn.write(b'\r\n')
        read(1)

        result = {}
        for cmd in ('show ip', 'show arp'):
            tn.write((cmd + '\r\n').encode())
            result[cmd] = read(2.5).strip()

        probe = {'status': 'unknown'}
        result['gateway_probe'] = probe

        if not probe_gateway:
            return result

        config = parse_vpc_structured(result['show ip'])
        try:
            gateway = ipaddress.IPv4Address(config['gateway'])
            source = ipaddress.IPv4Address(config['ip_addresses'][0]['address'])
        except (ValueError, IndexError):
            return result

        if gateway.is_unspecified or source.is_unspecified or gateway == source:
            return result

        target = str(gateway)
        probe['target'] = target

        try:
            tn.write((vpcs_gateway_ping_command(target) + '\r\n').encode())
            matched, _, raw = tn.expect([VPCS_PROMPT], timeout=12)
        except (OSError, EOFError):
            return result

        if matched >= 0:
            probe['status'] = classify_gateway_ping(
                raw.decode('utf-8', 'replace'), target
            )

        return result

def enrich_nodes(nodes):
    for node in nodes:
        commands = node['config']['commands']
        if node['config']['status'] == 'ok' and 'show running-config' in commands:
            parsed = parse_ios_config(commands.get('show running-config', ''))
            live = parse_ip_brief(commands.get('show ip interface brief', ''))
            # Lấy MAC interface thật, KHÔNG lấy bảng ARP/MAC của neighbor.
            local_macs = parse_cisco_interface_macs(commands.get('show interfaces', ''))
            for name, state in live.items():
                iface = parsed['interfaces'].setdefault(name, {'name': name, 'ip_addresses': []})
                iface['runtime'] = state
            for ifname, iface in parsed['interfaces'].items():
                iface['mac_address'] = local_macs.get(key_name(ifname))
            parsed['vlan_runtime'] = parse_vlan_brief(commands.get('show vlan brief', ''))
            parsed['routes_raw'] = commands.get('show ip route', '')
            parsed['trunks_raw'] = commands.get('show interfaces trunk', '')
            parsed['ospf_neighbors_raw'] = commands.get('show ip ospf neighbor', '')
            parsed['ospf_interfaces_raw'] = commands.get('show ip ospf interface brief', '')
            parsed['ospf_routes_raw'] = commands.get('show ip route ospf', '')
            parsed['ospf_protocols_raw'] = commands.get('show ip protocols', '')
            node['observed'] = parsed
        elif node['config']['status'] == 'ok' and 'show ip' in commands:
            node['observed'] = {'vpc': parse_vpc_show_ip(commands['show ip'])}
        else:
            node['observed'] = {'collection_status': 'unknown', 'reason': node['config']['error']}
        runtime = node.get('observed', {}).get('interfaces', {})
        for port in node['interfaces']:
            match = runtime.get(port['name'])
            port['runtime'] = match.get('runtime') if match else None
            port['ip_addresses'] = match.get('ip_addresses', []) if match else []
            port['vlan'] = ({'access': match.get('access_vlan'), 'mode': match.get('switchport_mode'),
                             'dot1q': match.get('dot1q_vlan')} if match else None)
            port['status_confidence'] = 'cli_observed' if port['runtime'] else 'unknown'

def parse_vpc_structured(text):
    info = {'ip_addresses': [], 'gateway': None, 'mac': None, 'raw_output': text}
    m = re.search(r'(?:IP/MASK|IP address)\s*:?\s*(\d{1,3}(?:\.\d{1,3}){3})/(\d{1,2})', text, re.I)
    if m:
        info['ip_addresses'].append({'address': m.group(1), 'prefix_length': int(m.group(2)), 'source': 'vpcs_show_ip'})
    gw = re.search(r'(?:GATEWAY|Gateway)\s*:?\s*(\d{1,3}(?:\.\d{1,3}){3})', text, re.I)
    if gw: info['gateway'] = gw.group(1)
    mac = re.search(r'\b(?:MAC|MAC address)\s*:?\s*([0-9a-f]{2}(?::[0-9a-f]{2}){5})', text, re.I)
    if mac: info['mac'] = normalize_mac(mac.group(1))
    return info

def build_device_interfaces(node):
    observed = node.get('observed', {})
    configured = observed.get('interfaces', {})
    by_name = {}
    for port in node['interfaces']:
        name = port['name']
        by_name[name] = {
            'name': name,
            'interface_type': 'physical',
            'eve_port_id': port['id'],
            'network_id': port['network_id'],
            'connected_to': [],
            'configured': {'ip_addresses': None, 'description': None, 'shutdown': None,
                           'switchport_mode': None, 'access_vlan': None, 'allowed_vlans': None,
                           'dot1q_vlan': None, 'commands': None},
            'observed': {'ip': None, 'admin_status': 'unknown',
                         'oper_status': 'unknown', 'protocol_status': 'unknown',
                         'source': None},
            'collection_status': 'not_collected'
        }
    for name, obj in configured.items():
        item = by_name.setdefault(name, {
            'name': name, 'interface_type': 'subinterface' if '.' in name else 'physical',
            'eve_port_id': None, 'network_id': None, 'connected_to': [],
            'configured': {}, 'observed': {}, 'collection_status': 'not_collected'
        })
        if '.' in name:
            item['interface_type'] = 'subinterface'
            item['parent_interface'] = name.split('.', 1)[0]
        item['configured'] = {
            'ip_addresses': obj.get('ip_addresses', []),
            'description': obj.get('description'),
            'shutdown': obj.get('shutdown_configured'),
            'switchport_mode': obj.get('switchport_mode'),
            'access_vlan': obj.get('access_vlan'),
            'allowed_vlans': obj.get('allowed_vlans'),
            'dot1q_vlan': obj.get('dot1q_vlan'),
            'commands': obj.get('commands', []),
        }
        rt = obj.get('runtime')
        if rt:
            item['observed'] = {
                'ip': rt['ip'], 'admin_status': rt['admin_status'],
                'oper_status': rt['oper_status'], 'protocol_status': rt['protocol_status'],
                'raw_status': rt['raw_status'], 'source': 'show ip interface brief',
                'mac_address': obj.get('mac_address')
            }
        else:
            item['observed'] = {'ip': None, 'admin_status': 'unknown',
                'oper_status': 'unknown', 'protocol_status': 'unknown', 'source': None,
                'mac_address': obj.get('mac_address')}
        item['collection_status'] = 'ok' if rt or obj.get('commands') is not None else 'partial'
    vpc = observed.get('vpc')
    if vpc:
        v = parse_vpc_structured(vpc.get('raw_output', ''))
        port = next((x for x in by_name.values() if x['name'].lower() == 'eth0'), None)
        if port is not None:
            port['observed']['ip'] = v['ip_addresses'][0]['address'] if v['ip_addresses'] else None
            port['observed']['source'] = 'vpcs show ip' if v['ip_addresses'] else None
            port['observed']['admin_status'] = 'unknown'
            port['observed']['oper_status'] = 'unknown'
            port['observed']['protocol_status'] = 'unknown'
            port['observed']['mac_address'] = v.get('mac')
            port['vpc'] = v
            port['collection_status'] = 'partial'
    return list(by_name.values())

def build_neighbor_details(nodes, links):
    by_id = {str(n['id']): n for n in nodes}
    for link in links:
        if link.get('kind') != 'point_to_point':
            continue
        a, b = link['source'], link['target']
        for src, dest in ((a, b), (b, a)):
            n = by_id.get(str(src['node_id']))
            if not n: continue
            for interface in n['device_interfaces']:
                if interface['name'] == src['interface']:
                    interface['connected_to'].append({
                        'device_id': dest['node_id'], 'device': dest['node_name'],
                        'interface': dest['interface'], 'network_id': link['network_id'],
                        'source': 'eve_ng_topology', 'connectivity_confirmed': False
                    })

def graph(nodes, networks):
    groups = {}
    for node in nodes:
        for iface in node['interfaces']:
            netid = iface['network_id']
            if netid is not None:
                groups.setdefault(netid, []).append({'node_id': node['id'], 'node_name': node['name'], 'interface': iface['name']})
    attachments = []
    links = []
    for netid, endpoints in groups.items():
        for ep in endpoints:
            attachments.append({'network_id': netid, **ep})
        if len(endpoints) == 2:
            links.append({'id': f'network:{netid}', 'network_id': netid,
                          'source': endpoints[0], 'target': endpoints[1], 'kind': 'point_to_point'})
        elif len(endpoints) > 2:
            links.append({'id': f'network:{netid}', 'network_id': netid,
                          'endpoints': endpoints, 'kind': 'multi_access_segment'})
    return attachments, links

def parse_pfsense_ifconfig(output):
    found = []
    for section in re.split(r'(?=^[A-Za-z0-9_.:-]+: flags=)', output, flags=re.M):
        m = re.match(r'^([A-Za-z0-9_.:-]+): flags=\d+<([^>]*)>', section)
        if not m:
            continue
        name, flags = m.groups()
        ipv4 = []
        for a in re.finditer(r'^\s+inet (\d+\.\d+\.\d+\.\d+) netmask (0x[0-9a-fA-F]+|\d+\.\d+\.\d+\.\d+)', section, re.M):
            mask = a.group(2)
            try:
                prefix = bin(int(mask,16)).count('1') if mask.startswith('0x') else ipaddress.IPv4Network('0.0.0.0/'+mask).prefixlen
            except Exception:
                prefix = None
            ipv4.append({'address':a.group(1),'prefix_length':prefix})
        mac = re.search(r'^\s+ether ([0-9a-f:]{17})', section, re.M|re.I)
        media = re.search(r'^\s+media: (.+)$', section, re.M)
        status = re.search(r'^\s+status: (\S+)', section, re.M)
        found.append({'name':name, 'ipv4':ipv4, 'mac':mac.group(1) if mac else None,
                      'admin_status':'up' if 'UP' in flags.split(',') else 'down',
                      'link_status':status.group(1).lower() if status else 'unknown',
                      'media':media.group(1).strip() if media else None})
    return found

def read_ssh_shell(host, port, username, password, key_file, known_hosts, timeout=18, commands=None):
    try:
        import paramiko
    except ImportError as e:
        raise RuntimeError('Install SSH dependency: python -m pip install paramiko') from e
    client = paramiko.SSHClient()
    #client.load_system_host_keys()
    #if known_hosts:
    #    client.load_host_keys(str(Path(known_hosts).expanduser()))
    
    # FIX: Tu dong chap nhan Host Key moi de khong bi chan boi known_hosts
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    
    commands = commands or {
        'ifconfig': 'ifconfig -a',
        'routing_table': 'netstat -rn -f inet',
        'firewall_rules_active': 'pfctl -P -sr',
        'nat_rules_active': 'pfctl -sn',
        'firewall_status': 'pfctl -s info',
        'gateway_to_internet': 'route -n get 8.8.8.8',
        'hostname': 'hostname',
    }
    outputs = {}
    try:
        client.connect(hostname=host, port=port, username=username,
                       password=password if not key_file else None,
                       key_filename=key_file or None,
                       look_for_keys=bool(key_file), allow_agent=bool(key_file),
                       timeout=timeout, auth_timeout=timeout, banner_timeout=timeout)
        ch = client.invoke_shell(width=220, height=1000)
        ch.settimeout(1.0)
        def receive_until(token=None, max_wait=timeout):
            import time as _time
            end = _time.monotonic() + max_wait
            buf = ''
            while _time.monotonic() < end:
                if ch.recv_ready():
                    buf += ch.recv(65535).decode('utf-8', 'replace')
                    if token and re.search(r"(?m)^" + re.escape(token) + r"\s*$", buf):
                        return buf
                else:
                    _time.sleep(.08)
            if token:
                raise TimeoutError('SSH shell did not return expected completion marker')
            return buf
        banner = receive_until(max_wait=3)
        if 'Enter an option' in banner or 'Shell' in banner and 'Assign Interfaces' in banner:
            ch.send('8\n')
            receive_until(max_wait=2)
        for label, cmd in commands.items():
            tag = 'NETTOPO_' + uuid.uuid4().hex[:16]
            marker_begin = tag + '_BEGIN'
            marker_end = tag + '_END'
            ch.send("printf '%s\\n' " + marker_begin + '; ' + cmd + "; printf '%s\\n' " + marker_end + '\n')
            raw = receive_until(marker_end, max_wait=timeout)
            start = re.search(r'(?m)^' + re.escape(marker_begin) + r'\s*$', raw)
            content = raw[start.end():] if start else raw
            end_match = re.search(r'(?m)^' + re.escape(marker_end) + r'\s*$', content)
            if end_match:
                content = content[:end_match.start()]
            outputs[label] = content.strip()
        ch.close()
        return outputs
    finally:
        client.close()

def parse_pfsense_routes(raw):
    routes = []
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[0].lower() in ('destination', 'routing', 'internet:'):
            continue
        if not ('/' in fields[0] or fields[0] == 'default' or re.match(r'^\d{1,3}(?:\.\d{1,3}){3}$', fields[0])):
            continue
        routes.append({'destination': fields[0], 'gateway': fields[1],
                       'flags': fields[2], 'interface': fields[3] if len(fields) == 4 else fields[-1],
                       'raw': line.strip(), 'source': 'netstat -rn -f inet'})
    return routes

def parse_pf_rule_lines(raw, nat=False):
    rules = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith('No ALTQ') or line.startswith('pfctl:'):
            continue
        action = re.match(r'^(pass|block|match|nat|rdr|binat|no nat|no rdr)\b', line, re.I)
        if not action:
            continue
        iface = re.search(r'\bon\s+(\S+)', line)
        source = re.search(r'\bfrom\s+(\S+)', line)
        dest = re.search(r'\bto\s+(\S+)', line)
        translate = re.search(r'->\s+(\S+)', line)
        proto = re.search(r'\bproto\s+(\S+)', line)
        quick = bool(re.search(r'\bquick\b', line))
        rules.append({'action': action.group(1).lower(), 'interface': iface.group(1) if iface else None,
                      'source': source.group(1) if source else None,
                      'destination': dest.group(1) if dest else None,
                      'protocol': proto.group(1) if proto else 'any_or_unspecified',
                      'translation': translate.group(1) if translate else None,
                      'quick': quick, 'raw': line, 'source_command': 'pfctl -sn' if nat else 'pfctl -P -sr'})
    return rules

def parse_firewall_state(raw):
    m = re.search(r'(?im)^Status:\s*(Enabled|Disabled)', raw)
    return (m.group(1).lower() if m else 'unknown')

def is_pfsense_node(node):
    raw = node.get('eve_raw') or {}
    fields = (node.get('name'), node.get('template'), node.get('type'),
              node.get('icon'), raw.get('image'), raw.get('template'))
    return any('pfsense' in str(value or '').lower() for value in fields)

def find_pfsense_nodes(data):
    return [node for node in data.get('nodes', []) if is_pfsense_node(node)]

def collect(s, base, lab, with_config=True):
    warnings_list = []
    path = '/api/labs/' + quote(lab.lstrip('/'), safe='/')
    metadata = endpoint(s, base, path, warnings_list)
    raw_nodes = endpoint(s, base, path + '/nodes', warnings_list)
    raw_networks = endpoint(s, base, path + '/networks', warnings_list)
    if raw_nodes is None:
        raise RuntimeError('Node listing unavailable. Verify the lab path and EVE permissions')
    nodes = []
    for key, raw in keyed_items(raw_nodes):
        if not isinstance(raw, dict):
            continue
        nid = str(raw.get('id') or key)
        detail = endpoint(s, base, path + '/nodes/' + quote(nid, safe=''), warnings_list)
        if isinstance(detail, dict):
            raw = {**raw, **detail}
        raw_ifaces = endpoint(s, base, path + '/nodes/' + quote(nid, safe='') + '/interfaces', warnings_list)
        if raw_ifaces is not None:
            raw['_api_interfaces'] = raw_ifaces
        kind = str(raw.get('template') or raw.get('type') or '').lower()
        console = telnet_port(raw)
        entry = {'id': nid, 'name': raw.get('name') or nid,
                 'template': raw.get('template'), 'type': raw.get('type'),
                 'status': raw.get('status'), 'icon': raw.get('icon'),
                 'position': {'left': raw.get('left'), 'top': raw.get('top')},
                 'interfaces': normalize_ports(raw), 'console_port': console,
                 'config': {'status': 'not_collected', 'commands': {}, 'error': None},
                 'eve_raw': raw}
        is_cisco = any(x in kind for x in ('dynamips', 'iol', 'vios', 'c7200', 'c3725', 'c2691', 'ios'))
        is_vpc = any(x in kind for x in ('vpcs', 'vpc'))
        if not with_config:
            entry['config']['status'] = 'disabled'
        elif is_vpc:
            state = vpc_node_status(entry['status'])
            if state == 'down':
                entry['config']['status'] = 'not_collected'
            elif console is None:
                entry['config']['status'] = 'unavailable'
                entry['config']['error'] = 'Missing VPC console port'
            else:
                try:
                    entry['config']['commands'] = vpc_commands(
                        HOST, console, probe_gateway=(state == 'up')
                    )
                    entry['config']['status'] = 'ok'
                except Exception as e:
                    entry['config']['status'] = 'failed'
                    entry['config']['error'] = str(e)
        elif is_pfsense_node(entry):
            entry['config']['status'] = 'not_collected'
            entry['config']['error'] = None
        elif not is_cisco:
            entry['config']['status'] = 'unsupported'
            entry['config']['error'] = 'This node has no configured CLI collector'
        elif console is None:
            entry['config']['status'] = 'unavailable'
            entry['config']['error'] = 'Missing Telnet console port (check node is started)'
        else:
            try:
                entry['config']['commands'] = console_commands(HOST, console)
                entry['config']['status'] = 'ok'
            except Exception as e:
                entry['config']['status'] = 'failed'
                entry['config']['error'] = str(e)
        nodes.append(entry)
        console_msg = 'SSH pending' if is_pfsense_node(entry) else entry['config']['status']
        print(f"  [{nid}] {entry['name']}: {console_msg}", flush=True)
    network_list = []
    for k, raw in keyed_items(raw_networks):
        if isinstance(raw, dict):
            network_list.append({'id': str(raw.get('id') or k), 'name': raw.get('name'), 'type': raw.get('type'), 'eve_raw': raw})
    enrich_nodes(nodes)
    attachments, links = graph(nodes, network_list)
    for node in nodes:
        node['device_interfaces'] = build_device_interfaces(node)
    build_neighbor_details(nodes, links)
    return {'schema_version': 'nettopoai.eve.snapshot.v4', 'collected_at_utc': datetime.now(timezone.utc).isoformat(),
            'source': {'system': 'EVE-NG', 'host': HOST, 'lab': lab},
            'lab_metadata': metadata, 'nodes': nodes, 'networks': network_list,
            'attachments': attachments, 'links': links,
            'data_semantics': {'eve_topology': 'designed connections, not proof of live connectivity',
                               'interface_runtime': 'IOS status observed from show ip interface brief; VPC IP from show ip; unknown is NOT down',
                               'interfaces': 'device_interfaces includes physical and virtual/subinterfaces, including ports without IP',
                               'missing_data': 'null/unknown means unobserved, not down'},
            'summary': {'nodes': len(nodes), 'networks': len(network_list), 'attachments': len(attachments),
                        'links': len(links), 'configs_ok': sum(n['config']['status'] == 'ok' for n in nodes),
                        'configs_unavailable': sum(n['config']['status'] != 'ok' for n in nodes)},
            'warnings': warnings_list + (['EVE interface attachment mapping unavailable; verify GET /api/labs/{lab}/nodes/{id}/interfaces and inspect eve_raw._api_interfaces'] if not attachments else []),
            'limitations': ['EVE-NG API provides designed topology, not automatic live status of every VPC/VM',
                            'VLAN/IP values come from parsed IOS/VPC CLI; pfSense/Ubuntu need separate collectors',
                            'Attachments and links depend on network IDs provided by this EVE-NG version',
                            'CLI parsing is best effort and may differ by Cisco image; IP/UP status remain unknown if unobserved']}

def write_json_atomic(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)

def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if v is not None and v != ''
                and (not isinstance(v, (list, dict)) or len(v) > 0)}
    if isinstance(value, list):
        return [clean(x) for x in value if x is not None and x != ''
                and (not isinstance(x, (list, dict)) or len(x) > 0)]
    return value

def key_name(name):
    s = str(name or '').strip().lower().replace(' ', '')
    for original in ('gigabitethernet', 'fastethernet', 'ethernet', 'tengigabitethernet',
                     'eth', 'et', 'fa', 'gi'):
        if s.startswith(original) and re.match(r'^\d', s[len(original):]):
            return 'e' + s[len(original):]
    return s

def ip_and_mask(value):
    value = str(value or '').strip()
    try:
        if '/' in value:
            i = ipaddress.IPv4Interface(value)
            return str(i.ip), str(i.network.netmask)
        a = value.split()
        if a and ipaddress.ip_address(a[0]).version == 4:
            if len(a) > 1:
                return a[0], str(ipaddress.IPv4Network('0.0.0.0/' + a[1]).netmask)
            return a[0], None
    except (ValueError, IndexError):
        pass
    return None, None

def canon(node_name):
    k = str(node_name or '').strip().lower()
    return CANONICAL.get(k, (re.sub(r'[^a-z0-9]+', '_', k).strip('_'), node_name, None))

def device_links(raw):
    linked = {}
    for l in raw.get('links') or []:
        if l.get('kind') == 'point_to_point':
            a, b = l.get('source') or {}, l.get('target') or {}
            for x, y in ((a, b), (b, a)):
                linked[(str(x.get('node_id')), key_name(x.get('interface')))] = (
                    str(y.get('node_name')), str(y.get('interface')))
    return linked

def is_ipv4_only(rule):
    t = ' '.join(str(v or '') for v in rule.values()).lower()
    return not (re.search(r'\binet6\b|\bicmp6\b|\bipv6\b', t)
                or re.search(r'\bfe80:|\bff02:|::1', t))

def interface_from_node(n, phys, observed, link_map, node_names, network_map):
    device_id = str(n['id'])
    eve_name = str(phys.get('name'))
    port_key = key_name(eve_name)
    by_key = {}
    for it in n.get('device_interfaces') or []:
        by_key.setdefault(key_name(it.get('name')), []).append(it)
    match = by_key.get(port_key, [])
    def confidence(item):
        obs = item.get('observed') or {}; cfg = item.get('configured') or {}
        return (3 if obs.get('oper_status') in ('up', 'down', 'active', 'no carrier', 'inactive') else 0) + (2 if obs.get('ip') or obs.get('ip_addresses') else 0) + (1 if cfg.get('ip_addresses') else 0)
    match.sort(key=confidence, reverse=True)
    pfsense_mapping = False
    if is_pfsense_node(n) and re.fullmatch(r'e\d+', eve_name.lower()):
        pfsense_mapping = True
        match = by_key.get('vtnet' + eve_name[1:], []) or match
        match.sort(key=confidence, reverse=True)
    item = match[0] if match else {}
    cfg = item.get('configured') or {}
    obs = item.get('observed') or {}
    ip_candidates = []
    for ip in (obs.get('ip_addresses') or []) + (cfg.get('ip_addresses') or []):
        if isinstance(ip, dict) and ip.get('address'):
            suffix = (('/' + str(ip['prefix_length'])) if ip.get('prefix_length') is not None
                      else (' ' + str(ip['mask'])) if ip.get('mask') else '')
            ip_candidates.append(str(ip['address']) + suffix)
    if not ip_candidates and obs.get('ip'):
        ip_candidates.append(str(obs['ip']))
    if not ip_candidates and n.get('observed', {}).get('vpc'):
        vpc = parse_vpc_structured(n['observed']['vpc'].get('raw_output', ''))
        ip_candidates += [x['address'] + '/' + str(x['prefix_length']) for x in vpc['ip_addresses']]
    ip, mask = (None, None)
    for candidate in ip_candidates:
        ip, mask = ip_and_mask(candidate)
        if ip: break

    peer = link_map.get((device_id, port_key))
    connected = None
    if peer:
        connected = f'{node_names.get(peer[0], peer[0])} ({peer[1]})'
    elif phys.get('network_id') is not None:
        net_info = network_map.get(str(phys['network_id']), {})
        connected = net_info.get('name') or net_info.get('type')
    elif item.get('connected_to'):
        x = item['connected_to'][0]
        connected = f'{node_names.get(x.get("device"), x.get("device"))} ({x.get("interface")})'

    status = obs.get('oper_status')
    if status == 'active': status = 'up'
    elif status in ('no carrier', 'inactive'): status = 'down'
    elif status not in ('up', 'down'): status = 'not_observed'
    admin = obs.get('admin_status')
    if admin not in ('up', 'down'): admin = None
    mac = normalize_mac(obs.get('mac_address'))
    row = {'name': eve_name, 'connected_to': connected,
           'mac_address': mac,
           'mac_collection_status': 'observed' if mac else 'not_observed',
           'ip_address': ip, 'subnet_mask': mask,
           'status': status, 'admin_status': admin}
    if obs.get('protocol_status') in ('up', 'down'):
        row['protocol_status'] = obs['protocol_status']
    if pfsense_mapping and item:
        row['device_interface'] = item.get('name')
        row['mapping_confidence'] = 'index_inferred'
    mode = cfg.get('switchport_mode')
    vlan = cfg.get('access_vlan')
    if mode: row['mode'] = mode
    if vlan is not None: row['vlan'] = vlan
    if cfg.get('allowed_vlans') is not None: row['allowed_vlans'] = cfg['allowed_vlans']
    if cfg.get('description'): row['description'] = cfg['description']
    if isinstance(cfg.get('shutdown'), bool): row['shutdown'] = cfg['shutdown']
    return clean(row)

def collect_interfaces(n, link_map, node_names, network_map):
    connected = [p for p in n.get('interfaces') or [] if p.get('network_id') is not None]
    result = [interface_from_node(n, p, n.get('observed') or {}, link_map, node_names, network_map)
              for p in connected]
    parents = {key_name(p['name']) for p in connected}
    for it in n.get('device_interfaces') or []:
        name = str(it.get('name') or '')
        if '.' not in name: continue
        parent = name.rsplit('.', 1)[0]
        if key_name(parent) not in parents and (
                not (is_pfsense_node(n) and re.fullmatch(r'vtnet\d+', parent)
                     and 'e' + parent[5:] in parents)):
            continue
        cfg = it.get('configured') or {}; obs = it.get('observed') or {}
        vlan = int(name.rsplit('.', 1)[1]) if is_pfsense_node(n) and name.rsplit('.', 1)[1].isdigit() else cfg.get('dot1q_vlan')
        ip = None; mask = None
        for x in (obs.get('ip_addresses') or []) + (cfg.get('ip_addresses') or []):
            if isinstance(x, dict) and x.get('address'):
                suff = ('/' + str(x['prefix_length']) if x.get('prefix_length') is not None else
                        ' ' + str(x['mask']) if x.get('mask') else '')
                ip, mask = ip_and_mask(str(x['address']) + suff)
                if ip: break
        status = obs.get('oper_status')
        if status == 'active': status = 'up'
        if status not in ('up', 'down'): status = 'not_observed'
        if is_pfsense_node(n):
            parent_e = 'e' + parent[5:] if parent.startswith('vtnet') else parent
            display = f'{parent_e}.{vlan}' if vlan is not None else name
        else:
            display = key_name(parent) + '.' + str(vlan) if vlan is not None else name
            parent_e = key_name(parent)
        result.append(clean({'name': display, 'device_interface': name,
                             'type': 'subinterface', 'parent_interface': parent_e,
                             'vlan_id': vlan, 'ip_address': ip, 'subnet_mask': mask,
                             'status': status,
                             'mac_address': normalize_mac(obs.get('mac_address')),
                             'mac_collection_status': ('observed' if normalize_mac(obs.get('mac_address')) else 'not_observed')}))
    return sorted(result, key=lambda i: (re.split(r'\.(?!.*\.)', i['name'])[0], i['name']))

def extract_pfsense_vlan_children(n, result):
    raw = (n.get('config') or {}).get('commands', {}).get('ifconfig', '')
    if not raw or not n.get('pfsense'): return result
    parent_by_virtual = {x.get('device_interface'): x['name'] for x in result if x.get('device_interface')}
    for section in re.split(r'(?=^[A-Za-z0-9_.:-]+: flags=)', raw, flags=re.M):
        m = re.match(r'^([A-Za-z0-9_.:-]+): flags=', section)
        if not m: continue
        virtual = m.group(1)
        vlan = re.search(r'\bvlan:\s*(\d+)\b', section)
        parent = re.search(r'(?:parent interface|vlandev):?\s*(vtnet\d+|em\d+|igb\d+)', section, re.I)
        if vlan and parent and parent.group(1) in parent_by_virtual:
            parent_display = parent_by_virtual[parent.group(1)]
            candidate = parent_display + '.' + vlan.group(1)
            if any(x['name'] == candidate for x in result): continue
            ips = parse_pfsense_ifconfig(section)
            first = ips[0] if ips else {}
            ipv4 = first.get('ipv4') or []
            addr = ipv4[0]['address'] if ipv4 else None
            mask = (str(ipaddress.IPv4Network('0.0.0.0/' + str(ipv4[0]['prefix_length'])).netmask)
                    if ipv4 and ipv4[0].get('prefix_length') is not None else None)
            st = first.get('link_status', 'unknown')
            st = {'active': 'up', 'no carrier': 'down', 'inactive': 'down'}.get(st, 'not_observed')
            result.append(clean({'name': candidate, 'device_interface': virtual,
                                 'type': 'subinterface', 'parent_interface': parent_display,
                                 'vlan_id': int(vlan.group(1)), 'ip_address': addr,
                                 'subnet_mask': mask, 'status': st,
                                 'mac_address': normalize_mac(first.get('mac')),
                                 'mac_collection_status': ('observed' if normalize_mac(first.get('mac')) else 'not_observed')}))
    return result

def cli_static_routes(n):
    routes = []
    for route in (n.get('observed') or {}).get('static_routes') or []:
        parts = route.split()
        if len(parts) < 3: continue
        try:
            dest = str(ipaddress.IPv4Network((parts[0], parts[1]), strict=False))
            row = {'destination': dest, 'next_hop': parts[2]}
            if not re.match(r'^\d+\.\d+\.\d+\.\d+$', parts[2]):
                row['interface'] = parts[2]
                if len(parts) > 3: row['next_hop'] = parts[3]
            routes.append(row)
        except (ValueError, TypeError): continue
    return routes

def pf_dest_and_port(raw):
    m = re.search(r'\bto\s+(\([^)]*\)|\S+)', raw)
    dst = m.group(1) if m else 'any'
    match = re.search(r'\bto\s+(?:\([^)]*\)|\S+)\s+port\s+(?:=\s*)?(\d+|\{[^}]+\})', raw)
    ports = [int(z) for z in re.findall(r'\d+', match.group(1))] if match else []
    return dst, ports

def pf_iface_map(interfaces):
    return {i['device_interface']: i['name'] for i in interfaces if 'device_interface' in i}

def parse_pf_runtime_rules(n, port_mapping):
    cmd = (n.get('config') or {}).get('commands') or {}
    out = []; seen = set()
    for line in str(cmd.get('firewall_rules_active') or '').splitlines():
        rule = line.strip()
        if not re.match(r'^(pass|block)\b', rule): continue
        if not is_ipv4_only({'raw': rule}) or re.search(r'\bon\s+!', rule): continue
        if '169.254.' in rule or '255.255.255.255' in rule: continue
        m = re.search(r'\bon\s+(\S+)', rule)
        dev = m.group(1) if m else None
        if dev is None: continue
        mapped = port_mapping.get(dev, dev)
        src = re.search(r'\bfrom\s+(\([^)]*\)|\S+)', rule)
        s = src.group(1) if src else 'any'
        dst, ports = pf_dest_and_port(rule)
        proto = re.search(r'\bproto\s+(\S+)', rule)
        p = proto.group(1).upper() if proto else 'IPv4 *'
        action = 'Pass' if rule.startswith('pass') else 'Block'
        if 'udp' in rule and ('port = 67' in rule or 'port = 68' in rule): continue
        if s == 'any' and dst == 'any' and action == 'Block': continue
        row = clean({'interface': mapped, 'action': action, 'protocol': p, 'source': s,
                     'destination': dst, 'destination_ports': ports or None})
        fingerprint = json.dumps(row, sort_keys=True)
        if fingerprint not in seen: seen.add(fingerprint); out.append(row)
    return out

def parse_nat_runtime(n, port_mapping):
    cmd = (n.get('config') or {}).get('commands') or {}
    outbound = []; forwards = []; seen = set()
    for line in str(cmd.get('nat_rules_active') or '').splitlines():
        rule = line.strip()
        a = re.match(r'^(nat|rdr|binat)\b', rule)
        if not a or not is_ipv4_only({'raw': rule}): continue
        dev = re.search(r'\bon\s+(\S+)', rule)
        dev = dev.group(1) if dev else None
        mapped = port_mapping.get(dev, dev) if dev else None
        src = re.search(r'\bfrom\s+(\([^)]*\)|\S+)', rule)
        target = re.search(r'->\s+(\([^)]*\)|\S+)', rule)
        if not target: continue
        if a.group(1) == 'nat':
            row = clean({'source': src.group(1) if src else None,
                         'interface': mapped, 'translation': target.group(1)})
            bucket = outbound
        elif a.group(1) == 'rdr':
            dst, ports = pf_dest_and_port(rule)
            post = rule[target.end():]
            target_port = re.search(r'\bport\s+(?:=\s*)?(\d+)', post)
            proto = re.search(r'\bproto\s+(tcp|udp)', rule, re.I)
            row = clean({'interface': mapped, 'protocol': proto.group(1).upper() if proto else None,
                         'destination': dst, 'external_port': ports[0] if ports else None,
                         'target_ip': target.group(1),
                         'target_port': int(target_port.group(1)) if target_port else None})
            bucket = forwards
        else: continue
        key = json.dumps(row, sort_keys=True)
        if key not in seen: seen.add(key); bucket.append(row)
    return clean({'outbound_rules': outbound, 'port_forward_pat': forwards})

def pf_routes_and_gateways(n, port_mapping):
    routes = []; gateways = []; gateway_seen = set()
    for item in (n.get('pfsense') or {}).get('routes') or []:
        dst = str(item.get('destination') or '')
        hop = str(item.get('gateway') or '')
        try:
            ipaddress.IPv4Address(hop)
        except ValueError: continue
        if dst == 'default': dst = '0.0.0.0/0'
        else:
            try:
                dst = str(ipaddress.IPv4Network(dst, strict=False))
            except ValueError: continue
        iface = port_mapping.get(item.get('interface'), item.get('interface'))
        if (hop, iface) not in gateway_seen:
            gateways.append(clean({'ip': hop, 'interface': iface,
                                   'default_gateway': True if dst == '0.0.0.0/0' else None}))
            gateway_seen.add((hop, iface))
        if dst != '0.0.0.0/0':
            routes.append({'destination': dst, 'gateway': hop})
    return gateways, routes

def classify_node(n):
    ident, label, t = canon(n['name'])
    if t: return ident, label, t
    name = str(n['name'])
    typ = ' '.join(str(n.get(k) or '') for k in ('template', 'type', 'icon', 'image')).lower()
    if 'vpc' in typ: return ident, label, 'host'
    if 'win' in typ or 'linux' in typ or name.lower() == 'server_farm': return ident, label, 'host'
    # EVE templates are often more specific than the display name.  Without
    # this mapping a newly added IOL/IOS router is treated as an unknown host
    # and the frontend draws a PC icon for it.
    if any(x in typ for x in ('pfsense', 'firewall', 'asa', 'fortigate')) or name.lower().startswith('fw'):
        return ident, label, 'firewall'
    if any(x in typ for x in ('viosl2', 'iol-l2', 'iol_l2', 'i86bi_linux_l2', 'l2 switch', 'l2_switch', 'switch')):
        return ident, label, 'l2_switch'
    if any(x in typ for x in ('iol', 'ios', 'vios', 'dynamips', 'c7200', 'c3725', 'c2691', 'router')):
        return ident, label, 'router'
    if any(x in name.lower() for x in ('sw', 'switch')): return ident, label, 'l2_switch'
    if 'router' in name.lower(): return ident, label, 'router'
    return ident, label, typ or 'unknown'

def observed_node_status(n, interfaces):
    live = [x.get('status') for x in interfaces if x.get('type') != 'subinterface']
    if 'up' in live: return 'up'
    if live and all(x == 'down' for x in live): return 'down'
    return 'not_observed'

# ==================== OSPF STRUCTURED COLLECTOR ====================
# Noi dung nay duoc TRICH tu Cisco CLI thuc te, khong copy gia tri Baseline.
# process/router-id/neighbor/route duoc dua vao JSON de Rule Engine su dung.

def ospf_cli_error(raw):
    """Nhan biet lenh IOS khong ho tro / da chay loi, khong bao nham DOWN."""
    return bool(re.search(
        r'%\s*(?:Invalid input|Incomplete command|Ambiguous command|Error)|'
        r'Unknown command|Unrecognized command|Router process.*not running|'
        r'OSPF.*not enabled', str(raw or ''), re.I))


def parse_ospf_config(running_config):
    """Trich OSPF process tu show running-config (khong can thu vien moi)."""
    processes = []
    active = None
    for raw in str(running_config or '').splitlines():
        line = raw.strip()
        m = re.match(r'^router ospf\s+(\d+)\b', line, re.I)
        if m and raw[:1] not in (' ', '\t'):
            active = {'process_id': int(m.group(1)), 'router_id': None,
                      'networks': [], 'passive_interface_default': False,
                      'non_passive_interfaces': [], 'passive_interfaces': [],
                      'default_information_originate': False}
            processes.append(active)
            continue
        if active is None:
            continue
        if line == '!' or (raw and not raw[0].isspace()):
            active = None
            continue
        m = re.match(r'^router-id\s+(\d+\.\d+\.\d+\.\d+)$', line, re.I)
        if m:
            active['router_id'] = m.group(1)
        m = re.match(r'^network\s+(\S+)\s+(\S+)\s+area\s+(\S+)$', line, re.I)
        if m:
            active['networks'].append({'network': m.group(1), 'wildcard': m.group(2), 'area': m.group(3)})
        if line.lower() == 'passive-interface default':
            active['passive_interface_default'] = True
        m = re.match(r'^no passive-interface\s+(.+)$', line, re.I)
        if m:
            active['non_passive_interfaces'].append(m.group(1))
        m = re.match(r'^passive-interface\s+(.+)$', line, re.I)
        if m and m.group(1).lower() != 'default':
            active['passive_interfaces'].append(m.group(1))
        if re.match(r'^default-information originate\b', line, re.I):
            active['default_information_originate'] = True
    return processes


def parse_ospf_neighbors(raw):
    """Vi du: 2.2.2.2 1 FULL/DR 00:00:38 172.16.20.1 Ethernet0/1."""
    result = []
    pat = re.compile(r'^\s*(\d+\.\d+\.\d+\.\d+)\s+(\d+)\s+(\S+)\s+'
                     r'(\S+)\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)', re.I)
    for line in str(raw or '').splitlines():
        m = pat.match(line)
        if not m: continue
        rid, priority, state, dead, addr, interface = m.groups()
        result.append({'router_id': rid, 'priority': int(priority), 'state': state,
                       'state_simple': state.split('/', 1)[0].upper(),
                       'dead_time': dead, 'address': addr, 'interface': interface})
    return result


def parse_ospf_interfaces(raw):
    """IOS show ip ospf interface brief: Int PID Area IP/Mask Cost State Nbrs F/C."""
    result = []
    pat = re.compile(r'^\s*(\S+)\s+(\d+)\s+(\S+)\s+'
                     r'(\d{1,3}(?:\.\d{1,3}){3}/\d{1,2})\s+'
                     r'(\d+)\s+(\S+)\s+(\d+)/(\d+)\s*$')
    for line in str(raw or '').splitlines():
        m = pat.match(line)
        if not m: continue
        name, pid, area, ip, cost, state, full, count = m.groups()
        result.append({'name': name, 'process_id': int(pid), 'area': area,
                       'ip_prefix': ip, 'cost': int(cost), 'state': state,
                       'neighbors_full': int(full), 'neighbors_total': int(count)})
    return result


def parse_ospf_routes(raw):
    """Parse O / O IA / O E2 / O*E2, giu raw de xu ly them neu IOS khac."""
    result = []
    pat = re.compile(r'^\s*(O(?:\*?)(?:\s*(?:IA|E1|E2|N1|N2))?)\s+'
                     r'(\d{1,3}(?:\.\d{1,3}){3}/\d{1,2})\s+'
                     r'\[(\d+)/(\d+)\]\s+via\s+'
                     r'(\d{1,3}(?:\.\d{1,3}){3})(?:,\s*.*)?$', re.I)
    for line in str(raw or '').splitlines():
        m = pat.match(line)
        if not m: continue
        code, prefix, ad, metric, next_hop = m.groups()
        result.append({'route_code': re.sub(r'\s+', '', code.upper()),
                       'destination': prefix, 'next_hop': next_hop,
                       'administrative_distance': int(ad), 'metric': int(metric)})
    return result


def parse_ospf_protocol_id(raw):
    """Fallback Router ID tu `show ip protocols` neu running-config khong co."""
    text = str(raw or '')
    # IOS: Router ID 1.1.1.1 hoac Routing for Networks: ...
    m = re.search(r'\bRouter ID\s+(\d+\.\d+\.\d+\.\d+)\b', text, re.I)
    return m.group(1) if m else None


def build_ospf_observation(n):
    """Ghi field 'ospf' cho Router/L3 Switch. Khong suy dien loi tu thieu du lieu."""
    config = n.get('config') or {}
    if config.get('status') != 'ok':
        return {'collection_status': 'not_observed',
                'reason': config.get('error') or 'Cisco CLI collection unavailable'}
    cmds = config.get('commands') or {}
    running = str(cmds.get('show running-config') or '')
    processes = parse_ospf_config(running)
    if not processes:
        return {'collection_status': 'ok', 'configured': False,
                'processes': [], 'neighbors': [], 'interfaces': [], 'routes': []}
    neighbor_raw = str(cmds.get('show ip ospf neighbor') or '')
    interface_raw = str(cmds.get('show ip ospf interface brief') or '')
    route_raw = str(cmds.get('show ip route ospf') or '')
    protocols_raw = str(cmds.get('show ip protocols') or '')
    errors = []
    for name, content in [('show ip ospf neighbor',neighbor_raw),
                          ('show ip ospf interface brief',interface_raw),
                          ('show ip route ospf',route_raw)]:
        # 'show ip route ospf' co the tra ve rong neu route OSPF dang
        # bi static route uu tien; khong tu dong coi do la loi collector.
        missing_command = name not in cmds
        empty_unexpected = not content.strip() and name != 'show ip route ospf'
        if missing_command or empty_unexpected or ospf_cli_error(content):
            errors.append(name + ' unavailable or unsupported')
    p = processes[0]
    rid = p.get('router_id') or parse_ospf_protocol_id(protocols_raw)
    areas = sorted(set(str(r.get('area')) for r in p['networks']) |
                   set(str(r.get('area')) for r in parse_ospf_interfaces(interface_raw)))
    obj = {'collection_status': 'partial' if errors else 'ok',
           'configured': True,
           'process_id': p['process_id'], 'router_id': rid,
           'areas': areas,
           'processes': processes,
           'neighbors': parse_ospf_neighbors(neighbor_raw) if 'show ip ospf neighbor unavailable or unsupported' not in errors else None,
           'interfaces': parse_ospf_interfaces(interface_raw) if 'show ip ospf interface brief unavailable or unsupported' not in errors else None,
           'routes': parse_ospf_routes(route_raw) if 'show ip route ospf unavailable or unsupported' not in errors else None,
           'errors': errors or None}
    # Neu command tra loi thanh cong, danh sach rong co nghia khong quan sat duoc
    # neighbor/route; Rule Engine phai doi chieu expected neighbors va health data.
    return obj

# ================================================================

def make_node(n, link_map, names, net_map):
    ident, label, typ = classify_node(n)
    interfaces = collect_interfaces(n, link_map, names, net_map)
    if typ == 'firewall':
        interfaces = extract_pfsense_vlan_children(n, interfaces)
    status = observed_node_status(n, interfaces)
    entry = {'id': ident, 'name': label, 'type': typ,
             'os': 'pfSense' if typ == 'firewall' else None,
             'vendor': 'Cisco' if typ in ('router', 'l2_switch', 'l3_switch') else None,
             'interfaces': interfaces, 'status': status}
    if typ == 'firewall':
        p = n.get('pfsense') or {}
        state = p.get('collection_status', 'not_collected')
        mapping = pf_iface_map(interfaces)
        if state in ('ok', 'partial'):
            if state == 'partial': entry['collection_status'] = 'partial'
            gateways, routes = pf_routes_and_gateways(n, mapping)
            entry['gateways'] = gateways
            entry['static_routes'] = routes
            entry['firewall_rules'] = parse_pf_runtime_rules(n, mapping)
            entry['nat_rules'] = parse_nat_runtime(n, mapping)
            for i in interfaces:
                if i.get('type') == 'subinterface':
                    for parent in interfaces:
                        if parent['name'] == i.get('parent_interface'):
                            network = None
                            if i.get('ip_address') and i.get('subnet_mask'):
                                network = str(ipaddress.IPv4Network(i['ip_address'] + '/' + i['subnet_mask'], strict=False))
                            parent.setdefault('sub_interfaces', []).append(clean({
                                'vlan_id': i.get('vlan_id'), 'ip_address': i.get('ip_address'),
                                'subnet_mask': i.get('subnet_mask'), 'network': network,
                                'status': i.get('status'),
                                'mac_address': i.get('mac_address'),
                                'mac_collection_status': i.get('mac_collection_status')}))
            entry['interfaces'] = [i for i in interfaces if i.get('type') != 'subinterface']
        else:
            entry['collection_status'] = state
            entry['collection_error'] = p.get('error') or (n.get('config') or {}).get('error')
    elif typ in ('router', 'l2_switch', 'l3_switch'):
        entry['static_routes'] = cli_static_routes(n)
        # Xuat OSPF ra output JSON cho router va L3 switch.
        if typ in ('router', 'l3_switch'):
            entry['ospf'] = build_ospf_observation(n)
        if (n.get('config') or {}).get('status') != 'ok':
            entry['collection_status'] = (n.get('config') or {}).get('status')
            entry['collection_error'] = (n.get('config') or {}).get('error')
    final = clean(entry)
    # OSPF: giu [] = lenh da doc nhung khong co neighbor/route,
    # va None = khong thu thap duoc (khac nhau quan trong cho Rule Engine).
    if 'ospf' in entry:
        final['ospf'] = entry['ospf']
    return final

def _ios_server_default_gateway(n, routes):
    """Read the actual IOS default route, never the manual IP plan."""
    for route in routes:
        if route.get('destination') == '0.0.0.0/0':
            return route.get('next_hop')
    commands = (n.get('config') or {}).get('commands') or {}
    route_table = str(commands.get('show ip route') or '')
    match = re.search(r"Gateway of last resort is\s+(\d{1,3}(?:\.\d{1,3}){3})", route_table, re.I)
    if match:
        return match.group(1)
    running = str(commands.get('show running-config') or '')
    match = re.search(r'(?im)^ip default-gateway\s+(\d{1,3}(?:\.\d{1,3}){3})\s*$', running)
    return match.group(1) if match else None


def _connected_cisco_server_interfaces(n, link_map, node_names, network_map):
    """Use only EVE-connected ports; distinguish EVE label from IOS interface.

    EVE sometimes labels a c7200 adapter e0 while Cisco reports FastEthernet0/0.
    In that case, infer a mapping only if exactly one connected EVE port and one
    IPv4-configured IOS interface exist. Mark that inference explicitly.
    """
    interfaces = collect_interfaces(n, link_map, node_names, network_map)
    connected_eve = [p for p in n.get('interfaces') or [] if p.get('network_id') is not None]
    real_ports = [row for row in interfaces if row.get('type') != 'subinterface']
    ios_ifaces = (n.get('observed') or {}).get('interfaces') or {}
    if len(connected_eve) == 1 and len(real_ports) == 1 and not real_ports[0].get('ip_address'):
        candidates = []
        for cli_name, cli_data in ios_ifaces.items():
            vals = cli_data.get('ip_addresses') or []
            if vals and isinstance(vals[0], dict) and vals[0].get('address'):
                candidates.append((cli_name, cli_data))
        if len(candidates) == 1:
            cli_name, cli_data = candidates[0]
            row = real_ports[0]
            ip = cli_data['ip_addresses'][0]
            row['ip_address'] = ip.get('address')
            row['subnet_mask'] = ip.get('mask')
            row['device_interface'] = cli_name
            row['mapping_confidence'] = 'single_connected_port_inferred'
            row['mac_address'] = normalize_mac(cli_data.get('mac_address'))
            row['mac_collection_status'] = 'observed' if row.get('mac_address') else 'not_observed'
            runtime = cli_data.get('runtime') or {}
            row['status'] = runtime.get('oper_status') if runtime.get('oper_status') in ('up','down') else 'not_observed'
            if runtime.get('protocol_status') in ('up','down'):
                row['protocol_status'] = runtime['protocol_status']
    return interfaces


def make_host(n, link_map=None, node_names=None, network_map=None):
    """VPCS normally; Cisco IOS routers used as Server_Farm specifically.

    Cisco server is still an end_devices.hosts record to preserve baseline schema.
    Its IP/default route/status come from actual Cisco CLI, not the manual plan.
    """
    name = HOST_NAMES.get(n['name'].lower(), n['name'])
    config = n.get('config') or {}
    config_status = str(config.get('status') or 'not_collected')
    commands = config.get('commands') or {}
    res = {'name': name, 'status': 'not_observed'}
    is_ios_server = (name.lower() == 'server_farm' and (
        'show running-config' in commands or
        any(tag in str(n.get(k) or '').lower() for k in ('template','type')
            for tag in ('dynamips','iol','vios','c7200','7200','c3725','c2691','ios'))))

    if is_ios_server:
        # For IOS routers used to emulate Server_Farm, read actual CLI fields.
        res['emulation'] = 'cisco_ios_router_as_server'
        res['collection_status'] = config_status
        if config_status != 'ok':
            res['collection_error'] = config.get('error') or 'IOS CLI not collected'
            res['mac_collection_status'] = 'not_observed'
            return clean(res)

        interfaces = _connected_cisco_server_interfaces(
            n, link_map or {}, node_names or {}, network_map or {})
        res['interfaces'] = interfaces
        res['status'] = observed_node_status(n, interfaces)
        # Prefer a configured address on an EVE-connected interface.
        ipv4_rows = [i for i in interfaces if i.get('ip_address') and i.get('subnet_mask')]
        if len(ipv4_rows) == 1:
            chosen = ipv4_rows[0]
            res['ip'] = chosen['ip_address']
            res['subnet'] = chosen['subnet_mask']
            res['primary_interface'] = chosen['name']
        elif len(ipv4_rows) > 1:
            # Multiple network cards: avoid guessing one primary IP.
            res['ip_addresses'] = [{'interface': x.get('name'),
                                    'ip': x.get('ip_address'),
                                    'subnet': x.get('subnet_mask')} for x in ipv4_rows]
        routes = cli_static_routes(n)
        res['static_routes'] = routes
        res['gateway'] = _ios_server_default_gateway(n, routes)
        macs = [{'interface': i.get('name'), 'mac_address': i.get('mac_address')}
                for i in interfaces if i.get('mac_address')]
        if len(macs) == 1:
            res['mac_address'] = macs[0]['mac_address']
        elif len(macs) > 1:
            res['mac_addresses'] = macs
        res['mac_collection_status'] = 'observed' if macs else 'not_observed'
        if not ipv4_rows:
            res['collection_status'] = 'partial'
            res['collection_warning'] = ('No IPv4 address was observed on EVE-connected IOS ports; '
                                         'check Cisco port numbering and console output')
        return clean(res)

    kind = str(n.get('template') or n.get('type') or '').lower()
    if 'vpc' in kind:
        res['eve_node_status'] = n.get('status')
        res['status'] = vpc_node_status(res['eve_node_status'])
        res['gateway_probe'] = commands.get('gateway_probe') or {'status': 'unknown'}

    # IP, gateway và MAC được đọc từ console VPCS nếu có dữ liệu.
    obj = (n.get('observed') or {}).get('vpc') or {}
    if obj:
        v = parse_vpc_structured(obj.get('raw_output', ''))
        if v['ip_addresses']:
            val = v['ip_addresses'][0]
            res['ip'] = val['address']
            res['subnet'] = str(ipaddress.IPv4Network('0.0.0.0/' + str(val['prefix_length'])).netmask)
        res['gateway'] = v.get('gateway')
        if v.get('mac'):
            res['mac_address'] = v['mac']
            res['mac_collection_status'] = 'observed'
    if 'mac_collection_status' not in res:
        res['mac_collection_status'] = 'not_observed'
    if config_status != 'ok':
        res['collection_status'] = config_status
        if config.get('error'):
            res['collection_error'] = config['error']
    return clean(res)

def build_manual_format(raw, selected_uid=None):
    names = {n['name']: classify_node(n)[1] for n in raw['nodes']}
    link_map = device_links(raw)
    net_map = {str(x['id']): x for x in raw.get('networks', [])}
    major = []; additional = []; hosts = []
    for n in raw['nodes']:
        if selected_uid is not None and n.get('uid') != selected_uid:
            continue
        node_id, label, typ = classify_node(n)
        if typ == 'host':
            hosts.append(make_host(n, link_map, names, net_map))
        else:
            obj = make_node(n, link_map, names, net_map)
            if node_id in {v[0] for v in CANONICAL.values()}:
                major.append(obj)
            else: additional.append(obj)
    priority = ['fw_external', 'fw_internal', 'core_switch', 'router_center', 'bo1', 'bo2', 'bo3', 'switch_hs']
    major.sort(key=lambda n: priority.index(n['id']) if n['id'] in priority else 999)
    host_priority = ['VPC1', 'VPC2', 'VPC3', 'VPC_IT', 'VPC_KT', 'VPC_GUESS', 'Server_Farm', 'Host_Win_Real']
    hosts.sort(key=lambda n: (host_priority.index(n['name']) if n['name'] in host_priority else 999, n['name']))
    if hosts:
        major.append({'id': 'end_devices', 'hosts': hosts, 'status': 'not_observed'})
    major.extend(sorted(additional, key=lambda n: n['name']))
    return {
        'metadata': {
            'topology_name': 'Enterprise_Double_Firewall_Branch_Network',
            'description': 'Observed network topology in manual v2 layout; OSPF, MAC and Cisco 7200 Server_Farm CLI added; no expected values copied',
            'version': '2.0',
            'collected_at_utc': datetime.now(timezone.utc).isoformat(),
            'source': 'automatic_eve_cli_ssh',
            'network_segments_source': 'manual_reference_plan'
        },
        'network_segments': NETWORK_SEGMENTS_PLAN,
        'nodes': major
    }

def apply_pfsense_ssh(data):
    # FIX: Chuyen key mapping ve chữ thường để khớp tên node không phân biệt hoa/thường
    ssh_map = {k.lower(): v for k, v in PFSENSE_SSH.items()}
    for n in find_pfsense_nodes(data):
        endpoint = ssh_map.get(str(n['name']).lower())
        n['pfsense'] = {'collection_status': 'not_collected'}
        if not endpoint:
            n['pfsense'].update(collection_status='unavailable', error='Missing pfSense name in PFSENSE_SSH setting')
            print(f"  [pfSense] {n['name']}: no endpoint mapping")
            continue
        host, port = endpoint
        try:
            data_ssh = read_ssh_shell(host=host, port=int(port), username=PFSENSE_USER,
                                    password=PFSENSE_PASSWORD, key_file=PFSENSE_KEY_FILE,
                                    known_hosts=SSH_KNOWN_HOSTS, timeout=20)
            ifaces = parse_pfsense_ifconfig(data_ssh.get('ifconfig', ''))
            routes = parse_pfsense_routes(data_ssh.get('routing_table', ''))
            fw = parse_pf_rule_lines(data_ssh.get('firewall_rules_active', ''))
            nat = parse_pf_rule_lines(data_ssh.get('nat_rules_active', ''), nat=True)
            stat = parse_firewall_state(data_ssh.get('firewall_status', ''))
            ok = bool(ifaces)
            state = 'ok' if ok and data_ssh.get('firewall_rules_active') else 'partial'
            n['config'] = {'status': state, 'commands': data_ssh}
            n['pfsense'] = {'collection_status': state, 'interfaces': ifaces, 'routes': routes,
                          'firewall': {'status': stat, 'rules': fw}, 'nat': {'active_rules': nat}}
            for it in ifaces:
                n['device_interfaces'].append({
                    'name': it['name'], 'interface_type': 'physical_or_virtual',
                    'configured': {'ip_addresses': it['ipv4']},
                    'observed': {'ip_addresses': it['ipv4'],
                                'ip': it['ipv4'][0]['address'] if it['ipv4'] else None,
                                'admin_status': it['admin_status'],
                                'oper_status': it['link_status'],
                                'mac_address': normalize_mac(it.get('mac'))},
                    'connected_to': []})
            print(f"  [pfSense] {n['name']}: {state}, {len(ifaces)} interface(s), "
                  f"{len(routes)} route(s), {len(nat)} NAT item(s)")
            if stat == 'disabled':
                print(f"  WARNING: pfSense {n['name']} PF disabled; NAT/firewall state may be unreliable")
        except Exception as exc:
            n['pfsense'].update(collection_status='failed', error=str(exc))
            n['config']['status'] = 'failed'
            print(f"  [pfSense] {n['name']}: SSH FAILED: {exc}")

def count_gateway_failures(snapshot, previous):
    """Count failed collector rounds by VPC and gateway, not by ping packet."""
    current = {}
    for node in snapshot['nodes']:
        if node.get('id') != 'end_devices':
            continue
        for host in node.get('hosts', []):
            probe = host.get('gateway_probe')
            if not probe:
                continue
            target = probe.get('target')
            failures = 0
            if host.get('status') == 'up' and probe.get('status') == 'unreachable' and target:
                key = (host['name'], target)
                failures = previous.get(key, 0) + 1
                current[key] = failures
            probe['consecutive_failures'] = failures
    return current


def main_auto():
    global HOST
    parser = argparse.ArgumentParser(description='Collect EVE-NG -> manual v2 JSON format, without interactive prompts')
    parser.add_argument('filename', nargs='?', default='Auto_Collect.json', help='Output JSON filename, e.g. Auto_Collect.json')
    parser.add_argument('--interval', type=int, default=0, help='Seconds between samples, e.g. 300; default once')
    parser.add_argument('--eve-host', default=HOST)
    parser.add_argument('--lab', default=LAB_PATH)
    parser.add_argument('--server-json', default=None, help='Optional extra JSON output for Server_Farm (saved in OUTPUT_DIR)')
    args = parser.parse_args()
    if args.interval < 0: parser.error('--interval must not be negative')
    if not args.eve_host or not USER or not PASSWORD or not args.lab:
        parser.error('Set EVE host, user, password and lab in monitoring/live_settings.json or environment')
    HOST = args.eve_host
    
    # FIX: Luon luu file vao thu muc OUTPUT_DIR (D:/network/DTU/NCKH/Implement/json/)
    filename_only = Path(args.filename).name
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTPUT_DIR / filename_only
    
    lab = args.lab
    previous_gateway_failures = {}
    while True:
        s = None
        try:
            print(f"[NetTopoAI] EVE={HOST}, lab={lab}, output={out}", flush=True)
            s = login('http://' + HOST)
            data = collect(s, 'http://' + HOST, lab, with_config=True)
            apply_pfsense_ssh(data)
            result = build_manual_format(data)
            next_gateway_failures = count_gateway_failures(result, previous_gateway_failures)
            write_json_atomic(out, result)
            previous_gateway_failures = next_gateway_failures
            server = next((h for item in result['nodes'] if item.get('id') == 'end_devices'
                           for h in item.get('hosts', []) if h.get('name') == 'Server_Farm'), None)
            if server is not None:
                print(f"  [Server_Farm] status={server.get('status', 'not_observed')}, "
                      f"collection={server.get('collection_status', 'unknown')}, "
                      f"ip={server.get('ip', 'not_observed')}, gateway={server.get('gateway', 'not_observed')}", flush=True)
                if args.server_json:
                    server_out = OUTPUT_DIR / Path(args.server_json).name
                    write_json_atomic(server_out, server)
                    print(f"  [Server_Farm] Saved separate JSON: {server_out}", flush=True)
            print(f"[OK] Saved {out} | nodes={len(result['nodes'])}", flush=True)
            for node in result['nodes']:
                if node['id'] == 'end_devices':
                    print(f"  end_devices: {len(node['hosts'])} host(s)")
                else:
                    print(f"  {node['name']}: {len(node.get('interfaces',[]))} connected interface(s)"
                          + (f", {node['collection_status']}" if node.get('collection_status') else ''))
        except Exception as exc:
            previous_gateway_failures = {}
            print(f'[ERROR] {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
        finally:
            if s: s.close()
        if not args.interval: break
        try: time.sleep(args.interval)
        except KeyboardInterrupt: break

if __name__ == '__main__':
    main_auto()
