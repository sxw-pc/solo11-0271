import argparse,json
from pathlib import Path
from .store import connect,run,replay,rows
from . import MODULES

def load_commands(path,scenario=None,contract=None):
    doc=json.loads(Path(path).read_text(encoding='utf-8'))
    if isinstance(doc,list):
        commands=doc
        if scenario is not None:raise ValueError('fixture has no named scenarios')
    else:
        scenarios={s['name']:s for s in doc['scenarios']}
        if scenario is None:
            if len(scenarios)!=1:raise ValueError('fixture has %d scenarios; pass --scenario %s'%(len(scenarios),'|'.join(scenarios)))
            scenario=next(iter(scenarios))
        if scenario not in scenarios:raise ValueError('unknown scenario %s; choose %s'%(scenario,'|'.join(scenarios)))
        commands=scenarios[scenario]['commands']
    if contract is not None:
        commands=apply_contract(commands,contract)
    return commands

def apply_contract(commands,contract):
    """Replay the same synthetic attempts under a chosen budget contract.

    The contract is attached to the fixture's `epoch` events; events without a
    service (or without an epoch) are left untouched.  This lets the acceptance
    trace built from `retry_epochs.json` run under either contract while the
    original fixture stays unmodified on disk.
    """
    rewritten=[]
    for c in commands:
        x=dict(c['input'])
        if x.get('op')=='epoch' and x.get('service'):
            x['contract']=contract
        rewritten.append(dict(c,input=x))
    return rewritten

def main():
    p=argparse.ArgumentParser()
    p.add_argument('command',choices=[*MODULES,'demo','replay','report'])
    p.add_argument('--db',default='demo.sqlite')
    p.add_argument('--fixture',help='JSON command list, or a document with named scenarios')
    p.add_argument('--scenario',help='scenario name to replay from a multi-scenario fixture')
    p.add_argument('--contract',choices=('carryover','isolated'),
                   help='override the budget contract recorded by the fixture epochs')
    p.add_argument('--op')
    p.add_argument('--input')
    a=p.parse_args()
    if a.command=='replay':
        result=replay(a.db)
    else:
        db=connect(a.db)
        if a.command=='report':result=rows(db,'SELECT * FROM events ORDER BY seq')
        elif a.command=='demo':
            result=[]
            for path in [Path('fixtures')/'path.json']:
                for item in json.loads(path.read_text(encoding='utf-8')):
                    result.append({'command':item['command'],'result':run(db,item['command'],item['input'])})
        else:
            if a.fixture:
                try:commands=load_commands(a.fixture,a.scenario,a.contract)
                except (ValueError,KeyError) as e:p.error(str(e) if not isinstance(e,KeyError) else 'unknown scenario %s'%a.scenario)
            elif a.input:
                commands=[json.loads(a.input)]
                if a.contract:commands=apply_contract(commands,a.contract)
            else:p.error('provide --fixture or --input')
            if a.op:
                for x in commands:x['op']=a.op
            result=[run(db,x['command'],x['input']) if 'command' in x else run(db,a.command,x) for x in commands]
        db.close()
    print(json.dumps(result,ensure_ascii=False,indent=2,sort_keys=True))
    if a.command=='replay' and not result['verified']:raise SystemExit(2)

if __name__=='__main__':main()
