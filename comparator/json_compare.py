"""Universal recursive JSON difference (works for ANY valid JSON input).

Keyed lists are compared by device, interface, VLAN, route, rule identity rather
than list index. MAC and volatile timer/timestamp information is excluded.
This is STRUCTURAL evidence, not proof that network is broken.
"""
from __future__ import annotations
import json
from typing import Any
from .normalizer import node_id, interface_id, connection_id, secret_key

IGNORE_EXACT = {'mac', 'mac_address', 'mac_addresses', 'mac_collection_status', 'observation_uid', 'observation_episode',
                'observation_evidence', 'observation_ids', 'presence_confirmed', 'has_run', 'ipv4_observed_at', 'host_address_observed_at', 'config_error_at',
                'mac_source', 'collected_at_utc', 'generated_at_utc',
                'last_seen', 'dead_time', 'uptime', 'last_change', 'gateway_probe'}
MISSING = object()


def _sanitized(obj: Any, parent: str = '') -> Any:
    if isinstance(obj, dict):
        out = {}
        for k,v in obj.items():
            key = str(k).lower()
            if key in IGNORE_EXACT or key.startswith('mac_') or secret_key(key):
                continue
            if parent == 'metadata' and key in ('description','source'):
                continue
            if parent == 'neighbors' and key == 'state' and isinstance(v, str):
                v = v.split('/')[0].upper()  # DR / BDR elections are transient
            if parent == 'interfaces' and key == 'state' and isinstance(v,str) and v.upper() in ('DR','BDR','DROTH','DROTHER'):
                continue
            if key == 'connected_to':
                v = connection_id(v)
            out[k] = _sanitized(v, key)
        return out
    if isinstance(obj,list):
        return [_sanitized(i, parent) for i in obj]
    return obj


def _ident(item: Any, path: str):
    if not isinstance(item, dict): return None
    p=path.lower()
    if p.endswith('/nodes') or p.endswith('/devices'):
        return 'id=' + node_id(item.get('id', item.get('name')))
    if p.endswith('/hosts'):
        return 'name=' + node_id(item.get('name',item.get('id')))
    if p.endswith('/sub_interfaces') or p.endswith('/subinterfaces'):
        v = item.get('vlan_id',item.get('vlan'))
        return 'vlan=' + str(v) if v is not None else None
    if p.endswith('/interfaces') or p.endswith('/ports'):
        v=item.get('name',item.get('interface'))
        return 'name=' + interface_id(v) if v else None
    if p.endswith('/neighbors'):
        v=item.get('router_id',item.get('address'))
        return 'router_id=' + str(v) if v else None
    if p.endswith('/processes'):
        v=item.get('process_id')
        return 'process_id=' + str(v) if v is not None else None
    if p.endswith('/static_routes'):
        v=item.get('destination')
        return 'destination=' + str(v) if v else None
    if p.endswith('/outbound_rules'):
        return 'source=' + str(item.get('source')) + ',interface=' + str(item.get('interface'))
    if p.endswith('/port_forward_pat'):
        return 'interface=' + str(item.get('interface')) + ',proto=' + str(item.get('protocol')) + ',port=' + str(item.get('external_port'))
    if p.endswith('/gateways'):
        v=item.get('interface',item.get('ip'))
        return 'interface=' + str(v) if v else None
    if p.endswith('/networks') and 'ospf' in p:
        return 'net=' + str(item.get('network')) + ',area=' + str(item.get('area'))
    if p.endswith('/routes') and 'ospf' in p:
        return 'prefix=' + str(item.get('destination')) + ',via=' + str(item.get('next_hop'))
    return None


def _indexed(items: list, path: str) -> dict | None:
    out = {}
    for i in items:
        key = _ident(i, path)
        if key is None or key in out:
            return None
        out[key] = i
    return out


def compare_json(expected: Any, actual: Any) -> list[dict]:
    """Return [{path, change, expected, actual}]; no MAC or credentials."""
    a=_sanitized(expected)
    b=_sanitized(actual)
    differences=[]
    def walk(left:Any,right:Any,path:str):
        if left is MISSING:
            differences.append({'path':path,'change':'ADDED','expected':None,'actual':right}); return
        if right is MISSING:
            differences.append({'path':path,'change':'REMOVED','expected':left,'actual':None}); return
        if isinstance(left,dict) and isinstance(right,dict):
            for key in sorted(set(left)|set(right)):
                walk(left.get(key,MISSING),right.get(key,MISSING),path+'/'+str(key));
            return
        if isinstance(left,list) and isinstance(right,list):
            lx=_indexed(left,path); rx=_indexed(right,path)
            if lx is not None and rx is not None and (lx or rx):
                for key in sorted(set(lx)|set(rx)):
                    walk(lx.get(key,MISSING),rx.get(key,MISSING),path+'['+key+']')
            elif all(not isinstance(x,(dict,list)) for x in left+right):
                # Primitive-set order should not be interpreted as a network change.
                try:
                    sl=sorted(left,key=lambda x:json.dumps(x,sort_keys=True))
                    sr=sorted(right,key=lambda x:json.dumps(x,sort_keys=True))
                    if sl!=sr:
                        differences.append({'path':path,'change':'CHANGED','expected':sl,'actual':sr})
                except TypeError:
                    if left!=right: differences.append({'path':path,'change':'CHANGED','expected':left,'actual':right})
            else:
                # For firewall rules with no stable single key, compare as multisets.
                ls=sorted((json.dumps(i,sort_keys=True,ensure_ascii=False) for i in left))
                rs=sorted((json.dumps(i,sort_keys=True,ensure_ascii=False) for i in right))
                if ls!=rs:
                    differences.append({'path':path,'change':'CHANGED','expected':left,'actual':right})
            return
        if left!=right or type(left)!=type(right):
            differences.append({'path':path or '/','change':'CHANGED','expected':left,'actual':right})
    walk(a,b,'')
    return differences
