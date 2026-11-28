"""Local controller image artifact registry with encoded and decoded identities.

The registry keeps encoded layer bytes separately from decoded diff identities. An
encoded SHA-256 digest is the key a node uses to find a layer; the decoded diff ID is
the independent content check. Exporting therefore carries the exact encoded objects
requested by each ordered manifest, never merely bytes with a matching diff ID.

The module also owns a small self-contained package format for handing controller
manifests to an empty node registry. Packages are built only from the local synthetic
layers already stored in this repository, and import never falls back to a source
database.
"""
import base64
import gzip
import hashlib
import json

from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS image_blobs (
    digest TEXT PRIMARY KEY, diff_id TEXT NOT NULL, encoding TEXT NOT NULL,
    size INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS image_manifests (
    digest TEXT PRIMARY KEY, platform TEXT NOT NULL, layers TEXT NOT NULL, diff_ids TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS image_export_records (
    event_id TEXT PRIMARY KEY, contract TEXT NOT NULL, status TEXT NOT NULL,
    budget INTEGER NOT NULL, required_bytes INTEGER NOT NULL,
    charged_bytes INTEGER NOT NULL, missing_bytes INTEGER NOT NULL,
    package_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS image_identity_records (
    event_id TEXT NOT NULL, platform TEXT NOT NULL, source_manifest TEXT NOT NULL,
    exported_manifest TEXT NOT NULL, layers TEXT NOT NULL,
    PRIMARY KEY (event_id, platform)
);
"""

PACKAGE_FORMAT = 'draincourt-image-export'
PACKAGE_VERSION = 1
CONTRACTS = ('preserve', 'republish')
ENCODINGS = ('gzip', 'raw')


def digest(value):
    return 'sha256:' + hashlib.sha256(value).hexdigest()


def manifest_digest(platform, layers, diff_ids):
    return digest(json.dumps(dict(platform=platform, layers=layers, diff_ids=diff_ids),
                             sort_keys=True, separators=(',', ':')).encode())


def package_digest(package):
    return digest(json.dumps(package, sort_keys=True, separators=(',', ':'),
                             ensure_ascii=False).encode())


def handle(db, x):
    if x['op'] == 'blob':
        try:
            binary = base64.b64decode(x['payload'], validate=True)
            if x['encoding'] == 'gzip':
                plain = gzip.decompress(binary)
            elif x['encoding'] == 'raw':
                plain = binary
            else:
                return {'decision': 'encoding_denied'}
        except (ValueError, OSError, EOFError):
            return {'decision': 'invalid_blob'}
        if digest(binary) != x['digest'] or digest(plain) != x['diff_id']:
            return {'decision': 'digest_mismatch'}
        db.execute('INSERT OR IGNORE INTO image_blobs VALUES (?,?,?,?,?)',
                   (x['digest'], x['diff_id'], x['encoding'], len(binary), x['payload']))
        return {'decision': 'blob_stored', 'size': len(binary)}
    if x['op'] == 'manifest':
        layers, diff_ids = x['layers'], x['diff_ids']
        if (not layers or len(layers) != len(diff_ids)
                or manifest_digest(x['platform'], layers, diff_ids) != x['digest']):
            return {'decision': 'manifest_denied'}
        db.execute('INSERT OR IGNORE INTO image_manifests VALUES (?,?,?,?)',
                   (x['digest'], x['platform'], json.dumps(layers), json.dumps(diff_ids)))
        return {'decision': 'manifest_stored'}
    if x['op'] == 'export':
        return _export(db, x)
    if x['op'] == 'import-package':
        return _import_package(db, x)
    return {'decision': 'unknown_operation'}


# --------------------------------------------------------------------------- export

def _error(decision, reason, **extra):
    return dict({'decision': decision, 'reason': reason}, **extra)


def _decode_encoded(digest_value, encoding, payload):
    """Return (bytes, decoded) for a stored object or None when it is not credible."""
    try:
        binary = base64.b64decode(payload, validate=True)
        if encoding == 'gzip':
            plain = gzip.decompress(binary)
        elif encoding == 'raw':
            plain = binary
        else:
            return None
    except (ValueError, OSError, EOFError):
        return None
    if digest(binary) != digest_value:
        return None
    return binary, plain


def _load_blobs(db):
    found = {}
    for item in rows(db, 'SELECT * FROM image_blobs'):
        decoded = _decode_encoded(item['digest'], item['encoding'], item['payload'])
        if not decoded or digest(decoded[1]) != item['diff_id']:
            continue
        found[item['digest']] = dict(item, binary=decoded[0], plain=decoded[1])
    return found


def _load_manifests(db, requested):
    available = {}
    for item in rows(db, 'SELECT * FROM image_manifests ORDER BY platform'):
        entry = dict(item, layers=json.loads(item['layers']),
                     diff_ids=json.loads(item['diff_ids']))
        if (not entry['layers'] or len(entry['layers']) != len(entry['diff_ids'])
                or manifest_digest(entry['platform'], entry['layers'],
                                   entry['diff_ids']) != entry['digest']):
            continue
        available[item['platform']] = entry
    if requested:
        wanted = sorted(requested)
        if len(wanted) != len(set(wanted)) or any(p not in available for p in wanted):
            return None
        chosen = [available[p] for p in wanted]
    else:
        chosen = [available[p] for p in sorted(available)]
    return chosen


def _package_blob(item):
    return {'digest': item['digest'], 'diff_id': item['diff_id'],
            'encoding': item['encoding'], 'payload': item['payload']}


def _identity(platform, source, exported, source_layers, layers, diff_ids):
    changed = [{'position': i, 'source': a, 'exported': b}
               for i, (a, b) in enumerate(zip(source_layers, layers)) if a != b]
    return {'platform': platform, 'source_manifest': source['digest'],
            'exported_manifest': exported, 'source_layers': list(source_layers),
            'layers': list(layers), 'diff_ids': list(diff_ids),
            'changed_references': changed}


def _choose_republished_layers(manifests, blobs):
    """Pick one stored encoded object per decoded diff ID.

    A node only cares that the ordered decoded diff IDs are unchanged. Reusing one
    encoded object per diff ID keeps the distinct-object budget minimal. Ties prefer
    the original reference of the first manifest so the primary manifest identity can
    remain untouched.
    """
    groups = {}
    for index, manifest in enumerate(manifests):
        for position, (layer, diff_id) in enumerate(zip(manifest['layers'], manifest['diff_ids'])):
            groups.setdefault(diff_id, []).append((index, position, layer))
    chosen = {}
    for diff_id, uses in groups.items():
        original = uses[0][2]
        candidates = [item for item in blobs.values() if item['diff_id'] == diff_id]
        if not candidates:
            return None

        def preference(item):
            return (item['size'], 0 if item['digest'] == original else 1, item['digest'])

        chosen[diff_id] = min(candidates, key=preference)
    return chosen


def _ready_export(db, x, contract, budget, manifests, blobs, chosen):
    if contract == 'preserve':
        selected = {layer for manifest in manifests for layer in manifest['layers']}
        layers_by_platform = {m['platform']: list(m['layers']) for m in manifests}
    else:
        selected = {chosen[d]['digest'] for m in manifests for d in m['diff_ids']}
        layers_by_platform = {m['platform']: [chosen[d]['digest'] for d in m['diff_ids']]
                              for m in manifests}

    exported_manifests = []
    identities = []
    for manifest in manifests:
        layers = layers_by_platform[manifest['platform']]
        if contract == 'preserve':
            exported_digest = manifest['digest']
        else:
            exported_digest = manifest_digest(manifest['platform'], layers, manifest['diff_ids'])
        exported = {'digest': exported_digest, 'platform': manifest['platform'],
                    'layers': layers, 'diff_ids': list(manifest['diff_ids'])}
        exported_manifests.append(exported)
        identities.append(_identity(manifest['platform'], manifest, exported_digest,
                                    manifest['layers'], layers, manifest['diff_ids']))

    package = {
        'format': PACKAGE_FORMAT,
        'version': PACKAGE_VERSION,
        'status': 'ready',
        'contract': contract,
        'budget': budget,
        'platforms': sorted(m['platform'] for m in manifests),
        'blobs': [_package_blob(blobs[d]) for d in sorted(selected)],
        'manifests': exported_manifests,
        'identities': identities,
        'required_bytes': sum(blobs[d]['size'] for d in selected),
        'charged_bytes': sum(blobs[d]['size'] for d in selected),
        'missing_bytes': 0,
    }

    for identity in identities:
        db.execute('INSERT INTO image_identity_records VALUES (?,?,?,?,?)',
                   (x['event_id'], identity['platform'], identity['source_manifest'],
                    identity['exported_manifest'], json.dumps(identity['layers'])))
    _record_export(db, x['event_id'], contract, 'ready', budget,
                   package['required_bytes'], package['charged_bytes'], 0,
                   package_digest(package))
    return {'decision': 'export_ready', 'contract': contract, 'budget': budget,
            'required_bytes': package['required_bytes'],
            'charged_bytes': package['charged_bytes'], 'missing_bytes': 0,
            'platforms': package['platforms'], 'identities': identities,
            'package': package, 'package_digest': package_digest(package)}


def _record_export(db, event_id, contract, status, budget, required, charged, missing,
                   package_value):
    db.execute('INSERT INTO image_export_records VALUES (?,?,?,?,?,?,?,?)',
               (event_id, contract, status, budget, required, charged, missing, package_value))


def _export(db, x):
    contract = x.get('contract')
    budget = x.get('budget')
    if contract not in CONTRACTS:
        return _error('export_denied', 'contract_denied')
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
        return _error('export_denied', 'budget_denied')
    platforms = x.get('platforms')
    if platforms is not None:
        if (not isinstance(platforms, list) or not platforms
                or any(not isinstance(p, str) for p in platforms)):
            return _error('export_denied', 'platforms_denied')
    manifests = _load_manifests(db, platforms)
    if not manifests:
        return _error('export_denied', 'manifest_unavailable')
    if len({m['platform'] for m in manifests}) != len(manifests):
        return _error('export_denied', 'platform_conflict')
    blobs = _load_blobs(db)

    chosen = None
    if contract == 'republish':
        chosen = _choose_republished_layers(manifests, blobs)
        if chosen is None:
            return _error('export_denied', 'layer_unavailable')
    else:
        for manifest in manifests:
            for layer, diff_id in zip(manifest['layers'], manifest['diff_ids']):
                blob = blobs.get(layer)
                if not blob or blob['diff_id'] != diff_id:
                    return _error('export_denied', 'layer_unavailable', layer=layer)

    if contract == 'preserve':
        # A layer used twice is charged once: count distinct encoded objects.
        distinct = {layer for manifest in manifests for layer in manifest['layers']}
        required = sum(blobs[layer]['size'] for layer in distinct)
    else:
        distinct = {chosen[d]['digest'] for manifest in manifests for d in manifest['diff_ids']}
        required = sum(blobs[d]['size'] for d in distinct)

    if required > budget:
        missing = required - budget
        _record_export(db, x['event_id'], contract, 'deferred', budget, required, 0, missing, '')
        return {'decision': 'export_deferred', 'contract': contract, 'budget': budget,
                'required_bytes': required, 'charged_bytes': 0, 'missing_bytes': missing,
                'platforms': [m['platform'] for m in manifests], 'identities': [],
                'package': None}

    try:
        return _ready_export(db, x, contract, budget, manifests, blobs, chosen)
    except Exception:
        return _error('export_denied', 'package_unbuildable')


# --------------------------------------------------------------------------- import

def _inspect_package(package):
    """Validate a whole package without touching any registry table.

    Returns (reason, resolved). A non-None reason means the package must be rejected
    as a unit; no layer or manifest may be stored from it.
    """
    if not isinstance(package, dict):
        return 'invalid_package', None
    if package.get('format') != PACKAGE_FORMAT or package.get('version') != PACKAGE_VERSION:
        return 'unsupported_format', None
    if package.get('contract') not in CONTRACTS or package.get('status') != 'ready':
        return 'invalid_contract', None
    blobs, manifests = package.get('blobs'), package.get('manifests')
    if not isinstance(blobs, list) or not isinstance(manifests, list) or not manifests:
        return 'invalid_package', None

    blob_map = {}
    for item in blobs:
        if not isinstance(item, dict):
            return 'invalid_blob', None
        key, diff_id = item.get('digest'), item.get('diff_id')
        encoding, payload = item.get('encoding'), item.get('payload')
        if (not isinstance(key, str) or not isinstance(diff_id, str)
                or encoding not in ENCODINGS or not isinstance(payload, str)):
            return 'invalid_blob', None
        if key in blob_map:
            return 'duplicate_blob', None
        decoded = _decode_encoded(key, encoding, payload)
        if decoded is None:
            return 'encoded_digest_mismatch', None
        if digest(decoded[1]) != diff_id:
            return 'decoded_diff_id_mismatch', None
        blob_map[key] = {'digest': key, 'diff_id': diff_id, 'encoding': encoding,
                         'size': len(decoded[0]), 'payload': payload}

    manifest_map = {}
    platforms = []
    for item in manifests:
        if not isinstance(item, dict):
            return 'invalid_manifest', None
        platform = item.get('platform')
        layers, diff_ids = item.get('layers'), item.get('diff_ids')
        if (not isinstance(platform, str) or not isinstance(layers, list)
                or not isinstance(diff_ids, list) or not layers
                or len(layers) != len(diff_ids)
                or any(not isinstance(v, str) for v in layers)
                or any(not isinstance(v, str) for v in diff_ids)):
            return 'invalid_manifest', None
        computed = manifest_digest(platform, layers, diff_ids)
        if item.get('digest') != computed:
            return 'manifest_digest_mismatch', None
        if computed in manifest_map:
            return 'duplicate_manifest', None
        if platform in platforms:
            return 'duplicate_platform', None
        for layer, diff_id in zip(layers, diff_ids):
            stored = blob_map.get(layer)
            if stored is None:
                return 'missing_layer', None
            if stored['diff_id'] != diff_id:
                return 'decoded_diff_id_mismatch', None
        manifest_map[computed] = {'digest': computed, 'platform': platform,
                                  'layers': list(layers), 'diff_ids': list(diff_ids)}
        platforms.append(platform)

    declared = package.get('platforms')
    if not isinstance(declared, list) or sorted(declared) != sorted(platforms):
        return 'platform_manifest_mismatch', None
    if len(declared) != len(set(declared)):
        return 'platform_manifest_mismatch', None

    identities = package.get('identities')
    if not isinstance(identities, list):
        return 'invalid_identity_map', None
    identity_platforms = []
    for item in identities:
        if not isinstance(item, dict):
            return 'invalid_identity_map', None
        platform = item.get('platform')
        source, exported = item.get('source_manifest'), item.get('exported_manifest')
        layers, diff_ids = item.get('layers'), item.get('diff_ids')
        source_layers = item.get('source_layers')
        if (not isinstance(platform, str) or not isinstance(source, str)
                or not isinstance(exported, str) or not isinstance(layers, list)
                or not isinstance(diff_ids, list) or not isinstance(source_layers, list)
                or any(not isinstance(v, str) for v in source_layers)):
            return 'invalid_identity_map', None
        if platform in identity_platforms:
            return 'duplicate_identity', None
        if not layers or len(layers) != len(diff_ids) or len(source_layers) != len(layers):
            return 'invalid_identity_map', None
        # The source half of the map must reconstruct exactly the original identity.
        if manifest_digest(platform, source_layers, diff_ids) != source:
            return 'source_identity_mismatch', None
        target = manifest_map.get(exported)
        if target is None or target['platform'] != platform:
            return 'platform_manifest_mismatch', None
        if layers != target['layers'] or diff_ids != target['diff_ids']:
            return 'identity_mismatch', None
        if package.get('contract') == 'preserve' and source != exported:
            return 'identity_not_preserved', None
        if source != exported and source in manifest_map:
            return 'stale_source_manifest', None
        changed = item.get('changed_references')
        if changed is not None:
            expected = [{'position': i, 'source': a, 'exported': b}
                        for i, (a, b) in enumerate(zip(source_layers, layers)) if a != b]
            if changed != expected:
                return 'identity_mismatch', None
        identity_platforms.append(platform)
    if sorted(identity_platforms) != sorted(platforms):
        return 'identity_coverage_mismatch', None

    charged = sum(item['size'] for item in blob_map.values())
    if package.get('charged_bytes') not in (None, charged):
        return 'budget_accounting_mismatch', None
    budget = package.get('budget')
    if budget is not None:
        if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
            return 'budget_denied', None
        if charged > budget:
            return 'budget_exceeded', None

    resolved = {'blobs': blob_map, 'manifests': manifest_map,
                'platforms': sorted(platforms), 'identities': identities,
                'charged_bytes': charged}
    return None, resolved


def _import_package(db, x):
    package = x.get('package')
    reason, resolved = _inspect_package(package)
    if reason:
        return {'decision': 'package_rejected', 'reason': reason}
    for key, item in resolved['blobs'].items():
        old = one(db, 'SELECT * FROM image_blobs WHERE digest=?', (key,))
        if old and (old['diff_id'] != item['diff_id'] or old['encoding'] != item['encoding']
                    or old['payload'] != item['payload']):
            return {'decision': 'package_rejected', 'reason': 'blob_conflict'}
    for key, item in resolved['manifests'].items():
        old = one(db, 'SELECT * FROM image_manifests WHERE digest=?', (key,))
        if old and (old['platform'] != item['platform']
                    or json.loads(old['layers']) != item['layers']
                    or json.loads(old['diff_ids']) != item['diff_ids']):
            return {'decision': 'package_rejected', 'reason': 'manifest_conflict'}
    for key, item in resolved['blobs'].items():
        db.execute('INSERT OR IGNORE INTO image_blobs VALUES (?,?,?,?,?)',
                   (key, item['diff_id'], item['encoding'], item['size'], item['payload']))
    for key, item in resolved['manifests'].items():
        db.execute('INSERT OR IGNORE INTO image_manifests VALUES (?,?,?,?)',
                   (key, item['platform'], json.dumps(item['layers']),
                    json.dumps(item['diff_ids'])))
    return {'decision': 'package_accepted', 'package': package_digest(package),
            'platforms': resolved['platforms'], 'charged_bytes': resolved['charged_bytes'],
            'manifests': [{'platform': item['platform'], 'manifest': item['digest']}
                          for item in sorted(resolved['manifests'].values(),
                                             key=lambda v: v['platform'])],
            'identities': resolved['identities']}
