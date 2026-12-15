"""NetTopoAI Phase 1: domain-aware checks for NetTopoAI manual baseline vs live JSON.

Deterministic: no LLM, no network calls, no auto-config. Missing collection data
never means the interface is down. Definitions live in rules/rules.json.
"""
from __future__ import annotations
from collections import Counter, defaultdict
from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
from typing import Any
from comparator.normalizer import to_network_model, is_unknown, is_unspecified_ip, interface_id, node_id, host_instance_key, observed_mac

RULES_PATH = Path(__file__).with_name('rules.json')


class NetworkRuleEngine:
    def __init__(self, rules_file: Path | str = RULES_PATH):
        rules_file = Path(rules_file)
        obj = json.loads(rules_file.read_text(encoding='utf-8'))
        self.defs = {r['id']: r for r in obj['rules'] if r.get('enabled', True)}
        self.catalog_count = 0
        self.catalog_path = rules_file.parent / obj.get('catalog_file', 'catalog_2000.json')
        if self.catalog_path.is_file():
            catalog = json.loads(self.catalog_path.read_text(encoding='utf-8'))
            self.catalog_count = len(catalog.get('rules', []))
            if self.catalog_count != catalog.get('count'):
                raise ValueError('catalog_2000.json count khong khop voi do dai rules; can kiem tra file.')
        self.checks: list[dict] = []

    def _vpc_gateway_checks(self, observed_model):
        end_devices = observed_model['nodes'].get('end_devices', {})
        for host in end_devices.get('hosts', {}).values():
            probe = host.get('gateway_probe')
            if not isinstance(probe, dict):
                continue

            target = probe.get('target')
            result = probe.get('status')
            failures = probe.get('consecutive_failures', 0)

            status = 'INSUFFICIENT_DATA'
            message = 'Chưa đủ dữ liệu để kết luận kết nối gateway.'

            if host.get('status') == 'up' and target:
                if result == 'reachable':
                    status = 'PASS'
                    message = f'Gateway {target} phản hồi ICMP.'
                elif result == 'unreachable' and isinstance(failures, int):
                    if failures >= 2:
                        status = 'WARNING'
                        message = f'Gateway {target} không phản hồi ICMP sau {failures} lượt quét.'
                    else:
                        message = f'Gateway {target} chưa phản hồi. Chờ lượt quét kế tiếp.'

            self.add(
                'NET-VPC-001', status, host['name'], 'gateway_probe',
                'reachable', probe, message,
            )

    def add(self, rid: str, status: str, device: str, field: str,
            expected: Any, actual: Any, message: str, recommendation: str = '', **metadata) -> None:
        rule = self.defs.get(rid)
        if not rule: return
        finding = {'rule_id':rid, 'category':rule['category'], 'status':status,
                   'severity':(rule['severity'] if status in ('FAIL','WARNING') else 'info' if status in ('NEEDS_REVIEW','INFO') else 'none'),
                   'device':device, 'field':field, 'expected':expected, 'actual':actual,
                   'message':message}
        if status in ('FAIL','WARNING'):
            finding['incident_key'] = f'{rid}:{device}:{field}'
        if recommendation: finding['recommendation'] = recommendation
        finding.update(metadata)
        self.checks.append(finding)

    def eq(self, rid: str, dev: str, field: str, expected: Any, actual: Any,
           *, desc: str = '', baseline_unknown_skip: bool = True,
           missing_actual: bool = True) -> None:
        if is_unknown(expected):
            if not baseline_unknown_skip:
                self.add(rid,'NEEDS_REVIEW',dev,field,expected,actual,desc + ': baseline chua ro')
            return
        if is_unknown(actual):
            if missing_actual:
                self.add(rid,'INSUFFICIENT_DATA',dev,field,expected,actual,desc + ': chua thu thap du')
            return
        good = str(expected).lower() == str(actual).lower() if isinstance(expected,str) and isinstance(actual,str) else expected == actual
        self.add(rid,'PASS' if good else 'FAIL',dev,field,expected,actual,
                 (desc or field) + (' khop baseline' if good else ' SAI so voi baseline'),
                 '' if good else 'Kiem tra gia tri tren thiet bi; xac minh baseline truoc khi doi cau hinh.')

    def _interfaces(self, dev: str, expected: dict, actual: dict) -> None:
        exp=expected.get('interfaces') or {}; act=actual.get('interfaces') or {}
        for name, e in exp.items():
            field=f'interfaces.{name}'
            if name not in act:
                self.add('NET-COLL-001','INSUFFICIENT_DATA',dev,field,'present',None,
                         'Cong trong baseline khong duoc thu thap; khong suy dien DOWN')
                continue
            a=act[name]
            if e.get('ip_address') is not None:
                self.eq('NET-IP-001',dev,field+'.ip_address',e.get('ip_address'),a.get('ip_address'),desc='Dia chi IP')
                self.eq('NET-IP-002',dev,field+'.subnet_mask',e.get('subnet_mask'),a.get('subnet_mask'),desc='Subnet mask')
            if e.get('status') in ('up','down'):
                self.eq('NET-IF-001',dev,field+'.status',e['status'],a.get('status'),desc='Trang thai cong')
            if e.get('connected_to'):
                # EVE's peer name is topology evidence, not a live ping.
                self.eq('NET-IF-002',dev,field+'.connected_to',e['connected_to'],a.get('connected_to'),desc='Dau noi trong topology')
            if e.get('mode') is not None:
                self.eq('NET-VLAN-002',dev,field+'.mode',e['mode'],a.get('mode'),desc='Access/trunk')
            if e.get('vlan') is not None:
                self.eq('NET-VLAN-001',dev,field+'.vlan',e['vlan'],a.get('vlan'),desc='VLAN access')
            if e.get('allowed_vlans') is not None:
                self.eq('NET-VLAN-004',dev,field+'.allowed_vlans',e.get('allowed_vlans'),a.get('allowed_vlans'),desc='Allowed trunk VLANs')
            for vid,sub in (e.get('sub_interfaces') or {}).items():
                suba=(a.get('sub_interfaces') or {}).get(vid)
                label=field+'.sub_interfaces.'+str(vid)
                if suba is None:
                    self.add('NET-VLAN-003','INSUFFICIENT_DATA' if a.get('status') in ('not_observed',None) else 'FAIL',
                             dev,label,'present',None,'Thieu VLAN subinterface theo baseline')
                    continue
                for k in ('ip_address','subnet_mask','vlan_id'):
                    self.eq('NET-VLAN-003',dev,label+'.'+k,sub.get(k),suba.get(k),desc='VLAN subinterface '+k)
                if sub.get('status') in ('up','down'):
                    self.eq('NET-IF-001',dev,label+'.status',sub.get('status'),suba.get('status'),desc='Trang thai VLAN subinterface')

    def _route_checks(self,dev:str, exp:list[dict],actual:list[dict],status:Any) -> None:
        for r in exp:
            dest=r.get('destination')
            hop=r.get('next_hop')
            if not dest:continue
            field='static_routes.'+str(dest)
            if status is not None and str(status).lower() in ('failed','unavailable','not_collected','unsupported','partial'):
                self.add('NET-ROUTE-001','INSUFFICIENT_DATA',dev,field,r,None,'Khong duoc ket luan mat route vi collector loi')
                continue
            candidates=[a for a in actual if a.get('destination') == dest]
            if not candidates:
                self.add('NET-ROUTE-001','FAIL',dev,field,r,None,'Thieu static route mong doi')
            elif not any(a.get('next_hop') == hop for a in candidates):
                self.add('NET-ROUTE-001','FAIL',dev,field,r,candidates,'Static route sai next-hop')
            else:
                self.add('NET-ROUTE-001','PASS',dev,field,r,r,'Static route khop baseline')
        existing={(r.get('destination'),r.get('next_hop')) for r in exp}
        for r in actual:
            key=(r.get('destination'),r.get('next_hop'))
            if key not in existing and r.get('destination'):
                self.add('NET-ROUTE-002','WARNING',dev,'static_routes.extra.'+str(r.get('destination'))+':'+str(r.get('next_hop')),
                         None,r,'Co static route moi khong nam trong baseline; can xac minh')

    def _firewall(self,dev:str,e:dict,a:dict) -> None:
        # Gateway matching by interface; omit dynamic/default runtime details not in baseline.
        eg={interface_id(g.get('interface')):g for g in e.get('gateways',[]) if g.get('interface')}
        ag={interface_id(g.get('interface')):g for g in a.get('gateways',[]) if g.get('interface')}
        for key, g in eg.items():
            self.eq('NET-GW-001',dev,'gateways.'+key+'.ip',g.get('ip'),ag.get(key,{}).get('ip'),desc='Gateway pfSense')
        en=e.get('nat_rules'); an=a.get('nat_rules')
        collection_incomplete=str(a.get('collection_status') or '').lower() in ('failed','unavailable','not_collected','unsupported','partial')
        if isinstance(en,dict):
            if collection_incomplete or not isinstance(an,dict):
                self.add('NET-COLL-001','INSUFFICIENT_DATA',dev,'nat_rules','observed',None,'Khong co bang chung NAT day du; khong bao thieu rule')
            else:
                for kind,rid in [('outbound_rules','NET-NAT-001'),('port_forward_pat','NET-PAT-001')]:
                    for rule in en.get(kind,[]):
                        if kind=='outbound_rules':
                            key=lambda r:(str(r.get('source')),str(r.get('interface')))
                        else:
                            key=lambda r:(str(r.get('interface')),str(r.get('protocol')).upper(),str(r.get('external_port')))
                        t=key(rule); found=[r for r in an.get(kind,[]) if key(r)==t]
                        path=kind+'.'+':'.join(t)
                        if not found:
                            self.add(rid,'FAIL',dev,path,rule,None,'Thieu NAT/PAT rule so voi baseline')
                        else:
                            def comparable(r):
                                if kind=='outbound_rules': return (str(r.get('translation')),)
                                return (str(r.get('target_ip')), str(r.get('target_port')))
                            match=any(comparable(r)==comparable(rule) for r in found)
                            self.add(rid,'PASS' if match else 'FAIL',dev,path,rule,found[0],
                                     'NAT/PAT khop baseline' if match else 'NAT/PAT sai dia chi dich hoac cong')
                    baseline_keys={key(r) for r in en.get(kind,[])}
                    extra_id='NET-NAT-002' if kind=='outbound_rules' else 'NET-PAT-002'
                    for idx,added in enumerate(an.get(kind,[])):
                        if key(added) not in baseline_keys:
                            self.add(extra_id,'WARNING',dev,kind+'.extra.'+str(idx),None,added,
                                     'NAT/PAT rule moi chua co trong baseline; kiem tra truoc khi chap nhan')
        ef=e.get('firewall_rules'); af=a.get('firewall_rules')
        if isinstance(ef,list):
            if collection_incomplete or not isinstance(af,list):
                self.add('NET-COLL-001','INSUFFICIENT_DATA',dev,'firewall_rules','observed',None,'Khong du du lieu firewall rules')
            else:
                # Identity covers direction/protocol/source/destination/port. Order is not significant.
                def fingerprint(r:dict)->str:
                    fields=('interface','action','protocol','source','destination','destination_ports')
                    return json.dumps({k:r.get(k) for k in fields if k in r},sort_keys=True,ensure_ascii=False)
                akeys=Counter(fingerprint(r) for r in af)
                ekeys=Counter(fingerprint(r) for r in ef)
                for idx,k in enumerate(sorted(ekeys)):
                    state='PASS' if akeys[k]>=ekeys[k] else 'FAIL'
                    self.add('NET-FW-001',state,dev,'firewall_rules.'+str(idx),
                             json.loads(k), akeys[k], 'Firewall rule dung' if state=='PASS' else 'Thieu firewall rule')
                for idx,k in enumerate(sorted(set(akeys)-set(ekeys))):
                    self.add('NET-FW-002','WARNING',dev,'firewall_rules.extra.'+str(idx),
                             None,json.loads(k),'Rule moi tren firewall chua co trong baseline; can xac minh')

    def _ospf(self, dev:str, e:dict|None, a:dict|None) -> None:
        if not isinstance(e,dict) or not e.get('configured'):return
        if not isinstance(a,dict) or a.get('collection_status') not in ('ok','partial'):
            self.add('NET-COLL-001','INSUFFICIENT_DATA',dev,'ospf','observed',None,'Khong doc duoc OSPF')
            return
        self.eq('NET-OSPF-001',dev,'ospf.configured',True,a.get('configured'),desc='OSPF enabled')
        if a.get('configured') is False:return
        self.eq('NET-OSPF-002',dev,'ospf.process_id',e.get('process_id'),a.get('process_id'),desc='OSPF process')
        self.eq('NET-OSPF-003',dev,'ospf.router_id',e.get('router_id'),a.get('router_id'),desc='OSPF router ID')
        self.eq('NET-OSPF-004',dev,'ospf.areas',e.get('areas'),a.get('areas'),desc='OSPF areas')
        en=e.get('neighbors') or {}; an=a.get('neighbors') or {}
        for rid, nb in en.items():
            if nb.get('state') == 'FULL':
                neighbor=an.get(rid)
                if neighbor is None and a.get('collection_status')=='partial':
                    status='INSUFFICIENT_DATA'; obs=None
                else:
                    obs=neighbor.get('state') if neighbor else None
                    status='PASS' if obs=='FULL' else 'FAIL'
                self.add('NET-OSPF-005',status,dev,'ospf.neighbors.'+rid+'.state','FULL',obs,
                         'OSPF Neighbor FULL' if status=='PASS' else 'OSPF Neighbor chua FULL hoac mat adjacency')
        ep=e.get('processes') or {}; ap=a.get('processes') or {}
        for pid, p in ep.items():
            cur=ap.get(pid)
            if cur is None:
                self.add('NET-OSPF-006','FAIL',dev,'ospf.processes.'+pid,p,None,'Thieu OSPF process')
                continue
            self.eq('NET-OSPF-006',dev,'ospf.processes.'+pid+'.networks',p.get('networks'),cur.get('networks'),desc='OSPF network statements')
            for field in ('passive_interface_default','non_passive_interfaces','passive_interfaces','default_information_originate'):
                self.eq('NET-OSPF-007',dev,'ospf.processes.'+pid+'.'+field,p.get(field),cur.get(field),desc='OSPF passive/originate policy')
        # OSPF route table is dynamic: record missing expected prefixes as WARNING,
        # not a hard failure when static routes may win over OSPF.
        expected_prefix={r['destination'] for r in e.get('routes') or [] if r.get('destination')}
        actual_prefix={r['destination'] for r in a.get('routes') or [] if r.get('destination')}
        for prefix in sorted(expected_prefix):
            st='PASS' if prefix in actual_prefix else 'WARNING'
            self.add('NET-OSPF-008',st,dev,'ospf.routes.'+prefix,'present',prefix if st=='PASS' else None,
                     'OSPF route da hoc' if st=='PASS' else 'Khong thay OSPF route; kiem tra static route thay the / convergence')

    def _hosts(self, e:dict, a:dict) -> None:
        eh=e.get('hosts') or {}; ah=a.get('hosts') or {}
        for hid, host in eh.items():
            name=str(host.get('name') or hid)
            actual=ah.get(hid)
            if actual is None:
                self.add('NET-NODE-001','INSUFFICIENT_DATA',name,'host','present',None,'Khong thu thap duoc host')
                continue
            self.add('NET-NODE-001','PASS',name,'host','present','present','Host ton tai')
            for fld, rid in [('ip','NET-IP-003'),('subnet','NET-IP-004'),('gateway','NET-IP-005')]:
                exp=host.get(fld); obs=actual.get(fld)
                if is_unspecified_ip(exp):
                    self.add('NET-IP-007','NEEDS_REVIEW',name,fld,exp,obs,
                             'Baseline host chua co gia tri '+fld+' hop le; can chot thiet ke')
                    continue
                if is_unspecified_ip(obs):
                    status='FAIL' if str(obs)=='0.0.0.0' else 'INSUFFICIENT_DATA'
                    self.add(rid,status,name,fld,exp,obs,
                             'Thiet bi chua duoc cau hinh '+fld if status=='FAIL' else 'Khong quan sat duoc '+fld)
                else:
                    self.eq(rid,name,fld,exp,obs,desc='Host '+fld)
            if str(actual.get('ip'))=='0.0.0.0':
                self.add('NET-IP-006','WARNING',name,'ip_configured','IPv4 assigned','0.0.0.0',
                         'Host dang chua duoc dat IPv4, mac du co the duoc xem la giong baseline snapshot')
            self._interfaces(name, host, actual)
            self._route_checks(name,host.get('static_routes') or [], actual.get('static_routes') or [],actual.get('collection_status'))

    def _duplicates(self, observed_model:dict) -> None:
        ips=defaultdict(set)
        for ident,n in observed_model['nodes'].items():
            if ident=='end_devices':
                for name,h in (n.get('hosts') or {}).items():
                    if not is_unspecified_ip(h.get('ip')): ips[str(h['ip'])].add(name)
            else:
                for i in (n.get('interfaces') or {}).values():
                    if not is_unspecified_ip(i.get('ip_address')):
                        ips[str(i['ip_address'])].add(ident)
                    for sub in (i.get('sub_interfaces') or {}).values():
                        if not is_unspecified_ip(sub.get('ip_address')):
                            ips[str(sub['ip_address'])].add(ident)
        for ip, devices in ips.items():
            if len(devices) > 1:
                self.add('NET-IP-008','FAIL',','.join(sorted(devices)),'duplicate_ip.'+ip,'unique',ip,
                         'Trung IP tren nhieu thiet bi: '+', '.join(sorted(devices)))

    def _validate_addresses(self, model:dict) -> None:
        """Syntax and local gateway validation from observed network model, never from MAC."""
        def test(dev:str, field:str, ip, mask, gateway=None):
            if is_unspecified_ip(ip):
                # VPC_IT = 0.0.0.0 is handled separately as baseline review / warning.
                return
            try:
                addr=ipaddress.IPv4Address(str(ip))
                if mask is None or is_unknown(mask):
                    self.add('NET-IP-009','INSUFFICIENT_DATA',dev,field+'.subnet', 'valid mask',mask,
                             'Co IPv4 nhung chua co subnet mask')
                    return
                net=ipaddress.IPv4Network(f'{addr}/{mask}',strict=False)
                self.add('NET-IP-009','PASS',dev,field+'.syntax','IPv4 and mask valid',f'{addr}/{net.prefixlen}',
                         'IPv4 va subnet mask hop le')
            except ValueError as exc:
                self.add('NET-IP-009','FAIL',dev,field+'.syntax','valid IPv4/mask',
                         {'ip':ip,'mask':mask},'IPv4 hoac subnet mask sai cu phap: '+str(exc))
                return
            if gateway is not None and not is_unspecified_ip(gateway):
                try:
                    g=ipaddress.IPv4Address(str(gateway))
                except ValueError:
                    self.add('NET-IP-010','FAIL',dev,field+'.gateway','valid gateway',gateway,'Gateway khong dung IPv4')
                    return
                ok=(g in net and g!=addr)
                self.add('NET-IP-010','PASS' if ok else 'FAIL',dev,field+'.gateway',str(net),str(g),
                         'Gateway nam trong LAN' if ok else 'Gateway khong thuoc LAN cua host (hoac trung IP host)')
        for ident, node in model['nodes'].items():
            if ident=='end_devices':
                for name,h in (node.get('hosts') or {}).items():
                    test(str(h.get('name') or name),'host',h.get('ip'),h.get('subnet'),h.get('gateway'))
                    for iface in (h.get('interfaces') or {}).values():
                        test(str(h.get('name') or name),'interfaces.'+str(iface.get('name')),iface.get('ip_address'),iface.get('subnet_mask'))
            else:
                for name,iface in (node.get('interfaces') or {}).items():
                    test(ident,'interfaces.'+name,iface.get('ip_address'),iface.get('subnet_mask'))
                    for vid,sub in (iface.get('sub_interfaces') or {}).items():
                        test(ident,'interfaces.'+name+'.sub_interfaces.'+vid,sub.get('ip_address'),sub.get('subnet_mask'))

    def _interface_health(self, baseline:dict, observed:dict) -> None:
        for ident,e in baseline['nodes'].items():
            a=observed['nodes'].get(ident)
            if a is None:continue
            if ident=='end_devices':
                pairs=[(k,h,(a.get('hosts') or {}).get(k)) for k,h in (e.get('hosts') or {}).items()]
            else:
                pairs=[(ident,e,a)]
            for label,expected,current in pairs:
                if current is None:continue
                for name,port in (expected.get('interfaces') or {}).items():
                    act=(current.get('interfaces') or {}).get(name)
                    if not act:continue
                    if port.get('protocol_status') in ('up','down'):
                        self.eq('NET-IF-003',label,'interfaces.'+name+'.protocol_status',
                                port['protocol_status'],act.get('protocol_status'),desc='Line protocol')
                    if port.get('status')=='up':
                        admin = act.get('admin_status')
                        status = 'FAIL' if admin == 'down' else 'PASS' if admin == 'up' else 'INSUFFICIENT_DATA'
                        self.add('NET-IF-004',status,label,'interfaces.'+name+'.admin_status',
                                 'not administratively down',admin,
                                 'Cong theo thiet ke dang bi shutdown' if status == 'FAIL' else
                                 'Cong khong bi shutdown' if status == 'PASS' else 'Chua xac nhan trang thai quan tri cong')

    def _ospf_consistency(self, observed:dict) -> None:
        ids={}; rid_to_dev={}; duplicate=set()
        for dev,n in observed['nodes'].items():
            ospf=n.get('ospf')
            if not isinstance(ospf,dict) or not ospf.get('configured') or ospf.get('collection_status') not in ('ok','partial'):
                continue
            rid=ospf.get('router_id')
            if rid and not is_unknown(rid):
                ids[dev]=str(rid)
                if rid in rid_to_dev:duplicate.add((rid_to_dev[rid],dev,str(rid)))
                rid_to_dev[rid]=dev
        for d1,d2,rid in sorted(duplicate):
            self.add('NET-OSPF-009','FAIL',d1+','+d2,'ospf.router_id','unique',rid,
                     'OSPF Router ID bi trung giua cac thiet bi')
        if not duplicate and ids:
            self.add('NET-OSPF-009','PASS','ospf-domain','ospf.router_id','unique','unique',
                     'OSPF Router ID cua cac node da thu thap khong trung nhau')
        verified=set()
        for dev,n in observed['nodes'].items():
            ospf=n.get('ospf')
            if not isinstance(ospf,dict) or ospf.get('collection_status') not in ('ok','partial') or not ospf.get('configured'):
                continue
            myid=ids.get(dev)
            if not myid:continue
            neighbors=ospf.get('neighbors') or {}
            for rid,nb in neighbors.items():
                other=rid_to_dev.get(rid)
                if not other or other==dev:continue
                pair=tuple(sorted((dev,other)))
                if pair in verified:continue
                verified.add(pair)
                other_ospf=(observed['nodes'][other].get('ospf') or {})
                reciprocal=(other_ospf.get('neighbors') or {}).get(myid)
                if other_ospf.get('collection_status')!='ok' or ospf.get('collection_status')!='ok':
                    result='INSUFFICIENT_DATA'
                else:
                    result='PASS' if nb.get('state')=='FULL' and reciprocal and reciprocal.get('state')=='FULL' else 'FAIL'
                self.add('NET-OSPF-010',result,dev+'<->'+other,'ospf.neighbors','FULL reciprocal',
                         {'from':nb.get('state'),'to':reciprocal.get('state') if reciprocal else None},
                         'OSPF adjacency FULL ca hai huong' if result=='PASS' else 'OSPF adjacency thieu hoac khong dong bo; xem lai 2 dau')
            if ospf.get('collection_status')!='ok':continue
            for ifname,info in (ospf.get('interfaces') or {}).items():
                if not isinstance(info.get('neighbors_full'),int):continue
                actual_count=sum(1 for nb in neighbors.values() if nb.get('interface')==ifname and nb.get('state')=='FULL')
                observed_full=info['neighbors_full']
                st='PASS' if actual_count==observed_full else 'WARNING'
                self.add('NET-OSPF-011',st,dev,'ospf.interfaces.'+ifname+'.neighbors_full',
                         observed_full,actual_count,
                         'OSPF neighbor counters dong bo' if st=='PASS' else 'Hai lenh OSPF khong dong bo; co the dang hoi tu hoac lay mau lech thoi diem')

    def _default_route_review(self, model:dict) -> None:
        def inspect(dev,n):
            networks=[]
            for port in (n.get('interfaces') or {}).values():
                ip=port.get('ip_address'); mask=port.get('subnet_mask')
                if not is_unspecified_ip(ip) and mask and not is_unknown(mask):
                    try:networks.append(ipaddress.IPv4Network(f'{ip}/{mask}',strict=False))
                    except ValueError:pass
                for child in (port.get('sub_interfaces') or {}).values():
                    ip=child.get('ip_address');mask=child.get('subnet_mask')
                    if not is_unspecified_ip(ip) and mask and not is_unknown(mask):
                        try:networks.append(ipaddress.IPv4Network(f'{ip}/{mask}',strict=False))
                        except ValueError:pass
            for route in n.get('static_routes') or []:
                if route.get('destination')!='0.0.0.0/0':continue
                hop=route.get('next_hop')
                try:
                    ip=ipaddress.IPv4Address(str(hop))
                except ValueError:continue
                if not networks:
                    self.add('NET-ROUTE-003','INSUFFICIENT_DATA',dev,'static_routes.0.0.0.0/0.next_hop',
                             'resolvable',hop,'Chua du IPv4 interface de xac minh next hop')
                    continue
                onlink=any(ip in subnet for subnet in networks)
                self.add('NET-ROUTE-003','PASS' if onlink else 'NEEDS_REVIEW',dev,
                         'static_routes.0.0.0.0/0.next_hop',
                         [str(x) for x in networks],str(ip),
                         'Default next hop thuoc mang ket noi' if onlink else
                         'Default next-hop khong thuoc subnet truc tiep; CAN KIEM TRA recursive route/baseline, chua ket luan FAIL')
        for dev,node in model['nodes'].items():
            if dev=='end_devices':
                for name,h in (node.get('hosts') or {}).items():inspect(str(h.get('name',name)),h)
            else:inspect(dev,node)

    def evaluate(self, baseline:Any, observed:Any, differences:list[dict], *, baseline_name:str,actual_name:str,
                 removed_end_devices=()) -> dict:
        self.checks=[]
        e=to_network_model(baseline); a=to_network_model(observed)
        if e is None or a is None:
            return self._report(differences,baseline_name,actual_name,False,
                                'Khong nhan dien duoc mang nodes/devices; chi co differences.json structural.')
        en=e['nodes']; an=a['nodes']
        for ident, node in en.items():
            current=an.get(ident)
            if current is None:
                self.add('NET-NODE-001','INSUFFICIENT_DATA',ident,'node','present',None,'Thieu node trong snapshot, khong ket luan node DOWN')
                continue
            if ident=='end_devices':
                self._hosts(node,current)
                continue
            self.add('NET-NODE-001','PASS',ident,'node','present','present','Node co trong snapshot')
            if node.get('status') in ('up','down'):
                self.eq('NET-NODE-003',ident,'status',node.get('status'),current.get('status'),desc='Trang thai node')
            col=current.get('collection_status')
            if col and col not in ('ok',):
                self.add('NET-COLL-001','INSUFFICIENT_DATA',ident,'collection_status','ok',col,
                         'Collector khong lay du cau hinh node')
            self._interfaces(ident,node,current)
            self._route_checks(ident,node.get('static_routes') or [],current.get('static_routes') or [],col)
            self._firewall(ident,node,current)
            self._ospf(ident,node.get('ospf'),current.get('ospf'))
        for ident in sorted(set(an)-set(en)):
            if ident != 'end_devices':
                self.add('NET-NODE-002','INFO',ident,'node',None,'present','Node moi chua co trong baseline')
        expected_hosts = en.get('end_devices', {}).get('hosts') or {}
        actual_hosts = an.get('end_devices', {}).get('hosts') or {}
        approved_names = set()
        def baseline_identity_match(item):
            host = item[1]
            expected = expected_hosts.get(node_id(host.get('name')))
            if expected:
                if expected.get('uid') and expected['uid'] == host.get('uid'):
                    return 0
                if observed_mac(expected) and observed_mac(expected) == observed_mac(host):
                    return 0
            return 1
        for hid, host in sorted(actual_hosts.items(), key=baseline_identity_match):
            name = str(host.get('name') or hid)
            canonical_name = node_id(name)
            expected = expected_hosts.get(canonical_name)
            uid, mac = host.get('uid'), observed_mac(host)
            identity = {'device_uid': uid, 'mac_address': mac,
                        'incident_key': 'NET-NODE-002:' + host_instance_key(host) + ':host'}
            # Preserve old name-only incident keys for offline snapshots that
            # contain neither a runtime UID nor a collected MAC.
            if not uid and not mac:
                identity['incident_key'] = f'NET-NODE-002:{name}:host'
            approved = expected is not None and canonical_name not in approved_names
            identity_basis = 'presence'
            if approved and expected.get('uid') and uid:
                approved = expected['uid'] == uid
                identity_basis = 'uid'
            elif approved and observed_mac(expected) and mac:
                approved = observed_mac(expected) == mac
                if not approved:
                    identity_basis = 'mac'
            actual_identity = {'presence': 'present', 'device_uid': uid, 'mac_address': mac}
            if identity_basis == 'mac':
                actual_identity['identity_basis'] = 'mac'
            if host.get('observation_episode'):
                actual_identity['observation_episode'] = host['observation_episode']
            if not approved:
                self.add('NET-NODE-002', 'WARNING', name, 'host', 'approved end device in baseline',
                         actual_identity, 'Phát hiện end device lạ — chưa có trong baseline' if expected is None else
                         'Phát hiện end device lạ — trùng tên nhưng khác định danh baseline',
                         'Xác minh thiết bị và quyền kết nối; chỉ cập nhật baseline sau khi được chấp thuận.', **identity)
            else:
                approved_names.add(canonical_name)
                self.add('NET-NODE-002', 'PASS', name, 'host', 'approved end device in baseline',
                         actual_identity, 'End device đã có trong baseline', **identity)
                if identity_basis == 'uid' and observed_mac(expected) and mac and observed_mac(expected) != mac:
                    self.add('NET-NODE-002', 'NEEDS_REVIEW', name, 'host.mac_address', observed_mac(expected), mac,
                        'UID đã có trong baseline nhưng MAC thay đổi; cần xác minh thay đổi định danh.', device_uid=uid)
        # Supplied only by live monitoring after confirmed inventory removal.
        for removed in removed_end_devices:
            if isinstance(removed, dict):
                self.add('NET-NODE-002', 'PASS', removed['device'], 'host', 'absent',
                         {'presence': 'absent', 'device_uid': removed.get('device_uid'), 'mac_address': removed.get('mac_address')},
                         removed.get('resolution_message') or 'End device lạ đã được gỡ khỏi topology EVE',
                         incident_key=removed['incident_key'], device_uid=removed.get('device_uid'), mac_address=removed.get('mac_address'))
            elif node_id(removed) not in actual_hosts:
                self.add('NET-NODE-002', 'PASS', removed, 'host', 'absent', 'absent',
                         'End device lạ đã được gỡ khỏi topology EVE')
        self._vpc_gateway_checks(a)
        self._duplicates(a)
        self._validate_addresses(a)
        self._interface_health(e,a)
        self._ospf_consistency(a)
        self._default_route_review(e)
        return self._report(differences,baseline_name,actual_name,True,None,observed)

    def _report(self,differences,baseline_name,actual_name,supported,note,observed=None):
        counts=Counter(x['status'] for x in self.checks)
        sev=Counter(x['severity'] for x in self.checks if x['status'] in ('FAIL','WARNING'))
        summary={'total_checks':len(self.checks),'pass':counts['PASS'], 'fail':counts['FAIL'],
                 'warning':counts['WARNING'], 'insufficient_data':counts['INSUFFICIENT_DATA'],
                 'needs_review':counts['NEEDS_REVIEW'],'info':counts['INFO'],
                 'structural_differences':len(differences),'network_schema_recognized':supported,
                 'active_rule_definitions':len(self.defs),'catalog_rule_specifications':self.catalog_count,'severity_counts':dict(sev)}
        meta=observed.get('metadata',{}) if isinstance(observed,dict) else {}
        return {'schema':'nettopoai.findings.v1',
                'generated_at_utc':datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'baseline_file':baseline_name,'actual_file':actual_name,
                'actual_collected_at_utc':meta.get('collected_at_utc'),
                'overall_status': 'ALERT' if counts['FAIL'] else 'WARNING' if counts['WARNING'] else 'INCOMPLETE' if counts['INSUFFICIENT_DATA'] or counts['NEEDS_REVIEW'] else 'OK',
                'summary':summary,
                'findings':[c for c in self.checks if c['status'] in ('FAIL','WARNING')],
                'insufficient_data':[c for c in self.checks if c['status']=='INSUFFICIENT_DATA'],
                'needs_review':[c for c in self.checks if c['status']=='NEEDS_REVIEW'],
                'checks':self.checks,
                'notes':[note] if note else [
                    'Khong so sanh MAC; khong ket luan DOWN khi collector khong du du lieu.',
                    'Baseline JSON do nguoi dung cung cap; gia tri 0.0.0.0 can xem lai, KHONG tu sua.',
                    'OSPF neighbor can FULL khi baseline yeu cau; bo qua DR/BDR va dead time.',
                    'Danh muc 2000 rule la knowledge base / kich ban; chi rules/rules.json co Python evaluator moi thuc thi.',
                    'Khong co tu dong thay doi cau hinh; chi rule duoc lap trinh moi thuc thi.',
                ]}
