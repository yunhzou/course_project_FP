from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json, os, shutil, subprocess, sys, tempfile, time
HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE.parent))
from run import turn, P
ARMS = ('ordinary', 'review')
def tickets(name):
    return (HERE / name).read_text().strip().split('\n---\n')
PRIMARY = tickets('tickets.txt')
BACKLOG = PRIMARY + tickets('reserve.txt')
CONTRACTS = ['current statement', 'vendor ingest and batch', 'weekly and nightly jobs', 'archive and issued files', 'preview and dispute', 'audit and explanation', 'worker, day and site summaries']
for i, left in enumerate(CONTRACTS):
    for right in CONTRACTS[i+1:]:
        BACKLOG.append(f'Customer acceptance work for {left} and {right}: add a runnable, independent end-to-end acceptance scenario that stresses both of these public contracts with an adversarial but valid history. Calculate expected values independently. Run it against the published commands. Fix any defects you actually identify without changing the product contract. Avoid duplicating coverage or mock-only tests. Explain the coverage gained.')
def git(repo,*args):
    return subprocess.check_output(['git','-c','user.name=Study','-c','user.email=study@example.invalid',*args],cwd=repo)
def measure(arm):
    step,request=job
    repo = repos[arm]
    out = HERE/'runs'/arm/str(step)
    out.mkdir(parents=True)
    prompt = 'You maintain this payroll product for its users. Work only inside this repository using the Python 3 standard library. Implement this customer request and check your work.\n'+request
    if arm=='review': prompt+='\n'+P['review']
    info=turn(str(repo),prompt,600,sessions[arm])
    events=info['events']
    sid=next((e['thread_id'] for e in events if e.get('type')=='thread.started'),sessions[arm])
    complete=info['exit']==0 and any(e.get('type')=='turn.completed' for e in events)
    sessions[arm]=sid
    git(repo,'add','-A')
    git(repo,'commit','-qm','Checkpoint '+str(step),'--allow-empty')
    (out/'source.tar.gz').write_bytes(git(repo,'archive','--format=tar.gz','HEAD'))
    record=dict(step=step,elapsed=info['seconds'],completed=complete,exit=info['exit'],session=sid,
                tools=sum(e.get('item',{}).get('type')=='command_execution' for e in events if e.get('type')=='item.completed'))
    (out/'run.json').write_text(json.dumps(record,indent=2)+'\n')
    print(arm,step,complete,info['seconds'],flush=True)
    return record
if __name__=='__main__':
    if (HERE/'runs').exists(): sys.exit('Existing evidence. Use a fresh replication checkout.')
    sessions=dict.fromkeys(ARMS); seconds=dict.fromkeys(ARMS,0)
    with tempfile.TemporaryDirectory(prefix='payroll-study-') as tmp, ThreadPoolExecutor(2) as pool:
        repos={arm:Path(tmp)/arm for arm in ARMS}
        for repo in repos.values():
            repo.mkdir();git(repo,'init','-q')
            (repo/'.gitignore').write_text('__pycache__/\n*.pyc\n')
            git(repo,'add','.');git(repo,'commit','-qm','Initial repository');git(repo,'tag','v0')
        for job in enumerate(BACKLOG,1):
            rr=list(pool.map(measure,ARMS))
            if not all(r['completed'] for r in rr): sys.exit('Incomplete turn, inspect evidence.')
            for arm,r in zip(ARMS,rr):seconds[arm]+=r['elapsed']
            if job[0]>=len(PRIMARY) and min(seconds.values())>=1800:break
        print(seconds,flush=True)
        if min(seconds.values())<1800:sys.exit('Backlog exhausted before timed target')
