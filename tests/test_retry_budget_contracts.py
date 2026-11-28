import json
import tempfile
import unittest
from pathlib import Path

from draincourt.__main__ import load_commands
from draincourt.store import connect, one, replay, rows, run

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'fixtures' / 'retry_budget_contracts.json'


def results_by_event(db, commands):
    return {c.get('event_id', c['input']['event_id']): run(db, c['command'], c['input'])
            for c in commands}


class RetryBudgetContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = {}

    def db_for(self, scenario):
        path = Path(self.tmp.name) / f'{scenario}.sqlite'
        self.paths[scenario] = path
        db = connect(str(path))
        self.addCleanup(db.close)
        return db

    def trace(self, scenario):
        commands = load_commands(FIXTURE, scenario)
        db = self.db_for(scenario)
        for c in commands:
            run(db, c['command'], c['input'])
        return db, commands

    # --- Contract A: carryover -------------------------------------------

    def test_carryover_denies_before_result_because_old_risk_is_held(self):
        db = self.db_for('carryover')
        commands = load_commands(FIXTURE, 'carryover')
        got = results_by_event(db, commands)
        self.assertEqual(got['a-next']['decision'], 'retry_budget_exhausted')
        self.assertEqual(got['a-next']['budget']['epoch'], 'w2')
        self.assertEqual(got['a-next']['budget']['carried'], 4)
        self.assertEqual(got['a-next']['budget']['available'], 1)
        # The denied dispatch did not quietly become a real attempt or fee.
        self.assertEqual(one(db, "SELECT COUNT(*) n FROM retry_attempts WHERE id='next'")['n'], 0)
        self.assertEqual(one(db, "SELECT COUNT(*) n FROM retry_reservations WHERE id='next'")['n'], 0)

    def test_carryover_releases_only_the_settled_attempt_then_rechecks(self):
        db = self.db_for('carryover')
        commands = load_commands(FIXTURE, 'carryover')
        got = results_by_event(db, commands)
        self.assertEqual(got['a-late-result']['decision'], 'result_recorded')
        self.assertEqual(got['a-late-result']['settled']['source_epoch'], 'w1')
        self.assertEqual(got['a-late-result']['settled']['spent'], 1)
        self.assertEqual(got['a-late-result']['released'],
                         [{'epoch': 'w2', 'units': 4, 'at': 12}])
        self.assertEqual(got['a-next-retry']['decision'], 'retry_dispatched')
        self.assertEqual(got['a-next-retry']['budget']['epoch'], 'w2')
        self.assertEqual(got['a-next-retry']['budget']['carried'], 0)
        self.assertEqual(got['a-next-retry']['budget']['remaining'], 2)
        # Actual cost stayed in the source window; w2 was never charged it.
        self.assertEqual(one(db, "SELECT spent FROM retry_attempts WHERE id='uncertain'")['spent'], 1)
        self.assertEqual(one(db, "SELECT e.name FROM retry_reservations r JOIN retry_epochs e "
                                 "ON e.name=r.epoch WHERE r.id='uncertain'")['name'], 'w1')
        self.assertEqual(one(db, "SELECT units FROM retry_reservations WHERE id='next-retry'")['units'], 3)
        self.assertEqual(one(db, "SELECT epoch FROM retry_reservations WHERE id='next-retry'")['epoch'], 'w2')

    def test_shared_attempt_is_held_once_no_matter_how_often_the_window_is_checked(self):
        db = self.db_for('carryover')
        commands = load_commands(FIXTURE, 'carryover')
        for c in commands[:4]:  # policy, two epochs, dispatch of `uncertain`
            run(db, c['command'], c['input'])
        # Peek at w2 several times, then make the real denied request.
        for _ in range(3):
            result = run(db, 'retryattempt', {'event_id': 'peek-%d' % _, 'op': 'budget',
                                              'service': 'checkout', 'at': 10})
            self.assertEqual(result['budget']['carried'], 4)
        for c in commands[4:7]:
            run(db, c['command'], c['input'])
        self.assertEqual(rows(db, "SELECT attempt, holder_epoch, units, released_at "
                                  "FROM retry_temp_holds WHERE holder_epoch='w2'"),
                         [{'attempt': 'uncertain', 'holder_epoch': 'w2', 'units': 4,
                           'released_at': None}])

    def test_only_the_named_attempt_is_released(self):
        db = self.db_for('carryover')
        commands = load_commands(FIXTURE, 'carryover')
        for c in commands[:4]:
            run(db, c['command'], c['input'])
        # A second in-flight attempt in w1, same logical request as `uncertain`.
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'sibling', 'id': 'sibling',
                             'op': 'dispatch', 'service': 'checkout', 'parent': 'original-a',
                             'at': 9, 'units': 1})['decision'], 'retry_dispatched')
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'peek', 'op': 'budget',
                             'service': 'checkout', 'at': 10})['budget']['carried'], 5)
        before = rows(db, "SELECT attempt, units, released_at FROM retry_temp_holds "
                          "WHERE holder_epoch='w2' ORDER BY attempt")
        self.assertEqual([(h['attempt'], h['units'], h['released_at']) for h in before],
                         [('sibling', 1, None), ('uncertain', 4, None)])
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'release-one', 'op': 'result',
                             'service': 'checkout', 'attempt': 'uncertain', 'at': 12,
                             'spent': 1})['released'], [{'epoch': 'w2', 'units': 4, 'at': 12}])
        after = rows(db, "SELECT attempt, released_at FROM retry_temp_holds "
                         "WHERE holder_epoch='w2' ORDER BY attempt")
        self.assertEqual([(h['attempt'], h['released_at']) for h in after],
                         [('sibling', None), ('uncertain', 12)])
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'peek2', 'op': 'budget',
                             'service': 'checkout', 'at': 12})['budget']['carried'], 1)

    # --- Contract B: isolated --------------------------------------------

    def test_isolated_dispatches_in_new_window_and_never_refunds_it(self):
        db = self.db_for('isolated')
        commands = load_commands(FIXTURE, 'isolated')
        got = results_by_event(db, commands)
        self.assertEqual(got['b-next']['decision'], 'retry_dispatched')
        self.assertEqual(got['b-next']['budget']['epoch'], 'w2')
        self.assertEqual(got['b-next']['budget']['carried'], 0)
        self.assertEqual(got['b-next']['budget']['remaining'], 2)
        self.assertEqual(got['b-late-result']['released'], [])
        self.assertEqual(got['b-late-result']['settled']['source_epoch'], 'w1')
        # No next-window temporary reservation was ever created.
        self.assertEqual(one(db, "SELECT COUNT(*) n FROM retry_temp_holds WHERE holder_epoch='w2'")['n'], 0)
        # The late 1-unit result does not return w1's unused 3 units to w2.
        after = run(db, 'retryattempt', {'event_id': 'b-peek', 'op': 'budget',
                                         'service': 'checkout', 'at': 12})
        self.assertEqual(after['budget']['epoch'], 'w2')
        self.assertEqual(after['budget']['available'], 2)
        self.assertEqual(got['b-retry-next']['decision'], 'retry_budget_exhausted')
        self.assertEqual(got['b-retry-next']['budget']['available'], 2)

    # --- Hard constraint 1: real dispatch only, source attribution -------

    def test_denied_dispatch_never_consumes_budget(self):
        for scenario in ('carryover', 'isolated'):
            db = self.db_for(scenario)
            commands = load_commands(FIXTURE, scenario)
            got = results_by_event(db, commands)
            denied = got['a-next'] if scenario == 'carryover' else got['b-retry-next']
            self.assertEqual(denied['decision'], 'retry_budget_exhausted')
            total = one(db, 'SELECT COALESCE(SUM(units),0) n FROM retry_reservations')['n']
            self.assertEqual(total, 8)  # w1 4+1 and w2 3, nothing from the denied request
            self.assertEqual(one(db, 'SELECT COUNT(*) n FROM retry_attempts')['n'], 3)

    def test_actual_spend_lands_in_the_source_window_only(self):
        db = self.db_for('carryover')
        commands = load_commands(FIXTURE, 'carryover')
        got = results_by_event(db, commands)
        self.assertEqual(got['a-late-result']['settled']['epoch'], 'w1')
        self.assertEqual(one(db, "SELECT COALESCE(SUM(a.spent),0) n FROM retry_attempts a "
                                 "JOIN retry_reservations r ON r.id=a.id "
                                 "WHERE r.epoch='w1' AND a.state='completed'")['n'], 2)
        self.assertEqual(one(db, "SELECT COALESCE(SUM(a.spent),0) n FROM retry_attempts a "
                                 "JOIN retry_reservations r ON r.id=a.id "
                                 "WHERE r.epoch='w2' AND a.state='completed'")['n'], 0)

    def test_another_attempt_completing_does_not_settle_the_old_one(self):
        db = self.db_for('carryover')
        commands = load_commands(FIXTURE, 'carryover')
        for c in commands[:4]:
            run(db, c['command'], c['input'])
        # Same logical request as `uncertain`, different attempt, fits in w1.
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'cousin', 'id': 'cousin',
                             'op': 'dispatch', 'service': 'checkout', 'parent': 'original-a',
                             'at': 9, 'units': 1})['decision'], 'retry_dispatched')
        # Cousin completing settles only cousin; `uncertain` stays unknown.
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'settle-cousin', 'op': 'result',
                             'service': 'checkout', 'attempt': 'cousin', 'at': 12,
                             'spent': 1})['decision'], 'result_recorded')
        self.assertEqual(one(db, "SELECT state FROM retry_attempts WHERE id='uncertain'")['state'], 'pending')
        self.assertEqual(one(db, "SELECT spent FROM retry_attempts WHERE id='uncertain'")['spent'], None)
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'probe', 'op': 'budget',
                             'service': 'checkout', 'at': 12})['budget']['carried'], 4)
        # A timeout observation is not a result: cost stays unknown.
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'timeout', 'op': 'timeout',
                             'service': 'checkout', 'attempt': 'uncertain', 'at': 12})['decision'],
                         'timeout_noted')
        self.assertEqual(one(db, "SELECT state FROM retry_attempts WHERE id='uncertain'")['state'], 'pending')
        self.assertEqual(one(db, "SELECT spent FROM retry_attempts WHERE id='uncertain'")['spent'], None)
        self.assertEqual(one(db, "SELECT released_at FROM retry_temp_holds "
                                 "WHERE attempt='uncertain' AND holder_epoch='w2'")['released_at'], None)
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'probe2', 'op': 'budget',
                             'service': 'checkout', 'at': 12})['budget']['carried'], 4)
        # Only a real receipt settles it.
        self.assertEqual(run(db, 'retryattempt', {'event_id': 'receipt', 'op': 'result',
                             'service': 'checkout', 'attempt': 'uncertain', 'at': 12,
                             'spent': 1})['decision'], 'result_recorded')
        self.assertEqual(one(db, "SELECT state FROM retry_attempts WHERE id='uncertain'")['state'], 'completed')

    # --- Duplicate result / replay determinism ---------------------------

    def test_duplicate_result_event_returns_cached_reply_without_releasing_again(self):
        db = self.db_for('carryover')
        commands = load_commands(FIXTURE, 'carryover')
        got = results_by_event(db, commands)
        late = next(c for c in commands if c['event_id'] == 'a-late-result')
        first = run(db, late['command'], late['input'])
        self.assertEqual(first, got['a-late-result'])
        self.assertEqual(one(db, "SELECT COUNT(*) n FROM retry_temp_holds "
                                 "WHERE attempt='uncertain' AND released_at IS NULL")['n'], 0)
        # A new event carrying the same result cannot release old holds twice.
        replay_result = run(db, 'retryattempt', {'event_id': 'late-result-again',
                                                 'op': 'result', 'service': 'checkout',
                                                 'attempt': 'uncertain', 'at': 13, 'spent': 1})
        self.assertEqual(replay_result['decision'], 'result_denied')
        # Making the same result valid again must not resurrect or re-add holds.
        self.assertEqual(one(db, "SELECT COUNT(*) n FROM retry_temp_holds WHERE attempt='uncertain'")['n'], 1)
        self.assertEqual(one(db, "SELECT released_at FROM retry_temp_holds "
                                 "WHERE attempt='uncertain' AND holder_epoch='w2'")['released_at'], 12)

    def test_duplicate_dispatch_event_is_idempotent_not_double_charged(self):
        prefix = {'carryover': 'a', 'isolated': 'b'}
        for scenario in ('carryover', 'isolated'):
            db = self.db_for(scenario)
            commands = load_commands(FIXTURE, scenario)
            got = results_by_event(db, commands)
            dispatch = next(c for c in commands if c['event_id'] == prefix[scenario] + '-uncertain')
            self.assertEqual(run(db, dispatch['command'], dispatch['input']), got[prefix[scenario] + '-uncertain'])
            self.assertEqual(one(db, "SELECT COUNT(*) n FROM retry_reservations WHERE id='uncertain'")['n'], 1)

    def test_both_scenarios_replay_exactly(self):
        for scenario in ('carryover', 'isolated'):
            with self.subTest(scenario=scenario):
                self.trace(scenario)
                report = replay(str(self.paths[scenario]))
                self.assertTrue(report['verified'], report['divergences'])
                self.assertEqual(report['decisions'], 9)

    # --- Contract selection ----------------------------------------------

    def test_contract_is_chosen_by_business_and_conflicts_are_denied(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        self.assertEqual(run(db, 'retrybudget', {'event_id': 'p1', 'op': 'policy',
                             'service': 'checkout', 'contract': 'carryover'})['decision'], 'policy_set')
        self.assertEqual(run(db, 'retrybudget', {'event_id': 'p2', 'op': 'policy',
                             'service': 'checkout', 'contract': 'carryover'})['decision'], 'policy_confirmed')
        self.assertEqual(run(db, 'retrybudget', {'event_id': 'p3', 'op': 'policy',
                             'service': 'checkout', 'contract': 'isolated'})['decision'], 'policy_denied')
        self.assertEqual(run(db, 'retrybudget', {'event_id': 'p4', 'op': 'policy',
                             'service': 'checkout', 'contract': 'bogus'})['decision'], 'policy_denied')
        self.assertEqual(run(db, 'retrybudget', {'event_id': 'e1', 'id': 'e1', 'op': 'epoch',
                             'service': 'checkout', 'start': 0, 'stop': 10, 'capacity': 5,
                             'contract': 'isolated'})['decision'], 'epoch_denied')
        self.assertEqual(run(db, 'retrybudget', {'event_id': 'e2', 'id': 'e2', 'op': 'epoch',
                             'service': 'checkout', 'start': 0, 'stop': 10, 'capacity': 5,
                             'contract': 'carryover'})['decision'], 'epoch_available')

    # --- Original fixture still behaves ---------------------------------

    def test_original_fixture_under_each_contract_matches_acceptance(self):
        for contract, expected in (('carryover', 'retry_budget_exhausted'),
                                   ('isolated', 'retry_dispatched')):
            with self.subTest(contract=contract):
                path = Path(self.tmp.name) / f'legacy-{contract}.sqlite'
                self.paths[contract] = path
                db = connect(str(path))
                self.addCleanup(db.close)
                commands = load_commands(ROOT / 'fixtures' / 'retry_epochs.json',
                                         contract=contract)
                got = results_by_event(db, commands)
                self.assertEqual(got['next']['decision'], expected)
                self.assertEqual(got['next']['budget']['epoch'], 'w2')
                if contract == 'carryover':
                    self.assertEqual(got['next']['budget']['carried'], 4)
                    self.assertEqual(got['next']['budget']['available'], 1)
                else:
                    self.assertEqual(got['next']['budget']['remaining'], 2)
                report = replay(str(path))
                self.assertTrue(report['verified'], report['divergences'])

    def test_legacy_fixture_defaults_to_isolated_and_replays(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        commands = json.loads((ROOT / 'fixtures' / 'retry_epochs.json').read_text(encoding='utf8'))
        got = results_by_event(db, commands)
        self.assertEqual(got['next']['decision'], 'retry_dispatched')
        self.assertEqual(got['next']['budget']['contract'], 'isolated')
        self.assertEqual(got['late-result']['released'], [])
        self.assertEqual(one(db, "SELECT epoch FROM retry_reservations WHERE id='uncertain'")['epoch'], 'w1')


if __name__ == '__main__':
    unittest.main()
