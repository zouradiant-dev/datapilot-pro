# Verifying Numbers and Citations in Business Reports with DataPilot Pro

**Author:** Rui Zou\
**Affiliation:** Harbin Institute of Technology\
**Email:** [`25S012045@stu.hit.edu.cn`](mailto:25S012045@stu.hit.edu.cn)\
**Project:** [DataPilot Pro on GitHub](https://github.com/zouradiant-dev/datapilot-pro)

[Read the paper (PDF)](DataPilot-Pro-English.pdf) · [Download the LaTeX source (ZIP)](DataPilot-Pro-English-LaTeX.zip)

The English manuscript examines the evidence a business analytics agent can attach to an answer. It includes the archived 60-case SaaS evaluation, a worked six-row ledger, the five-run engineering demonstration, and a replay of the monitoring extension. The scripts below use public synthetic inputs.

## Build the paper

From this directory, with TeX Live (pdfLaTeX, IEEEtran, TikZ and BibTeX), run:

~~~sh
pdflatex -halt-on-error paper.tex
bibtex paper
pdflatex -halt-on-error paper.tex
pdflatex -halt-on-error paper.tex
~~~

The result is `paper.pdf`. In Overleaf, upload the source archive, select pdfLaTeX and set `paper.tex` as the main document. Both figures are editable vector diagrams. Figure 1 follows an analytics request through approval, tool execution, verification, and publication (`workflow-figure.tex`). Figure 2 shows how a number and a document citation are checked (`evidence-figure.tex`). External research publications are in `literature.bib`. Commit-pinned project records are in `project.bib`.

## Repeat the public checks

The commands below assume a fresh working directory with the unpacked manuscript in `paper/`. Check out the same public revision that the manuscript cites:

~~~sh
git clone https://github.com/zouradiant-dev/datapilot-pro.git
git -C datapilot-pro checkout c67c3ce18146f1d6c429ee4f8732db6ed4030e3a
python paper/check_invoice.py datapilot-pro
~~~

The fixture yields 400.00 CNY for September and 300.00 CNY for October. The two altered October queries in the introduction yield 800.00 and 1,299.00 CNY. This check uses the Python standard library.

For the two virtual 52-week streams, run from the pinned source tree, with uv and Python 3.11 available:

~~~sh
cd datapilot-pro
uv sync --locked --python 3.11
uv run --locked python -m evaluation.p16.replay --split dev --out replay-dev.json
uv run --locked python -m evaluation.p16.replay --split holdout --out replay-holdout.json
~~~

Use unused output filenames on a repeat run. Check `confusion`, `signal_precision`, `signal_recall` and `useful_alert_rate` against Table II. Both streams report a virtual clock and no model provider.

## Evidence and availability

- [Public release used for the manuscript](https://github.com/zouradiant-dev/datapilot-pro/tree/c67c3ce18146f1d6c429ee4f8732db6ed4030e3a)
- [Formal SaaS evaluation, terminal states, per-route usage and frozen candidate identifiers](https://github.com/zouradiant-dev/datapilot-pro/blob/c67c3ce18146f1d6c429ee4f8732db6ed4030e3a/docs/research/p7-formal60-48k-acceptance.md)
- [Restart and report checks using scripted decisions and real PostgreSQL](https://github.com/zouradiant-dev/datapilot-pro/blob/c67c3ce18146f1d6c429ee4f8732db6ed4030e3a/docs/releases/p7-engineering-candidate-v1/frozen/p7-demo-acceptance.md)
- [Monitoring fixtures, labels and implementation](https://github.com/zouradiant-dev/datapilot-pro/tree/c67c3ce18146f1d6c429ee4f8732db6ed4030e3a/evaluation/p16)

The language-model results come from the project's archived acceptance run. Its complete task materials and signed per-run records remain local to the project. The invoice check and both monitoring streams were rerun for this manuscript. Before submission, the author should confirm the funding, competing-interest and tool-use declarations for the chosen venue.
