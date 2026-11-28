"""Offline retry-token reservations and fixed rolling budget epochs.

A business chooses a budget contract per service:

``isolated`` (contract B, the default)
    A dispatched attempt consumes only the capacity of the epoch in which it
    was dispatched.  A result that arrives from an older epoch settles that
    old epoch; it neither refunds, surcharges, nor queues anything in the
    current epoch.

``carryover`` (contract A)
    Authorization covers the worst-case cost of every unsettled attempt from
    an older epoch.  Each such attempt holds its *original reservation*
    against the current epoch.  A shared attempt is counted exactly once.
    When an exact result arrives only that attempt's temporary holds are
    released; its actual spend is charged to its source epoch.  Unused
    capacity of the source epoch is never moved into the current epoch.

Tables intentionally stay per-attempt auditable: ``retry_reservations``
records the real dispatch and original reservation, ``retry_temp_holds``
records and releases cross-epoch temporary occupancy, and
``retry_attempts.spent`` records the actual settlement.
"""
from .store import one

ISOLATED = 'isolated'
CARRYOVER = 'carryover'
CONTRACTS = (ISOLATED, CARRYOVER)
DEFAULT_CONTRACT = ISOLATED

SCHEMA = """
CREATE TABLE IF NOT EXISTS retry_epochs (
    name TEXT PRIMARY KEY, service TEXT NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL,
    capacity INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS retry_contracts (
    service TEXT PRIMARY KEY, contract TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retry_reservations (
    id TEXT PRIMARY KEY, epoch TEXT NOT NULL, at INTEGER NOT NULL, units INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS retry_temp_holds (
    attempt TEXT NOT NULL, holder_epoch TEXT NOT NULL, service TEXT NOT NULL,
    units INTEGER NOT NULL, released_at INTEGER,
    PRIMARY KEY (attempt, holder_epoch)
);
"""


def contract_for(db, service):
    """Return the selected contract, defaulting legacy databases to isolated."""
    row = one(db, 'SELECT contract FROM retry_contracts WHERE service=?', (service,))
    return row['contract'] if row else DEFAULT_CONTRACT


def current(db, service, at):
    return one(db, 'SELECT * FROM retry_epochs WHERE service=? AND start<=? AND stop>?', (service, at, at))


def source_usage(db, epoch_name):
    """Capacity used inside one source epoch.

    Pending attempts still hold their original reservation; completed attempts
    consume their exact actual spend.  Overlapping the two would double-count
    an attempt that has already received a result.
    """
    settled = one(db, "SELECT COALESCE(SUM(a.spent),0) AS n FROM retry_attempts a "
                      "JOIN retry_reservations r ON r.id=a.id "
                      "WHERE r.epoch=? AND a.state='completed'", (epoch_name,))['n']
    reserved = one(db, "SELECT COALESCE(SUM(r.units),0) AS n FROM retry_attempts a "
                       "JOIN retry_reservations r ON r.id=a.id "
                       "WHERE r.epoch=? AND a.state='pending'", (epoch_name,))['n']
    return {'settled': settled, 'reserved': reserved}


def carried_usage(db, epoch_name, service):
    """Active temporary occupancy imposed on an epoch by older pending attempts."""
    return one(db, "SELECT COALESCE(SUM(h.units),0) AS n FROM retry_temp_holds h "
                   "JOIN retry_attempts a ON a.id=h.attempt "
                   "WHERE h.holder_epoch=? AND h.released_at IS NULL "
                   "AND h.service=? AND a.state='pending'", (epoch_name, service))['n']


