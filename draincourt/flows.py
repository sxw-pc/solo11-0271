"""Recorded packet-batch observations from local synthetic flow samplers."""
from .store import one, rows
from .addresses import covers, lease_intervals, overlaps

SCHEMA = """
CREATE TABLE IF NOT EXISTS flow_batches (
    id TEXT PRIMARY KEY, node TEXT NOT NULL, address TEXT NOT NULL, phase TEXT NOT NULL,
    start INTEGER NOT NULL, end INTEGER NOT NULL, bytes INTEGER NOT NULL, token TEXT
);
"""

PRE = 'pre-translation'
POST = 'post-translation'

CONTRACTS = ('interface', 'origin')

# Confirmed and pending amounts in one report always share this single business
# counting unit; translation copies are listed as evidence but never counted twice.
BUSINESS_UNITS = {
    'interface': 'interface_observation_bytes',
    'origin': 'origin_business_bytes',
}

CONTRACT_BASIS = {
    'interface': 'interface payload audit: every sampled observation point is real load borne by '
                 'the interface; cross-interface merge is not authorized, so each view is counted '
                 'under the lease active over its own sampled interval',
    'origin': 'customer origin settlement: proven translation correlations merge a pre/post pair '
              'into one business unit attributed by the pre-translation origin lease; '
              'translation-side arrival across address reuse cannot move that attribution',
}


def handle(db, x):
    if x['op'] != 'observe':
        return {'decision': 'unknown_operation'}
    if (x['phase'] not in (PRE, POST) or not x['start'] < x['end']
            or x['bytes'] < 0 or one(db, 'SELECT id FROM flow_batches WHERE id=?', (x['id'],))):
        return {'decision': 'flow_denied'}
    db.execute('INSERT INTO flow_batches VALUES (?,?,?,?,?,?,?,?)',
               (x['id'], x['node'], x['address'], x['phase'], x['start'], x['end'], x['bytes'], x.get('token')))
    return {'decision': 'flow_recorded', 'bytes': x['bytes']}


def _interval_text(start, end):
    return '[%s,%s)' % (start, 'open' if end is None else end)


def _lease_text(lease):
    return 'lease %s owned by %s over %s' % (
        lease['id'], lease['owner'], _interval_text(lease['start'], lease['released']))


def _lease_analysis(db, batch):
    """Split recorded leases for the batch's node/address into covering and overlapping."""
    leases = lease_intervals(db, batch['node'], batch['address'])
    overlapping = [lease for lease in leases if overlaps(lease, batch['start'], batch['end'])]
    covering = [lease for lease in overlapping if covers(lease, batch['start'], batch['end'])]
    teams = sorted({lease['owner'] for lease in overlapping})
    return (covering[0] if len(covering) == 1 else None), overlapping, teams


def _lease_outcome(db, batch):
    """Attribute one raw batch to the lease holding its address for the whole sample.

    Leases are half-open intervals and a batch carries only a byte total over its
    sampled interval, so a batch is confirmed only when one lease interval contains
    the whole sample. A batch that straddles a lease change cannot be split by
    uniform rate, batch end time or current lease: the whole batch stays pending and
    every overlapping lease owner is listed as a possible team.
    """
    lease, overlapping, teams = _lease_analysis(db, batch)
    if lease is not None:
        return {'status': 'confirmed', 'team': lease['owner'], 'possible_teams': teams,
                'basis': 'sampled %s lies within %s' % (
                    _interval_text(batch['start'], batch['end']), _lease_text(lease))}
    if overlapping:
        basis = ('sampled %s is not contained in any single lease; it overlaps %s; with only a '
                 'byte total and no packet-level evidence the whole batch stays pending'
                 % (_interval_text(batch['start'], batch['end']),
                    '; '.join(_lease_text(l) for l in overlapping)))
    else:
        basis = ('sampled %s overlaps no recorded lease on node %s address %s'
                 % (_interval_text(batch['start'], batch['end']), batch['node'], batch['address']))
    return {'status': 'pending', 'possible_teams': teams, 'basis': basis}


def _entry(batch, disposition, status, team, counted, pending, teams, basis, copy_of=None, merged=()):
    return {
        'id': batch['id'], 'node': batch['node'], 'address': batch['address'],
        'phase': batch['phase'], 'interval': [batch['start'], batch['end']],
        'bytes': batch['bytes'], 'token': batch['token'],
        'disposition': disposition, 'status': status, 'team': team,
        'counted_bytes': counted, 'pending_bytes': pending, 'possible_teams': teams,
        'copy_of': copy_of, 'merged_copies': list(merged), 'basis': basis,
    }


def _attribute_interface(db, batches):
    """Contract 甲: each observation point is real interface load, counted on its own lease."""
    entries = []
    for batch in batches:
        outcome = _lease_outcome(db, batch)
        if outcome['status'] == 'confirmed':
            entries.append(_entry(batch, 'metering_original', 'confirmed', outcome['team'],
                                  batch['bytes'], 0, outcome['possible_teams'], outcome['basis']))
        else:
            entries.append(_entry(batch, 'unattributable', 'pending', None, 0, batch['bytes'],
                                  outcome['possible_teams'], outcome['basis']))
    return entries


