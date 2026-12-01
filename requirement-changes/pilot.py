"""Run the two fixed tasks on tagged repositories. Preserve a patch for every edit."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from run import turn

PROTOCOL = json.loads((ROOT / 'protocol.json').read_text())

def git(repo, *args):
    return subprocess.check_output(['git', '-c', 'user.name=Pilot', '-c',
        'user.email=pilot@example.invalid', *args], cwd=repo)

def run(job):
    task, arm = job
    target = ROOT / 'runs' / task / arm
    target.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='change-pilot-') as tmp:
        repo = Path(tmp)
        seed_task = 'export' if task == 'downstream' else task
        shutil.copytree(ROOT / seed_task / 'seed', repo, dirs_exist_ok=True)
        if task == 'downstream':
            shutil.copytree(ROOT / task / 'seed-extra', repo, dirs_exist_ok=True)
        git(repo, 'init', '-q')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'Initial working version')
        git(repo, 'tag', 'v1')
        sid = None
        for stage, request in enumerate(PROTOCOL[seed_task], 1):
            before = git(repo, 'rev-parse', 'HEAD').decode().strip()
            prompt = PROTOCOL['common'] + '\n' + request
            if arm == 'review':
                prompt += '\n' + PROTOCOL['review']
            reply = turn(str(repo), prompt, 180, sid)
            events = reply['events']
            sid = next((e['thread_id'] for e in events if e.get('type') == 'thread.started'), sid)
            step = target / str(stage)
            step.mkdir()
            git(repo, 'add', '-A')
            (step / 'edit.patch').write_bytes(git(repo, 'diff', '--cached', '--binary', before))
            git(repo, 'commit', '--allow-empty', '-qm', f'Checkpoint {stage}')
            log = dict(exit=reply['exit'], seconds=reply['seconds'], session=sid,
                       completed=any(e.get('type') == 'turn.completed' for e in events))
            (step / 'run.json').write_text(json.dumps(log, indent=2)+'\n')
            print(task, arm, stage, log['exit'], flush=True)
            if not sid or not log['completed']:
                break

if __name__ == '__main__':
    if sys.argv[1:] not in ([], ['--downstream']):
        sys.exit('Usage: pilot.py [--downstream]')
    tasks = ('downstream',) if sys.argv[1:] else ('export', 'identity')
    if any((ROOT / 'runs' / task).exists() for task in tasks):
        sys.exit('Use a fresh output directory for the selected task(s).')
    jobs = [(task, arm) for task in tasks for arm in ('ordinary', 'review')]
    with ThreadPoolExecutor(len(jobs)) as pool:
        list(pool.map(run, jobs))
