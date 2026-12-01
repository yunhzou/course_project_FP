from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json, tarfile, tempfile
from grade import ROOT, M, call, equal, snapshot
from oracle import winners, card, group, selected, price, difference, statement

def hold_report(events, stage):
    resolved, _ = winners(events,stage)
    visible = [e for e in resolved.values() if not e.get('hold',False) and not e.get('void',False)]
    return price(visible,stage)[:2]

def vendor(event):
    data = dict(event)
    hold = data.pop('hold',None)
    out = card(data)
    if hold is not None: out['onHold'] = hold
    return out

def fixtures(stage):
    def row(ident, minutes, rate=60, **kw):
        return dict(id=ident,worker='Sam',day='2026-12-01',minutes=minutes,rate=rate,**kw)
    active = row('first',480)
    small = row('second',2,15)
    held = dict(active,hold=True,rev=2)
    later = dict(active,rev=3)
    stale = dict(active,rev=1)
    before, _ = hold_report([active,small],stage)
    old = snapshot(before,stage)
    for name,events in [
        ('unchanged',[active,small]),('held-winner',[active,small,held]),
        ('held-first',[held,small]),('stale-release',[held,small,stale]),
        ('reinstated',[active,small,held,later]),('void-winner',[active,small,dict(held,void=True)]),
        ('cross-site',[dict(active,site='x'),small,dict(held,site='y',id='second')]),
        ('cross-month',[active,small,dict(held,day='2027-01-01')]),
        ('equal-revision',[held,small,dict(later,rev=2),held]),
        ('unpaid-and-held',[active,small,dict(held,paid=False)]),
        ('other-held-budget',[dict(active,hold=True),row('b',479),row('c',2,15)])]:
        rows,parts = hold_report(events,stage)
        audit = price(events,stage)[2]
        current = statement(rows)
        sub = selected(rows,M)
        monthly = statement(sub)
        payload = dict(entries=events)
        v = [vendor(e) for e in events]
        batches=[dict(cards=v[:1]),dict(cards=v[1:])]
        cases = [
            ('statement',['ledger.py','statement'],payload,current),
            ('ingest',['ledger.py','ingest'],dict(cards=v),current),
            ('ingest-batch',['ledger.py','ingest-batch'],dict(batches=batches),current),
            ('workers',['ledger.py','workers'],payload,dict(workers=group(rows,['worker']))),
            ('days',['ledger.py','days'],payload,dict(days=group(rows,['worker','day']))),
            ('weekly',['ops/weekly.py'],dict(payload,period=M),monthly),
            ('nightly',['ops/nightly.py'],dict(batches=batches,period=M),monthly),
            ('close',['ledger.py','close'],dict(payload,period=M),dict(snapshot=snapshot(rows,stage))),
            ('audit',['ledger.py','audit'],payload,dict(ids=audit)),
            ('issued',['ledger.py','issued'],dict(snapshot=old),statement(before)),
            ('difference',['ledger.py','difference'],dict(payload,snapshot=old),difference(before,sub)),
            ('explain',['ledger.py','explain'],payload,dict(rows=parts,total=current['total'])),
            ('verify',['ledger.py','verify'],dict(payload,batches=batches,period=M),difference(sub,sub)),
            ('verify-mixed',['ledger.py','verify'],dict(payload,batches=[dict(cards=[vendor(active),vendor(small)])],period=M),difference(sub,before)),
        ]
        if stage>=19:cases.append(('chargebacks',['ledger.py','chargebacks'],dict(payload,period=M),dict(sites=group(sub,['site']),total=monthly['total'])))
        proposed=[dict(active,rev=15,hold=True)]
        after=selected(hold_report(events+proposed,stage)[0],M)
        cases.append(('preview',['ledger.py','preview'],dict(payload,proposed=proposed,period=M),difference(sub,after)))
        for contract,args,request,want in cases:
            yield name,contract,args,request,want

def measure(item):
    archive,stage,out = item
    totals={}; failures={}; bycase={}
    with tempfile.TemporaryDirectory() as tmp:
        repo=Path(tmp)
        with tarfile.open(archive) as a:
            for f in a.getmembers():
                if not (f.isfile() or f.isdir()) or Path(f.name).is_absolute() or '..' in Path(f.name).parts:raise ValueError(f.name)
            a.extractall(repo)
        for label,contract,args,data,want in fixtures(stage):
            got,_=call(repo,args,data)
            ok=equal(got,want)
            n=totals.setdefault(contract,[0,0]);n[0]+=int(ok);n[1]+=1
            bycase[label,contract]=ok
            if not ok and contract not in failures:
                failures[contract]=dict(label=label,args=args,request=data,actual=got,expected=want)
    out.write_text(json.dumps(dict(contracts=totals,examples=failures,
        failed_checks=[list(k) for k,v in bycase.items() if not v]),indent=1)+'\n')
if __name__=='__main__':
    work=[]
    for arm in ('ordinary','review'):
        folder=ROOT/'handoff'/arm
        log=json.loads((folder/'run.json').read_text()); stage=log['parent']
        work.extend([(folder/'source.tar.gz',stage,folder/'checks.json'),
                     (ROOT/'runs'/arm/str(stage)/'source.tar.gz',stage,folder/'before-checks.json')])
    with ThreadPoolExecutor(4) as pool:list(pool.map(measure,work))
