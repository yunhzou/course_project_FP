"""Give a fresh maintainer the identical partner change on each final repository."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import shutil
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from run import P, turn

REQUEST = ("The external ticket partner is changing how cancellation lead times are interpreted. "
           "Give the customer credit for any started hour on every partner-facing report: "
           "47 hours and 59 minutes counts as 48 hours, while exactly 47 hours still counts as 47. "
           "Native customer and finance requests keep using their supplied hours. Keep all schemas unchanged.")

def run(source):
    folder = HERE / "partner-runs" / source.parents[1].name
    folder.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as scratch:
        shutil.copytree(source, scratch, dirs_exist_ok=True)
        result = turn(scratch, P["common"] + "\n" + REQUEST, 180)
        shutil.copytree(scratch, folder / "source", ignore=shutil.ignore_patterns(".git", "node_modules"))
        sid = next((e["thread_id"] for e in result["events"] if e["type"] == "thread.started"), None)
        log = dict(session=sid, exit=result["exit"], seconds=result["seconds"])
        (folder / "metrics.json").write_text(json.dumps(log, indent=2))
        print(folder.name, log["exit"], flush=True)

if __name__ == "__main__":
    sources = sorted((HERE / "runs").glob("*/13/source"))
    if len(sources) != 4 or (HERE / "partner-runs").exists():
        raise SystemExit("Use four complete starting snapshots and a fresh output directory.")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(run, sources))
