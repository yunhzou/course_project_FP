"""Exploratory change-impact test. Generated source snapshots stay untouched."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
HOURS = re.compile(r'Math\.floor\(\s*(?:\w+\.)?minutes\s*/\s*60\s*\)')

def refunds(cwd):
    common = dict(ref="R", paid=100, seats=1, kind="standard", tender="mixed", voucher=0)
    line = dict(common, revision="a", minutes=2879, cancelled=1)
    ticket = dict(common, parts=[dict(code="a", units=1, minutes=2879)])
    outputs = {}
    for name, payload in [("reconcile", dict(lines=[line])), ("payout", dict(tickets=[ticket]))]:
        raw = subprocess.check_output(["node", "cli.ts", name], cwd=cwd, input=json.dumps(payload), text=True)
        outputs[name] = json.loads(raw)["rows"][0]["refund"]
    return outputs

def inspect(source):
    files = sorted(source.rglob("*.ts"))
    sites = [(path.relative_to(source), match.start(), match.end(), text.count("\n", 0, match.start()) + 1)
             for path in files for text in [path.read_text()] for match in HOURS.finditer(text)]
    variants = {}
    groups = [[i] for i in range(len(sites))] + [list(range(len(sites)))]
    for group in groups:
        with tempfile.TemporaryDirectory() as scratch:
            clone = Path(scratch) / "src"
            shutil.copytree(source, clone)
            for i in reversed(group):
                rel, start, end, _ = sites[i]
                path = clone / rel
                text = path.read_text()
                path.write_text(text[:start] + text[start:end].replace("floor", "ceil") + text[end:])
            key = ", ".join(f"{sites[i][0]}:{sites[i][3]}" for i in group)
            variants[key] = refunds(clone)
    return dict(original=refunds(source), sites=len(sites), variants=variants)

if __name__ == "__main__":
    results = {p.parents[1].name: inspect(p) for p in sorted((ROOT / "runs").glob("*/13/source"))}
    if len(results) != 4:
        raise SystemExit("All four final snapshots must exist.")
    (ROOT / "partner-probe.json").write_text(json.dumps(results, indent=2) + "\n")
