"""Normalize NetTopoAI Cisco/pfSense/VPCS snapshots for semantic comparison.

No baseline values are copied into actual observations. Missing != down.
Uses Python standard library only (Python 3.12 compatible).
"""
from __future__ import annotations
import ipaddress
import re
from typing import Any

UNKNOWN = {"", "unknown", "not_observed", "not_collected", "unavailable", "unsupported", "failed", "n/a", "none", "null"}
SECRET_FRAGMENTS = ("password", "passwd", "secret", "credential", "api_key", "private_key", "authorization", "ssh_key", "token")


def secret_key(key: str) -> bool:
    return any(word in str(key).lower() for word in SECRET_FRAGMENTS)


def strip_private(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: strip_private(v) for k, v in obj.items() if not secret_key(k)}
    if isinstance(obj, list):
        return [strip_private(v) for v in obj]
    return obj


def node_id(value: Any) -> str:
    s = re.sub(r'[^a-z0-9]+', '', str(value or '').lower())
    aliases = {
        'coreswitch':'core_switch', 'coresw':'core_switch', 'corel3switch':'core_switch',
        'routercenter':'router_center', 'centerrouter':'router_center',
        'fwexternal':'fw_external', 'firewallexternal':'fw_external',
        'fwinternal':'fw_internal', 'firewallinternal':'fw_internal',
        'hs':'switch_hs', 'switchhs':'switch_hs',
        'enddevices':'end_devices', 'serverfarm':'server_farm',
        'vpcit':'vpc_it','it':'vpc_it', 'vpckt':'vpc_kt','kt':'vpc_kt',
        'vpcguess':'vpc_guess','guess':'vpc_guess',
    }
    return aliases.get(s, s)


def interface_id(value: Any) -> str:
    """Do not confuse FastEthernet (fa) with Ethernet (e)."""
    s = re.sub(r'\s+', '', str(value or '').lower())
    substitutions = ((r'^tengigabitethernet', 'te'),(r'^gigabitethernet','gi'),
                     (r'^fastethernet','fa'),(r'^ethernet','e'))
    for pattern, repl in substitutions:
        s = re.sub(pattern, repl, s)
    # Cisco OSPF CLI often abbreviates Ethernet0/1 to Et0/1.
    s = re.sub(r'^et(?=\d)', 'e', s)
    return s


def connection_id(value: Any) -> Any:
    """Compare known device aliases and port spellings, preserving real peers.

    IT (eth0) and VPC_IT (eth0) identify the same endpoint. Different ports or
    devices remain different. Only explicit known device aliases are expanded.
    """
    if not isinstance(value, str) or not value.strip():
        return value
    match = re.fullmatch(r'\s*(.*?)\s*\(\s*([^()]*)\s*\)\s*', value)
    if match:
        return f'{node_id(match.group(1))} ({interface_id(match.group(2))})'
    return node_id(value)


def is_unknown(v: Any) -> bool:
    return v is None or isinstance(v, str) and v.strip().lower() in UNKNOWN


def is_unspecified_ip(v: Any) -> bool:
    return is_unknown(v) or str(v).strip().lower() in ('0.0.0.0', 'unassigned')


def _array(value: Any, identity: str = 'name') -> list[dict]:
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
        return [dict({identity: k}, **v) if identity not in v else v
                for k, v in value.items() if isinstance(v, dict)]
    return []


def normalize_mask(value: Any) -> str | None:
    if is_unknown(value):
        return None
    try:
        return str(ipaddress.IPv4Network('0.0.0.0/' + str(value)).netmask)
    except (ValueError, TypeError):
        return str(value)


def ip_mask(addr: Any, mask: Any) -> tuple[Any, Any]:
    if isinstance(addr, str) and '/' in addr:
        try:
            a = ipaddress.IPv4Interface(addr)
            return str(a.ip), str(a.network.netmask)
        except ValueError:
            pass
    return addr, normalize_mask(mask)


def _interfaces(raw: Any) -> dict[str, dict]:
    result = {}
    for iface in _array(raw):
        name = iface.get('name') or iface.get('interface') or iface.get('port')
        if not name:
            continue
        k = interface_id(name)
        addr = iface.get('ip_address', iface.get('ip'))
        mask = iface.get('subnet_mask', iface.get('mask', iface.get('prefix_length')))
        addr, mask = ip_mask(addr, mask)
        status = iface.get('status', iface.get('oper_status', iface.get('link_status')))
        subs = iface.get('sub_interfaces', iface.get('subinterfaces'))
        children = {}
        for child in _array(subs):
            vlan = child.get('vlan_id', child.get('vlan'))
            if vlan is None:
                continue
            c_ip, c_mask = ip_mask(child.get('ip_address', child.get('ip')),
                                   child.get('subnet_mask', child.get('mask')))
            children[str(vlan)] = {
                'vlan_id': str(vlan), 'ip_address': c_ip, 'subnet_mask': c_mask,
                'status': child.get('status'), 'network': child.get('network'),
            }
        result[k] = {
            'name': k, 'ip_address': addr, 'subnet_mask': mask,
            'status': str(status).lower() if status is not None else None,
            'admin_status': iface.get('admin_status'),
            'protocol_status': iface.get('protocol_status'),
            'mode': str(iface.get('mode')).lower() if iface.get('mode') else None,
            'vlan': iface.get('vlan', iface.get('vlan_id')),
            'allowed_vlans': iface.get('allowed_vlans'),
            'connected_to': connection_id(iface.get('connected_to')),
            'sub_interfaces': children,
            'shutdown': iface.get('shutdown'),
        }
    return result


