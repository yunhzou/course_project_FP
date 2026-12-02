import json, glob, os, statistics as st, csv
rows = []
for f in sorted(glob.glob('props/mut/*.json')):
    run = os.path.basename(f)[:-5]
    g = 'reference' if run == 'reference' else run.replace('forge_', '').rsplit('_r', 1)[0]
    try: d = json.load(open(f))
    except Exception: print('UNREADABLE', f); continue
    for rule, v in d.items():
        rows.append(dict(group=g, run=run, rule=rule, routes=v['routes'], baseline_ok=v['baseline_ok'], literal_sites=v['literal_sites'],
                         effective_sites=v['effective_sites'], max_routes_changed=v['max_routes_changed'], single_owner=v['single_owner'],
                         per_site=';'.join(str(s['routes_changed']) for s in v['sites'])))
with open('props/mutation_results.csv', 'w', newline='') as fh:
    w = csv.DictWriter(fh, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
print('rule                  group      runs  single_owner  mean_effective_sites  mean_literal_sites  per-run effective sites')
for rule in ('parse_error', 'unsupported_revision', 'latest', 'revision'):
    for g in ('reference', 'baseline', 'antislop', 'fp'):
        rs = [r for r in rows if r['rule'] == rule and r['group'] == g]
        if not rs: continue
        print(f"{rule:21} {g:10} {len(rs):3}   {sum(r['single_owner'] for r in rs)}/{len(rs)}          {st.mean(r['effective_sites'] for r in rs):5.1f}               {st.mean(r['literal_sites'] for r in rs):5.1f}            {[r['effective_sites'] for r in rs]}")
print('\nper-site route coverage (routes changed by each single mutation; 24 routes total)')
for r in rows:
    if r['group'] != 'reference' and (not r['single_owner'] or r['effective_sites'] > 1):
        print(f"  {r['run']:20} {r['rule']:21} sites: {r['per_site']}")
