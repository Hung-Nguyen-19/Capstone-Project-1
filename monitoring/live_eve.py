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
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import quote, urlparse

import nettopoai_auto_collect_json_main as c
from .observations import CollectionDeferred
from .diagnostics import create_diagnostics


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
    def __init__(self, settings, *, diagnostics=None):
        self.settings = settings
        self.diagnostics = diagnostics if diagnostics is not None else create_diagnostics()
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
        self.power_requested = threading.Event()
        self.authenticated = False
        self.consoles = {}
        self.locks = {}
        self.lock_guard = threading.Lock()
        self.probe_requests = {}
        self.closed = threading.Event()
        self.port_observer = None
        self.collection_allowed = None
        self.collection_yield = None
        self.inventory_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="eve-api")

    def lock(self, uid):
        with self.lock_guard:
            return self.locks.setdefault(uid, threading.Lock())

    def probe_request(self, uid):
        with self.lock_guard:
            return self.probe_requests.setdefault(uid, threading.Event())

    @contextmanager
    def _api_slot(self, power=False):
        while not self.closed.is_set():
            if not power and self.power_requested.is_set():
                self.closed.wait(.05)
                continue
            if not self.session_lock.acquire(timeout=.1):
                continue
            if not power and self.power_requested.is_set():
                self.session_lock.release()
                continue
            try:
                yield
            finally:
                self.session_lock.release()
            return
        raise RuntimeError('Monitor stopped')

    def request(self, suffix, *, power=False):
        with self._api_slot(power):
            for attempt in range(2):
                if not self.authenticated:
                    self.diagnostics.info('[EVE-AUTH] Logging in for %s request %s', 'power' if power else 'topology', suffix)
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
                    self.diagnostics.warning('[EVE-AUTH] Request %s rejected (HTTP %s); retrying with a new login', suffix, r.status_code)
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
                    self.diagnostics.warning('[EVE-AUTH] Request %s returned API %s; next request will require login', suffix, obj.get('status'))
                    self.authenticated = False
                    raise RuntimeError('EVE API returned an unsuccessful response')
                return obj.get('data', obj)
            raise RuntimeError('EVE session unavailable')

    def uid(self, key, raw):
        # UUID prevents a reused numeric node ID from inheriting old config.
        return self.lab + ':' + str(raw.get('uuid') or raw.get('id') or key)

    def powers(self):
        self.power_requested.set()
        try:
            return {self.uid(k, n): state(n.get('status')) for k, n in c.keyed_items(self.request('/nodes', power=True)) if isinstance(n, dict)}
        finally:
            self.power_requested.clear()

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
        # A single CR avoids a second empty command/prompt being mistaken for
        # completion of the next show command on IOS consoles.
        tn.write((command + '\r').encode('ascii'))
        pattern = rb'(?m)^[^\r\n ]+[>#]\s*$'
        # Use one multiline flag at the beginning (Python 3.11+ requires this).
        if vpc:
            pattern = c.VPCS_PROMPT
        deadline = time.monotonic() + timeout
        text = ''
        while time.monotonic() < deadline:
            i, _, raw = tn.expect([pattern], timeout=max(.01, deadline - time.monotonic()))
            text += re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', raw.decode('utf-8', 'replace')).replace('\r', '')
            if re.search(r'(?:Username|Password|login):\s*$', text, re.I):
                raise RuntimeError('Console requires authentication')
            if i < 0:
                break
            # Ignore leftover prompts until this command's own echo arrives.
            if not command or command in text:
                if re.search(r'(?m)^[^\r\n ]+\(config[^)]*\)[>#]\s*$', text):
                    raise RuntimeError('Console is in configuration mode')
                return text
        raise TimeoutError('No complete response for CLI command')

    @staticmethod
    def interface_observation(output):
        ports, details = {}, {}
        for raw_name, row in c.parse_ip_brief(output).items():
            admin, oper, protocol = (row.get(k) for k in ('admin_status', 'oper_status', 'protocol_status'))
            observed = 'down' if 'down' in (admin, oper, protocol) else 'up' if oper == protocol == 'up' else 'unknown'
            key = c.key_name(raw_name)
            if row['ip'] is not None:
                ipaddress.IPv4Address(row['ip'])
            ports[key] = observed
            details[key] = {k: row[k] for k in ('admin_status', 'oper_status', 'protocol_status')}
            details[key]['ip_address'] = row['ip'] if row['ip'] is not None else 'unassigned'
        if not ports:
            raise ValueError('CLI response has no interface rows')
        return {'reachable': True, 'ports': ports, 'port_details': details, 'reason': 'CLI / show ip interface brief'}

    def probe(self, device):
        uid, n = device['uid'], device['_raw']
        lock = self.lock(uid)
        self.probe_request(uid).set()
        if not lock.acquire(blocking=False):
            return None  # Config owns this console. Never interleave CLI commands.
        self.probe_request(uid).clear()
        step = 'open console'
        try:
            kind = ' '.join(str(n.get(key) or '') for key in ('template', 'type', 'icon', 'image')).lower()
            if c.is_pfsense_node(n):
                endpoint = {k.lower(): v for k, v in c.PFSENSE_SSH.items()}.get(n['name'].lower())
                if not endpoint:
                    return {'reachable': None, 'ports': {}, 'reason': 'Chưa có SSH mapping cho pfSense'}
                step = 'SSH / ifconfig'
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
            step = 'console prompt'
            self._command(tn, '', vpc='vpc' in kind)
            if 'vpc' in kind:
                step = 'show ip'
                out = self._command(tn, 'show ip', vpc=True)
                cfg = c.parse_vpc_structured(out)
                addressing = {}
                if cfg.get('ip_addresses'):
                    address = cfg['ip_addresses'][0]
                    addressing = {'ip_address': address['address'], 'subnet': str(ipaddress.IPv4Network('0.0.0.0/' + str(address['prefix_length'])).netmask)}
                if cfg.get('gateway') is not None:
                    addressing['gateway'] = cfg['gateway']
                # ``show ip`` is the live source.  The fallback is useful for
                # VPCS consoles that omit GATEWAY in their prompt output while
                # the saved config already contains the intended gateway.
                gateway = cfg.get('gateway') or n.get('gateway') or device.get('gateway')
                try:
                    target = str(ipaddress.IPv4Address(gateway))
                except (ValueError, TypeError):
                    return {'reachable': True, 'ports': {'eth0': 'unknown'}, 'host_addressing': addressing, 'reason': 'VPCS chưa có gateway', 'gateway_probe': {'status': 'unknown'}}
                if target == '0.0.0.0':
                    return {'reachable': True, 'ports': {'eth0': 'unknown'}, 'host_addressing': addressing, 'reason': 'VPCS chưa có gateway', 'gateway_probe': {'status': 'unknown', 'target': target}}
                step = c.vpcs_gateway_ping_command(target)
                # Bound the ping itself, but leave room for ARP and a slow VM
                # to return its prompt. This is a ceiling, not a fixed sleep.
                out = self._command(tn, step, vpc=True, timeout=8)
                probe = c.classify_gateway_ping(out, target)
                return {'reachable': True, 'host_addressing': addressing, 'ports': {'eth0': 'up' if probe == 'reachable' else 'down' if probe == 'unreachable' else 'unknown'}, 'gateway_probe': {'status': probe, 'target': target},
                        'reason': 'VPCS gateway probe'}
            step = 'show ip interface brief'
            out = self._command(tn, step)
            return self.interface_observation(out)
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                self.diagnostics.warning('[PROBE] CLI timeout for UID %s while reading %s', uid, step)
            self.drop_console(uid)
            # Authentication/parser failures are not evidence of power off.
            return {'reachable': None, 'ports': {}, 'reason': 'Kiểm tra chưa thành công: ' + type(exc).__name__}
        finally:
            lock.release()

    def _config_command(self, device, command):
        uid = device['uid']
        if self.collection_yield and self.collection_yield(device):
            raise CollectionDeferred('Higher priority device waiting')
        # A pending probe gets the console before the next configuration
        # command. Never interrupt a command already in flight.
        deadline = time.monotonic() + 5
        while self.probe_request(uid).is_set() and time.monotonic() < deadline:
            if self.closed.wait(.05):
                raise RuntimeError('Monitor stopped')
        if self.closed.is_set() or (self.collection_allowed and not self.collection_allowed(device)):
            raise RuntimeError('Device power changed during collection')
        with self.lock(uid):
            tn = self._console(uid, device['_raw'])
            try:
                tn.read_very_eager()
                prompt = self._command(tn, '')
                if prompt.rstrip().endswith('>'):
                    self._command(tn, 'enable')
                self._command(tn, 'terminal length 0')
                timeout = 12 if str(device.get('name')).lower() == 'server_farm' and command in ('show running-config', 'show interfaces') else 6 if command == 'show interfaces' else 4
                output = self._command(tn, command, timeout=timeout)
                if command == 'show ip interface brief' and self.port_observer:
                    self.port_observer(device, self.interface_observation(output))
                return output
            except Exception:
                self.diagnostics.warning('[CONFIG] CLI collection failed for UID %s while reading %s', uid, command)
                self.drop_console(uid)
                raise

    def collect_config(self, device):
        uid = device['uid']
        raw = copy.deepcopy(device['_context'])
        n = next(n for n in raw['nodes'] if n['uid'] == uid)
        kind = ' '.join(str(n.get(key) or '') for key in ('template', 'type', 'icon', 'image')).lower()
        if c.is_pfsense_node(n):
            with self.lock(uid):
                c.apply_pfsense_ssh({'nodes': [n]})
            if n['config']['status'] not in ('ok', 'partial'):
                raise RuntimeError('pfSense SSH chưa sẵn sàng; kiểm tra mapping / đăng nhập')
        else:
            if 'vpc' in kind:
                with self.lock(uid):
                    self.drop_console(uid)
                    commands = c.vpc_commands(self.host, n['console_port'], probe_gateway=True)
            elif any(x in kind for x in ('iol', 'ios', 'vios', 'viosl2', 'dynamips', 'c7200', 'c3725', 'c2691')):
                if str(device.get('name')).lower() == 'server_farm':
                    # Router acting as a server: collect its actual host fields,
                    # without requiring switch-only/OSPF diagnostic commands.
                    commands = {cmd: self._config_command(device, cmd) for cmd in
                        ('show ip interface brief', 'show running-config', 'show ip route', 'show interfaces')}
                    if 'interface ' not in commands['show running-config'] and 'version ' not in commands['show running-config']:
                        raise RuntimeError('No usable running-config returned from IOS server')
                else:
                    commands = c.console_commands(self.host, n['console_port'],
                                                  command_runner=lambda cmd: self._config_command(device, cmd))
            else:
                raise RuntimeError('Chưa có collector cấu hình cho loại thiết bị này')
            n['config'] = {'status': 'ok', 'commands': commands, 'error': None}
            c.enrich_nodes([n])
            n['device_interfaces'] = c.build_device_interfaces(n)
        converted = flatten(c.build_manual_format(raw, selected_uid=uid))
        obj = next(x for x in converted if x['name'] == device['name'])
        obj['type'] = device['type']
        return obj

    def close(self):
        self.closed.set()
        self.inventory_pool.shutdown(wait=False, cancel_futures=True)
        self.session.close()
        for uid in list(self.consoles):
            if self.lock(uid).acquire(blocking=False):
                try:
                    self.drop_console(uid)
                finally:
                    self.lock(uid).release()