def _translation_pairs(batches):
    """Match pre/post views of one real batch through authorized translation tokens.

    A match is confirmed only when a pre-translation and a post-translation batch
    share node, token and byte count and the pairing is unique on both sides. A
    missing side, duplicate candidates or conflicting byte counts never merge
    batches and never erase bytes; every unmatched batch keeps an explanation.
    """
    groups = {}
    for batch in batches:
        if batch['token'] is not None:
            groups.setdefault((batch['node'], batch['token']), []).append(batch)
    partner, reason = {}, {}
    for (node, token), members in sorted(groups.items()):
        pres = [b for b in members if b['phase'] == PRE]
        posts = [b for b in members if b['phase'] == POST]
        for pre in pres:
            candidates = [q for q in posts if q['bytes'] == pre['bytes']]
            if len(candidates) == 1 and sum(1 for r in pres if r['bytes'] == pre['bytes']) == 1:
                partner[pre['id']] = candidates[0]['id']
                partner[candidates[0]['id']] = pre['id']
        for pre in pres:
            if pre['id'] in partner:
                continue
            if not posts:
                reason[pre['id']] = ('no post-translation observation carries token %s on node %s'
                                     % (token, node))
            elif not any(q['bytes'] == pre['bytes'] for q in posts):
                reason[pre['id']] = ('no equal-byte post-translation counterpart for token %s on '
                                     'node %s' % (token, node))
            else:
                reason[pre['id']] = ('token %s on node %s cannot be paired uniquely with a single '
                                     'post-translation observation; correlation is not unique'
                                     % (token, node))
        for post in posts:
            if post['id'] in partner:
                continue
            if not pres:
                reason[post['id']] = ('no pre-translation observation carries token %s on node %s'
                                      % (token, node))
            elif not any(p['bytes'] == post['bytes'] for p in pres):
                reason[post['id']] = ('no equal-byte pre-translation counterpart for token %s on '
                                      'node %s' % (token, node))
            else:
                reason[post['id']] = ('token %s on node %s cannot be paired uniquely with a single '
                                      'pre-translation observation; correlation is not unique'
                                      % (token, node))
    return partner, reason


def _attribute_origin(db, batches):
    """Contract 乙: proven pre/post pairs settle once, at the pre-translation origin lease."""
    partner, reason = _translation_pairs(batches)
    entries = []
    for batch in batches:
        outcome = _lease_outcome(db, batch)
        if batch['phase'] == POST and batch['id'] in partner:
            original = partner[batch['id']]
            entries.append(_entry(
                batch, 'translation_copy', 'merged_copy', None, 0, 0, [],
                'same real batch as pre-translation original %s: unique token %s match on node %s '
                'with equal %d bytes; kept as separately listed copy evidence and counted 0 so the '
                'business unit is settled exactly once'
                % (original, batch['token'], batch['node'], batch['bytes']),
                copy_of=original))
        elif batch['phase'] == PRE:
            merged = [partner[batch['id']]] if batch['id'] in partner else []
            basis = outcome['basis']
            if merged:
                basis += ('; post-translation copy %s is merged into this unit by the unique token '
                          '%s match; translation-side arrival across address reuse cannot move the '
                          'attribution' % (merged[0], batch['token']))
            elif batch['token'] is not None:
                basis += '; %s; bytes stay counted at the origin lease' % reason[batch['id']]
            if outcome['status'] == 'confirmed':
                entries.append(_entry(batch, 'metering_original', 'confirmed', outcome['team'],
                                      batch['bytes'], 0, outcome['possible_teams'], basis,
                                      merged=merged))
            else:
                entries.append(_entry(batch, 'unattributable', 'pending', None, 0, batch['bytes'],
                                      outcome['possible_teams'], basis, merged=merged))
        else:
            if batch['token'] is None:
                why = 'no translation token; cannot be correlated to a pre-translation origin'
            else:
                why = reason[batch['id']]
            basis = ('%s; origin cannot be proven from the translation-side view, so the batch is '
                     'neither merged nor attributed to the translation-side lease; %s'
                     % (why, outcome['basis']))
            entries.append(_entry(batch, 'unattributable', 'pending', None, 0, batch['bytes'],
                                  outcome['possible_teams'], basis))
    return entries


def _summarize(entries):
    confirmed = {}
    for entry in entries:
        if entry['status'] == 'confirmed':
            confirmed[entry['team']] = confirmed.get(entry['team'], 0) + entry['counted_bytes']
    return {
        'confirmed_bytes': confirmed,
        'confirmed_total': sum(confirmed.values()),
        'pending_bytes': sum(entry['pending_bytes'] for entry in entries),
        'translation_copy_bytes': sum(entry['bytes'] for entry in entries
                                      if entry['disposition'] == 'translation_copy'),
        'observed_bytes': sum(entry['bytes'] for entry in entries),
    }


def attribute(db, contract, start=None, end=None):
    """Attribute recorded flow batches to lease owners under one settlement contract.

    Pure read-only report over the recorded observations: the same inputs and the
    same contract always replay to the same attribution, historical lease intervals
    decide ownership, and no current lease ever rewrites an original observation.
    Only batches overlapping the selected half-open statistical range are traced.
    """
    if contract not in CONTRACTS:
        raise ValueError('unknown contract %r' % (contract,))
    batches = rows(db, 'SELECT * FROM flow_batches ORDER BY start, end, id')
    if start is not None:
        batches = [b for b in batches if b['end'] > start]
    if end is not None:
        batches = [b for b in batches if b['start'] < end]
    if contract == 'interface':
        entries = _attribute_interface(db, batches)
    else:
        entries = _attribute_origin(db, batches)
    return {
        'contract': contract,
        'contract_basis': CONTRACT_BASIS[contract],
        'business_unit': BUSINESS_UNITS[contract],
        'range': {'start': start, 'end': end},
        'summary': _summarize(entries),
        'batches': entries,
    }
