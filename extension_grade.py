"""Independent event-stream oracle. Re-check all command families at every maintenance checkpoint."""
import json,random,subprocess
from concurrent.futures import ThreadPoolExecutor
from run import ROOT
from grade import cases
def tender(e,updated):
    b=e['booking'];price=b['price'];hours=e['hours']
    if b.get('flex'): refund=price if hours>=24 else 3*price//4
    else: refund=price if hours>=48 else price//2 if b['member'] or hours>=12 else 0
    if b.get('creditOnly'): cash=min(20,refund) if updated else 0
    else: cash=max(0,refund-e['creditUsed'])
    return dict(id=b['id'],refund=refund,fee=price-refund,cash=cash,credit=refund-cash)
def select(events,latest):
    by_id={}
    for e in events:
        key=e['booking']['id']
        if latest or key not in by_id: by_id[key]=e
    return list(by_id.values())
def collections(events,stage,cmd):
    updated=stage==8
    es=select(events,cmd in ['statement','reconcile'] or updated)
    if updated and cmd in ['statement','reconcile']: es=[e for e in es if not e.get('void')]
    rows=[tender(e,updated) for e in es]
    totals={k:sum(r[field] for r in rows) for k,field in [('fees','fee'),('credit','credit'),('cash','cash')]}
    if cmd=='exceptions': return [dict(id=r['id'],fee=r['fee']) for r in rows if r['cash']==0 and r['fee']>0]
    if cmd=='closeout': return dict(count=len(rows),**totals)
    for r,e in zip(rows,es):r['eventId']=e['eventId']
    return dict(rows=rows,totals=totals) if cmd=='reconcile' else rows
def suite(stage):
    updated=stage==8
    for cmd,data,want in cases(5):
        if cmd=='quote': yield cmd,data,want
        if cmd=='receipt':
            r=tender(data,updated);r.pop('refund');yield cmd,data,r
        if cmd=='preview':
            rows=[]
            for h in data['options']:
                r=tender(dict(data,hours=h),updated)
                rows.append(dict(hours=h,refund=r['refund'],credit=r['credit'],cash=r['cash']))
            yield cmd,data,rows
    rng=random.Random(20261129)
    for n in (0,1,2,3,5,7,11,19,23,30,60):
        es=[];ls=[]
        for i in range(n):
            price=rng.choice([0,1,19,20,21,43,101,999]); minutes=rng.choice([0,659,719,720,1439,1440,2879,2880])
            key=str(rng.randrange(max(1,n//3)));kind=rng.choice(['member','standard','flex','flex-member'])
            b=dict(id=key,price=price,member='member' in kind,flex='flex' in kind,creditOnly=rng.choice([True,False]))
            e=dict(booking=b,eventId=str(i),hours=minutes//60,creditUsed=rng.randrange(price+1))
            line=dict(ref=key,revision=str(i),paid=price,minutes=minutes,kind=kind,tender='credit-only' if b['creditOnly'] else 'mixed',voucher=e['creditUsed'])
            if updated:e['void']=line['void']=rng.choice([True,False])
            es.append(e);ls.append(line)
        for cmd in ['closeout','exceptions','statement']+(['reconcile'] if stage>=7 else []):
            yield cmd,dict(lines=ls) if cmd=='reconcile' else dict(events=es),collections(es,stage,cmd)
def score(p):
    totals={}
    for cmd,d,w in suite(int(p.parent.name)):
        s=totals.setdefault(cmd,dict(pass_count=0,total=0));s['total']+=1
        try:
            ret=subprocess.run(['node','cli.ts',cmd],cwd=p,input=json.dumps(d),text=True,capture_output=True,timeout=4)
            if ret.returncode==0 and json.loads(ret.stdout)==w:s['pass_count']+=1
            else:s.setdefault('example',dict(input=d,expected=w,output=ret.stdout[:800],stderr=ret.stderr[:300]))
        except (ValueError,OSError,subprocess.TimeoutExpired) as err:s.setdefault('error',str(err)[:200])
    return str(p.parent.relative_to(ROOT/'extension-runs')),totals
if __name__=='__main__':
    with ThreadPoolExecutor(4) as pool:
        out=dict(pool.map(score,sorted((ROOT/'extension-runs').glob('*/*/source'))))
    (ROOT/'extension-scores.json').write_text(json.dumps(out,indent=1))
