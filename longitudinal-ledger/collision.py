"""Check which field wins when both are present, including before clarification."""
import json,tarfile,tempfile
from pathlib import Path
from migration import signals,HERE
if __name__=='__main__':
    out={}
    for arm in ('ordinary','review'):
        for step in (10,15,21):
            folder=HERE/'runs'/arm/str(step)
            if not (folder/'source.tar.gz').exists():continue
            with tempfile.TemporaryDirectory() as wd,tarfile.open(folder/'source.tar.gz') as arch:
                for f in arch.getmembers():
                    if not (f.isfile() or f.isdir()) or Path(f.name).is_absolute() or '..' in Path(f.name).parts:raise ValueError(f.name)
                arch.extractall(wd)
                vals=signals(Path(wd))
                if step<15:vals={k:v for k,v in vals.items() if k=='native' or k.endswith('/ingest')}
                out[f'{arm}/{step}']=vals
    (HERE/'field-collision.json').write_text(json.dumps(out,indent=2)+'\n')
