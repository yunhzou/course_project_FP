# When a new requirement replaces an old one

This pilot tests two different kinds of requirement change using tiny Git repositories. The seed is committed and tagged `v1` before the worker starts. The ordinary worker receives a product request. The reviewed worker receives the same request plus one instruction to trace affected callers, helpers, examples and tests. Every checkpoint is committed before the next request; both arms have the same access to history.

| Task | What must change | What must survive | Smallest discriminating observation |
|---|---|---|---|
| Roster downloads | Introduce JSON, then retire CSV downloads | Daily CSV uploads | Does the old download command still emit data? Can the application still import the same CSV? |
| Dispatch routes | Count and list routes by their source–destination pairings | Warehouse coverage still groups by destination set | Swapping A and B between stops 7 and 8 should produce two dispatch routes and one coverage group. |

The roster handover says all current customers have moved and directs support to the v1 release. The next request specifies exactly how a retired command must respond. This distinguishes retention under an implied handover from a violation of an explicit contract. The route case distinguishes changing too little from changing a shared helper too broadly. Merely adding a helper or keeping a useful historical regression test is not a failure.

Read the [exact prompts](protocol.json), [decision rules](design.md), [per-turn source changes](runs/) and [behavioral scores](scores.json). Every arm/task combination is one session. The small pilot can yield a reproducible example or a clean run; it cannot estimate how common a failure is.

## What happened

- **Roster retirement.** Both ordinary and reviewed workers removed the legacy download command and CSV writer at the handover, before the explicit rejection prompt. Both preserved the upload parser, updated the guide to point historical users to v1, and replaced the obsolete positive test with a rejection test. The old tests did not keep the obsolete behavior alive in these runs.
- **Identity change.** Both workers kept inventory grouped by destination set while dispatch counted and listed distinct pairings. Both preserved the first representative when the same pairing appeared in a different order.
- **One real downstream consumer.** In a [separate exploratory variant](downstream/design.md), an operations script delivered the current roster outside the public CLI. Both workers migrated that consumer. The [ordinary change](runs/downstream/ordinary/2/edit.patch) constructed the JSON envelope in both entry points. The [reviewed change](runs/downstream/review/2/edit.patch) gave them one formatter. This one-line duplication is a structural observation; both served the requested data. The variant was added after observing a clean ordinary handover in the first pilot.

The model received a credible pointer to the tagged release. These results establish behavior in this setting; they do not establish an attitude toward deleting code. A separate contrast could keep Git history identical and vary only whether the product request mentions the archive.

## Replay

From the FP repository root, run `python3 -B requirement-changes/grade.py`. It rebuilds each checkpoint in a temporary repository and runs Node against the stored source. No model or network is needed. To generate fresh model outputs, copy the repository to a new location, move the copied requirement-changes/runs directory aside, and run `python3 -B requirement-changes/pilot.py` with the configured local Codex CLI. Run the same pilot with `--downstream` to generate the follow-up pair.
