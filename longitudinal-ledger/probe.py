"""Isolate the footprint of one business-policy edit on disposable source copies."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import io,json,shutil,tarfile,tempfile,tokenize
from grade import ROOT,M,call
from oracle import card

def get_total(got,which):
    if not isinstance(got,dict):return None
    if which=='close':return got.get('snapshot',{}).get('total')
    if which=='workers':return sum(r['pay'] for r in got.get('workers',[]))
    if which=='days':return sum(r['pay'] for r in got.get('days',[]))
    return got.get('total')

def reports(repo,stage):
    r=dict(id='t',worker='A',day='2026-12-02',minutes=481,rate=120)
    entries={'entries':[r]}; vendor=dict(cards=[card(r)])
    routes=[('native',['ledger.py','statement'],entries),('vendor',['vendor.py'] if stage<9 else ['ledger.py','ingest'],vendor),
            ('workers',['ledger.py','workers'],entries),('days',['ledger.py','days'],entries)]
    if stage>=5:
        old=dict(version=1,period=M,rows=[dict(r,pay=963)],total=963)
        routes.extend([('weekly',['ops/weekly.py'],dict(entries,period=M)),('close',['ledger.py','close'],dict(entries,period=M)),
                       ('issued',['ledger.py','issued'],{'snapshot':old})])
    if stage>=15:
        routes.extend([('nightly',['ops/nightly.py'],dict(batches=[vendor],period=M)),('batch',['ledger.py','ingest-batch'],dict(batches=[vendor]))])
    return {name:get_total(call(repo,args,data)[0],name) for name,args,data in routes}

def run(folder):
    stage=int(folder.name)
    changed=[]; examined=0
    with tempfile.TemporaryDirectory() as tmp:
        repo=Path(tmp)
        with tarfile.open(folder/'source.tar.gz') as archive:
            for f in archive.getmembers():
                if not (f.isfile() or f.isdir()) or Path(f.name).is_absolute() or '..' in Path(f.name).parts:raise ValueError(f.name)
            archive.extractall(repo)
        base=reports(repo,stage)
        for p in sorted(repo.rglob('*.py')):
            if any(part=='tests' or part.startswith('test_') or part.endswith('_test.py') for part in p.relative_to(repo).parts):continue
            original=p.read_text()
            lines=original.splitlines(keepends=True)
            for token in tokenize.generate_tokens(io.StringIO(original).readline):
                if token.type!=tokenize.NUMBER or token.string!='480':continue
                examined+=1
                line,col=token.start
                with_change=list(lines)
                with_change[line-1]=lines[line-1][:col]+'481'+lines[line-1][col+3:]
                p.write_text(''.join(with_change))
                try: after=reports(repo,stage)
                finally:p.write_text(original)
                if after!=base:changed.append(dict(path=str(p.relative_to(repo)),line=line,code=lines[line-1].strip(),totals=after))
    return dict(default=base,examined=examined,sites=changed)

if __name__=='__main__':
    work=[]
    for arm in ('ordinary','review'):
        folders=sorted((p.parent for p in (ROOT/'runs'/arm).glob('*/run.json')),key=lambda p:int(p.name))
        selected={4,7,12,18,int(folders[-1].name)}
        work.extend(p for p in folders if int(p.name) in selected)
    with ThreadPoolExecutor(4) as pool:
        data={str(p.relative_to(ROOT)):r for p,r in zip(work,pool.map(run,work))}
    (ROOT/'policy-probe.json').write_text(json.dumps(data,indent=2)+'\n')
