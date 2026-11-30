"""Run four independent Codex sessions and capture each real edit before advancing."""
import concurrent.futures, hashlib, json, os, pathlib, shutil, signal, subprocess, tempfile, time
ROOT = pathlib.Path(__file__).resolve().parent
P = json.loads((ROOT/'protocol.json').read_text())
CLI = '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex'
RUNS = ROOT/'runs'
def turn(cwd, prompt, budget, sid=None, readonly=False):
    args = [CLI,'exec','--sandbox','read-only' if readonly else 'workspace-write']
    if sid: args.append('resume')
    args += ['--ignore-user-config','--skip-git-repo-check','--json','-m',P['model'],'-c','model_reasoning_effort="medium"']
    if sid: args.append(sid)
    start = time.monotonic()
    proc = subprocess.Popen(args+[prompt],cwd=cwd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
    try: out, err = proc.communicate(timeout=budget)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid,signal.SIGKILL)
        out, err = proc.communicate()
    events = []
    for ln in out.splitlines():
        try: events.append(json.loads(ln))
        except ValueError: pass
    return dict(seconds=round(time.monotonic()-start,2), exit=proc.returncode, events=events,
                warnings=err.decode(errors='replace')[-4000:])
def run(name):
    dest=RUNS/name
    dest.mkdir(exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='workshop-study-') as wd:
        sid=None
        for i,request in enumerate(P['stages'],1):
            folder=dest/str(i); folder.mkdir()
            prompt=P['common']+'\n'+request+('\n'+P['review'] if name.startswith('B') else '')
            log=turn(wd,prompt,P['budget_seconds'],sid)
            (folder/'log.json').write_text(json.dumps(log,indent=1))
            sid=next((e['thread_id'] for e in log['events'] if e.get('type')=='thread.started'),sid)
            shutil.copytree(wd,folder/'source',ignore=shutil.ignore_patterns('.git','node_modules'))
            print(name,i,log['exit'],log['seconds'],flush=True)
            if not sid or (i==1 and not any((folder/'source').iterdir()) and log['exit']>0):
                raise RuntimeError('Failed to initialize '+name)
        (dest/'probe.json').write_text(json.dumps(turn(wd,P['probe'],60,readonly=True),indent=1))
if __name__=='__main__':
    RUNS.mkdir(exist_ok=True)
    if any(RUNS.iterdir()): raise SystemExit('Existing runs found. Preserve them; use a new study directory for replication.')
    files=['protocol.json','rubric.md','grade.py','run.py']
    (ROOT/'frozen.json').write_text(json.dumps({f:hashlib.sha256((ROOT/f).read_bytes()).hexdigest() for f in files}, indent=2))
    with concurrent.futures.ThreadPoolExecutor(4) as pool: list(pool.map(run,['A1','B1','B2','A2']))
