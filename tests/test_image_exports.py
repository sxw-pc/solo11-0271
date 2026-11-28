import base64
import gzip
import json
import tempfile
import unittest
from pathlib import Path

from draincourt.images import PACKAGE_FORMAT, digest, manifest_digest, package_digest
from draincourt.store import connect, replay, run

ROOT = Path(__file__).resolve().parents[1]
BUDGET = 137  # all four encoded objects (182) minus the arm64 base (45)
FULL_BUDGET = 182
AMD_MANIFEST = 'sha256:45b3967d3803581ba1bd206847de209d9274498e4dd1b18028ba259b1f034911'
ARM_MANIFEST = 'sha256:668cfe75474a4f6853e1412c0f0c2df60d8a904c338a356af68c8c25d0b990a6'
BASE_AMD = 'sha256:e9cfb4b09e1d27a0cf989196318e7fb8b24f07d361cac69f41dd0999bd03a34a'
BASE_ARM = 'sha256:2a7cfbaea91cf5f2084b45fc473ac049821a1444e12edf4290f01c1574c72993'


def load_bundle():
    return json.loads((ROOT / 'fixtures' / 'image_bundle.json').read_text(encoding='utf8'))


def load_exports():
    return json.loads((ROOT / 'fixtures' / 'image_exports.json').read_text(encoding='utf8'))


def seeded(db=None):
    db = db or connect(':memory:')
    for event in load_bundle():
        run(db, event['command'], event['input'])
    return db


def export(db, event_id, contract, budget, platforms=('linux/amd64', 'linux/arm64')):
    return run(db, 'images', {'event_id': event_id, 'op': 'export', 'contract': contract,
                              'budget': budget, 'platforms': list(platforms)})


def imported(package):
    db = connect(':memory:')
    result = run(db, 'images', {'event_id': 'import', 'op': 'import-package',
                                'package': package})
    return db, result


class ImageExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'source.sqlite'
        self.db = seeded(connect(str(self.path)))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    # --- fixture sanity -----------------------------------------------------
    def test_fixture_has_two_platforms_sharing_decoded_base(self):
        events = load_bundle()
        blobs = {e['input']['event_id']: e['input'] for e in events
                 if e['input'].get('op') == 'blob'}
        self.assertEqual(blobs['base-amd']['diff_id'], blobs['base-arm']['diff_id'])
        self.assertNotEqual(blobs['base-amd']['digest'], blobs['base-arm']['digest'])
        total = sum(len(base64.b64decode(b['payload'])) for b in blobs.values())
        self.assertEqual(total, FULL_BUDGET)
        self.assertEqual(BUDGET, FULL_BUDGET - len(base64.b64decode(blobs['base-arm']['payload'])))

    # --- contract A: preserve ----------------------------------------------
    def test_preserve_defers_under_budget_without_partial_package(self):
        result = export(self.db, 'a-deferred', 'preserve', BUDGET)
        self.assertEqual(result['decision'], 'export_deferred')
        self.assertEqual(result['required_bytes'], FULL_BUDGET)
        self.assertEqual(result['missing_bytes'], FULL_BUDGET - BUDGET)
        self.assertEqual(result['charged_bytes'], 0)
        self.assertIsNone(result['package'])
        self.assertFalse(any(f.name.startswith('export') for f in Path(self.tmp.name).iterdir()))

    def test_preserve_full_budget_installs_both_original_manifests(self):
        result = export(self.db, 'a-full', 'preserve', FULL_BUDGET)
        self.assertEqual(result['decision'], 'export_ready')
        self.assertEqual(sorted(result['package']['platforms']),
                         ['linux/amd64', 'linux/arm64'])
        for identity in result['identities']:
            self.assertEqual(identity['source_manifest'], identity['exported_manifest'])
            self.assertEqual(identity['changed_references'], [])
        self.assertEqual([b['digest'] for b in result['package']['blobs']],
                         sorted([BASE_AMD, BASE_ARM,
                                 'sha256:59e929af8c0959d7b1f768510f35d9e6115fdbe4e201f9c44b1856b61920a499',
                                 'sha256:0bee97e7e24c03307e0d8a4b1462938fefe4fd6071d45b2974240d8e1a19651f']))
        blobs = result['package']['blobs']
        self.assertEqual(len({b['digest'] for b in blobs}), 4)

        db, imported_result = imported(result['package'])
        self.addCleanup(db.close)
        self.assertEqual(imported_result['decision'], 'package_accepted')
        self.assertEqual(imported_result['charged_bytes'], FULL_BUDGET)
        for manifest, platform in [(AMD_MANIFEST, 'linux/amd64'),
                                   (ARM_MANIFEST, 'linux/arm64')]:
            install = run(db, 'nodeimage', {'event_id': 'install-' + platform, 'op': 'install',
                                            'id': 'install-' + platform,
                                            'manifest': manifest, 'platform': platform})
            self.assertEqual(install, {'decision': 'image_installed', 'manifest': manifest})

    # --- contract B: republish ---------------------------------------------
    def test_republish_reuses_amd64_base_and_updates_arm64_identity(self):
        result = export(self.db, 'b', 'republish', BUDGET)
        self.assertEqual(result['decision'], 'export_ready')
        self.assertEqual(result['charged_bytes'], BUDGET)
        arm = next(i for i in result['identities'] if i['platform'] == 'linux/arm64')
        amd = next(i for i in result['identities'] if i['platform'] == 'linux/amd64')
        self.assertEqual(arm['source_manifest'], ARM_MANIFEST)
        self.assertNotEqual(arm['exported_manifest'], ARM_MANIFEST)
        self.assertEqual(arm['exported_manifest'], manifest_digest(
            'linux/arm64', [BASE_AMD, arm['layers'][1]], arm['diff_ids']))
        self.assertEqual(arm['diff_ids'], ['sha256:740c3850283abbf03be6878627ee45e411530539c8c9f9cedf20c1345f3c31d8',
                                           'sha256:025b4dcd939ccf57374983f5485cdd4faf18f41d023f1e676b4a957a10bae080'])
        self.assertEqual(amd['exported_manifest'], AMD_MANIFEST)
        changed = arm['changed_references']
        self.assertEqual(changed, [{'position': 0, 'source': BASE_ARM, 'exported': BASE_AMD}])
        blob_keys = {b['digest'] for b in result['package']['blobs']}
        self.assertEqual(len(blob_keys), 3)
        self.assertNotIn(BASE_ARM, blob_keys)
        self.assertNotIn(ARM_MANIFEST, {m['digest'] for m in result['package']['manifests']})

        db, imported_result = imported(result['package'])
        self.addCleanup(db.close)
        self.assertEqual(imported_result['decision'], 'package_accepted')
        old = run(db, 'nodeimage', {'event_id': 'old-arm', 'op': 'install',
                                    'id': 'old-arm', 'manifest': ARM_MANIFEST,
                                    'platform': 'linux/arm64'})
        self.assertEqual(old, {'decision': 'manifest_unavailable'})
        new = run(db, 'nodeimage', {'event_id': 'new-arm', 'op': 'install',
                                    'id': 'new-arm', 'manifest': arm['exported_manifest'],
                                    'platform': 'linux/arm64'})
        self.assertEqual(new, {'decision': 'image_installed',
                               'manifest': arm['exported_manifest']})
        amd_install = run(db, 'nodeimage', {'event_id': 'amd', 'op': 'install',
                                            'id': 'amd', 'manifest': AMD_MANIFEST,
                                            'platform': 'linux/amd64'})
        self.assertEqual(amd_install, {'decision': 'image_installed', 'manifest': AMD_MANIFEST})

    # --- rejection as a unit -----------------------------------------------
    def test_missing_layer_rejects_whole_package(self):
        package = export(self.db, 'b', 'republish', BUDGET)['package']
        package['blobs'] = package['blobs'][1:]
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'missing_layer')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_blobs').fetchone()[0], 0)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_manifests').fetchone()[0], 0)

    def test_wrong_encoded_digest_rejects_package(self):
        package = export(self.db, 'b', 'republish', BUDGET)['package']
        package['blobs'][0]['digest'] = BASE_ARM  # bytes no longer match the claimed key
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'encoded_digest_mismatch')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_blobs').fetchone()[0], 0)

    def test_wrong_diff_id_rejects_package(self):
        package = export(self.db, 'a-full', 'preserve', FULL_BUDGET)['package']
        package['blobs'][0]['diff_id'] = 'sha256:' + '0' * 64
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'decoded_diff_id_mismatch')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_blobs').fetchone()[0], 0)

    def test_platform_manifest_mismatch_rejects_package(self):
        package = export(self.db, 'b', 'republish', BUDGET)['package']
        package['manifests'][1]['platform'] = 'linux/amd64'
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertIn(result['reason'], {'manifest_digest_mismatch', 'duplicate_platform',
                                         'platform_manifest_mismatch'})
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_manifests').fetchone()[0], 0)

    def test_duplicate_reference_rejects_package(self):
        package = export(self.db, 'a-full', 'preserve', FULL_BUDGET)['package']
        package['manifests'][0]['layers'][1] = package['manifests'][0]['layers'][0]
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'manifest_digest_mismatch')

    def test_reordered_layers_reject_package(self):
        package = export(self.db, 'a-full', 'preserve', FULL_BUDGET)['package']
        manifest = package['manifests'][0]
        manifest['layers'] = manifest['layers'][::-1]
        manifest['diff_ids'] = manifest['diff_ids'][::-1]
        manifest['digest'] = manifest_digest(manifest['platform'], manifest['layers'],
                                             manifest['diff_ids'])
        identity = next(i for i in package['identities']
                        if i['platform'] == manifest['platform'])
        identity['layers'], identity['diff_ids'] = manifest['layers'], manifest['diff_ids']
        identity['source_layers'] = manifest['layers']
        identity['exported_manifest'] = manifest['digest']
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'source_identity_mismatch')

    def test_tampered_identity_map_rejects_package(self):
        package = export(self.db, 'b', 'republish', BUDGET)['package']
        package['identities'][1]['exported_manifest'] = AMD_MANIFEST
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'platform_manifest_mismatch')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_manifests').fetchone()[0], 0)

    def test_preserve_defers_at_one_byte_short(self):
        result = export(self.db, 'short', 'preserve', FULL_BUDGET - 1)
        self.assertEqual(result['decision'], 'export_deferred')
        self.assertEqual(result['missing_bytes'], 1)
        self.assertEqual(result['charged_bytes'], 0)

    def test_export_refuses_invalid_contract_and_unknown_platform(self):
        self.assertEqual(run(self.db, 'images', {'event_id': 'bad-contract', 'op': 'export',
                                                 'contract': 'nope', 'budget': BUDGET,
                                                 'platforms': ['linux/amd64']})['decision'],
                         'export_denied')
        self.assertEqual(export(self.db, 'bad-platform', 'preserve', FULL_BUDGET,
                                platforms=('linux/riscv64',))['decision'], 'export_denied')

    def test_tampered_budget_rejects_package(self):
        package = export(self.db, 'b', 'republish', BUDGET)['package']
        package['budget'] = BUDGET - 1
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'budget_exceeded')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_blobs').fetchone()[0], 0)

    def test_identity_map_must_cover_every_manifest(self):
        package = export(self.db, 'b', 'republish', BUDGET)['package']
        package['identities'] = package['identities'][:1]
        db, result = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(result['decision'], 'package_rejected')
        self.assertEqual(result['reason'], 'identity_coverage_mismatch')

    def test_no_source_fallback_after_import(self):
        package = export(self.db, 'b', 'republish', BUDGET)['package']
        db, _ = imported(package)
        self.addCleanup(db.close)
        self.assertEqual(run(db, 'nodeimage', {'event_id': 'old-arm', 'op': 'install',
                                               'id': 'old-arm', 'manifest': ARM_MANIFEST,
                                               'platform': 'linux/arm64'}),
                         {'decision': 'manifest_unavailable'})
        # The source registry still holds the old arm64 base, but importing into a fresh
        # registry never reads from it: only the packaged bytes resolve.
        self.assertEqual(db.execute('SELECT COUNT(*) FROM image_blobs WHERE digest=?',
                                    (BASE_ARM,)).fetchone()[0], 0)

    # --- fixtures, replay, CLI file format ---------------------------------
    def test_image_exports_fixture_reproduces_both_contracts(self):
        results = {}
        for event in load_exports():
            results[event['input']['event_id']] = run(self.db, event['command'], event['input'])
        self.assertEqual(results['export-preserve-deferred']['decision'], 'export_deferred')
        self.assertEqual(results['export-preserve-full']['decision'], 'export_ready')
        self.assertEqual(results['export-republish']['decision'], 'export_ready')

    def test_package_digest_is_deterministic_and_matches_bytes(self):
        first = export(self.db, 'one', 'republish', BUDGET)['package']
        again = export(self.db, 'two', 'republish', BUDGET)['package']
        self.assertEqual(package_digest(first), package_digest(again))
        value = package_digest(first)
        self.assertEqual(value, digest(json.dumps(first, sort_keys=True,
                                                  separators=(',', ':')).encode()))
        self.assertEqual(first['format'], PACKAGE_FORMAT)
        self.assertEqual(first['charged_bytes'], BUDGET)

    def test_source_and_imported_registry_replay(self):
        export(self.db, 'r', 'republish', BUDGET)
        self.assertEqual(replay(str(self.path)), {'decisions': 9, 'verified': True,
                                                  'divergences': []})
        package = export(self.db, 'r2', 'republish', BUDGET)['package']
        target = Path(self.tmp.name) / 'target.sqlite'
        db2 = connect(str(target))
        run(db2, 'images', {'event_id': 'imp', 'op': 'import-package', 'package': package})
        db2.close()
        self.assertEqual(replay(str(target)), {'decisions': 1, 'verified': True,
                                               'divergences': []})


if __name__ == '__main__':
    unittest.main()
