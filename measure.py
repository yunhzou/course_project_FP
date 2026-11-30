"""Derive audit evidence from stored artifacts without running an agent."""
import csv,difflib,hashlib,json,re
from pathlib import Path
ROOT=Path(__file__).resolve().parent
def churn(before,after):
    delta=list(difflib.unified_diff(before.splitlines(),after.splitlines(),n=0))
    return sum(l.startswith('+') and not l.startswith('+++') for l in delta),sum(l.startswith('-') and not l.startswith('---') for l in delta)
def save(name,rows):
    with (ROOT/name).open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
def owners(src,patterns):
    """Index anchors for manual call-path review; adapt patterns if replicating with different source."""
    found={k:[] for k in patterns};symbol='(top level)'
    for i,l in enumerate(src.splitlines(),1):
        m=re.match(r'function\*? (\w+)',l)
        if m:symbol=m[1]
        if re.match(r'const command|const commands',l):symbol='dispatch'
        for k,pat in patterns.items():
            if re.search(pat,l):
                found[k].append(f'{symbol}@{i}')
    return {k:' '.join(v) for k,v in found.items()}
def main():
    rows=[];audits=[]
    for collection in ('runs','extension-runs','boundary-runs'):
        for p in sorted((ROOT/collection).rglob('log.json')):
            d=json.loads(p.read_text()); folder=p.parent
            name=folder.relative_to(ROOT/collection).parts[0]
            stage=int(folder.name) if collection!='boundary-runs' else 0
            code=(folder/'source/cli.ts').read_text()
            if stage==1: before=''
            elif stage in [0,6]:before=(ROOT/'runs'/name.split('-')[0]/'5/source/cli.ts').read_text()
            else:before=(folder.parent/str(stage-1)/'source/cli.ts').read_text()
            add,delete=churn(before,code)
            events=d['events']
            rows.append(dict(collection=collection,run=name,stage=stage,session=next(x['thread_id'] for x in events if x['type']=='thread.started'),exit=d['exit'],seconds=d['seconds'],commands=sum(e.get('item',{}).get('type')=='command_execution' for e in events if e['type']=='item.completed'),input_reads=code.count('readFileSync(0'),lines=len(code.splitlines()),added=add,deleted=delete,sha256=hashlib.sha256(code.encode()).hexdigest()))
            if stage in [2,4,5,8]:
                audits.append(dict(collection=collection,run=name,stage=stage,**owners(code,dict(refund=r'\b48\b',allocation=r'Math.min\(refund, (input\.|creditUsed)|Math.min\(input.creditUsed',identity=r'new (Set|Map)',void_filter=r'(if|filter).*\.void',read=r'readFileSync\(0',sum_credit=r'credit \+='))))
    save('measurements.csv',rows);save('source-anchors.csv',audits)
if __name__=='__main__':main()
