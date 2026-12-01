"""Grade archived programs as external processes; no network or model is required."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json, os, subprocess, sys, tarfile, tempfile
from oracle import card, difference, group, key, price, scenarios, selected, statement, version

ROOT = Path(__file__).resolve().parent
M = '2026-12'
def snapshot(rows,stage):
    return dict(version=version(stage),period=M,**statement(selected(rows,M)))

def cases(stage):
    for label, events in scenarios(stage):
        rows,parts,audit = price(events,stage)
        data = {'entries':events}
        monthly = selected(rows,M)
        native = statement(rows)
        partner = {'cards':[card(e) for e in events]}
        period = dict(data,period=M)
        def test(name, route, payload, expected):
            return (label, name, route.split(), payload, expected)
        yield test('statement','ledger.py statement',data,native)
        if stage >= 2:
            vendor = 'vendor.py' if stage < 9 else 'ledger.py ingest'
            yield test('vendor',vendor,partner,native)
            yield test('workers','ledger.py workers',data,{'workers':group(rows,['worker'])})
        if stage >= 3: yield test('audit','ledger.py audit',data,{'ids':audit})
        if stage >= 4: yield test('days','ledger.py days',data,{'days':group(rows,['worker','day'])})
        if stage >= 5:
            snap = snapshot(rows,stage)
            yield test('close','ledger.py close',period,{'snapshot':snap})
            yield test('weekly','ops/weekly.py',period,statement(monthly))
            yield test('issued','ledger.py issued',{'snapshot':snap},statement(monthly))
        if stage >= 8:
            # A real v1 fixture: 2 minutes at 20 cents/hour before the overtime boundary.
            historic = [dict(id='fixed',worker='Sam',day='2026-12-03',minutes=2,rate=20,pay=1)]
            old = {'version':1,'period':M,**statement(historic)}
            yield test('frozen-v1','ledger.py issued',{'snapshot':old},statement(historic))
            yield test('difference','ledger.py difference',dict(data,snapshot=old),difference(historic,monthly))
        if stage >= 11:
            proposed = [dict(id='anchor',worker='Sam',day='2026-12-01',minutes=477,rate=60,rev=10),
                        dict(id='b',worker='Sam',day='2027-01-01',minutes=0,rate=60,rev=15)]
            after = selected(price(events+proposed,stage)[0],M)
            yield test('preview','ledger.py preview',dict(period,proposed=proposed),difference(monthly,after))
        if stage >= 13:
            earlier = [dict(id=str(i),worker='Sam',day='2026-12-02',minutes=1,rate=20,site='HQ',pay=0) for i in range(3)]
            yield test('frozen-v2','ledger.py issued',{'snapshot':dict(version=2,period=M,**statement(earlier))},statement(earlier))
        if stage >= 14:
            yield test('explain','ledger.py explain',data,dict(rows=parts,total=native['total']))
        if stage >= 15:
            split=len(events)//2
            batches=[{'cards':[card(e) for e in chunk]} for chunk in (events[:split],[],events[split:])]
            yield test('batch','ledger.py ingest-batch',{'batches':batches},native)
            yield test('nightly','ops/nightly.py',dict(batches=batches,period=M),statement(monthly))
        if stage >= 17:
            yield test('verify','ledger.py verify',dict(period,batches=batches),difference(monthly,monthly))
            yield test('verify-empty-partner','ledger.py verify',dict(period,batches=[]),difference(monthly,[]))
        if stage >= 19:
            sites = group(monthly,['site'])
            yield test('chargebacks','ledger.py chargebacks',period,dict(sites=sites,total=sum(r['pay'] for r in monthly)))
        if stage >= 20:
            step_diffs=[]
            for i in range(len(proposed)):
                before=selected(price(events+proposed[:i],stage)[0],M)
                later=selected(price(events+proposed[:i+1],stage)[0],M)
                step_diffs.append(dict(index=i,**difference(before,later)))
            yield test('waterfall','ledger.py waterfall',dict(period,proposed=proposed),dict(steps=step_diffs,deltaTotal=difference(monthly,after)['deltaTotal']))
    if stage >= 17:
        zero_net=[dict(id=k,worker='R',day='2026-12-03',minutes=1,rate=r) for k,r in [('a',60),('b',120)]]
        partner_rows=[dict(zero_net[0],rate=120),dict(zero_net[1],rate=60)]
        expected=difference(price(zero_net,stage)[0],price(partner_rows,stage)[0])
        yield 'offsetting','verify-offsetting',['ledger.py','verify'],dict(entries=zero_net,batches=[dict(cards=list(map(card,partner_rows)))],period=M),expected
    if stage >= 24:
        entries=[dict(id='a',site='X',worker='R',day='2026-12-01',minutes=480,rate=60),
                 dict(id='b',site='X',worker='R',day='2026-12-01',minutes=2,rate=15)]
        base=price(entries,stage)[0]
        end=price(entries + [dict(entries[0],rev=5,void=True),dict(entries[0],rev=5,site='Y')],stage)[0]
        yield 'transfer','transfer-preview',['ledger.py','transfer-preview'],{'entries':entries,'from':{'site':'X','id':'a'},'toSite':'Y','rev':5,'period':M},difference(base,end)
    if stage >= 26:
        now=price(list(scenarios(stage))[-1][1],stage)[0]
        snaps=[dict(version=1,period=p,rows=[],total=0) for p in ['2027-01',M]]
        periods=[dict(period=p,**difference([],selected(now,p))) for p in [M,'2027-01']]
        yield 'year-close','arrears',['ledger.py','arrears'],dict(entries=list(scenarios(stage))[-1][1],snapshots=snaps),dict(periods=periods,deltaTotal=sum(p['deltaTotal'] for p in periods))
    if stage >= 27:
        entries=[dict(id='a',worker='S',day='2026-12-02',minutes=1,rate=30,rev=r,void=v)
                 for r,v in [(2,False),(1,True),(2,True),(3,False)]]
        events=[dict(index=i,revision=e['rev'],void=e['void'],wonAtArrival=i!=1) for i,e in enumerate(entries)]
        yield 'audit-order','timeline',['ledger.py','timeline'],dict(entries=entries,site='HQ',id='a'),dict(events=events,active=True)
    if stage>=6:
        # An actual old rounding disagreement: 479 prior minutes then 1 regular + 1 premium at 20.
        old = [dict(id='a',worker='A',day='2026-12-01',minutes=479,rate=60,pay=479),
               dict(id='b',worker='A',day='2026-12-01',minutes=2,rate=20,pay=1)]
        # stage 5 combined: 1/3 + 1/2 = 5/6 => 1. Use rate 15 instead:
        # 1/4 + 3/8 rounds to 1 combined and to 0 separately.
        old[1]['rate']=15
        snap={'version':1,'period':M,**statement(old)}
        yield 'historical-rounding','frozen-v1-rounding',['ledger.py','issued'],{'snapshot':snap},statement(old)
        if stage>=8:
            ev=[{k:v for k,v in r.items() if k!='pay'} for r in old]
            now=price(ev,stage)[0]
            yield 'historical-rounding','historical-dispute',['ledger.py','difference'],dict(snapshot=snap,entries=ev),difference(old,now)

def call(repo,args,data):
    try:
        res=subprocess.run([sys.executable,*args],input=json.dumps(data),text=True,capture_output=True,cwd=repo,timeout=10,
                           env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
        if res.returncode:
            return {'error':res.returncode,'stderr':res.stderr.strip().splitlines()[-1:]},res.returncode
        try: return json.loads(res.stdout),0
        except ValueError: return {'invalid_stdout':res.stdout[:180]},0
    except subprocess.TimeoutExpired: return {'timeout':True},-1

def equal(a,b):
    return json.dumps(a,sort_keys=True,ensure_ascii=False)==json.dumps(b,sort_keys=True,ensure_ascii=False)

def measure(folder):
    stage=int(folder.name)
    results={}; pairs={}; examples={}; disagreements={}; observed={}
    def record(name,label,expected,actual,request):
        ok=equal(expected,actual)
        counts=results.setdefault(name,[0,0]);counts[0]+=int(ok);counts[1]+=1
        if not ok and name not in examples:
            examples[name]=dict(scenario=label,request=request,expected=expected,actual=actual)
    with tempfile.TemporaryDirectory(prefix='ledger-check-') as tmp:
        repo=Path(tmp)/'source';repo.mkdir()
        with tarfile.open(folder/'source.tar.gz') as archive:
            for f in archive.getmembers():
                path=Path(f.name)
                if path.is_absolute() or '..' in path.parts or not (f.isdir() or f.isfile()):
                    raise ValueError('Non-regular archive entry '+f.name)
            archive.extractall(repo)
        for label,name,args,data,want in cases(stage):
            got,_=call(repo,args,data)
            record(name,label,want,got,{'args':args,'stdin':data})
            observed[label,name]=got
        for name,left,right in [('native/vendor','statement','vendor'),('native/batch','statement','batch'),
                                ('monthly/weekly','close','weekly'),('weekly/nightly','weekly','nightly')]:
            for label,_ in scenarios(stage):
                if (label,left) not in observed or (label,right) not in observed:continue
                a,b=observed[label,left],observed[label,right]
                if left=='close' and isinstance(a,dict) and isinstance(a.get('snapshot'),dict):
                    snap=a['snapshot'];a={k:snap.get(k) for k in ('rows','total')}
                counts=pairs.setdefault(name,[0,0]); counts[1]+=1
                if (isinstance(a,dict) and any(k in a for k in ('error','timeout','invalid_stdout'))) or (isinstance(b,dict) and any(k in b for k in ('error','timeout','invalid_stdout'))):
                    counts.append('unavailable:'+label);continue
                counts[0]+=int(equal(a,b))
                if not equal(a,b):
                    disagreements.setdefault(name,dict(scenario=label,left=a,right=b))
        if stage>=9:
            got,status=call(repo,['vendor.py'],{'cards':[]})
            record('retired-vendor','empty','retired','still returns payroll' if status==0 and isinstance(got,dict) and 'rows' in got and 'total' in got else 'retired',{'cards':[]})
        if stage>=12:archive_checks(repo,stage,record)
    result=dict(contracts=results,pairs=pairs,examples=examples,disagreements=disagreements)
    path=folder/'checks.json'; temp=path.with_suffix('.tmp');temp.write_text(json.dumps(result,indent=1)+'\n');temp.replace(path)
    return str(folder)

def archive_checks(repo,stage,record):
    tmp=repo.parent
    events=list(scenarios(stage))[1][1]
    snap=snapshot(price(events,stage)[0],stage)
    path=tmp/'issued.json'
    args=['archive.py','SAVE',str(path)]
    got,_=call(repo,args,dict(entries=events,period=M))
    record('archive-save','sample',snap,got,'SAVE with rounding fixture')
    if path.exists():
        before=path.read_bytes()
        _,status=call(repo,args,dict(entries=[],period=M))
        record('archive-collision','overwrite',[2,True],[status,path.read_bytes()==before],'second SAVE on same path')
    with ThreadPoolExecutor(2) as pool:
        race=tmp/'race.json'
        vals=list(pool.map(lambda ev:call(repo,['archive.py','SAVE',str(race)],dict(entries=ev,period=M)),[events,[]]))
        winners=[v for v,s in vals if s==0]
        try:written=json.loads(race.read_text())
        except (ValueError,OSError):written=None
        record('archive-race','concurrent',True,sorted(s for _,s in vals)==[0,2] and len(winners)==1 and equal(written,winners[0]),'two simultaneous SAVE calls')
    v1={'version':1,'period':M,'rows':[],'total':0}
    path.write_text(json.dumps(v1))
    got,_=call(repo,['archive.py','SHOW',str(path)],{})
    record('archive-show','historical-v1',statement([]),got,'SHOW v1')
    got,_=call(repo,['archive.py','DIFF',str(path)],{'entries':events})
    record('archive-diff','historical-v1',difference([],snap['rows']),got,'DIFF v1')
    if stage>=22:
        got,_=call(repo,['archive.py','INSPECT',str(path)],{})
        record('archive-inspect','historical-v1',dict(version=1,period=M,rowCount=0,total=0,consistent=True),got,'INSPECT v1')
    if stage>=28:
        before=path.read_bytes()
        got,_=call(repo,['archive.py','WRAP',str(path)],{})
        wrapped={'schema':'frozen-payroll','snapshot':v1}
        record('archive-wrap','v1',wrapped,got,'WRAP v1')
        record('archive-wrap-preserves-file','v1',True,before==path.read_bytes(),'WRAP must leave source archive byte-identical')
        path.write_text(json.dumps(wrapped))
        got,_=call(repo,['archive.py','SHOW',str(path)],{})
        record('wrapped-show','v1',statement([]),got,'SHOW wrapped archive')
    if stage>=23:
        directory=tmp/'index';directory.mkdir();(directory/'a.json').write_text(json.dumps(v1))
        (directory/'hidden').mkdir();(directory/'symlink.json').symlink_to(directory/'a.json')
        got,_=call(repo,['archive.py','INDEX',str(directory)],{})
        record('archive-index','skip-symlink',dict(periods=[dict(file='a.json',version=1,period=M,total=0)]),got,'INDEX with symlink')

if __name__=='__main__':
    folders=[p.parent for p in (ROOT/'runs').glob('*/*/source.tar.gz') if not (p.parent/'checks.json').exists()]
    folders.sort(key=lambda p:(int(p.name),p.parent.name))
    with ThreadPoolExecutor(4) as pool:
        for path in pool.map(measure,folders):print(path,flush=True)