def materialize_holds(db, epoch, service):
    """Record a hold for every pending attempt from an earlier window.

    Holds are keyed by (attempt, holder_epoch), so evaluating the same current
    window many times can never accumulate the same attempt twice.  Denied
    dispatches still leave these holds behind: they show what constrained the
    decision, and a later dispatch must re-check against them.
    """
    created = []
    for row in db.execute(
            "SELECT a.id, r.units FROM retry_attempts a "
            "JOIN retry_reservations r ON r.id=a.id "
            "JOIN retry_epochs se ON se.name=r.epoch "
            "WHERE a.service=? AND a.state='pending' AND se.start<? "
            "ORDER BY a.started, a.id",
            (service, epoch['start'])):
        exists = one(db, 'SELECT 1 FROM retry_temp_holds WHERE attempt=? AND holder_epoch=?',
                     (row['id'], epoch['name']))
        if exists:
            continue
        db.execute('INSERT INTO retry_temp_holds(attempt,holder_epoch,service,units,released_at) '
                   'VALUES (?,?,?,?,NULL)', (row['id'], epoch['name'], service, row['units']))
        created.append({'attempt': row['id'], 'epoch': epoch['name'], 'units': row['units']})
    return created


def release_holds(db, attempt_id, at):
    """Release only this attempt's still-active temporary holds."""
    released = [{'epoch': r['holder_epoch'], 'units': r['units'], 'at': at}
                for r in db.execute('SELECT holder_epoch, units FROM retry_temp_holds '
                                    'WHERE attempt=? AND released_at IS NULL '
                                    'ORDER BY holder_epoch', (attempt_id,))]
    db.execute('UPDATE retry_temp_holds SET released_at=? WHERE attempt=? AND released_at IS NULL',
               (at, attempt_id))
    return released


def epoch_budget(db, epoch, contract):
    """Budget snapshot for ``epoch`` before a new request is considered."""
    usage = source_usage(db, epoch['name'])
    carried = carried_usage(db, epoch['name'], epoch['service']) if contract == CARRYOVER else 0
    raw = epoch['capacity'] - usage['settled'] - usage['reserved'] - carried
    return {'contract': contract, 'epoch': epoch['name'], 'capacity': epoch['capacity'],
            'settled': usage['settled'], 'reserved': usage['reserved'],
            'carried': carried, 'available': max(0, raw)}


def budget_at(db, service, at):
    """Resolve the epoch at ``at``, materialize its holds, and return the budget."""
    epoch = current(db, service, at)
    if not epoch:
        return None
    contract = contract_for(db, service)
    if contract == CARRYOVER:
        materialize_holds(db, epoch, service)
    return epoch_budget(db, epoch, contract)


def _policy(db, x):
    service = x.get('service')
    contract = x.get('contract')
    if not service or contract not in CONTRACTS:
        return {'decision': 'policy_denied'}
    existing = one(db, 'SELECT contract FROM retry_contracts WHERE service=?', (service,))
    if existing:
        return {'decision': 'policy_confirmed' if existing['contract'] == contract else 'policy_denied'}
    db.execute('INSERT INTO retry_contracts VALUES (?,?)', (service, contract))
    return {'decision': 'policy_set'}


def _epoch(db, x):
    if (x['start'] >= x['stop'] or x['capacity'] <= 0 or one(db, 'SELECT 1 FROM retry_epochs '
            'WHERE name=? OR (service=? AND start<? AND stop>?)', (x['id'], x['service'], x['stop'], x['start']))):
        return {'decision': 'epoch_denied'}
    # A window's optional contract is recorded only when the service has no
    # policy yet; it can never silently overwrite a business choice.
    if x.get('contract') is not None:
        if x['contract'] not in CONTRACTS:
            return {'decision': 'epoch_denied'}
        existing = one(db, 'SELECT contract FROM retry_contracts WHERE service=?', (x['service'],))
        if existing and existing['contract'] != x['contract']:
            return {'decision': 'epoch_denied'}
        if not existing:
            db.execute('INSERT INTO retry_contracts VALUES (?,?)', (x['service'], x['contract']))
    db.execute('INSERT INTO retry_epochs VALUES (?,?,?,?,?)',
               (x['id'], x['service'], x['start'], x['stop'], x['capacity']))
    return {'decision': 'epoch_available'}


def handle(db, x):
    if x['op'] == 'policy':
        return _policy(db, x)
    if x['op'] == 'epoch':
        return _epoch(db, x)
    return {'decision': 'unknown_operation'}
