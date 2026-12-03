"""Merge interface evidence without reviving flags from an older observation."""
import copy


class CollectionDeferred(Exception):
    """Yield a configuration slot at a command boundary to more urgent work."""

PORT_STATE_FIELDS = ('status', 'admin_status', 'oper_status', 'protocol_status', 'shutdown', 'raw_status')


def merge_port(previous, fresh, *, complete=False):
    # A full collection replaces configuration too (removed IP/VLAN/settings
    # must stay removed). A runtime-only update can retain saved configuration,
    # but missing observation fields must never inherit an old DOWN/shutdown.
    merged = {} if complete else copy.deepcopy(previous)
    for field in PORT_STATE_FIELDS:
        merged.pop(field, None)
    merged.update(copy.deepcopy(fresh))
    return merged


def apply_port_evidence(port, observed, details, *, config_stale, power):
    """Apply identical precedence to physical, nested and standalone subports."""
    if details:
        for field in ('admin_status', 'oper_status', 'protocol_status'):
            port[field] = details.get(field, 'unknown')
        admin = details.get('admin_status')
        if admin in ('up', 'down'):
            port['shutdown'] = admin == 'down'
        else:
            port.pop('shutdown', None)
    elif observed == 'up':
        port.update(admin_status='up', shutdown=False)
    elif config_stale or power != 'up':
        port['admin_status'] = 'unknown'
        port.pop('shutdown', None)
        port['protocol_status'] = 'unknown'
