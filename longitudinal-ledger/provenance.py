"""Export only the model/effort and number of recorded turns for these study sessions."""
from pathlib import Path
import json
from grade import ROOT
def main():
    records=sorted((ROOT/'runs').glob('*/*/run.json'))+sorted((ROOT/'handoff').glob('*/run.json'))+sorted((ROOT/'migration').glob('*/*/run.json'))
    sessions={}
    for p in records:
        log=json.loads(p.read_text())
        if log['session']:
            sessions.setdefault(log['session'],[]).append(str(p.parent.relative_to(ROOT)))
    base=Path.home()/'.codex/sessions'
    metadata={}
    for sid,stages in sessions.items():
        matches=list(base.glob(f'*/*/*/*{sid}.jsonl'))
        models=set();efforts=set();contexts=0
        for path in matches:
            for line in path.open():
                if '"turn_context"' not in line:continue
                record=json.loads(line)
                if record.get('type')!='turn_context':continue
                context=record['payload']; contexts+=1
                if context.get('model'):models.add(context['model'])
                if context.get('effort'):efforts.add(context['effort'])
        metadata[sid]=dict(checkpoints=stages,model=sorted(models),effort=sorted(efforts),recorded_contexts=contexts)
    (ROOT/'model-evidence.json').write_text(json.dumps(metadata,indent=2)+'\n')
if __name__=='__main__':main()
