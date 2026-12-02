"""Figures for the report. Drawn at print size (ACM two-column: 85 mm column, 178 mm text width)."""
import csv, json, statistics as st
from collections import defaultdict
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

MM = 1 / 25.4
plt.rcParams.update({'font.size': 7, 'axes.linewidth': 0.5, 'font.family': 'sans-serif', 'axes.spines.top': False,
                     'axes.spines.right': False, 'xtick.major.width': 0.5, 'ytick.major.width': 0.5,
                     'xtick.major.size': 2.5, 'ytick.major.size': 2.5, 'pdf.fonttype': 42})
STYLE = {'baseline': dict(color='#222222', marker='s', ls='-', label='Baseline'),
         'antislop': dict(color='#2b6f9e', marker='^', ls='--', label='Anti-slop'),
         'fp': dict(color='#a3214f', marker='o', ls='-', label='Functional')}

rows = list(csv.DictReader(open('../slopbench/summary_per_checkpoint.csv')))
data = defaultdict(lambda: defaultdict(list))  # (problem, group, metric) -> ckpt -> values
for r in rows:
    for k in ('strict_pass_rate', 'sloc', 'mass.high_cc_pct', 'verbosity', 'cc_max'):
        data[(r['problem'], r['group'], k)][int(r['checkpoint'])].append(float(r[k] or 0))

def panel(ax, prob, metric, ylabel, scale=1.0, labels=None, yticks=None, ylim=None):
    for g, s in STYLE.items():
        d = data[(prob, g, metric)]; xs = sorted(d)
        mean = [st.mean(d[x]) * scale for x in xs]
        lo = [min(d[x]) * scale for x in xs]; hi = [max(d[x]) * scale for x in xs]
        ax.fill_between(xs, lo, hi, color=s['color'], alpha=0.12, lw=0)
        ax.plot(xs, mean, color=s['color'], marker=s['marker'], ls=s['ls'], lw=1.0, ms=2.8)
        if labels and g in labels:
            x, y, ha = labels[g]; ax.text(x, y, s['label'], color=s['color'], ha=ha, va='center', fontsize=6.5)
    ax.set_xlabel('Checkpoint'); ax.set_ylabel(ylabel); ax.set_xticks(sorted(d))
    if yticks is not None: ax.set_yticks(yticks)
    if ylim: ax.set_ylim(*ylim)

fig, axes = plt.subplots(1, 3, figsize=(178 * MM, 52 * MM))
panel(axes[0], 'forge', 'mass.high_cc_pct', 'Erosion', labels={'baseline': (4.6, 0.67, 'center'), 'antislop': (2.2, 0.03, 'left'), 'fp': (5.6, 0.36, 'center')},
      yticks=[0, 0.2, 0.4, 0.6, 0.8], ylim=(-0.03, 0.9))
panel(axes[1], 'forge', 'sloc', 'Source lines', yticks=[0, 500, 1000, 1500, 2000], ylim=(0, 2000),
      labels={'baseline': (8.3, 800, 'left'), 'antislop': (8.3, 1150, 'left'), 'fp': (8.3, 1750, 'left')})
axes[1].set_xlim(0.6, 11.2)
panel(axes[2], 'forge', 'strict_pass_rate', 'Tests passed (%)', scale=100, yticks=[80, 85, 90, 95, 100], ylim=(80, 100.5))
for ax, letter in zip(axes, 'abc'):
    ax.text(-0.2, 1.06, letter, transform=ax.transAxes, fontweight='bold', fontsize=8, va='bottom')
fig.tight_layout(pad=0.4, w_pad=1.6)
fig.savefig('figures/forge_trajectories.pdf')

# Figure 2: what the verbosity score counts (forge, final checkpoint)
vb = json.load(open('../slopbench/verbosity_breakdown.json'))
agg = defaultdict(lambda: [[], []])
for run, v in vb.items():
    if not run.startswith('forge_'): continue
    g = run.replace('forge_', '').rsplit('_r', 1)[0]
    dc = sum(c for r, c in v['rules'].items() if 'dataclass' in r); ot = sum(c for r, c in v['rules'].items() if 'dataclass' not in r)
    agg[g][0].append(dc); agg[g][1].append(ot)
fig, ax = plt.subplots(figsize=(85 * MM, 42 * MM))
gs = ['baseline', 'antislop', 'fp']; ys = [2, 1, 0]
other = [st.mean(agg[g][1]) for g in gs]; dcs = [st.mean(agg[g][0]) for g in gs]
ax.barh(ys, other, color='#9a9a9a', height=0.55)
ax.barh(ys, dcs, left=other, color='#a3214f', height=0.55)
ax.set_yticks(ys); ax.set_yticklabels([STYLE[g]['label'] for g in gs]); ax.set_xlabel('Rule findings per program')
ax.set_xticks([0, 50, 100, 150, 200, 250]); ax.set_xlim(0, 255)
ax.text(other[2] / 2, 0, 'other rules', color='white', ha='center', va='center', fontsize=6.5)
ax.text(other[2] + dcs[2] / 2, 0, 'dataclass rules', color='white', ha='center', va='center', fontsize=6.5)
fig.tight_layout(pad=0.4)
fig.savefig('figures/verbosity_rules.pdf')
print('other', other, 'dataclass', dcs)
