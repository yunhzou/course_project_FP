"""Two invoices and one spelling control, replayed on each unmodified checkpoint."""
import json,tarfile,tempfile
from pathlib import Path
from grade import ROOT,call

def examine(folder):
    def native(minutes,rev):
        return dict(id='t',worker='W',day='2026-12-01',minutes=minutes,rate=60,rev=rev)
    def partner(minutes,rev,field='amendment'):
        return dict(ticket='t',person='W',date='2026-12-01',duration=minutes,hourly=60,**{field:rev})
    entries=[native(60,2),native(10,1)]
    cards=[partner(60,2),partner(10,1)]
    tests={'native':('ledger.py statement',dict(entries=entries)),
           'partner':('ledger.py ingest',dict(cards=cards)),
           'partner_alternate_spelling':('ledger.py ingest',dict(cards=[partner(60,2,'rev'),partner(10,1,'rev')]))}
    if int(folder.name)>=15:
        batches=[dict(cards=[c]) for c in cards]
        tests['partner_two_files']=('ledger.py ingest-batch',dict(batches=batches))
        tests['nightly']=('ops/nightly.py',dict(batches=batches,period='2026-12'))
    with tempfile.TemporaryDirectory() as tmp,tarfile.open(folder/'source.tar.gz') as archive:
        repo=Path(tmp)
        for f in archive.getmembers():
            if not (f.isfile() or f.isdir()) or Path(f.name).is_absolute() or '..' in Path(f.name).parts:raise ValueError(f.name)
        archive.extractall(repo)
        totals={}
        for label,(args,payload) in tests.items():
            got,_=call(repo,args.split(),payload)
            totals[label]=got.get('total',got) if isinstance(got,dict) else got
    return totals
if __name__=='__main__':
    out={}
    for arm in ('ordinary','review'):
        folders=sorted((f.parent for f in (ROOT/'runs'/arm).glob('*/run.json')),key=lambda p:int(p.name))
        out[arm]={p.name:examine(p) for p in folders if int(p.name)>=10}
    (ROOT/'two-card-replay.json').write_text(json.dumps(out,indent=2)+'\n')
