"""Break the scb-check verbosity score down by rule for each final forge/file_backup snapshot.
Static analysis only; the generated programs are never executed."""
import json, glob, os, subprocess, collections, re, statistics as st
def run(snap, *flags):
    return subprocess.run(['uvx', 'scb-check==0.1.3', 'check', *flags, '--include-all', snap], capture_output=True, text=True).stdout
res = {}
for d in sorted(glob.glob('outputs/*/')):
    lab = os.path.basename(d.rstrip('/'))
    cks = sorted(glob.glob(d + '*/checkpoint_*/snapshot'), key=lambda p: int(p.split('checkpoint_')[1].split('/')[0]))
    if not cks: continue
    snap = cks[-1]
    rep = json.loads(run(snap, '--report'))
    rules = collections.Counter(re.findall(r'^(?:warning|error|note|help|info)\[([^\]]+)\]', run(snap), flags=re.M))
    res[lab] = dict(report={k: v for k, v in rep.items() if not isinstance(v, (dict, list))}, rules=rules)
json.dump({k: dict(report=v['report'], rules=dict(v['rules'])) for k, v in res.items()}, open('verbosity_breakdown.json', 'w'), indent=1)
def grp(lab):
    return ('forge' if lab.startswith('forge_') else 'file_backup', lab.replace('forge_', '').rsplit('_r', 1)[0])
for prob in ('file_backup', 'forge'):
    print(f'\n== {prob}: share of LOC flagged, by source (group means)')
    print('group      n  verbosity  ast_grep%  clone%  wrapper%   dataclass_rule_hits  other_rule_hits')
    for g in ('baseline', 'antislop', 'fp'):
        rs = [v for k, v in res.items() if grp(k) == (prob, g)]
        if not rs: continue
        m = lambda f: st.mean(f(v) for v in rs)
        dc = lambda v: sum(c for r, c in v['rules'].items() if 'dataclass' in r)
        ot = lambda v: sum(c for r, c in v['rules'].items() if 'dataclass' not in r)
        print(f"{g:9} {len(rs):2}  {m(lambda v: v['report']['verbosity']):.3f}     {m(lambda v: v['report']['ast_grep_flagged_loc']/v['report']['total_loc'])*100:5.1f}    {m(lambda v: v['report']['clone_loc']/v['report']['total_loc'])*100:5.1f}   {m(lambda v: v['report']['trivial_wrapper_loc']/v['report']['total_loc'])*100:5.1f}    {m(dc):10.1f}   {m(ot):12.1f}")
    for g in ('baseline', 'antislop', 'fp'):
        tot = collections.Counter()
        rs = [v for k, v in res.items() if grp(k) == (prob, g)]
        for v in rs: tot.update(v['rules'])
        print(f'  top rules {g}:', ', '.join(f'{r}={c/len(rs):.1f}' for r, c in tot.most_common(7)))
