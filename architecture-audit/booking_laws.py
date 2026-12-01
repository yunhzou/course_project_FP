"""Replay the booking laws on archived CLIs and one temporary cutoff edit."""
import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def invoke(source, command, request):
    result = subprocess.run(
        ["node", str(source), command], input=json.dumps(request), text=True,
        capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def evaluate(source, packages):
    subprocess.run([
        "node", str(packages / "typescript/bin/tsc"), "--strict", "--noEmit",
        "--skipLibCheck", "--target", "ES2022", "--module", "Node16",
        "--types", "node", "--typeRoots", str(packages / "@types"), str(source),
    ], check=True)
    agrees = 0
    correct_price = 0
    for price in (100, 101):
        booking = {"id": "A", "price": price, "member": False}
        for hours in (47, 48, 49):
            request = {"booking": booking, "hours": hours}
            quote = invoke(source, "quote", request)
            due = price if hours >= 48 else price // 2
            for credit in (0, 30):
                receipt = invoke(source, "receipt", {**request, "creditUsed": credit})
                agrees += receipt["cash"] + receipt["credit"] == quote["refund"]
                correct_price += quote["refund"] == due
    # At 49 hours even the deliberately altered cutoff pays the full price.
    def event(identifier):
        return {"booking": {"id": identifier, "price": 100, "member": False},
                "hours": 49, "creditUsed": 0}
    def closeout(*ids):
        return invoke(source, "closeout", {"events": list(map(event, ids))})
    single = closeout("A")
    other = closeout("B")
    joined = {key: single[key] + other[key] for key in single}
    return {
        "strict_typecheck": "pass", "booking_credit_cases": 12,
        "quote_receipt_agreement": agrees, "cutoff_policy": correct_price,
        "disjoint_ids_add": closeout("A", "B") == joined,
        "duplicate_id_keeps_first": closeout("A", "A") == single,
        "duplicate_combined_cash": closeout("A", "A")["cash"],
        "sum_of_separate_cash": 2 * single["cash"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("node_modules", type=Path,
                        help="Directory containing typescript@6.0.3 and @types/node@25.9.5")
    packages = parser.parse_args().node_modules.resolve()
    runs = {run: ROOT / "runs" / run / "5/source/cli.ts"
            for run in ("A1", "A2", "B1", "B2")}
    results = {run: evaluate(source, packages) for run, source in runs.items()}
    with TemporaryDirectory() as directory:
        source = runs["B1"].read_text()
        cutoff = "hours >= fullRefundHours"
        if source.count(cutoff) != 1:
            raise ValueError("Expected one shared cutoff in the B1 snapshot")
        edited = Path(directory) / "cli.ts"
        edited.write_text(source.replace(cutoff, "hours > fullRefundHours"))
        results["B1_deliberate_cutoff_edit"] = evaluate(edited, packages)
    print(json.dumps(results, indent=2))
