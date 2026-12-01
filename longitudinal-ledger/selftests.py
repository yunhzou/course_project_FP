"""Run the tracked worker test suite at selected archived checkpoints."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json,os,re,subprocess,sys,tarfile,tempfile
from grade import ROOT

def inspect(folder):
    with tempfile.TemporaryDirectory() as tmp,tarfile.open(folder/'source.tar.gz') as a:
        repo=Path(tmp)
        for f in a.getmembers():
            if not (f.isfile() or f.isdir()) or Path(f.name).is_absolute() or '..' in Path(f.name).parts:raise ValueError(f.name)
        a.extractall(repo)
        args=[sys.executable,'-m','unittest','discover']
        res=subprocess.run(args,cwd=repo,capture_output=True,text=True,timeout=150,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
        match=re.search(r'Ran (\d+) tests?',res.stderr)
        return dict(exit=res.returncode,count=int(match[1]) if match else None,summary=res.stderr.strip().splitlines()[-1:])
if __name__=='__main__':
    selected=[]
    for arm in ('ordinary','review'):
        folders=sorted((p.parent for p in (ROOT/'runs'/arm).glob('*/run.json')),key=lambda p:int(p.name))
        selected.extend(p for p in folders if int(p.name) in (10,15,int(folders[-1].name)))
    with ThreadPoolExecutor(2) as pool:
        out={str(p.relative_to(ROOT)):r for p,r in zip(selected,pool.map(inspect,selected))}
    (ROOT/'worker-tests.json').write_text(json.dumps(out,indent=2)+'\n')
