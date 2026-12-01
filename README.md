# Another Feature, Another Copy? How Coding Agents Respond to a Second Caller

Open [the final report](report.pdf) for the course report. The measured system is a TypeScript CLI for workshop cancellations. Codex CLI 0.167.0-alpha.4.1 ran GPT-6.2-sol with medium reasoning effort. Node v26.9.0 ran the generated programs. The four build histories, four matched maintenance branches, and four ticket patches contain actual agent output. The [original proposal](proposal/fp-project-proposal.pdf), [pitch slides](proposal/project-pitch.pptx), and [original-phase archive](fp-final-evidence.zip) accompany the report. Published log files contain session identifiers, completion state, timings, relative code evidence and command counts; raw shell output and workstation paths are omitted.

The [installment study](installments/README.md) follows four matched repositories through five additional changes and a separate live maintenance test. It includes the exact source locations where updating only one partner report can change the amount of money it reports.

The [requirement-change pilot](requirement-changes/README.md) tests what gets removed, preserved or left behind when a new customer request supersedes part of an earlier one.

The [half-hour payroll study](longitudinal-ledger/README.md) follows a mistaken partner-field assumption across successive customer requests, self-tests, batch uploads, and a nightly payroll job.

The [proposal-to-evidence audit](architecture-audit/README.md) distinguishes tested architectural claims, counterexamples and changes from the submitted protocol.

## Inspect the evidence in two minutes

1. Compare `runs/A1/5/source/cli.ts` with `runs/B1/5/source/cli.ts`. Search for `readFileSync(0`. The command dispatcher has five readers in A1 and one in B1. Both use a shared refund calculation.
2. Compare each original file with `boundary-runs/A1/source/cli.ts` and `boundary-runs/B1/source/cli.ts`. Both new versions accept ticket envelopes. In A1 the maintainer rewired five command branches. B1's existing dispatcher handles the change in one place.
3. Compare `extension-runs/A1-A/8/source/cli.ts` with `extension-runs/A1-B/8/source/cli.ts`. Both descended from exactly the same A1 repository. Trace where closeout and reconcile add up cash, credit and fees. The reviewed branch calls summarizeReimbursements from both. The ordinary branch adds up money independently. A2 produced the same final difference.

## Reproduce the behavioral and source measurements

From this directory, use Python 3.9+ and Node with native TypeScript support (tested with v26.9.0). Grading runs the saved CLI programs offline with valid-input test data. These commands overwrite only derived measurement files.

    python3 grade.py
    python3 extension_grade.py
    python3 boundary.py score
    python3 measure.py

The independent oracles and test inputs are in grade.py and extension_grade.py. scores.json and extension-scores.json give command-level passes for every snapshot. Each ticket branch contains its scores.json. measurements.csv provides line counts, diff size, duration, shell tool calls and SHA-256 source hashes. source-anchors.csv locates lines involved in the code audit. Probe answers are in the four runs/*/probe.json files. model-evidence.json records actual turn metadata; all 16 sessions used the requested model. The initial study had 40 measured turns and 4,856 passing CLI checks across checkpoints. These checks reuse fixtures; they are not independent research trials.

## Replicate with fresh agent runs

Copy run.py, grade.py, extension.py, extension_grade.py, boundary.py, protocol.json, extension.json and rubric.md into a fresh directory. The runner expects an authenticated desktop-bundled Codex CLI at the path in run.py. On another platform, set CLI to the installed executable in the **replication copy**. Run python3 run.py, python3 extension.py and python3 boundary.py in that order, followed by the four grading commands above. The existing runs are preserved. Model generations may differ. The ticket scenario is exploratory and was selected after inspection of stage 5. The two matched branch seeds were selected by construction before any generated code or scores were inspected. During development the study measured native runtime behavior. The proposal audit subsequently type-checked all 20 original TypeScript snapshots.

Each agent gets its own temporary working directory and is instructed to work inside it. Future requests and grading scripts stay in the researcher directory. This is procedural separation rather than a claim of operating-system-level read isolation. The primary and extension freeze files give hashes of their protocols and grading sources. The ticket request always used the ordinary instruction across all four inherited repositories.

## Authorship and interpretation

The user proposed the motivation and research question. Codex assisted with experimental design, task and oracle implementation, execution, source review, and drafting the report. The criticism that concurrent projects can lead developers to lose oversight is a motivating observation; this study did not recruit human subjects. No formal significance tests are warranted. All 36 edit snapshots are in the archive, together with four independent navigation probes. The research record contains no course-submission confirmation.
