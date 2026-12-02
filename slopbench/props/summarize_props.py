import json, glob, os, statistics as st, csv
rows = []
for f in sorted(glob.glob('props/results/forge_*_ck*.json')):
    lab = os.path.basename(f)[:-5]; run, ck = lab.rsplit('_ck', 1)
    g = run.replace('forge_', '').rsplit('_r', 1)[0]
    try: d = json.load(open(f))
    except Exception: print('UNREADABLE', f); continue
    for p, rs in d.items():
        n = len(rs); ok = sum(rs.values())
        kind = 'all_pass' if ok == n else ('all_fail' if ok == 0 else 'split')
        rows.append(dict(group=g, run=run, ckpt=int(ck), prop=p, routes=n, routes_ok=ok, kind=kind,
                         failing=';'.join(r for r, v in rs.items() if not v)))
with open('props/property_results.csv', 'w', newline='') as fh:
    w = csv.DictWriter(fh, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
for ck in (7, 8):
    print(f'\n== checkpoint {ck}: per property, runs by outcome (all_pass / split / all_fail) and mean share of routes that comply')
    props = sorted({r['prop'] for r in rows if r['ckpt'] == ck})
    print(f"{'property':28}" + ''.join(f"{g:>22}" for g in ('baseline', 'antislop', 'fp')))
    for p in props:
        line = f'{p:28}'
        for g in ('baseline', 'antislop', 'fp'):
            rs = [r for r in rows if r['ckpt'] == ck and r['prop'] == p and r['group'] == g]
            c = lambda k: sum(r['kind'] == k for r in rs)
            share = st.mean(r['routes_ok'] / r['routes'] for r in rs) if rs else float('nan')
            line += f"   {c('all_pass')}/{c('split')}/{c('all_fail')}  ({share*100:3.0f}%)   "
        print(line)
    print('  totals (property x run cells):')
    for g in ('baseline', 'antislop', 'fp'):
        rs = [r for r in rows if r['ckpt'] == ck and r['group'] == g]
        runs = len({r['run'] for r in rs})
        print(f"   {g:9} runs={runs} all_pass={sum(r['kind']=='all_pass' for r in rs)} split={sum(r['kind']=='split' for r in rs)} all_fail={sum(r['kind']=='all_fail' for r in rs)}  failing route-checks={sum(r['routes']-r['routes_ok'] for r in rs)}/{sum(r['routes'] for r in rs)}")
print('\nsplit cells in detail:')
for r in rows:
    if r['kind'] == 'split': print(f"  {r['run']:20} ck{r['ckpt']} {r['prop']:26} {r['routes_ok']}/{r['routes']}  fails: {r['failing'][:110]}")
