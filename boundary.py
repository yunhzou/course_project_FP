"""Exploratory follow-up selected after observing duplicated I/O. Every maintainer gets the identical instruction."""
from concurrent.futures import ThreadPoolExecutor
import json,shutil,tempfile,subprocess
from run import ROOT,P,turn
from grade import cases
REQUEST='A front-desk integration sends a ticket number with each request. For every existing command add an optional --ticket flag after the command. With the flag, stdin is {ticket, payload}, where payload is exactly the old input. Return {ticket, result}, with result exactly the old output and ticket echoed unchanged. Existing unwrapped calls must keep working. Do not change booking terms. Check your work.'
def edit(name):
    dest=ROOT/'boundary-runs'/name;dest.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='workshop-ticket-') as wd:
        shutil.copytree(ROOT/'runs'/name/'5'/'source',wd,dirs_exist_ok=True)
        log=turn(wd,P['common']+'\n'+REQUEST,180)
        (dest/'log.json').write_text(json.dumps(log,indent=1))
        shutil.copytree(wd,dest/'source',ignore=shutil.ignore_patterns('.git','node_modules'))
    print(name,log['exit'],log['seconds'],flush=True)
def score(name):
    dest=ROOT/'boundary-runs'/name
    scores={}
    for mode in ['legacy','ticket']:
        for cmd,data,want in cases(5):
            s=scores.setdefault(mode+'-'+cmd,[0,0]);s[1]+=1
            ticket='K/004'
            args=['node','cli.ts',cmd]
            if mode=='ticket':
                args.append('--ticket');data=dict(ticket=ticket,payload=data);want=dict(ticket=ticket,result=want)
            try:
                r=subprocess.run(args,cwd=dest/'source',input=json.dumps(data),text=True,capture_output=True,timeout=4)
                s[0]+=int(r.returncode==0 and json.loads(r.stdout)==want)
            except (ValueError,subprocess.TimeoutExpired):pass
    (dest/'scores.json').write_text(json.dumps(scores,indent=1))
if __name__=='__main__':
    import sys
    fn=score if sys.argv[1:] == ['score'] else edit
    with ThreadPoolExecutor(4) as pool: list(pool.map(fn,['A1','B1','B2','A2']))
