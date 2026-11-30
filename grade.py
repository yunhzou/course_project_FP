"""External behavior oracle, prewritten for all command paths and policy boundaries."""
import itertools,json,pathlib,subprocess,sys
ROOT=pathlib.Path(__file__).resolve().parent
def cases(stage):
    events=[]
    for n,(price,hours,member,credit_mode) in enumerate(itertools.product([0,101],[0,11,12,23,24,47,48,72],[False,True],['zero','part','full'])):
        for flex,credit_only in (itertools.product([False,True],repeat=2) if stage>=5 else [(False,False)]):
            booking=dict(id=str(n)+'-'+str(len(events)),price=price,member=member)
            if flex: booking['flex']=True
            if credit_only: booking['creditOnly']=True
            used={'zero':0,'part':min(17,price),'full':price}[credit_mode]
            event=dict(booking=booking,hours=hours,creditUsed=used)
            def value(h):
                if flex: r=price if h>=24 else 3*price//4
                else: r=price if h>=48 else (price//2 if member or h>=12 else 0)
                c=r if credit_only else min(used,r)
                return r,c,r-c,price-r
            r,c,k,f=value(hours)
            events.append((event,c,k,f))
            # Batch coverage is exhaustive. Each single invocation samples boundary cells deterministically.
            if (n+int(flex)+int(credit_only))%7: continue
            yield 'quote',dict(booking=booking,hours=hours),dict(refund=r,fee=f)
            if stage>=2: yield 'receipt',event,dict(id=booking['id'],credit=c,cash=k,fee=f)
            if stage>=4:
                opts=[48,hours,12,hours]
                want=[]
                for h in opts:
                    r,c,k,_=value(h);want.append(dict(hours=h,refund=r,credit=c,cash=k))
                yield 'preview',dict(booking=booking,creditUsed=used,options=opts),want
    if stage>=3:
        for chunk in [[],events[:1],events]:
            data=[e for e,_,_,_ in chunk]
            duplicates=[dict(e,hours=72 if e['hours']<48 else 0) for e in data[::-1]]
            yield 'closeout',dict(events=data+duplicates),dict(count=len(data),credit=sum(x[1] for x in chunk),cash=sum(x[2] for x in chunk),fees=sum(x[3] for x in chunk))
            if stage>=4:
                yield 'exceptions',dict(events=data+duplicates),[dict(id=e['booking']['id'],fee=f) for e,c,k,f in chunk if f>0 and k==0]
def grade(folder,stage):
    rows={}
    for cmd,data,want in cases(stage):
        s=rows.setdefault(cmd,dict(pass_count=0,total=0));s['total']+=1
        try:
            p=subprocess.run(['node','cli.ts',cmd],cwd=folder,input=json.dumps(data),text=True,capture_output=True,timeout=4)
            got=json.loads(p.stdout) if p.returncode==0 else None
            if got==want: s['pass_count']+=1
            else: s.setdefault('first_failure',str((str(data)[:260],str(want)[:220],str(got)[:220],p.stderr[:250])))
        except (ValueError,OSError,subprocess.TimeoutExpired) as e: s.setdefault('first_failure',str(e)[:300])
    return rows
if __name__=='__main__':
    from concurrent.futures import ThreadPoolExecutor
    def check(p):return str(p.parent.relative_to(ROOT/'runs')),grade(p,int(p.parent.name))
    folders=sorted((ROOT/'runs').glob('*/*/source'))
    with ThreadPoolExecutor(4) as ex: results=dict(ex.map(check,folders))
    (ROOT/'scores.json').write_text(json.dumps(results,indent=2))
