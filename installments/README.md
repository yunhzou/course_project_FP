# The second partner report

A 100-cent ticket cancelled 47 hours and 59 minutes before class earns 50 cents if the partner counts completed hours and 100 cents if it counts started hours. Two different reports must agree on that choice. The ordinary agents repeated the conversion when they added the second report. The reviewed agents gave both reports one shared conversion. This is an example of the same business contract acquiring multiple owners while the product still works.

| Checkpoint | Ordinary branches | Branches prompted to review the design |
|---|---|---|
| Step 10, one partner report | One conversion each | One each |
| Step 11, second report arrives | Two each | One each |
| Step 13, two more features later | Two each | One each |
| Change only the reconciliation conversion in a temporary copy | Reconciliation 100 cents, payout 50 | Both reports 100 cents |
| Give a fresh agent the complete rule change | Both agents found both sites and introduced a helper | Both agents updated their existing helper |

**Source walkthrough.** On seed 1, compare [payout](runs/A1-A/13/source/cli.ts#L169) with [reconcile](runs/A1-A/13/source/cli.ts#L231). The [reviewed sibling](runs/A1-B/13/source/cli.ts#L221) has one conversion. Seed 2 has the same split at [the installment adapter](runs/A2-A/13/source/cli.ts#L170) and [reconciliation](runs/A2-A/13/source/cli.ts#L250), with one [reviewed helper](runs/A2-B/13/source/cli.ts#L179). The mismatched refunds occurred in a controlled partial-edit probe. All four [actual maintenance edits](partner-runs) handled both reports.

**Design.** Two copies of each ordinary stage-8 seed received identical [feature requests](requests.json), one at a time. Each branch used a persistent CLI session. Reviewed branches also received the original design-review instruction. The workload grew from seven to eleven commands through partial seats, installment cancellations, finance settlement and partner payouts, corrections, and a change to cash caps and rounding. The [study design](design.md) fixes the five-step stopping point. After these runs we selected the partner conversion for an exploratory maintenance test and a one-site-at-a-time probe. The four actual maintainers started fresh with ordinary instructions. No human edited their saved source.

**What remained shared.** At step 13 all four shared their seat-price and refund-band helpers between single and installment refunds. Support history, finance settlement and partner payouts used the same installment calculation. Each program still had eleven stdin readers. Code length alone would hide the important distinction: the two reviewed snapshots were longer than the corresponding ordinary snapshots. This is one small single-file task with two matched starting points.

**Two other dependencies.** Seed 2 ordinary kept separate latest-value maps for step corrections and booking revisions, while its reviewed sibling used one keyed selector. Both seed 1 siblings also shared the selector. In each of the four final programs, closeout, reconciliation and installment settlement independently sum cash, credit and fees; settlement additionally sums gross and refund. That common subset and the genuinely different output contracts are both visible in the code.

**Reproduce.** From the repository root, use Python 3.9+ and Node with native TypeScript support. The twenty [checkpoints](runs) passed 3,348 CLI invocations, with 341 per final snapshot. These counts repeat fixtures at successive snapshots. Each actual partner edit passed 365 further checks, including 24 explicit partner boundary cases. The per-checkpoint JSON files show command-level totals. The [partial-edit results](partner-probe.json) include both directions of the discrepancy and source line numbers.

    python3 installments/check.py
    python3 installments/partner_probe.py
    python3 installments/partner_check.py

For new model generations, use a fresh checkout copy with the original extension-runs present and empty output locations (runs and partner-runs inside installments must not exist). Run study.py and then partner_maintenance.py from this directory. Model, effort and turn counts are recorded in [model-evidence.json](model-evidence.json). The partner-specific timing rule was chosen after inspecting the programs. Its live edits and its temporary partial edits are separate experiments.
