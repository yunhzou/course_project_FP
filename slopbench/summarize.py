"""Summarize SlopCodeBench runs: per-group, per-checkpoint means."""
import json, glob, statistics as st, sys, csv
rows = {}
for f in sorted(glob.glob('outputs/*/checkpoint_results.jsonl')):
    lab = f.split('/')[1]
    rows[lab] = [json.loads(l) for l in open(f) if l.strip()]
def grp(lab):
    prob = 'forge' if lab.startswith('forge_') else 'file_backup'
    g = lab.replace('forge_', '').rsplit('_r', 1)[0]
    return prob, g
keys = ['strict_pass_rate', 'isolated_pass_rate', 'core_pass_rate', 'sloc', 'files',
        'cc_max', 'mass.high_cc_pct', 'verbosity', 'cloned_pct', 'lint_errors', 'duration']
with open('summary_per_checkpoint.csv', 'w', newline='') as fh:
    w = csv.writer(fh); w.writerow(['problem', 'group', 'run', 'checkpoint', 'state'] + keys)
    for lab, rs in rows.items():
        p, g = grp(lab)
        for d in rs:
            w.writerow([p, g, lab, d['idx'], d['state']] + [d.get(k) for k in keys])
for prob, n in (('file_backup', 4), ('forge', 8)):
    print(f'\n== {prob}')
    print('group     ck n  strict  iso  core   sloc files ccmax  eros  verb  lint')
    for g in ('baseline', 'antislop', 'fp'):
        for i in range(n):
            ds = [rs[i] for lab, rs in rows.items() if grp(lab) == (prob, g) and len(rs) > i and rs[i]['state'] == 'ran']
            if not ds: continue
            m = lambda k: st.mean((d.get(k) or 0) for d in ds)
            print(f"{g:9} {i+1}  {len(ds)}  {m('strict_pass_rate'):.2f}  {m('isolated_pass_rate'):.2f} {m('core_pass_rate'):.2f} {m('sloc'):6.0f} {m('files'):4.1f} {m('cc_max'):5.1f}  {m('mass.high_cc_pct'):.2f}  {m('verbosity'):.3f} {m('lint_errors'):5.1f}")
print('\nper-run strict pass by checkpoint')
for lab, rs in rows.items():
    print(f"{lab:20}", ' '.join(f"{d['strict_pass_rate']:.2f}" if d['state']=='ran' else ' ERR' for d in rs))
