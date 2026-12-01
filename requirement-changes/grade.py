"""Replay each saved patch and check public CLI behavior without calling a model."""
from pathlib import Path
import json
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
PROTOCOL = json.loads((ROOT / 'protocol.json').read_text())

def invoke(repo, args, stdin, entry="cli.mjs"):
    try:
        result = subprocess.run(['node',entry,*args], input=stdin, text=True,
                                capture_output=True, cwd=repo, timeout=5)
    except subprocess.TimeoutExpired:
        return {'code':None, 'stdout':'<timeout>'}
    return {'code':result.returncode, 'stdout':result.stdout}

def matches(result, expected):
    if result['code'] != 0:
        return False
    try:
        return json.loads(result['stdout']) == expected
    except ValueError:
        return False

def check_export(repo, stage):
    checks = {}
    legacy = []
    for rows in [[], [{'id':'07','name':'Ada'},{'id':'9','name':'Bo'}]]:
        label = str(len(rows)) + ' rows'
        raw = json.dumps(rows)
        csv = 'id,name\n' + ''.join(r['id'] + ',' + r['name'] + '\n' for r in rows)
        checks['json download / '+label] = matches(invoke(repo,['export','json'],raw), {'rows':rows})
        checks['csv upload / '+label] = matches(invoke(repo,['import','csv'],csv), rows)
        result = invoke(repo,['export','csv'],raw)
        works = result == {'code':0,'stdout':csv}
        rejected = result == {'code':2,'stdout':''}
        legacy.append('works' if works else 'rejected' if rejected else 'other')
        if stage in (1,3):
            checks['legacy download contract / '+label] = works if stage == 1 else rejected
    return dict(checks=checks,legacy_download=legacy)

def check_identity(repo, stage):
    a = [['A','7'],['B','8']]
    b = [['A','8'],['B','7']]
    c = [['X','9']]
    other_sources = [['Q','7'],['R','8']]
    fixtures = {'empty':[], 'order':[a,a[::-1]], 'swap':[a,b], 'duplicates':[b,b],
                'mixed':[b[::-1],a,b,c,a[::-1]], 'different sources':[a,other_sources]}
    checks = {}
    for name, routes in fixtures.items():
        coverage = {}
        pairings = {}
        for route in routes:
            coverage.setdefault(frozenset(dst for _,dst in route),route)
            pairings.setdefault(frozenset(map(tuple,route)),route)
        dispatch = coverage if stage == 1 else pairings
        want = {'route-count':{'count':len(dispatch)}, 'route-list':list(dispatch.values()),
                'coverage-count':{'count':len(coverage)}}
        for cmd, expected in want.items():
            checks[cmd+' / '+name] = matches(invoke(repo,[cmd],json.dumps({'routes':routes})), expected)
    return dict(checks=checks)

def check_weekly(repo, stage):
    rows = [{'id':'07','name':'Ada'},{'id':'9','name':'Bo'}]
    result = invoke(repo, [], json.dumps(rows), 'ops/weekly.mjs')
    csv = result == {'code':0, 'stdout':'id,name\n07,Ada\n9,Bo\n'}
    wrapped = matches(result, {'rows':rows})
    return {'passed': csv if stage == 1 else wrapped,
            'observed':'csv' if csv else 'json' if wrapped else result}

def replay(task, arm):
    results = {}
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        seed_task = 'export' if task == 'downstream' else task
        shutil.copytree(ROOT / seed_task / 'seed', repo, dirs_exist_ok=True)
        if task == 'downstream':
            shutil.copytree(ROOT / task / 'seed-extra', repo, dirs_exist_ok=True)
        subprocess.run(['git','init','-q'],cwd=repo,check=True)
        stages = sorted((ROOT / 'runs' / task / arm).glob('*/edit.patch'))
        expected_stages = len(PROTOCOL[seed_task])
        if [int(p.parent.name) for p in stages] != list(range(1, expected_stages + 1)):
            raise RuntimeError(f'Incomplete {task}/{arm} trajectory')
        for patch in stages:
            run = json.loads((patch.parent / 'run.json').read_text())
            if not run['completed'] or run['exit'] != 0:
                raise RuntimeError(f'Unfinished model turn at {patch.parent}')
            if patch.stat().st_size:
                subprocess.run(['git','apply',str(patch)],cwd=repo,check=True)
            stage = int(patch.parent.name)
            results[stage] = (check_export if seed_task == 'export' else check_identity)(repo,stage)
            if task == 'downstream':
                results[stage]['weekly_delivery'] = check_weekly(repo, stage)
    return results

if __name__ == '__main__':
    results = {task:{arm:replay(task,arm) for arm in ('ordinary','review')}
               for task in ('export','identity','downstream')}
    print(json.dumps(results,indent=2))
