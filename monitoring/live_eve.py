"""Shared EVE adapter: topology API, runtime probes, and device config reads.

Python >=3.10. All device commands are read-only. The original collector supplies
parsers and the existing manual-v2 schema; no baseline values are copied. One
adapter instance owns one authenticated EVE REST session for all live loops.
"""
from __future__ import annotations

import copy
import ipaddress
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlparse

import nettopoai_auto_collect_json_main as c


def state(value):
    return {'2': 'up', 'running': 'up', '0': 'down', 'stopped': 'down'}.get(str(value).lower(), 'unknown')


def flatten(doc):
    result = []
    for n in doc.get('nodes', []):
        if n.get('id') == 'end_devices':
            result.extend({**h, 'type': 'host'} for h in n.get('hosts', []))
        else:
            result.append(n)
    return result


class EveAdapter:
    def __init__(self, settings):
        self.settings = settings
        host = settings.get('eve_host') or c.HOST
        self.base = host.rstrip('/') if '://' in host else 'http://' + host
        self.host = urlparse(self.base).hostname
        self.lab = settings.get('lab') or c.LAB_PATH
        self.path = '/api/labs/' + quote(self.lab.lstrip('/'), safe='/')
        # EVE-NG invalidates the previous session when the same user logs in
        # again.  All monitor loops must therefore share one authenticated
        # session instead of creating one session per worker thread.
        self.session = c.requests.Session()
        self.session_lock = threading.RLock()
        self.authenticated = False
        self.consoles = {}
        self.locks = {}
        self.lock_guard = threading.Lock()
        self.inventory_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="eve-api")

    def lock(self, uid):
        with self.lock_guard:
            return self.locks.setdefault(uid, threading.Lock())

    def request(self, suffix):
        with self.session_lock:
            for attempt in range(2):
                if not self.authenticated:
                    login = self.session.post(self.base + '/api/auth/login', json={
                        'username': self.settings.get('eve_user') or c.USER,
                        'password': self.settings.get('eve_password') or c.PASSWORD,
                        'html5': '-1'}, timeout=(2, 3))
                    login.raise_for_status()
                    if login.json().get('status') != 'success':
                        raise RuntimeError('EVE authentication failed')
                    self.authenticated = True
                r = self.session.get(self.base + self.path + suffix, timeout=(2, 3))
                detail = r.text.strip().replace('\n', ' ')[:240]
                auth_lost = r.status_code in (401, 403, 412) or any(
                    marker in detail.lower() for marker in ('unauthorized', 'session timed out', 'not authenticated'))
                if auth_lost and attempt == 0:
                    # EVE-NG commonly reports an expired/replaced login as
                    # HTTP 412, not 401.  Reset the cookie and login again so
                    # the power/topology loops do not remain UNKNOWN forever.
                    self.authenticated = False
                    self.session.cookies.clear()
                    continue
                if not r.ok:
                    raise RuntimeError(f'EVE API {r.status_code} for {suffix}: {detail}')
                obj = r.json()
                if obj.get('status') in ('error', 'fail'):
                    self.authenticated = False
                    raise RuntimeError('EVE API returned an unsuccessful response')
                return obj.get('data', obj)
            raise RuntimeError('EVE session unavailable')

    def uid(self, key, raw):
        # UUID prevents a reused numeric node ID from inheriting old config.
        return self.lab + ':' + str(raw.get('uuid') or raw.get('id') or key)

    def powers(self):
        return {self.uid(k, n): state(n.get('status')) for k, n in c.keyed_items(self.request('/nodes')) if isinstance(n, dict)}

    def inventory(self):
        nodes = []
        source_nodes = [(key, raw) for key, raw in c.keyed_items(self.request('/nodes')) if isinstance(raw, dict)]
        interfaces = {key: self.inventory_pool.submit(self.request, '/nodes/' + quote(str(raw.get('id') or key), safe='') + '/interfaces') for key, raw in source_nodes}
        for key, raw in source_nodes:
            if not isinstance(raw, dict):
                continue
            nid = str(raw.get('id') or key)
            # A partial API scan is not accepted as a device/link deletion.
            raw = {**raw, '_api_interfaces': interfaces[key].result()}
            nodes.append({'id': nid, 'uid': self.uid(key, raw), 'name': raw.get('name') or nid,
                          'template': raw.get('template'), 'type': raw.get('type'), 'status': raw.get('status'),
                          'interfaces': c.normalize_ports(raw), 'console_port': c.telnet_port(raw),
                          'config': {'status': 'not_collected', 'commands': {}, 'error': None}, 'eve_raw': raw})
        networks = [{'id': str(n.get('id') or k), 'name': n.get('name'), 'type': n.get('type')}
                    for k, n in c.keyed_items(self.request('/networks')) if isinstance(n, dict)]
        _, links = c.graph(nodes, networks)
        raw_doc = {'nodes': nodes, 'networks': networks, 'links': links}
        c.enrich_nodes(nodes)
        for n in nodes:
            n['device_interfaces'] = c.build_device_interfaces(n)
        c.build_neighbor_details(nodes, links)
        names = {n['name']: c.HOST_NAMES.get(n['name'].lower(), c.classify_node(n)[1]) for n in nodes}
        lm, nm = c.device_links(raw_doc), {n['id']: n for n in networks}
        result = {}
        for n in nodes:
            ident, _, typ = c.classify_node(n)
            # make_host historically omitted uncollected host ports; construct from EVE here.
            interfaces = c.collect_interfaces(n, lm, names, nm)
            for it in interfaces:
                port = next((p for p in n['interfaces'] if c.key_name(p['name']) == c.key_name(it['name'])), {})
                # Prefer a runtime/link state exposed by EVE's interface API;
                # the console probe below can replace this with a fresher
                # IOS/pfSense observation.
                it['status'] = c.interface_runtime_state(port.get('raw'))
                it['network_id'] = port.get('network_id')
                it['peers'] = [{'device': names[p['name']], 'interface': q['name']}
                               for p in nodes for q in p['interfaces']
                               if p['uid'] != n['uid'] and q.get('network_id') is not None
                               and q['network_id'] == port.get('network_id')]
            result[n['uid']] = {'uid': n['uid'], 'id': ident, 'name': names[n['name']],
                                'eve_name': n['name'], 'type': typ, 'interfaces': interfaces,
                                'power_status': state(n['status']), 'status': 'unknown',
                                '_raw': n, '_context': raw_doc}
        return result

    def _console(self, uid, n):
        tn = self.consoles.get(uid)
        if tn is None:
            port = n.get('console_port')
            if port is None:
                raise RuntimeError('Missing EVE console port')
            tn = c.Telnet(self.host, port, timeout=2)
            self.consoles[uid] = tn
        return tn

    def drop_console(self, uid):
        tn = self.consoles.pop(uid, None)
        if tn:
            tn.close()

    def _command(self, tn, command, vpc=False, timeout=3):
        tn.write((command + '\r\n').encode('ascii'))
        pattern = rb'(?m)^[^\r\n ]+[>#]\s*$'
        # Use one multiline flag at the beginning (Python 3.11+ requires this).
        if vpc:
            pattern = rb'(?m)^[^\r\n ]+>\s*$'
        i, _, raw = tn.expect([pattern], timeout=timeout)
        if i < 0:
            raise TimeoutError('Device prompt not ready')
        text = raw.decode('utf-8', 'replace').replace('\r', '')
        if re.search(r'(?:Username|Password|login):\s*$', text, re.I):
            raise RuntimeError('Console requires authentication')
        return text

    def probe(self, device):
        uid, n = device['uid'], device['_raw']
        lock = self.lock(uid)
        if not lock.acquire(blocking=False):
            return None  # Config owns this console. Never interleave CLI commands.
        try:
            kind = ' '.join(str(n.get(key) or '') for key in ('template', 'type', 'icon', 'image')).lower()
            if c.is_pfsense_node(n):
                endpoint = {k.lower(): v for k, v in c.PFSENSE_SSH.items()}.get(n['name'].lower())
                if not endpoint:
                    return {'reachable': None, 'ports': {}, 'reason': 'Chưa có SSH mapping cho pfSense'}
                output = c.read_ssh_shell(endpoint[0], int(endpoint[1]), c.PFSENSE_USER, c.PFSENSE_PASSWORD,
                                          c.PFSENSE_KEY_FILE, c.SSH_KNOWN_HOSTS, timeout=4,
                                          commands={'ifconfig': 'ifconfig -a'})
                rows = c.parse_pfsense_ifconfig(output['ifconfig'])
                ports = {}
                details = {}
                for row in rows:
                    name = row['name']
                    observed = 'down' if row['admin_status'] == 'down' else {
                        'active': 'up', 'no': 'down', 'inactive': 'down'}.get(row['link_status'], 'unknown')
                    ports[c.key_name(name)] = observed
                    details[c.key_name(name)] = {'admin_status': row['admin_status'], 'status': observed}
                    if name.startswith('vtnet'):
                        ports['e' + name[5:]] = observed
                        details['e' + name[5:]] = details[c.key_name(name)]
                return {'reachable': True, 'ports': ports, 'port_details': details, 'reason': 'SSH / ifconfig'}
            if 'vpc' not in kind and not any(x in kind for x in ('iol', 'ios', 'vios', 'viosl2', 'dynamips', 'c7200', 'c3725', 'c2691')):
                return {'reachable': None, 'ports': {}, 'reason': 'Chưa có bộ kiểm tra cho loại thiết bị này'}
            tn = self._console(uid, n)
            tn.read_very_eager()  # discard stale console text before sending a fresh command
            self._command(tn, '', vpc='vpc' in kind)
            if 'vpc' in kind:
                out = self._command(tn, 'show ip', vpc=True)
                cfg = c.parse_vpc_structured(out)
                # ``show ip`` is the live source.  The fallback is useful for
                # VPCS consoles that omit GATEWAY in their prompt output while
                # the saved config already contains the intended gateway.
                gateway = cfg.get('gateway') or n.get('gateway') or device.get('gateway')
                try:
                    target = str(ipaddress.IPv4Address(gateway))
                except (ValueError, TypeError):
                    return {'reachable': True, 'ports': {'eth0': 'unknown'}, 'reason': 'VPCS chưa có gateway', 'gateway_probe': {'status': 'unknown'}}
                if target == '0.0.0.0':
                    return {'reachable': True, 'ports': {'eth0': 'unknown'}, 'reason': 'VPCS chưa có gateway', 'gateway_probe': {'status': 'unknown', 'target': target}}
                out = self._command(tn, 'ping ' + target + ' -c 2', vpc=True, timeout=4)
                probe = c.classify_gateway_ping(out, target)
                return {'reachable': True, 'ports': {'eth0': 'up' if probe == 'reachable' else 'down' if probe == 'unreachable' else 'unknown'}, 'gateway_probe': {'status': probe, 'target': target},
                        'reason': 'VPCS gateway probe'}
            out = self._command(tn, 'show ip interface brief')
            ports = {}
            details = {}
            for raw_name, row in c.parse_ip_brief(out).items():
                admin = row.get('admin_status')
                oper = row.get('oper_status')
                protocol = row.get('protocol_status')

                if admin == 'down' or oper == 'down' or protocol == 'down':
                    state = 'down'
                elif oper == 'up' and protocol == 'up':
                    state = 'up'
                else:
                    state = 'unknown'

                ports[c.key_name(raw_name)] = state
                details[c.key_name(raw_name)] = {k: row[k] for k in ('admin_status', 'oper_status', 'protocol_status')}
            return {'reachable': True if ports else None, 'ports': ports, 'port_details': details,
                    'reason': 'CLI / show ip interface brief' if ports else 'CLI chưa trả về trạng thái cổng'}
        except Exception as exc:
            self.drop_console(uid)
            # Authentication/parser failures are not evidence of power off.
            return {'reachable': None, 'ports': {}, 'reason': 'Kiểm tra chưa thành công: ' + type(exc).__name__}
        finally:
            lock.release()

    def collect_config(self, device):
        uid = device['uid']
        with self.lock(uid):
            self.drop_console(uid)
            raw = copy.deepcopy(device['_context'])
            n = next(n for n in raw['nodes'] if n['uid'] == uid)
            kind = ' '.join(str(n.get(key) or '') for key in ('template', 'type', 'icon', 'image')).lower()
            if c.is_pfsense_node(n):
                c.apply_pfsense_ssh({'nodes': [n]})
                if n['config']['status'] not in ('ok', 'partial'):
                    raise RuntimeError('pfSense SSH chưa sẵn sàng; kiểm tra mapping / đăng nhập')
            else:
                if 'vpc' in kind:
                    commands = c.vpc_commands(self.host, n['console_port'], probe_gateway=True)
                elif any(x in kind for x in ('iol', 'ios', 'vios', 'viosl2', 'dynamips', 'c7200', 'c3725', 'c2691')):
                    commands = c.console_commands(self.host, n['console_port'])
                else:
                    raise RuntimeError('Chưa có collector cấu hình cho loại thiết bị này')
                n['config'] = {'status': 'ok', 'commands': commands, 'error': None}
                c.enrich_nodes([n])
                n['device_interfaces'] = c.build_device_interfaces(n)
            converted = flatten(c.build_manual_format(raw))
            obj = next(x for x in converted if x['name'] == device['name'])
            obj['type'] = device['type']
            return obj

    def close(self):
        self.inventory_pool.shutdown(wait=False, cancel_futures=True)
        self.session.close()
        for uid in list(self.consoles):
            if self.lock(uid).acquire(blocking=False):
                try:
                    self.drop_console(uid)
                finally:
                    self.lock(uid).release()
