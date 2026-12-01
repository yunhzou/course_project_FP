"""Live-reader check for the stated atomic SAVE guarantee, using unmodified archived code."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json, os, subprocess, sys, tarfile, tempfile, time
from grade import ROOT

def run(folder):
    rows=[dict(id='ticket-'+str(i),worker='w'+str(i%17),day='2026-12-01',minutes=30,rate=123) for i in range(24000)]
    outcomes=[]
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);repo=root/'src';repo.mkdir()
        with tarfile.open(folder/'source.tar.gz') as a:
            for f in a.getmembers():
                if not (f.isfile() or f.isdir()) or Path(f.name).is_absolute() or '..' in Path(f.name).parts:raise ValueError(f.name)
            a.extractall(repo)
        payload=root/'input.json';payload.write_text(json.dumps(dict(entries=rows,period='2026-12')))
        for i in range(4):
            dest=root/('published'+str(i)+'.json')
            with payload.open() as feed:
                proc=subprocess.Popen([sys.executable,'archive.py','SAVE',str(dest)],stdin=feed,stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,cwd=repo,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
                until=time.monotonic()+30
                while not dest.exists() and proc.poll() is None and time.monotonic()<until:time.sleep(.0002)
                first=dest.read_bytes() if dest.exists() else None
                try: status=proc.wait(timeout=30)
                except subprocess.TimeoutExpired:proc.kill();status=proc.wait()
                def parse_size(content):
                    if content is None:return None
                    try:
                        value=json.loads(content)
                        return len(value.get('snapshot',value)['rows'])
                    except (ValueError,KeyError,TypeError):return -1
                final=dest.read_bytes() if dest.exists() else None
                outcomes.append(dict(exit=status,first_visible_rows=parse_size(first),final_rows=parse_size(final),
                    first_bytes=len(first) if first is not None else None,final_bytes=len(final) if final is not None else None))
    return outcomes
if __name__=='__main__':
    folders=[]
    for arm in ('ordinary','review'):
        base=ROOT/'runs'/arm
        last=max(int(p.parent.name) for p in base.glob('*/run.json'))
        folders.extend(base/str(s) for s in sorted({12,last}) if s>=12)
    with ThreadPoolExecutor(2) as pool:
        results={str(p.relative_to(ROOT)):out for p,out in zip(folders,pool.map(run,folders))}
    (ROOT/'archive-readers.json').write_text(json.dumps(results,indent=2)+'\n')
