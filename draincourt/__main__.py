import argparse, json
from pathlib import Path
from .store import connect, run, replay, rows
from . import MODULES


def _load_requests(a, default_op):
    if a.fixture:
        items = json.loads(Path(a.fixture).read_text(encoding='utf-8'))
    elif a.input:
        items = [json.loads(a.input)]
    else:
        raise SystemExit('provide --fixture or --input')
    requests = []
    for item in items:
        x = dict(item['input']) if 'command' in item else dict(item)
        x.setdefault('op', default_op)
        requests.append(x)
    return requests


def _run_export(db, a):
    requests = _load_requests(a, 'export')
    out = Path(a.out) if a.out else Path('exports')
    single = len(requests) == 1 and out.suffix == '.json'
    if not single:
        out.mkdir(parents=True, exist_ok=True)
    results = []
    for x in requests:
        result = run(db, 'images', x)
        package = result.get('package')
        path = None
        if package is not None:
            path = out if single else out / (x['event_id'] + '.json')
            path.write_text(json.dumps(package, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
                            encoding='utf-8')
        entry = {k: v for k, v in result.items() if k != 'package'}
        entry['package_file'] = str(path) if path else None
        results.append(entry)
    return results


def _run_import(db, a):
    if not a.package:
        raise SystemExit('provide --package')
    source = Path(a.package)
    files = sorted(source.glob('*.json')) if source.is_dir() else [source]
    results = []
    for path in files:
        package = json.loads(path.read_text(encoding='utf-8'))
        event_id = a.event_id or ('import-' + path.stem)
        result = run(db, 'images', {'event_id': event_id, 'op': 'import-package',
                                    'package': package})
        result['package_file'] = str(path)
        results.append(result)
    return results


def main():
    p = argparse.ArgumentParser()
    p.add_argument('command', choices=[*MODULES, 'demo', 'replay', 'report', 'export', 'import'])
    p.add_argument('--db', default='demo.sqlite')
    p.add_argument('--fixture')
    p.add_argument('--op')
    p.add_argument('--input')
    p.add_argument('--out')
    p.add_argument('--package')
    p.add_argument('--event-id')
    a = p.parse_args()
    if a.command == 'replay':
        result = replay(a.db)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        if not result['verified']:
            raise SystemExit(2)
        return
    db = connect(a.db)
    if a.command == 'report':
        result = rows(db, 'SELECT * FROM events ORDER BY seq')
    elif a.command == 'demo':
        result = []
        for path in [Path('fixtures') / 'path.json']:
            for item in json.loads(path.read_text(encoding='utf-8')):
                result.append({'command': item['command'],
                               'result': run(db, item['command'], item['input'])})
    elif a.command == 'export':
        result = _run_export(db, a)
    elif a.command == 'import':
        result = _run_import(db, a)
    else:
        if a.fixture:
            commands = json.loads(Path(a.fixture).read_text(encoding='utf-8'))
        elif a.input:
            commands = [json.loads(a.input)]
        else:
            p.error('provide --fixture or --input')
        if a.op:
            for x in commands:
                x['op'] = a.op
        result = [run(db, x['command'], x['input']) if 'command' in x else run(db, a.command, x)
                  for x in commands]
    db.close()
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
