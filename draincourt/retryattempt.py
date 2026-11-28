"""Issue simulated backend attempts under the service's retry budget contract.

Only a dispatch that actually happened consumes budget.  Its original
reservation belongs to the source epoch forever; a late ``result`` settles the
actual spend against that same source epoch.  Under the ``carryover`` contract
an unsettled older attempt also occupies its original reservation in each new
epoch until its own exact result arrives; that temporary occupancy lives in
``retry_temp_holds`` and is never confused with real spend.
"""
from .retrybudget import budget_at, current, release_holds
from .store import one


SCHEMA = """
CREATE TABLE IF NOT EXISTS retry_attempts (
    id TEXT PRIMARY KEY, parent TEXT NOT NULL, service TEXT NOT NULL, started INTEGER NOT NULL,
    state TEXT NOT NULL, observed INTEGER, spent INTEGER
);
"""


def _dispatch(db, x):
    epoch = current(db, x['service'], x['at'])
    if (not epoch or one(db, 'SELECT 1 FROM retry_attempts WHERE id=?', (x['id'],))
            or not isinstance(x['units'], int) or isinstance(x['units'], bool) or x['units'] < 1):
        return {'decision': 'dispatch_denied'}
    budget = budget_at(db, x['service'], x['at'])
    if x['units'] > budget['available']:
        return {'decision': 'retry_budget_exhausted',
                'budget': dict(budget, requested=x['units'], remaining=budget['available'])}
    db.execute('INSERT INTO retry_reservations VALUES (?,?,?,?)',
               (x['id'], epoch['name'], x['at'], x['units']))
    db.execute('INSERT INTO retry_attempts VALUES (?,?,?,?,?,NULL,NULL)',
               (x['id'], x['parent'], x['service'], x['at'], 'pending'))
    return {'decision': 'retry_dispatched',
            'budget': dict(budget, requested=x['units'], remaining=budget['available'] - x['units'])}


def _result(db, x):
    attempt = one(db, 'SELECT * FROM retry_attempts WHERE id=?', (x['attempt'],))
    reservation = one(db, 'SELECT * FROM retry_reservations WHERE id=?', (x['attempt'],))
    spent = x.get('spent')
    if (not attempt or not reservation or attempt['service'] != x['service']
            or attempt['state'] != 'pending' or x['at'] < attempt['started']
            or not isinstance(spent, int) or isinstance(spent, bool)
            or not 0 <= spent <= reservation['units']):
        return {'decision': 'result_denied'}
    db.execute("UPDATE retry_attempts SET state='completed', observed=?, spent=? WHERE id=?",
               (x['at'], spent, attempt['id']))
    released = release_holds(db, attempt['id'], x['at'])
    epoch = current(db, x['service'], attempt['started'])
    return {'decision': 'result_recorded',
            'settled': {'attempt': attempt['id'], 'source_epoch': reservation['epoch'],
                        'reserved': reservation['units'], 'spent': spent,
                        'epoch': epoch['name'] if epoch else None},
            'released': released}


def _timeout(db, x):
    """Record a timeout observation without pretending the cost is known.

    A timed-out logical request, or another attempt of the same request
    finishing, carries no evidence of this attempt's actual spend.  It must
    therefore leave the attempt pending and its temporary occupancy intact.
    """
    attempt = one(db, 'SELECT * FROM retry_attempts WHERE id=?', (x['attempt'],))
    if (not attempt or attempt['service'] != x['service']
            or attempt['state'] != 'pending' or x['at'] < attempt['started']):
        return {'decision': 'timeout_denied'}
    return {'decision': 'timeout_noted',
            'attempt': attempt['id'], 'state': 'pending', 'at': x['at']}


def handle(db, x):
    if x['op'] == 'dispatch':
        return _dispatch(db, x)
    if x['op'] == 'result':
        return _result(db, x)
    if x['op'] == 'timeout':
        return _timeout(db, x)
    if x['op'] == 'budget':
        budget = budget_at(db, x['service'], x['at'])
        return {'decision': 'budget_available', 'budget': budget} if budget else {'decision': 'epoch_unknown'}
    return {'decision': 'unknown_operation'}
