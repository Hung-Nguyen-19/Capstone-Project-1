"""Collect a fresh, reviewed-later baseline candidate; never overwrite baseline."""
import argparse
import copy
import ipaddress
import sys
from pathlib import Path
import urllib.error
import urllib.request

from .diagnostics import create_diagnostics, close_diagnostics
from .live_eve import EveAdapter
from .live_monitor import atomic, manual_document, read_json, utc
from comparator.normalizer import observed_mac

ROOT = Path(__file__).resolve().parents[1]


def topology_signature(inventory):
    return sorted((uid, d['name'], sorted((p.get('name'), str(p.get('network_id')),
        str(p.get('connected_to'))) for p in d.get('interfaces', []))) for uid, d in inventory.items())


def capture(root=ROOT, *, expected_nodes=18, output=None, adapter=None):
    root = Path(root)
    output = Path(output) if output else root/'json/baseline_candidate.json'
    if not output.is_absolute():
        output = root/output
    protected = {p.resolve() for p in [root/'json/baseline.json', root/'json/Auto_Collect.json',
                                      *list((root/'json').glob('live_*'))]}
    if output.resolve() in protected:
        raise ValueError('Chỉ ghi candidate riêng; không ghi đè baseline hoặc dữ liệu live.')
    if expected_nodes < 1:
        raise ValueError('expected_nodes phải lớn hơn 0')
    diagnostics = create_diagnostics(root)
    own_adapter = adapter is None
    adapter = adapter if adapter is not None else EveAdapter(read_json(root/'monitoring/live_settings.json'), diagnostics=diagnostics)
    started = utc()
    try:
        inventory = adapter.inventory()
        if len(inventory) != expected_nodes:
            raise ValueError(f'Cần đúng {expected_nodes} thiết bị đã được chấp thuận; hiện có {len(inventory)}.')
        powers = adapter.powers()
        if set(powers) != set(inventory) or any(powers.get(uid) != 'up' for uid in inventory):
            raise ValueError('Tất cả thiết bị phải đang UP và inventory phải đầy đủ trước khi thu baseline.')
        rows = []
        for uid, device in inventory.items():
            try:
                config = adapter.collect_config(copy.deepcopy(device))
            except Exception as exc:
                raise RuntimeError(f"Không thu đủ cấu hình {device['name']} ({type(exc).__name__}); baseline cũ không thay đổi.") from exc
            if config.get('collection_status', 'ok') != 'ok':
                raise ValueError(f"{device['name']}: cấu hình chưa đầy đủ; không chấp nhận candidate.")
            if any((p.get('connected_to') or p.get('peers') or p.get('network_id')) and
                   (p.get('status') == 'down' or p.get('admin_status') == 'down' or p.get('shutdown') is True)
                   for p in config.get('interfaces', [])):
                raise ValueError(f"{device['name']}: có cổng đang kết nối nhưng DOWN; khôi phục trước khi lấy baseline.")
            if device.get('type') == 'host':
                if not observed_mac(config) or not (config.get('ip') or config.get('ip_address') or config.get('ip_addresses')):
                    raise ValueError(f"{device['name']}: chưa thu được IP/MAC mới đầy đủ.")
                primary_ip = config.get('ip') or config.get('ip_address')
                if primary_ip and ipaddress.IPv4Address(primary_ip).is_unspecified:
                    raise ValueError(f"{device['name']}: chưa được gán IPv4 hợp lệ.")
                probe = config.get('gateway_probe')
                if isinstance(probe, dict) and probe.get('status') != 'reachable':
                    raise ValueError(f"{device['name']}: gateway chưa được xác nhận hoạt động; khôi phục cấu hình trước.")
            elif device.get('interfaces') and not config.get('interfaces'):
                raise ValueError(f"{device['name']}: thiếu dữ liệu interface.")
            row = {**config, 'id': device['id'], 'name': device['name'], 'type': device['type'],
                   'uid': uid, 'observation_uid': uid, 'status': 'up', 'config_updated_at': utc()}
            rows.append(row)
        final_inventory = adapter.inventory()
        final_powers = adapter.powers()
        if topology_signature(final_inventory) != topology_signature(inventory) or set(final_powers) != set(inventory) or \
                any(final_powers.get(uid) != 'up' for uid in inventory):
            raise ValueError('Topology hoặc power thay đổi trong lúc thu; chưa lưu candidate, hãy thu lại khi ổn định.')
        document = manual_document(rows)
        document['metadata'].update(source='fresh_baseline_candidate', collection_started_at_utc=started,
            collected_at_utc=utc(), expected_device_count=expected_nodes,
            note='Fresh CLI/SSH only; UID retained. Review before promoting to baseline.json.')
        atomic(output, document)
        return output
    finally:
        if own_adapter:
            adapter.close()
        close_diagnostics(diagnostics)


def require_dashboard_stopped(url='http://127.0.0.1:8501/api/live'):
    try:
        with urllib.request.urlopen(url, timeout=1):
            pass
    except urllib.error.HTTPError:
        raise RuntimeError('Hãy dừng app.py trước để tránh hai phiên EVE/console cùng hoạt động.') from None
    except (urllib.error.URLError, TimeoutError, OSError):
        return
    raise RuntimeError('Hãy dừng app.py trước để tránh hai phiên EVE/console cùng hoạt động.')


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expected-nodes', type=int, default=18)
    parser.add_argument('--output', default='json/baseline_candidate.json')
    parser.add_argument('--dashboard-url', default='http://127.0.0.1:8501/api/live')
    args = parser.parse_args()
    try:
        require_dashboard_stopped(args.dashboard_url)
        path = capture(expected_nodes=args.expected_nodes, output=args.output)
    except (ValueError, RuntimeError) as exc:
        parser.exit(1, str(exc) + '\n')
    except Exception as exc:
        parser.exit(1, 'Không thể thu candidate (' + type(exc).__name__ + '); baseline cũ không thay đổi.\n')
    print('Đã tạo ' + str(path) + '. Kiểm tra nội dung trước khi thay baseline.json.')


if __name__ == '__main__':
    main()
