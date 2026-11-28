"""Offline allocation inventory for historical pod network addresses."""
from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS address_leases (
    id TEXT PRIMARY KEY, node TEXT NOT NULL, address TEXT NOT NULL, owner TEXT NOT NULL,
    pod TEXT NOT NULL, start INTEGER NOT NULL, released INTEGER
);
"""


def handle(db, x):
    if x['op'] == 'allocate':
        if (one(db, 'SELECT id FROM address_leases WHERE id=?', (x['id'],))
                or one(db, 'SELECT id FROM address_leases WHERE node=? AND address=? AND '
                           '(released IS NULL OR released>?)', (x['node'], x['address'], x['at']))):
            return {'decision': 'allocation_denied'}
        db.execute('INSERT INTO address_leases VALUES (?,?,?,?,?,?,NULL)',
                   (x['id'], x['node'], x['address'], x['owner'], x['pod'], x['at']))
        return {'decision': 'address_allocated'}
    if x['op'] == 'release':
        lease = one(db, 'SELECT * FROM address_leases WHERE id=?', (x['lease'],))
        if not lease or lease['released'] is not None or x['owner'] != lease['owner'] or x['at'] < lease['start']:
            return {'decision': 'lease_release_denied'}
        db.execute('UPDATE address_leases SET released=? WHERE id=?', (x['at'], x['lease']))
        return {'decision': 'address_released'}
    return {'decision': 'unknown_operation'}


def lease_intervals(db, node, address):
    """Recorded leases for one node/address as half-open [start, released) intervals.

    A NULL released means the lease is still open. Leases on one node/address never
    overlap, because allocation is denied while an earlier lease is still active.
    """
    return rows(db, 'SELECT * FROM address_leases WHERE node=? AND address=? ORDER BY start, id',
                (node, address))


def covers(lease, start, end):
    """True when the half-open lease interval contains the whole sampled [start, end)."""
    return lease['start'] <= start and (lease['released'] is None or end <= lease['released'])


def overlaps(lease, start, end):
    """True when the half-open lease interval shares at least one instant with [start, end)."""
    return lease['start'] < end and (lease['released'] is None or start < lease['released'])