def _routes(raw: Any) -> list[dict]:
    routes = []
    for row in _array(raw, 'destination'):
        destination = row.get('destination', row.get('network', row.get('prefix')))
        if not destination:
            continue
        try:
            destination = str(ipaddress.IPv4Network(destination, strict=False))
        except ValueError:
            destination = str(destination)
        routes.append({'destination': destination,
                       'next_hop': row.get('next_hop', row.get('gateway', row.get('via'))),
                       'interface': interface_id(row['interface']) if row.get('interface') else None})
    return routes


def _ospf(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    neighbors = {}
    for row in _array(raw.get('neighbors')):
        key = row.get('router_id') or row.get('address')
        if not key:
            continue
        state = str(row.get('state_simple') or row.get('state') or '').upper().split('/')[0] or None
        neighbors[str(key)] = {'router_id': str(key), 'state': state,
                               'address': row.get('address'),
                               'interface': interface_id(row.get('interface')),
                               'source_state': row.get('state')}
    processes = {}
    for row in _array(raw.get('processes'), 'process_id'):
        pid = row.get('process_id')
        if pid is None:
            continue
        networks = set()
        for network in _array(row.get('networks'), 'network'):
            networks.add((str(network.get('network')),str(network.get('wildcard')),str(network.get('area'))))
        processes[str(pid)] = {
            'process_id': str(pid), 'router_id': row.get('router_id'),
            'networks': sorted(networks),
            'passive_interface_default': row.get('passive_interface_default'),
            'non_passive_interfaces': sorted(interface_id(v) for v in row.get('non_passive_interfaces', [])),
            'passive_interfaces': sorted(interface_id(v) for v in row.get('passive_interfaces', [])),
            'default_information_originate': row.get('default_information_originate'),
        }
    interfaces = {}
    for row in _array(raw.get('interfaces')):
        k = interface_id(row.get('name'))
        if k:
            interfaces[k] = {'area': str(row.get('area')) if row.get('area') is not None else None,
                             'process_id': str(row.get('process_id')) if row.get('process_id') is not None else None,
                             'neighbors_full': row.get('neighbors_full'),
                             'neighbors_total': row.get('neighbors_total')}
    return {
        'collection_status': raw.get('collection_status'),
        'configured': raw.get('configured'),
        'process_id': str(raw['process_id']) if raw.get('process_id') is not None else None,
        'router_id': raw.get('router_id'),
        'areas': sorted(str(a) for a in raw.get('areas', [])),
        'neighbors': neighbors, 'interfaces': interfaces, 'processes': processes,
        'routes': _routes(raw.get('routes')),
    }


def observed_mac(host: dict) -> str | None:
    if host.get('mac_collection_status') == 'not_observed':
        return None
    value = re.sub(r'[^0-9a-f]', '', str(host.get('mac_address') or host.get('mac') or '').lower())
    if len(value) != 12 or value in ('000000000000', 'ffffffffffff'):
        return None
    return ':'.join(value[i:i+2] for i in range(0, 12, 2))


def host_instance_key(host: dict) -> str:
    uid = host.get('observation_uid') or host.get('uid') or host.get('device_uid')
    if uid:
        return 'uid=' + str(uid)
    mac = observed_mac(host)
    return 'mac=' + mac if mac else 'name=' + node_id(host.get('name') or host.get('device'))


def _hosts(raw: Any) -> dict[str, dict]:
    hosts = {}
    for h in _array(raw):
        name = h.get('name', h.get('id'))
        if not name: continue
        addr, mask = ip_mask(h.get('ip',h.get('ip_address')),h.get('subnet',h.get('subnet_mask')))
        key = node_id(name)
        if key in hosts:
            # Keep the legacy name key for the first host, but never overwrite
            # a distinct node merely because EVE gave it the same display name.
            key += '@' + host_instance_key(h)
            while key in hosts:
                key += '#'
        hosts[key] = {
            'name': str(name), 'ip': addr, 'subnet': mask, 'gateway': h.get('gateway'), 'gateway_probe': h.get('gateway_probe'),
            'uid': h.get('observation_uid') or h.get('uid'), 'mac_address': observed_mac(h),
            'observation_episode': h.get('observation_episode'),
            'status': h.get('status'), 'collection_status': h.get('collection_status'),
            'interfaces': _interfaces(h.get('interfaces')), 'static_routes': _routes(h.get('static_routes')),
        }
    return hosts


def to_network_model(raw: Any) -> dict | None:
    if not isinstance(raw, dict): return None
    root = raw['topology'] if isinstance(raw.get('topology'), dict) else raw
    nodes = root.get('nodes',root.get('devices'))
    if nodes is None: return None
    output = {}
    for n in _array(nodes, 'id'):
        ident = n.get('id', n.get('name',n.get('hostname')))
        if not ident: continue
        ident = node_id(ident)
        if ident == 'end_devices':
            output[ident] = {'id': ident, 'name': n.get('name','end_devices'),
                             'type': 'end_devices', 'hosts': _hosts(n.get('hosts')),
                             'status': n.get('status')}
            continue
        output[ident] = {
            'id': ident, 'name': n.get('name',str(ident)), 'type': n.get('type'),
            'status': n.get('status'), 'collection_status': n.get('collection_status'),
            'interfaces': _interfaces(n.get('interfaces',n.get('ports'))),
            'static_routes': _routes(n.get('static_routes')),
            'gateways': _array(n.get('gateways'), 'ip'),
            'nat_rules': n.get('nat_rules',n.get('nat')),
            'firewall_rules': n.get('firewall_rules'),
            'ospf': _ospf(n.get('ospf')),
        }
    return {'nodes': output, 'metadata': root.get('metadata') or {},
            'network_segments': root.get('network_segments') or {}}
