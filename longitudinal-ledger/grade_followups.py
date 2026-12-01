"""Recheck the original product contract after independent maintenance changes."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json,shutil,tempfile
from grade import ROOT,measure

def score(item):
    folder,stage=item
    with tempfile.TemporaryDirectory(prefix='ledger-followup-regression-') as td:
        checkpoint=Path(td)/str(stage);checkpoint.mkdir()
        shutil.copyfile(folder/'source.tar.gz',checkpoint/'source.tar.gz')
        measure(checkpoint)
        shutil.copyfile(checkpoint/'checks.json',folder/'original-contracts.json')

if __name__=='__main__':
    todo=[]
    for arm in ('ordinary','review'):
        h=ROOT/'handoff'/arm
        stage=json.loads((h/'run.json').read_text())['parent']
        todo.extend([(h,stage),(ROOT/'migration'/arm/'2',stage)])
    with ThreadPoolExecutor(4) as pool:list(pool.map(score,todo))
