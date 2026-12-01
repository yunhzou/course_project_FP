"""Tabulate successful model-call time separately from reused behavioral fixtures."""
from pathlib import Path
import csv,json,tarfile
from grade import ROOT

def count_code(folder):
    loc={'product':0,'test':0}
    with tarfile.open(folder/'source.tar.gz') as a:
        for f in a.getmembers():
            if not f.isfile() or not f.name.endswith('.py'):continue
            bucket='test' if any(part.startswith('test') or part.endswith('_test.py') for part in Path(f.name).parts) else 'product'
            loc[bucket]+=len(a.extractfile(f).read().splitlines())
    return loc

def summarize():
    rows=[];summary={}
    for arm in ['ordinary','review']:
        base=ROOT/'runs'/arm
        folders=sorted((f.parent for f in base.glob('*/run.json')),key=lambda p:int(p.name))
        elapsed=0
        for p in folders:
            run=json.loads((p/'run.json').read_text());checks=json.loads((p/'checks.json').read_text())
            if run['completed']:elapsed+=run['elapsed']
            stats=checks['contracts']; code=count_code(p)
            rows.append(dict(arm=arm,step=int(p.name),completed=run['completed'],turn_seconds=run['elapsed'],
                 cumulative_seconds=round(elapsed,2),product_lines=code['product'],test_lines=code['test'],
                 directly_scored_contracts=len(stats),failed_contracts=' '.join(k for k,(a,b) in stats.items() if a<b),
                 fixture_passes=sum(v[0] for v in stats.values()),fixture_calls=sum(v[1] for v in stats.values()),
                 channel_disagreements=' '.join(checks['disagreements'])))
        summary[arm]=dict(successful_model_call_seconds=round(elapsed,2),turns=len(folders),
                          all_completed=all(r['completed'] for r in rows if r['arm']==arm))
    with (ROOT/'checkpoint-summary.csv').open('w') as f:
        writer=csv.DictWriter(f,fieldnames=rows[0],lineterminator='\n');writer.writeheader();writer.writerows(rows)
    (ROOT/'exposure.json').write_text(json.dumps(summary,indent=2)+'\n')
    return rows

def figure():
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.colors import ListedColormap,BoundaryNorm
    from matplotlib.patches import Patch
    data=json.loads((ROOT/'two-card-replay.json').read_text())
    stages=sorted(int(k) for k in data['ordinary'])
    keys=['native','partner','partner_two_files','nightly']
    labels=['Native CLI','Partner CLI','Partner batch','Nightly job']
    cmap=ListedColormap(['#e8ecf0','#acd9c1','#c54c3e','#e9ad45'])
    norm=BoundaryNorm([-.5,.5,1.5,2.5,3.5],cmap.N)
    fig,axes=plt.subplots(2,1,figsize=(max(8.5,len(stages)*.5),4.1))
    for ax,arm in zip(axes,['ordinary','review']):
        cells=[]
        for k in keys:
            row=[]
            for s in stages:
                d=data[arm][str(s)]
                row.append(0 if k not in d else 1 if d[k]==60 else 2 if d[k]==10 else 3)
            cells.append(row)
        ax.imshow(cells,cmap=cmap,norm=norm,aspect='auto',interpolation='nearest')
        ax.set_yticks(range(len(keys)),labels=labels,fontsize=9)
        ax.set_xticks(range(len(stages)),labels=[str(v) for v in stages],fontsize=8)
        ax.tick_params(length=0)
        ax.set_title('Feature request only' if arm=='ordinary' else 'Feature request + design review',loc='left',fontsize=11,fontweight='bold')
        for i in range(1,len(stages)):ax.axvline(i-.5,color='white',lw=.8)
        for i in range(1,len(keys)):ax.axhline(i-.5,color='white',lw=.8)
        for spine in ax.spines.values():spine.set_visible(False)
    axes[-1].set_xlabel('Successive product requests',fontsize=9)
    leg=[Patch(facecolor=cmap(i),label=t) for i,t in enumerate(['Not introduced','60 cents · current revision','10 cents · stale revision'])]
    if any(3 in r for r in cells):leg.append(Patch(facecolor=cmap(3),label='Other / unavailable'))
    fig.legend(handles=leg,loc='lower center',ncol=len(leg),frameon=False,fontsize=9)
    fig.suptitle('Two timecards, one worker: which revision reached payroll?',fontweight='bold',fontsize=15)
    fig.subplots_adjust(left=.17,right=.98,top=.80,bottom=.22,hspace=.62)
    fig.savefig(ROOT/'revision-timeline.png',dpi=175)
    plt.close(fig)

if __name__=='__main__':summarize();figure()
