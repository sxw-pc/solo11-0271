import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from draincourt.flows import CONTRACTS, attribute
from draincourt.store import connect, replay, rows, run

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'fixtures' / 'address_reuse.json'
REPORTS = ROOT / 'fixtures' / 'flow_attribution_reports.json'


def feed(db):
    events = json.loads(FIXTURE.read_text(encoding='utf-8'))
    return [run(db, e['command'], e['input']) for e in events]


def observe(db, **kw):
    event = {'op': 'observe', 'node': 'n1', 'address': '192.0.2.3'}
    event.update(kw)
    event.setdefault('event_id', event['id'])
    return run(db, 'flows', event)


def entry(report, batch_id):
    return next(b for b in report['batches'] if b['id'] == batch_id)


class FlowAttributionReportTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        feed(self.db)

    def test_interface_contract_counts_each_observation_point(self):
        report = attribute(self.db, 'interface')
        self.assertEqual(report['business_unit'], 'interface_observation_bytes')
        summary = report['summary']
        self.assertEqual(summary['confirmed_bytes'], {'team-a': 90, 'team-b': 130})
        self.assertEqual(summary['confirmed_total'], 220)
        self.assertEqual(summary['pending_bytes'], 10)
        self.assertEqual(summary['translation_copy_bytes'], 0)
        self.assertEqual(summary['observed_bytes'], 230)
        # post is load borne by the interface during team-b's lease
        post = entry(report, 'post')
        self.assertEqual(post['team'], 'team-b')
        self.assertEqual(post['disposition'], 'metering_original')
        self.assertEqual(post['counted_bytes'], 90)

    def test_origin_contract_merges_proven_translation_pair_once(self):
        report = attribute(self.db, 'origin')
        summary = report['summary']
        self.assertEqual(report['business_unit'], 'origin_business_bytes')
        self.assertEqual(summary['confirmed_bytes'], {'team-a': 90, 'team-b': 40})
        self.assertEqual(summary['pending_bytes'], 10)
        self.assertEqual(summary['translation_copy_bytes'], 90)
        self.assertEqual(summary['observed_bytes'], 230)
        # confirmed and pending share one business unit; copies are evidence only
        self.assertEqual(summary['confirmed_total'] + summary['pending_bytes']
                         + summary['translation_copy_bytes'], summary['observed_bytes'])
        pre = entry(report, 'pre')
        self.assertEqual(pre['status'], 'confirmed')
        self.assertEqual(pre['team'], 'team-a')
        self.assertEqual(pre['merged_copies'], ['post'])
        post = entry(report, 'post')
        self.assertEqual(post['disposition'], 'translation_copy')
        self.assertEqual(post['status'], 'merged_copy')
        self.assertEqual(post['copy_of'], 'pre')
        self.assertEqual(post['counted_bytes'], 0)
        # nat-x's second observation is never team-b origin traffic
        self.assertIsNone(post['team'])
        new = entry(report, 'new')
        self.assertEqual(new['team'], 'team-b')
        self.assertEqual(new['counted_bytes'], 40)

    def test_crossing_batch_stays_pending_with_all_possible_teams(self):
        for contract in CONTRACTS:
            with self.subTest(contract=contract):
                report = attribute(self.db, contract)
                crossing = entry(report, 'crossing')
                self.assertEqual(crossing['status'], 'pending')
                self.assertEqual(crossing['disposition'], 'unattributable')
                self.assertEqual(crossing['pending_bytes'], 10)
                self.assertEqual(crossing['counted_bytes'], 0)
                self.assertEqual(crossing['possible_teams'], ['team-a', 'team-b'])
                self.assertIn('no packet-level evidence', crossing['basis'])

    def test_lease_boundaries_are_half_open(self):
        observe(self.db, id='edge-old', phase='pre-translation', start=19, end=20, bytes=5)
        observe(self.db, id='edge-new', phase='pre-translation', start=20, end=21, bytes=7)
        report = attribute(self.db, 'interface')
        # a sample ending exactly at the lease change stays with the old owner
        self.assertEqual(entry(report, 'edge-old')['team'], 'team-a')
        # a sample starting exactly at the lease change belongs to the new owner
        self.assertEqual(entry(report, 'edge-new')['team'], 'team-b')
        self.assertEqual(entry(report, 'pre')['team'], 'team-a')
        self.assertEqual(entry(report, 'post')['team'], 'team-b')

    def test_duplicate_token_candidates_block_the_merge(self):
        observe(self.db, id='post-dup', phase='post-translation', start=20, end=22,
                bytes=90, token='nat-x')
        report = attribute(self.db, 'origin')
        self.assertEqual([b['id'] for b in report['batches']
                          if b['disposition'] == 'translation_copy'], [])
        pre = entry(report, 'pre')
        # the original keeps its own lease-based count; bytes are never erased
        self.assertEqual(pre['status'], 'confirmed')
        self.assertEqual(pre['team'], 'team-a')
        self.assertEqual(pre['merged_copies'], [])
        self.assertIn('not unique', pre['basis'])
        for copy_id in ('post', 'post-dup'):
            copy = entry(report, copy_id)
            self.assertEqual(copy['status'], 'pending')
            self.assertEqual(copy['pending_bytes'], 90)
        summary = report['summary']
        self.assertEqual(summary['confirmed_bytes'], {'team-a': 90, 'team-b': 40})
        self.assertEqual(summary['pending_bytes'], 190)

    def test_conflicting_token_bytes_block_the_merge(self):
        observe(self.db, id='pre-z', phase='pre-translation', start=21, end=22,
                bytes=50, token='nat-z')
        observe(self.db, id='post-z', phase='post-translation', start=21, end=22,
                bytes=60, token='nat-z')
        report = attribute(self.db, 'origin')
        pre = entry(report, 'pre-z')
        self.assertEqual(pre['status'], 'confirmed')
        self.assertEqual(pre['team'], 'team-b')
        self.assertEqual(pre['counted_bytes'], 50)
        post = entry(report, 'post-z')
        self.assertEqual(post['status'], 'pending')
        self.assertEqual(post['pending_bytes'], 60)
        self.assertIn('no equal-byte pre-translation counterpart', post['basis'])

    def test_one_sided_token_never_erases_or_merges_bytes(self):
        observe(self.db, id='post-q', phase='post-translation', start=21, end=22,
                bytes=70, token='nat-q')
        report = attribute(self.db, 'origin')
        post = entry(report, 'post-q')
        self.assertEqual(post['status'], 'pending')
        self.assertEqual(post['pending_bytes'], 70)
        self.assertEqual(post['possible_teams'], ['team-b'])
        self.assertIn('no pre-translation observation carries token nat-q', post['basis'])
        # the one-sided pre-translation batch `new` still counts for team-b
        self.assertEqual(entry(report, 'new')['team'], 'team-b')
        self.assertEqual(report['summary']['confirmed_bytes'], {'team-a': 90, 'team-b': 40})
        self.assertEqual(report['summary']['pending_bytes'], 80)

    def test_selected_range_limits_traced_batches(self):
        report = attribute(self.db, 'interface', start=20, end=22)
        self.assertEqual([b['id'] for b in report['batches']], ['crossing', 'post', 'new'])
        self.assertEqual(report['summary']['confirmed_bytes'], {'team-b': 130})
        self.assertEqual(report['summary']['pending_bytes'], 10)
        origin = attribute(self.db, 'origin', start=20)
        # pre is outside the range, so post loses its proven counterpart
        self.assertEqual(entry(origin, 'post')['status'], 'pending')
        self.assertEqual(origin['summary']['confirmed_bytes'], {'team-b': 40})
        self.assertEqual(origin['summary']['pending_bytes'], 100)

    def test_attribution_is_deterministic_read_only_and_replayable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'flows.sqlite')
            db = connect(path)
            feed(db)
            events_before = rows(db, 'SELECT * FROM events ORDER BY seq')
            batches_before = rows(db, 'SELECT * FROM flow_batches ORDER BY rowid')
            first = {c: attribute(db, c) for c in CONTRACTS}
            second = {c: attribute(db, c) for c in CONTRACTS}
            self.assertEqual(first, second)
            self.assertEqual(rows(db, 'SELECT * FROM events ORDER BY seq'), events_before)
            self.assertEqual(rows(db, 'SELECT * FROM flow_batches ORDER BY rowid'), batches_before)
            db.close()
            self.assertTrue(replay(path)['verified'])

    def test_committed_reports_match_recomputation(self):
        expected = {c: attribute(self.db, c) for c in CONTRACTS}
        actual = json.loads(REPORTS.read_text(encoding='utf-8'))
        self.assertEqual(actual, expected)

    def test_cli_records_observations_then_reports_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / 'flows.sqlite')
            recorded = subprocess.run(
                [sys.executable, '-m', 'draincourt', 'flows', '--db', db,
                 '--fixture', str(FIXTURE)], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(recorded.returncode, 0, recorded.stderr)
            decisions = [r['decision'] for r in json.loads(recorded.stdout)]
            self.assertEqual(decisions, ['address_allocated', 'address_released',
                                         'address_allocated'] + ['flow_recorded'] * 4)
            reported = subprocess.run(
                [sys.executable, '-m', 'draincourt', 'flows', 'attribution', '--db', db,
                 '--contract', 'origin'], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(reported.returncode, 0, reported.stderr)
            origin = json.loads(reported.stdout)
            self.assertEqual(origin['summary']['confirmed_bytes'], {'team-a': 90, 'team-b': 40})
            self.assertEqual(origin['summary']['pending_bytes'], 10)
            replayed = subprocess.run(
                [sys.executable, '-m', 'draincourt', 'replay', '--db', db],
                cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(replayed.returncode, 0, replayed.stderr)
            self.assertTrue(json.loads(replayed.stdout)['verified'])


if __name__ == '__main__':
    unittest.main()
