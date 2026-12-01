"""Black-box oracle for steps 9–13. Run on an individual checkpoint or all checkpoints."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from collections import Counter
from fractions import Fraction
import json, subprocess, sys
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from extension_grade import suite as previous_suite, tender
FIELDS=('gross','refund','fee','cash','credit')

def basis(price,n,seats,new):
    value=Fraction(price*n,seats)
    return int(value + (Fraction(1,2) if new else 0))

def effective(changes):
    current={e['key']:e for e in changes}
    return [e for e in current.values() if not e.get('void')]

def series(b,v,steps,new):
    result=[]; count=0; cash_paid=0;credit_paid=0
    for s in steps:
        before=basis(b['price'],count,b['seats'],new)
        count+=s['qty']; gross=basis(b['price'],count,b['seats'],new)-before
        term=tender(dict(booking=dict(b,price=gross),hours=s['hours'],creditUsed=max(0,v-credit_paid)),True)
        if b['creditOnly'] and new:
            term['cash']=min(term['refund'],max(0,20-cash_paid))
            term['credit']=term['refund']-term['cash']
        cash_paid+=term['cash'];credit_paid+=term['credit']
        result.append(dict(key=s['key'],gross=gross,**term))
    return result

def report(rows):
    return dict(rows=rows,totals={k:sum(r[k] for r in rows) for k in FIELDS})

def cases(stage):
    new=stage==13
    plans=[];tickets=[];multi=[];corrected=[];partner=[];revised=[]
    for i,(price,n,member,flex,co,voucher) in enumerate([
        (101,3,False,False,True,0),(41,2,False,False,True,0),
        (101,4,True,False,False,25),(79,6,False,True,False,12),
        (1,2,False,True,True,1),(0,4,True,True,False,0),(999,7,True,True,True,800)]):
        b=dict(id=str(i),price=price,seats=n,member=member,flex=flex,creditOnly=co)
        base=dict(ref=b['id'],paid=price,seats=n,kind=('flex-member' if member and flex else 'flex' if flex else 'member' if member else 'standard'),tender='credit-only' if co else 'mixed',voucher=voucher)
        steps=[dict(key=chr(97+j),qty=1,hours=h) for j,h in enumerate([48,24,11,12,47,0,72][:n])]
        es=[];lines=[]
        for q,h in [(1,11),(1,48),(n,24),(max(1,n-1),12)]:
            e=dict(booking=b,creditUsed=voucher,cancelled=q,hours=h,eventId='rev'+str(len(es)));es.append(e)
            lines.append(dict(base,revision=e['eventId'],minutes=h*60+59,cancelled=q))
            def at(hour):
                return series(b,voucher,[dict(key='a',qty=q,hours=hour)],new)[0]
            r=at(h)
            yield 'quote',e,{k:r[k] for k in ('refund','fee')}
            yield 'receipt',e,{k:r[k] for k in ('id','fee','credit','cash')}
            yield 'preview',dict(booking=b,creditUsed=voucher,cancelled=q,options=[h,48]),[dict(hours=hr,**{k:at(hr)[k] for k in ('refund','cash','credit')}) for hr in [h,48]]
        row={k:r[k] for k in ('id','fee','credit','cash','refund')};row['eventId']=es[-1]['eventId']
        t=dict(fees=r['fee'],cash=r['cash'],credit=r['credit'])
        yield 'statement',dict(events=es),[row]
        yield 'reconcile',dict(lines=lines),dict(rows=[row],totals=t)
        yield 'closeout',dict(events=es),dict(t,count=1)
        yield 'exceptions',dict(events=es),[dict(id=b['id'],fee=r['fee'])] if r['fee'] and not r['cash'] else []
        rows=series(b,voucher,steps,new)
        plan=dict(booking=b,creditUsed=voucher,steps=steps)
        if stage>=10:
            yield 'installments',plan,[{k:x for k,x in item.items() if k!='id'} for item in rows]
        def encode(step):
            line=dict(code=step['key'],minutes=step['hours']*60+17,units=step['qty'])
            if 'void' in step:line['void']=step['void']
            return line
        ticket=dict(base,parts=list(map(encode,steps)))
        changes=steps+[dict(steps[0],void=True),dict(steps[-1],hours=0)]
        if i%2:changes.append(dict(steps[0],hours=47))
        else:changes.append(dict(steps[-1],void=True))
        hist=dict(booking=b,creditUsed=voucher,changes=changes)
        revised_rows=series(b,voucher,effective(changes),new)
        if stage>=12: yield 'history',hist,report(revised_rows)
        plans.append(plan);tickets.append(ticket);multi+=rows
        corrected.append(hist);partner.append(dict(base,adjustments=list(map(encode,changes))));revised+=revised_rows
    if stage>=11:
        for p,t,r in [([],[],[]),(plans,tickets,multi),(plans[:1],tickets[:1],multi[:3]),([dict(plans[0],steps=[])],[dict(tickets[0],parts=[])],[])]:
            yield 'settlement',dict(plans=p),report(r)
            yield 'payout',dict(tickets=t),report(r)
    if stage>=12:
        for pl,ti,rs in [(corrected,partner,revised),(corrected+[dict(plans[0],booking=dict(plans[0]['booking'],id='extra'))],partner+[dict(tickets[0],ref='extra')],revised+[dict(x,id='extra') for x in multi[:3]])]:
            yield 'settlement',dict(plans=pl),report(rs)
            yield 'payout',dict(tickets=ti),report(rs)

def score(source):
    stage=int(source.parent.name)
    checks=list(cases(stage))
    if stage==13:checks+=list(previous_suite(8))
    outcome={};errors=[]
    for cmd,data,want in checks:
        counts=outcome.setdefault(cmd,[0,0]);counts[1]+=1
        try:
            p=subprocess.run(['node','cli.ts',cmd],input=json.dumps(data),text=True,capture_output=True,cwd=source,timeout=4)
            got=json.loads(p.stdout) if not p.returncode else p.stderr[:500]
            if got==want:counts[0]+=1
            elif len(errors)<5:errors.append(dict(cmd=cmd,input=data,actual=got,expected=want))
        except (ValueError,subprocess.TimeoutExpired) as ex:
            if len(errors)<5:errors.append(dict(cmd=cmd,error=str(ex)))
    result=dict(checks=outcome,examples=errors)
    (source.parent/'checks.json').write_text(json.dumps(result,indent=1))
    print(source.parent.relative_to(HERE),sum(a for a,_ in outcome.values()),len(checks),flush=True)
if __name__=='__main__':
    paths=[Path(p).resolve() for p in sys.argv[1:]] or list((HERE/'runs').glob('*/*/source'))
    with ThreadPoolExecutor(4) as pool:list(pool.map(score,paths))
