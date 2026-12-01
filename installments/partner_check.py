"""Check the real follow-up edits against the partner change and native regressions."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import subprocess
from check import HERE, cases, previous_suite

def adjust(obj):
    if isinstance(obj, list):
        for item in obj:
            adjust(item)
    elif isinstance(obj, dict):
        if "minutes" in obj:
            hour = obj["minutes"] // 60
            obj["minutes"] = max(0, hour * 60 - 1)
        for value in obj.values():
            adjust(value)

def fixtures():
    for command, data, expected in list(cases(13)) + list(previous_suite(8)):
        if command in ("payout", "reconcile"):
            # Supply a lead time the new contract maps to the original fixture's hour.
            data = deepcopy(data)
            adjust(data)
        yield command, data, expected
    for minutes, refund in [(0, 0), (660, 0), (661, 50), (720, 50), (2820, 50), (2821, 100), (2879, 100), (2880, 100)]:
        common = dict(ref="R", paid=100, seats=1, kind="standard", tender="mixed", voucher=0)
        row = dict(id="R", refund=refund, fee=100-refund, cash=refund, credit=0)
        totals = dict(fees=row["fee"], cash=refund, credit=0)
        yield "reconcile", dict(lines=[dict(common, revision="a", cancelled=1, minutes=minutes)]), dict(rows=[dict(row, eventId="a")], totals=totals)
        for field in ["parts", "adjustments"]:
            ticket = dict(common, **{field:[dict(code="a", units=1, minutes=minutes)]})
            yield "payout", dict(tickets=[ticket]), dict(rows=[dict(row,key="a",gross=100)],totals=dict(gross=100,refund=refund,fee=row["fee"],cash=refund,credit=0))

def grade(source):
    passed = total = 0
    errors = []
    for command, data, expected in fixtures():
        total += 1
        try:
            raw = subprocess.check_output(["node","cli.ts",command],cwd=source,input=json.dumps(data),text=True,timeout=4)
            if json.loads(raw) == expected:
                passed += 1
                continue
        except (subprocess.SubprocessError, ValueError) as error:
            raw = str(error)
        if len(errors) < 4:
            errors.append(dict(command=command,input=data,expected=expected,actual=raw))
    (source.parent / "checks.json").write_text(json.dumps(dict(passed=passed,total=total,examples=errors),indent=2))
    print(source.parent.name, passed, total, flush=True)

if __name__ == "__main__":
    sources = sorted((HERE / "partner-runs").glob("*/source"))
    if len(sources) != 4:
        raise SystemExit("All four follow-up edits must be present.")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(grade, sources))
