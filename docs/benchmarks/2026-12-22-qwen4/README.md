# Qwen4-35B-A3B against Qwen3.8-27B, 2026-12-22

Why the default became `qwen4:35b-a3b-q4_K_M` with `--think low`
([decision 0005](../../decisions/0005-default-model-by-measurement.md), update of 2026-12-22). The
target machine, Ollama 0.40.25 for both, live quantic.finance data. The week is 2026-W53: about 40
companies going ex-dividend, against 2 in October's comparison.

## Speed and fit ([`bench.json`](bench.json), thinking off, 32K)

| Model | Prompt tok/s | Gen tok/s | On GPU |
|---|---|---|---|
| Qwen4-35B-A3B Q4_K_M | 1102 | 50 | 48% |
| Qwen3.8-27B `UD-IQ3_S` | 1661 | 35 | 94% |

Qwen4 generates as fast at 64K (52). Qwen3.8 did 21 on Ollama 0.34.4: the upgrade alone sped it up.
The `qwen3.5:9b` row is half its September speed, unexplained: don't rely on it.

## The prose alone, six ways ([`prose.jsonl`](prose.jsonl))

One saved week, 6 writings each, a Catalan translation of each that passed; the harness is
[`prose.py.txt`](prose.py.txt). "Slips" are posts with at least one sentence the data contradicts,
from one reading by Claude that knew which model wrote what. A rough guide, not a score.

| | Passed | Slips | English, median | Catalan, median |
|---|---|---|---|---|
| Qwen3.8, off (the default until now) | 6 | 6 | 14s | 10s |
| Qwen3.8, on | 6 | 1, saying very little | 173s | 191s |
| Qwen4, off | 6 | 3 | 10s | 6s |
| Qwen4, off, the card's non-thinking sampling | 5 | about 4 | 11s | 5s |
| Qwen4, `low` | 6 | 3 | 30s | 18s |
| Qwen4, `high` | 6 | about 3, milder | 47s | 26s |

Without thinking Qwen4's Catalan sometimes kept a Spanish or English clause; at `high` it invented
words ("palankat").

## End to end ([`final-runs.txt`](final-runs.txt), [`week-ahead.txt`](week-ahead.txt), 64K)

| | Published in English | Time |
|---|---|---|
| Qwen4 `low`, 10 runs | 10 | 172–255s |
| Qwen4 off, 5 runs, 32K | 4 | 95–142s |
| Qwen3.8 off, 5 runs, 32K | 5 | 103–203s |

At `low`, 69 of 70 files were ready; one German one was held, 0.58 times as long as the English.
6 of the 10 posts had a slip: a safe company called watch (twice), "more than doubling" for exactly
double, the sharpest raises misnamed. 7 of 10 needed all three attempts. The Catalan still has
non-words ("maracades", "liquidesat").

Tool calls ([`evaltools.json`](evaltools.json), thinking off): 49 of 50; the 27B had 48 in October.
The one miss is the usual 180 days of a 120-day calendar. `low` wasn't measured here.

## Daily X posts ([`daily.jsonl`](daily.jsonl), 5 runs each, three companies, three versions)

| | Versions ready | Time |
|---|---|---|
| Qwen4 `low` | 45 of 45 | 96–158s |
| Qwen3.8 off | 39 of 45 | 89–107s |

The gap is mostly the check's: 6 of the 27B's 8 held versions wrote "0.1851", which is right, and
the data holds `0.18510000000000001`. Each run had an empty database, so no posted examples
(decision 0022) were shown.

## What it doesn't show

- That Qwen4 makes fewer mistakes: the samples are small and the reading wasn't blind.
- Research questions (`--research`) end to end, or a week with other work on the GPU.
