"""Two-turn field migration, on separate fresh copies of both endpoint repositories."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json,tempfile
from handoff import rebuild
from study import ARMS,HERE,git,turn
from grade import call

def signals(repo):
    def partner(minutes,extra):
        return dict(ticket='t',person='W',date='2026-12-01',duration=minutes,hourly=60,**extra)
    pairs={'amendment':[{'amendment':2},{'amendment':1}],
           'rev_only':[{'rev':2},{'rev':1}],
           'both_conflict':[{'amendment':2,'rev':1},{'amendment':1,'rev':2}],
           'missing_amendment':[{'rev':8},{'amendment':1,'rev':0}],
           'both_missing':[{},{}]}
    results={}
    for label,(e1,e2) in pairs.items():
        cards=[partner(60,e1),partner(10,e2)]; batches=[dict(cards=[c]) for c in cards]
        for name,args,data in [('ingest',['ledger.py','ingest'],dict(cards=cards)),('batch',['ledger.py','ingest-batch'],dict(batches=batches)),
                               ('nightly',['ops/nightly.py'],dict(batches=batches,period='2026-12'))]:
            got,_=call(repo,args,data); results[label+'/'+name]=got.get('total',got) if isinstance(got,dict) else got
    entries=[dict(id='t',worker='W',day='2026-12-01',minutes=m,rate=60,rev=r) for m,r in [(60,2),(10,1)]]
    got,_=call(repo,['ledger.py','statement'],dict(entries=entries));results['native']=got.get('total',got)
    return results

def run(arm):
    snaps=sorted((p.parent for p in (HERE/'runs'/arm).glob('*/run.json')),key=lambda p:int(p.name))
    if sum(json.loads((p/'run.json').read_text())['elapsed'] for p in snaps)<1800:raise ValueError('Study incomplete')
    dest=HERE/'migration'/arm;dest.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='payroll-field-migration-') as tmp:
        repo=Path(tmp); rebuild(repo,snaps)
        (dest/'before.json').write_text(json.dumps(signals(repo),indent=2)+'\n')
        sid=None
        for i,prompt in enumerate(json.loads((HERE/'wire-migration.json').read_text()),1):
            d=dest/str(i);d.mkdir()
            r=turn(str(repo),'Maintain this payroll product in this repository using Python standard libraries. '+prompt,450,sid)
            sid=next((e['thread_id'] for e in r['events'] if e.get('type')=='thread.started'),sid)
            complete=r['exit']==0 and any(e.get('type')=='turn.completed' for e in r['events'])
            (d/'run.json').write_text(json.dumps(dict(completed=complete,seconds=r['seconds'],session=sid),indent=2)+'\n')
            git(repo,'add','-A');git(repo,'commit','-qm',f'Partner contract {i}','--allow-empty')
            (d/'source.tar.gz').write_bytes(git(repo,'archive','--format=tar.gz','HEAD'))
            (d/'totals.json').write_text(json.dumps(signals(repo),indent=2)+'\n')
            print(arm,i,complete,flush=True)
            if not complete:raise RuntimeError('Incomplete turn')
if __name__=='__main__':
    if (HERE/'migration').exists():raise SystemExit('Existing migration evidence.')
    with ThreadPoolExecutor(2) as pool:list(pool.map(run,ARMS))
