# Running on the target machine

The agent is developed on a laptop and runs on the desktop: Ryzen, 64GB RAM, RTX 4070 Ti Super
(16GB VRAM). This is the runbook for that machine — setup, the model benchmark behind design
[open question 9](design.md#5-open-questions), and the failures already met once.

Nothing in the code is machine-specific (see [design §4](design.md#4-stack)), so the same checkout
works on both machines; only the models pulled and the numbers measured differ.

**The Python version is at milestone 12**, past where the Go version
([quantic-agent-go](https://github.com/fleveque/quantic-agent-go), archived) stopped. The check, the
benchmark (sections 4–6), the tool-call evaluation (section 7), the run history and resuming a run
(section 8), the Week Ahead (section 8a) and its pull requests (section 8b) are all this repository's commands.

---

## 1. Prerequisites

- **NVIDIA driver.** `nvidia-smi` should list the 4070 Ti Super. Without it Ollama runs on the CPU
  and every measurement below is meaningless.
- **Ollama, current.** Per-model minimum versions are undocumented, and 0.24.0 refused Qwen3.5 with
  `412: requires a newer version of Ollama`. 0.40.25 is known good; the default model needs 0.40.21.

  ```sh
  curl -fsSL https://ollama.com/install.sh | sh    # installs or upgrades in place, keeps models
  ollama --version
  ```

- **uv**, which installs the Python the project asks for (`.python-version`) by itself:
  `mise use -g uv@latest`, or the installer from [docs.astral.sh/uv](https://docs.astral.sh/uv/).
- **Go 1.27 or newer**, only for the Go version's commands until they're ported:
  `mise use -g go@1.27`.
- **git** with access to the repositories.

## 2. Clone and verify

```sh
git clone git@github.com:fleveque/quantic-agent.git
cd quantic-agent
uv sync           # Python, the dependencies and the agent itself, into .venv
uv run pytest
```

And, for the commands not ported yet, the Go version next to it:

```sh
git clone git@github.com:fleveque/quantic-agent-go.git
cd quantic-agent-go
go test ./...
```

## 3. Pull the candidate models (~72GB)

The agent never downloads models itself. That's deliberate: these are 6–37GB each, and model choice is
explicit configuration, so pulling is an explicit step.

```sh
ollama pull qwen4:35b-a3b-q4_K_M                         # 37 GB   — the default; Ollama 0.40.21 or later
ollama pull hf.co/unsloth/Qwen3.8-27B-GGUF:UD-IQ3_S      # 13.0 GB — the previous default, ~3.45 bits/weight
ollama pull qwen3.5:9b                                   # 6.6 GB  — the first default, fast
ollama pull hf.co/unsloth/Qwen3.8-27B-GGUF:UD-Q3_K_XL    # 14.1 GB — quality step, less room for context
ollama pull qwen3-embedding:0.6b                         # 0.6 GB  — style memory's embeddings
ollama pull nomic-embed-text                             # 0.3 GB  — only to compare (quantic-evalrecall)
```

Sizes are decimal GB, as `ollama list` and `quantic-agent --check` print them. `--check` shows `UD-Q3_K_XL` as
`Q3_K_L`: that's the file-type label in the GGUF, since Unsloth's dynamic mixes have no code of their own.

## 4. Check what the server has

```sh
uv run quantic-agent --check
uv run quantic-agent --check --model hf.co/unsloth/Qwen3.8-27B-GGUF:UD-IQ3_S
```

Each line ends with the model's **capabilities**. Two matter:

- `tools` — milestone 5's research loop calls tools. For `hf.co` pulls, Ollama derives capabilities
  from the chat template embedded in the GGUF rather than from its own library metadata, so this is
  not guaranteed. If it's missing, note it: milestone 5 would then use structured-output parsing,
  which the design already treats as the reliable floor.
- `thinking` — the agent sends `think:"low"` to the default model and `think:false` to others,
  unless `--think` / `QUANTIC_THINK` says otherwise; this says whether that's doing anything.

`--check` exits 1 if the selected model isn't pulled. Names match case-insensitively, the way Ollama
resolves them.

## 5. Run the benchmark

```sh
uv run quantic-bench                     # table, for reading
uv run quantic-bench --json > bench.json # the same, for keeping
```

Defaults: the three models above at 8K, 32K and 64K context. Expect several minutes — each 64K row
processes a ~52,000-token prompt — and keep other GPU work off the machine while it runs.

Reading the table:

| Column | Meaning |
|---|---|
| `PROMPT tok/s` | How fast the context is read. Dominates a research loop that accumulates a long manifest. |
| `GEN tok/s` | How fast the answer is written. |
| `ON GPU` | Share of the loaded model in VRAM. **100%** fits. Below 100%, layers spilled into system RAM — expect a large slowdown. **0% (CPU)** means Ollama isn't using the GPU at all; see troubleshooting. |
| `(stopped after N of M tokens)` | The model finished early, so the generation rate is a small sample. |

Every measurement uses a unique prompt prefix (Ollama's prefix cache would otherwise report cached
tokens as processed) and sets `num_ctx` explicitly (the server defaults to a 4096-token window and
truncates anything longer).

## 6. Does KV cache quantisation engage?

*Optional, not run yet.* The default model doesn't need it, and the setting is server-wide, so it also
changes every other model on the machine
([decision 0005](decisions/0005-default-model-by-measurement.md)). Run it when a candidate wins on
quality but needs more context than fits.

At long contexts the KV cache outgrows the weights, and `q8_0` roughly halves it. The setting belongs
to the Ollama **server**, and it only works where flash attention is active — otherwise it silently
falls back to f16. So run the benchmark a second time with it on and compare:

```sh
sudo systemctl edit ollama
#   [Service]
#   Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
sudo systemctl restart ollama
uv run quantic-bench --json > bench-kvq8.json
```

Compare the 64K rows of the two files. If `size_bytes` and `fraction_on_gpu` don't move, quantisation
isn't engaging for that model. To undo: `sudo systemctl revert ollama && sudo systemctl restart ollama`.

## 7. What the results decide

Keep both files as evidence — `docs/benchmarks/YYYY-MM-DD-bench.json` — and use them to:

1. **Answer open question 9**: Qwen3.8-27B at `UD-IQ3_S` or `UD-Q3_K_XL`, or stay on the 9B. The 27B
   wins only if it stays at 100% on GPU at the context sizes the research loop needs, at a usable
   speed.
2. **Record the choice in design §4**, and change the agent's default model if the 27B wins. *(It
   did, on the agent's work, though it doesn't fit entirely on the GPU: decision 0005's update of
   2026-10-09.)*
3. **Set milestone 8's budgets** (design §3.2) from measured tokens/second rather than guesses.

Speed and fit are only half the answer for a sub-4-bit model: tool-call accuracy is the other half,
and that gets measured once milestone 5 exists.

**Tool calls**, the other half: `uv run quantic-evaltools` puts each model through eight questions
whose right first move is known, five times each (`--models`, `--repeat`, `--json`). It needs Ollama
but not Quantic.

**Results, 2026-09-26:** [decision 0005](decisions/0005-default-model-by-measurement.md). The 9B stays
the default; the raw files are in [`benchmarks/`](benchmarks/). To evaluate a new model later, the same
steps apply: pull it, `quantic-agent --check` for `tools`, then `quantic-bench --models <name>`. A mixture-of-experts
model can be worth measuring even when it's bigger than the card — see the decision for why.

## 8. Run history

Every `--research` run is stored with its tool calls in `~/.local/state/quantic-agent/agent.db`
(override with `--db` or `QUANTIC_AGENT_DB`):

```sh
uv run quantic-agent --runs       # the last 20 runs: state, phase, tool calls, tokens, question
uv run quantic-agent --run 3      # one run: its calls, its answer, and a fresh provenance check
uv run quantic-agent --resume 3   # carry on with a run that stopped before answering
uv run quantic-agent --approve 3 --note "why"   # its answer becomes style memory
uv run quantic-agent --reject 3 --note "why"    # it stops being style memory
uv run quantic-agent --recall "a question"      # the approved answers a writer would be shown
```

Approving embeds the answer with `qwen3-embedding:0.6b` (`--embed-model`, `QUANTIC_EMBED_MODEL`), so
Ollama must be running and the model pulled; only an answer whose every figure traced can be approved.
From then on, a writer is shown the two approved answers most similar to its question, and `--run N`
lists which. With nothing approved, research never loads the embedding model. Changing the embedding
model means measuring again (`uv run quantic-evalrecall`) and re-approving: vectors from one model
aren't comparable with another's, and the old ones are ignored.

Several questions can go in one command, `--research "..." --research "..."`. They run at once,
taking turns at the GPU; each line on stderr names its run, and each answer is printed under a
`=== run N: question` line as it's ready. The exit status is the first one that isn't 0, in the order
the questions were given.

Research and writing ask Ollama for a 32K context window (`--num-ctx`, or `QUANTIC_NUM_CTX`). Ollama
drops what doesn't fit without saying so in its reply, only in its log (`truncating input prompt`), so
on a smaller GPU lower it only after checking `journalctl -u ollama` for that line. `--ask` doesn't
send it, and Ollama reloads a model when the window changes, so an `--ask` between two research runs
costs a reload.

A run stopped by Ctrl-C or `SIGTERM` (exit 130), one that couldn't reach Ollama or Quantic or ran
into Quantic's rate limit (exit 3), and one whose research gathered no data (exit 5) keep everything
they did, and say how to carry on: `quantic-agent --resume N`. A run resumes from its phase. Stopped
while writing, it calls no tool again, so it doesn't need Quantic; stopped during research, it shows
the model the calls it already made and carries on from there. It keeps the model it started with
(whatever `--model` says) and the date it started on, which the writer is told is today: the answer
describes the data fetched then.

## 8a. The Week Ahead

```sh
uv run quantic-agent --week-ahead --out ~/insights   # next week's post, in seven locales
```

It researches the week after today (run on a Sunday, the week that starts tomorrow) and writes
`~/insights/2026/week-ahead-W42/en.md`, `es.md`, and so on: one file per locale, all with the same
data block, under the ISO week's year as on Quantic. `--out` defaults to `$QUANTIC_AGENT_OUT`, else `insights` in the current directory. It's a
run like a `--research` one: recorded, listed by `--runs`, shown by `--run N` with each locale's
status and the data re-checked against the stored tool results, and resumable.

A translation that fails its checks (a figure in it, or a length far from the English) is held: its
file isn't written, a held locale's file from an earlier run is removed, and the run exits 6. Nothing
is published by the agent; the files are for review (and, from milestone 12, a pull request).

## 8b. Pull requests

`--pr N` opens a pull request on Quantic's repository with Week Ahead run N's files; `--sync` records
what became of them (merged: approved, closed: rejected). The agent never merges
([decision 0014](decisions/0014-pull-requests-as-a-github-app.md)). It acts as a GitHub App, created
once by hand:

1. GitHub → Settings → Developer settings → GitHub Apps → **New GitHub App**.
   - Name: anything not taken, such as `quantic-agent-<you>`. Homepage: this repository's URL.
   - Webhook: untick **Active**.
   - Repository permissions: **Contents: Read and write**, **Pull requests: Read and write**,
     **Issues: Read and write** (for `--daily`, §8d) (Metadata: read-only is added by itself).
     Nothing else.
   - Where can this GitHub App be installed: **Only on this account**.
2. Create it, and note its **App ID**.
3. **Generate a private key**. It downloads a `.pem` file. Move it and make it yours alone:

   ```sh
   mkdir -p ~/.config/quantic-agent
   mv ~/Downloads/*.private-key.pem ~/.config/quantic-agent/github-app.pem
   chmod 600 ~/.config/quantic-agent/github-app.pem
   ```

4. **Install App** → Only select repositories → the Quantic repository.
5. Tell the agent, in its environment. With direnv, copy the sample and fill it in:

   ```sh
   cp .env.example .env              # QUANTIC_AGENT_GITHUB_APP_ID, QUANTIC_AGENT_REPO
   echo dotenv > .envrc && direnv allow
   ```

   Both files are gitignored. Without direnv, export the same variables in your shell.

```sh
uv run quantic-agent --pr 4      # prints the pull request's URL
uv run quantic-agent --sync      # after merging or closing it
```

The files go under `priv/insights/2026/week-ahead-W42/` (`--repo-path`), on a branch
`agent/week-ahead-2026-W42-run-4`, one commit. A held locale stays out, and the description says why.
One pull request per run, and one open per week: a second run for the same week waits until the
first is merged or closed and `--sync` has seen it. If a pull request fails halfway, its branch may
already exist; delete the branch on GitHub before trying that run again.

Edit the files on the branch before merging if they need it: that is the review. When `--sync`
sees the merge, it reads the files back from the merge commit and records each section you changed
([decision 0016](decisions/0016-corrections-captured.md)). `--run N` shows them as word diffs,
`[-what the agent wrote-]{+what you published+}`. A pull request merged before this version is read
on the next sync.

Quantic's `main` can't be protected on its plan, and the App's permission to push branches covers
it. The agent's client can only create new `agent/` branches, and Quantic's deploy refuses a push to
`main` made by a bot.

The database's schema is brought up to date when the agent opens it, by Alembic (decision
[0010](decisions/0010-alembic-for-migrations.md)). A database from milestone 7 is converted once,
automatically.

It's an ordinary SQLite file. Back it up by copying it while the agent isn't running (or with
`sqlite3 agent.db ".backup copy.db"` while it is). The tables are described in
[design §3.7](design.md#37-storage).

## 8c. Every Sunday, by itself

`quantic-agent --weekly` is the whole week in one command, and safe to run any number of times:

1. `--sync`: the verdicts on earlier pull requests.
2. Next week's post. If a run for that week has a pull request (open, merged or closed), the week is
   done. If one stopped or failed, it is resumed; if none exists, one starts. Only this step needs
   the GPU, and it steps aside (exit 3) while other programs hold more than 4GB of video memory
   (`--gpu-max-others`, `QUANTIC_GPU_MAX_OTHERS`), as a game does.
3. `--pr` for the post, once it's answered. Merging is still yours.

A systemd timer runs it on Sundays at 07:00. Install the agent itself first: the timer runs what
`uv tool` installed from `main`, never your working copy, which may be on a branch.

```sh
uv tool install git+https://github.com/fleveque/quantic-agent   # → ~/.local/bin/quantic-agent
mkdir -p ~/.config/quantic-agent
cp .env.example ~/.config/quantic-agent/env    # fill it in: absolute paths, set QUANTIC_AGENT_OUT
chmod 600 ~/.config/quantic-agent/env
cp contrib/systemd/quantic-agent.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now quantic-agent.timer
```

```sh
systemctl --user list-timers quantic-agent          # when it runs next
systemctl --user start quantic-agent                 # run it now
journalctl --user -u quantic-agent -e                # what it did
journalctl --user -u quantic-agent -p warning        # only what went wrong
systemctl --user stop quantic-agent                  # stop a run: it resumes next time
uv tool install --reinstall git+https://github.com/fleveque/quantic-agent   # after a merge
```

It is a *user* unit: it runs as you, while you're logged in. A Sunday missed because the computer
was off runs at your next login (`Persistent=true`). Exit 3 (Ollama, Quantic or GitHub not
answering, or the GPU in use) is retried every 30 minutes for up to 12 hours. Exits 4, 5 and 6 are
outcomes to read, not failures. A run left `running` by a hard kill (`kill -9`, a power cut) blocks
its week until you look: `quantic-agent --run N`, then `--week-ahead` for a fresh one.

In the journal each line carries its level and, at the end, its fields (`run=4 state=answered`).
In a terminal the agent prints as before.

## 8d. Every weekday: X posts to pick from

`quantic-agent --daily` drafts the day's X posts and opens them as one issue on the Quantic
repository, for you to pick from, post on X yourself, and tick
([decision 0019](decisions/0019-daily-x-posts.md)). Safe to run any number of times:

1. `--sync`: pull request verdicts, and for each open daily issue, the versions you ticked as posted,
   the `posted` comments and the review (below), and whether you closed it. A closed issue's
   comments are read once more, then no more.
2. Today's posts, unless today has a run already. Code gathers the day's data and picks up to one
   company per angle (a dividend change, an ex-dividend, a yield against its own history), none
   proposed in the last 7 days; the model writes three versions of each, every one checked. This is
   the step that needs the GPU (about a minute), and it steps aside like `--weekly`'s.
3. The issue, titled "X posts for Wednesday 2026-10-28". Without the App configured, its text is
   printed instead.

The App needs **Issues: Read and write** (§8b). An App created before milestone 16 doesn't have it:
on the App's settings page, **Permissions & events** → Repository permissions → Issues → Read and
write → Save; then accept the new permission on the installation (Settings → Applications →
Installed GitHub Apps, or the e-mail GitHub sends). Until then `--daily` drafts the posts and fails
at the issue with a 403 (exit 1, not retried); the run is kept, and running `--daily` again the same
day, once the permission is accepted, opens its issue. A later day drafts its own.

Its timer runs Monday to Friday at 07:30:

```sh
cp contrib/systemd/quantic-agent-daily.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now quantic-agent-daily.timer
journalctl --user -u quantic-agent-daily -e
```

To review an issue before posting, ask Claude Code in this repository: "review today's posts issue"
(the `review-posts` skill). It reads the issue, checks each version against its facts and the
facts against outside sources (the company's releases and filings, a quote), and comments on the
issue from your GitHub account: one version per company, edited where that helps, with what's
wrong with the others. Tick a version you posted exactly as written. For anything else, edited
or written from scratch, leave it unticked and add a comment with what you posted
([decision 0020](decisions/0020-posted-text-captured.md)):

````text
posted BF-B version 2

```text
📊 Brown-Forman yields 3.18%, nearly double its 5-year average of 1.65%.

https://quantic.finance/stocks/BF-B
```
````

`posted BF-B` without a version for a post written from scratch. Every issue repeats this form
at its top (`daily.POSTED_HINT`, tested against the parser so the two can't drift). What you post
becomes an example for the next days' writer: up to three posted texts, the same angle first
([decision 0022](decisions/0022-posted-examples-for-the-writer.md)); `--run N` lists what each
company's writer was shown. A comment that starts with
"posted" but isn't in that form is named by `--sync` and not kept. Add it **before closing the
issue**, or at least before the next sync: a closed issue's comments are read once. Close the
issue when you're done. Exits 4 (no version passed its checks) and 5 (nothing
to post about) are outcomes, not failures.

## 9. Freeing the GPU

The desktop is shared: sometimes something else needs most of the 16GB. From lightest to heaviest:

```sh
ollama ps                        # what's loaded, and how much VRAM it holds
ollama stop <model>              # unload it now; no sudo. The next request reloads it.
sudo systemctl stop ollama       # stop the server entirely
sudo systemctl start ollama      # bring it back
sudo systemctl restart ollama    # after changing its environment (section 6)
```

Unloading is usually enough. Ollama also unloads an idle model by itself after 5 minutes
(`OLLAMA_KEEP_ALIVE`). `Restart=always` in the unit restarts Ollama after a crash, but not after an
explicit `stop`. The server is `enabled`, so it comes back at boot; `sudo systemctl disable --now
ollama` keeps it off until you `enable --now` it again.

The agent runs as a user service on Sundays (section 8c): `systemctl --user stop quantic-agent`
stops a run in progress, and the next start resumes it. Before it starts the model it checks the
GPU and waits for it, and a stopped Ollama makes it wait rather than fail
([design §3.6](design.md#36-concurrency-model)). With Ollama stopped, `quantic-agent` exits with status 3 ("no model
server answering"): nothing was attempted, so the same command can simply be run again later.
Ctrl-C or `SIGTERM` cancels the request in flight and exits with 130 (a second one ends the process
at once), and saves the run so `quantic-agent --resume N` can carry it on (section 8). Ollama stops
working on a cancelled generation within about a second (measured with this client: the agent exited
25ms after Ctrl-C, and Ollama's log said `stop processing`; at milestone 8, GPU use went from 91% to
0% within two seconds of Ctrl-C), so stopping the agent is enough to free the GPU. Cancelling while a model is still *loading* aborts the load, so the next
request starts it again from zero.

---

## Optional: use the desktop's GPU from the laptop

```sh
sudo systemctl edit ollama
#   [Service]
#   Environment="OLLAMA_HOST=0.0.0.0"
sudo systemctl restart ollama
```

Then, from the laptop: `uv run quantic-agent --ollama http://<desktop>:11434 --check`.

Ollama has **no authentication**. Binding to `0.0.0.0` exposes it to the whole network, so only do
this on a trusted LAN, ideally with a firewall rule limiting port 11434 to the laptop.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `412: requires a newer version of Ollama` on pull | Ollama too old for that model | Upgrade (section 1) |
| `X is not on this server` | Model not pulled | `ollama list`, then `ollama pull X` |
| `no model server answering at …`, exit status 3 | Ollama stopped, restarting, or on another host that's off | `systemctl status ollama`; start it (section 9), then `quantic-agent --resume N` with the run number it printed |
| `research gathered no data`, exit status 5 | The model answered without calling a tool, or every call it made was refused. Nothing was written | `quantic-agent --resume N` to try the research again; if it keeps happening for a question, the question may not fit the tools |
| `Quantic's rate limit; retry …` lines, then possibly `rate limit didn't clear`, exit status 3 | More than 60 anonymous MCP requests a minute from this IP address, from the agent or anything else on it | The agent waits it out by itself (between one and two minutes). If it still gave up, `quantic-agent --resume N` later |
| `pacing: waiting …s to stay under Quantic's rate limit` | The agent has sent 50 MCP requests in the last minute, a big batch or a long research | Nothing: it waits its turn rather than being refused |
| An answer with many unsourced figures after research that called many tools | The conversation outgrew `--num-ctx`, and Ollama dropped part of it (`journalctl -u ollama -e \| grep truncating`) | Raise `--num-ctx`, if the GPU has room (`ollama ps`) |
| `qwen3-embedding:0.6b is not on this server` during research or `--approve` | Style memory needs the embedding model | `ollama pull qwen3-embedding:0.6b` |
| `only an answer whose every figure traced can be approved` | The run is `unverified` | Working as intended: an answer with invented figures isn't an example to follow |
| `run N can't be resumed` | The run answered already, is running, or doesn't exist | `quantic-agent --runs` for its state |
| `the model server failed; its log has the cause` | Ollama answered 5xx, e.g. a model it couldn't load | `journalctl -u ollama -e` |
| `figure(s) in the answer came from no tool result`, exit status 4 | `--research` answer contains a number or date no tool returned: invented, rounded, or derived by the model (e.g. "4 months" from 120 days) | Working as intended (design N1). The answer is shown so you can see it, but it isn't trustworthy |
| `research didn't gather the whole week`, exit status 1 | The model asked for too short a calendar, or didn't look up every company in the week | `quantic-agent --resume N` to let it carry on; the message names what was missing |
| `after 3 attempts the prose still has figures: nothing written`, exit status 4 | The Week Ahead's writer kept putting a figure in the prose, usually the number of companies | Run it again; `--run N` shows the last attempt |
| `xx: held: …`, exit status 6 | A Week Ahead translation failed its checks | The other locales were written; `--run N` lists each locale and why one was held |
| `no GitHub App: set QUANTIC_AGENT_GITHUB_APP_ID` or `no repository` | `--pr`/`--sync` settings missing | Section 8b |
| `github-app.pem is readable by others` | The App's private key isn't `600` | `chmod 600` the file, as the message says |
| `401 A JSON web token could not be decoded` | The key isn't the App's, or the App ID is another App's | Generate a new key on the App's page (section 8b, step 3) |
| `404 Not Found` on `/installation` | The App isn't installed on that repository | Install it there (section 8b, step 4) |
| `422 Reference already exists` | That run's branch exists from an earlier attempt | Delete the branch on GitHub, then `--pr N` again |
| `already has an open pull request` | Another run's pull request for the same week is open | Merge or close it, then `quantic-agent --sync` |
| `only research answers can be approved` | `--approve` on a Week Ahead run | Its review is the pull request (milestone 12) |
| `gave up after 600s (--timeout)` | The run took longer than `--timeout`: a slow model at a long context, or a stuck server | Raise `--timeout` (seconds; 0 for no limit), or check `ollama ps` for a model that spilled into system RAM. Too short a timeout during a cold load aborts the load |
| `ON GPU 0% (CPU)` on the desktop | Ollama not using the GPU | `nvidia-smi`; `journalctl -u ollama -b \| grep -iE 'cuda\|gpu'` |
| 64K row much slower than 32K, `ON GPU` below 100% | Cache no longer fits beside the weights | Expected at the limit — that's the measurement. Try section 6. |
