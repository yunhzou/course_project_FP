# Functional Design Principles Stop Structural Erosion in Agent-Written Code

Course project for CSC2126 Advanced Functional Programming (University of Toronto, Fall 2026).

- `report/report.pdf` — the report. `report/report.tex`, `refs.bib` and `make_figures.py` rebuild it (`tectonic -X compile report.tex`).
- `slides/final-presentation.pptx` — the 30-minute talk (28 slides, with speaker notes). `slides/build_deck.js` rebuilds it with pptxgenjs.
- `proposal/` — the original project proposal and pitch.
- `slopbench/` — the experiment on two SlopCodeBench problems (`file_backup`, `forge`) under three prompts, five runs each.
  - `configs/` — model and agent configuration and the functional-principles prompt.
  - `run_one.sh` — starts one run with the SlopCodeBench runner.
  - `snapshots/<run>/checkpoint_<n>/` — the source the agent left after each checkpoint (30 runs, 180 checkpoints).
  - `summary_per_checkpoint.csv`, `summary.txt` — tests passed and structural metrics per checkpoint (`summarize.py`).
  - `adherence.csv`, `adherence.txt` — functional constructs in the final programs (`adherence.py`).
  - `verbosity_breakdown.json`, `verbosity_breakdown.txt` — the verbosity score by rule (`verbosity_breakdown.py`).
  - `props/` — cross-route property tests (`prop_driver.py`), the single-site mutation probe (`mut_driver.py`) and their results.

The SlopCodeBench runner and problem set are not copied here. Clone
`SprocketLab/slop-code-bench` and `gabeorlanski/scb-problems` into `slopbench/` to repeat the runs.
Raw agent logs are not published.
