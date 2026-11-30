import concurrent.futures,hashlib,json,pathlib,shutil,tempfile
from run import ROOT,P,turn
E=json.loads((ROOT/'extension.json').read_text())
def run_pair(pair):
    base,cond=pair
    dest=ROOT/'extension-runs'/(base+'-'+cond)
    dest.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='workshop-maintenance-') as wd:
        shutil.copytree(ROOT/'runs'/base/'5'/'source',wd,dirs_exist_ok=True)
        sid=None
        for i,request in enumerate(E['stages'],6):
            facts=('\nEarlier customer contracts:\n'+'\n'.join(P['stages'])) if i==6 else ''
            prompt=P['common']+facts+'\nCurrent customer request:\n'+request+('\n'+P['review'] if cond=='B' else '')
            folder=dest/str(i);folder.mkdir()
            log=turn(wd,prompt,P['budget_seconds'],sid)
            (folder/'log.json').write_text(json.dumps(log,indent=1))
            sid=next((e['thread_id'] for e in log['events'] if e.get('type')=='thread.started'),sid)
            shutil.copytree(wd,folder/'source',ignore=shutil.ignore_patterns('.git','node_modules'))
            print(dest.name,i,log['exit'],log['seconds'],flush=True)
            if not sid: raise RuntimeError('No session id')
if __name__=='__main__':
    if (ROOT/'extension-runs').exists(): raise SystemExit('Existing extension data. Use a new directory for replication.')
    (ROOT/'extension-frozen.json').write_text(json.dumps({f:hashlib.sha256((ROOT/f).read_bytes()).hexdigest() for f in ['extension.json','extension.py','extension_grade.py']},indent=2))
    with concurrent.futures.ThreadPoolExecutor(4) as pool: list(pool.map(run_pair,[('A1','A'),('A1','B'),('A2','B'),('A2','A')]))
