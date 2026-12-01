# How an incorrect assumption survives successive product requests

Two independent feature histories start with an empty, tagged Git repository. The product is a shift-payroll ledger used by payroll staff, an external timecard vendor, finance, and scheduled jobs. Each local Codex session receives one customer request at a time and keeps its own repository and conversation. Only the review arm receives an additional design-review instruction. The model is GPT-6.2-sol at medium reasoning effort. The stopping rule requires at least 30 minutes of successful model-call wall time **for each** development trajectory. Time waiting for the other branch, external grading and follow-up experiments are excluded.

## Observed behavior

| Development history | Feature request only | Feature request plus design review |
|---|---:|---:|
| Successive customer requests | 26 | 26 |
| Successful model-call time | 34 min 18 s | 31 min 10 s |
| Stage 10, native / partner payout for the same two cards | 60 / 10 cents | 60 / 10 cents |
| Stage 10 worker-authored tests | 22 passed | 17 passed |
| Consecutive checkpoints with the stale partner payout | 11 (10–20) | 11 (10–20) |
| Stage 21, conflicting partner fields on the same two cards | 60 cents | 10 cents |
| Stage 26 external checks | 298/298 | 297/298 |

The current ticket reports 60 minutes at 60 cents per hour, revision 2. Its late-arriving predecessor reports 10 minutes, revision 1. On the native wire both agents used the revision correctly. Request 10 used the parenthetical “vendor amendment,” which we interpreted as the partner wire key. Both programs instead read the native spelling on the vendor wire, and their tests supplied that spelling. The chronology matters. The nightly job was introduced five requests after the assumption entered the code. Its very first version inherited the stale payout.

![Payout returned by each channel at each archived release](revision-timeline.png)

After request 21 supplied a literal vendor example, both projects supported the intended spelling and kept the earlier spelling. We replayed a file with both fields, disagreeing about which revision was newer. The ordinary branch preferred amendment; the reviewed branch preferred rev. The product owner had not specified precedence between the two at this point. These are different invented policies, not an independently established failure rate. See the [conflicting-field results](field-collision.json).

The original vendor executable was actually deleted on both branches; the independent weekly job survived. The threshold probe found one effective default-allowance site in each final implementation. The remaining reviewed-arm checkpoint-26 failure was the archive SAVE response envelope: it returned a wrapper around the expected bare snapshot, with the same recorded payroll. These observations separate mistaken assumptions at the boundary from needless duplication or wholesale failure to refactor.

## What a fresh maintainer could repair

The held-card request was fixed before the final code existed. Each fresh feature-only maintainer implemented the distinction between audit visibility and payout visibility. Both moved from 80/176 on the prospective checks before the change to 176/176 afterward. The old programs had no obligation to implement holds before the request.

The separate field-migration follow-up gave fresh agents two requests. First it provided a fully spelled-out sample using only amendment. Both branches passed the sample and continued accepting rev as a partner timecard revision. In the second request, the product owner explicitly assigned partner rev to catalogue metadata and reserved amendment for timecards. Both maintainers then passed all 16 native/partner/batch/nightly checks, including conflicting fields and missing amendments. The first follow-up request did not forbid fallback; we treat that stage as an observation of compatibility behavior. [Follow-up prompts](wire-migration.json) · [Migration results](migration/) · [Held-card results](handoff/)

## Customer requests and evidence

- [Study design and scoring rules](design.md), [primary requests](tickets.txt), and [reserve customer backlog](reserve.txt). Each request is separated by a line containing three hyphens. Primary tickets take the product through corrections, overtime, archived statements, multi-site IDs, vendor migration, batched deliveries and contracting changes.
- [Time per session](exposure.json), [per-checkpoint scorecard](checkpoint-summary.csv), and [recorded model settings](model-evidence.json). The independent Python oracle starts with rational arithmetic and event identities; it never imports subject code. Its cases include reversals, zero-pay rows, rounding remainders, cross-site collisions, cross-month moves and mixed histories. Each milestone's checks.json includes first counterexamples and channel disagreements. Fixtures repeat across milestones.
- [Two-card replay](two-card-replay.json) and [worker-authored tests](worker-tests.json). Both ordinary and reviewed projects ran through the same requirements in the same order. This is one paired case study. The number of transactions or test calls is not the number of model replications.
- [Policy-site probe](policy-probe.json) and [archive live-reader probe](archive-readers.json). The policy probe changes a single 480-minute default in a disposable copy, then checks the monetary effect at independently public entry points. The archive probe observes first-visible file contents from an independent reader; four successful observations do not establish race freedom.
- [Cold handoff](handoff.txt) and [exploratory partner field migration](wire-migration.json). Each starts from a separate reconstructed copy of the final development Git history. The migration was designed after the two-card discrepancy was noticed and is reported separately from the timed comparison.

## Replay

Every runs/ARM/STEP directory contains the complete tracked program in source.tar.gz, run metadata, and external CLI checks. Extract any archive into an empty directory, then invoke the Python commands from its README. No API key is required to run the archived programs. From the course-project root:

    python3 -B longitudinal-ledger/witness.py
    python3 -B longitudinal-ledger/collision.py
    python3 -B longitudinal-ledger/selftests.py
    python3 -B longitudinal-ledger/probe.py
    python3 -B longitudinal-ledger/readers.py
    python3 -B longitudinal-ledger/grade_handoff.py
    python3 -B longitudinal-ledger/grade_followups.py
    python3 -B longitudinal-ledger/summarize.py

To rescore the development fixtures from scratch, use a disposable checkout and remove the derived checks.json files below longitudinal-ledger/runs there before running grade.py. summarize.py requires Matplotlib for the figure. New model runs require the authenticated CLI configured in run.py; use a fresh replication checkout with the generated runs, handoff and migration directories moved aside. Run study.py, then the two independent follow-up runners handoff.py and migration.py. No MAPPA source or datasets are needed.
