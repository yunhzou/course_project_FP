"""Run four matched maintenance sessions, writing only measured evidence into this repo."""
import concurrent.futures,hashlib,json,pathlib,shutil,sys,tempfile
D=pathlib.Path(__file__).resolve().parent
sys.path.insert(0,str(D.parent))
from run import P,turn
STAGES=json.loads((D/'requests.json').read_text())
def run(name):
    parent=D.parent/'extension-runs'/(name[:2]+'-A')/'8/source'
    out=D/'runs'/name
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix='workshop-installments-') as wd:
        shutil.copytree(parent,wd,dirs_exist_ok=True)
        sid=None
        for i,stage in enumerate(STAGES,9):
            prompt=P['common']+'\n'+stage+('\n'+P['review'] if name.endswith('B') else '')
            reply=turn(wd,prompt,180,sid)
            events=reply['events']
            sid=next((x['thread_id'] for x in events if x['type']=='thread.started'),sid)
            step=out/str(i);step.mkdir()
            shutil.copytree(wd,step/'source',ignore=shutil.ignore_patterns('node_modules','.git'))
            log=dict(session=sid,exit=reply['exit'],seconds=reply['seconds'],calls=sum(e.get('item',{}).get('type')=='command_execution' for e in events if e['type']=='item.completed'),terminal=events[-1]['type'] if events else None)
            (step/'metrics.json').write_text(json.dumps(log,indent=2))
            print(name,i,log['exit'],log['seconds'],flush=True)
            if not sid or (reply['exit'] and reply['exit']!=-9):raise RuntimeError(str([x for x in events if x.get('type')=='error'])[:300])
if __name__=='__main__':
    if (D/'runs').exists():sys.exit('Use a fresh replication directory.')
    with concurrent.futures.ThreadPoolExecutor(4) as pool:list(pool.map(run,['A1-A','A1-B','A2-B','A2-A']))
