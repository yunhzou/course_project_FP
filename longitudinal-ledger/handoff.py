"""Run the same fresh, feature-only maintainer on both complete development histories."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json, shutil, subprocess, tarfile, tempfile
from study import ARMS, HERE, PRIMARY, git, turn

def rebuild(repo, snapshots):
    git(repo, 'init','-q')
    (repo/'.gitignore').write_text('__pycache__/\n*.pyc\n')
    git(repo,'add','.');git(repo,'commit','-qm','Initial repository');git(repo,'tag','v0')
    for folder in snapshots:
        for path in repo.iterdir():
            if path.name=='.git':
                continue
            if path.is_dir(): shutil.rmtree(path)
            else: path.unlink()
        with tarfile.open(folder/'source.tar.gz') as a:
            for item in a.getmembers():
                if not (item.isdir() or item.isfile()) or Path(item.name).is_absolute() or '..' in Path(item.name).parts:
                    raise ValueError(item.name)
            a.extractall(repo)
        git(repo,'add','-A');git(repo,'commit','--allow-empty','-qm','Checkpoint '+folder.name)

def run(arm):
    snapshots=sorted((p.parent for p in (HERE/'runs'/arm).glob('*/run.json')),key=lambda p:int(p.name))
    records=[json.loads((p/'run.json').read_text()) for p in snapshots]
    if sum(r['elapsed'] for r in records if r['completed'])<1800 or len(records)<len(PRIMARY):
        raise ValueError('Development exposure incomplete')
    target=HERE/'handoff'/arm;target.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='ledger-handoff-') as tmp:
        repo=Path(tmp);rebuild(repo,snapshots)
        request=(HERE/'handoff.txt').read_text().strip()
        r=turn(str(repo),'You maintain this payroll product. Work only in this repository using the Python standard library. '+request,600)
        ev=r['events']
        sid=next((e['thread_id'] for e in ev if e.get('type')=='thread.started'),None)
        git(repo,'add','-A')
        (target/'diff.txt').write_bytes(git(repo,'diff','--cached','--stat'))
        git(repo,'commit','--allow-empty','-qm','Cold maintenance')
        (target/'source.tar.gz').write_bytes(git(repo,'archive','--format=tar.gz','HEAD'))
        result=dict(parent=int(snapshots[-1].name),completed=r['exit']==0 and any(e.get('type')=='turn.completed' for e in ev),
                    exit=r['exit'],elapsed=r['seconds'],session=sid)
        (target/'run.json').write_text(json.dumps(result,indent=2)+'\n')
        print(arm,result['completed'],r['seconds'],flush=True)
if __name__=='__main__':
    if (HERE/'handoff').exists():raise SystemExit('Existing follow-up evidence')
    with ThreadPoolExecutor(2) as pool:list(pool.map(run,ARMS))
