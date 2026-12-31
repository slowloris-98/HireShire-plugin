# HireShire

**An automated job search that runs on your own machine, on your own Claude
subscription.** HireShire sweeps job board APIs across **47,000+ employer boards**,
scores every opening against your resume, and fills out the applications.

Your resume never leaves your disk. The sweep runs from your own IP. Scoring runs
on your Claude Pro or Max subscription, so there is no API bill and no shared
rate limit.

## Install

Make a folder for your job search, put your resume in it, and open Claude Code
there:

```
hireshire_job_search/
└── resume/
    └── original/
        └── your_resume.pdf
```

Then, in Claude Code:

```
/plugin marketplace add slowloris-98/HireShire-plugin
/plugin install hireshire@hireshire
/hireshire:setup
```

That is the whole installation. No `git clone`, no terminal, no YAML.

Setup adopts the folder you launched from, finds the resume you left there, and
writes every run's results back into it. You do not have to create the folders
first — point setup at an empty folder and it builds the layout for you, copying
in a resume from wherever you keep it.

**Requirements:** Claude Code with a Pro or Max subscription (a ChatGPT plan via
the Codex CLI can do the scoring, the applying, or both instead; an OpenAI API key can
do the scoring), Python 3.10+, and about 2 GB of disk — most of it PyTorch,
the rest the two small models the funnel uses. On a machine with an NVIDIA (or AMD)
GPU the install picks PyTorch's GPU build, which runs the funnel's models far faster
and needs about 4-5 GB instead; without one, or on a Mac, you get the standard build.
Node 18+ only if you want auto-apply.

### Platform support

| | |
|---|---|
| **macOS** | Supported. Needs `python3` on PATH — `brew install python` or the python.org installer. |
| **Linux** | Supported. Some distros split out the venv module: `apt install python3-venv`. |
| **Windows** | Supported, and needs **Git Bash** (bundled with [Git for Windows](https://git-scm.com/download/win)). |

Everything mutable resolves through one module, so there are no hardcoded paths
and no shell-specific engine code — the venv is built at
`venv/bin/python` or `venv\Scripts\python.exe` as appropriate, and every
later invocation uses that interpreter by absolute path.

The Git Bash requirement on Windows is the one real constraint: the startup hook
and the recurring sweep are POSIX shell one-liners that probe for
`python3`, then `python`, then `py`. That probe is what makes the same command
work on a Mac, where there is no bare `python` at all.

## The commands

| | |
|---|---|
| `/hireshire:setup` | One-time guided setup. Asks about ten questions in plain English and does the first-run downloads. |
| `/hireshire:start-orchestration` | Sweeps now and then on a schedule until you stop it: scrapes, scores and ranks, writes a CSV per sweep, and — only if you turned auto-apply on — submits applications as jobs are shortlisted. See [Safety](#safety). |
| `/hireshire:apply-link <link>` | Applies to one job on any site, given only its link. Submits a real application, and works with auto-apply off. Other programs can call it too: [APPLY_LINK.md](APPLY_LINK.md). |
| `/hireshire:mark-applied` | Records a job you applied to yourself, or one you are not pursuing. |

## How it decides what to score

Diagrams of the whole flow and of the funnel below: [sys_arch.md](sys_arch.md).

Scoring every posting with an LLM is what makes a search this wide accurate — and
also what makes it expensive. HireShire spends that budget deliberately:

```
location + age filter    free
exclude keywords         free
bi-encoder recall net    cheap semantic check on the job title
detail hydration         fetches descriptions for the survivors that need one
cross-encoder rerank     reads full descriptions against your candidate profile
                         and drops the ones that do not clear the cutoff
LLM score                a real 0-100 verdict on what is left
```

Everything above the last line runs on your own machine and costs nothing, so the
cutoff is the only thing standing between a 19,000-employer sweep and a very large
bill.

The reranker is the part that matters. It reads your profile and the job
description *together*, so it recognises that "seeking strong frontend state
management" is asking for the React work on your resume. Keyword and
embedding filters miss that; this is built to catch it.

Every stage is a yes/no about one job, which is why results appear **while the
sweep is still running** rather than all at once at the end. A separate `top_k`
setting caps how many LLM calls any single run may make — a fuse, not the way jobs
are chosen — so a badly-set cutoff costs you a quiet run rather than your whole
Claude allowance.

Setup writes an expanded "ideal candidate" profile from your resume: not just the
words on it, but the transferable skills underneath, in the vocabulary employers
actually use. That profile is the reranker's query. It is generated from *your*
resume and *your* answers, which is why this works for any field, not just
engineering.

## Scale

| Board | Companies | In the default sweep |
|---|---:|:--:|
| Workday | 13,209 | |
| BambooHR | 11,800 | |
| Greenhouse | 9,996 | ✓ |
| Lever | 4,398 | ✓ |
| Ashby | 4,639 | ✓ |
| Gem | 798 | ✓ |
| Direct portals | 77 | ✓ |
| Oracle Recruiting Cloud | 494 | ✓ |
| Pinpoint | 390 | ✓ |
| Rippling | 1,568 | ✓ |
| Avature | 81 | ✓ |
| **Total** | **47,450** | **22,441** |

**The default sweep is 22,441 of these** — Greenhouse, Ashby, Lever, Gem, Pinpoint, Rippling, Oracle Recruiting
Cloud and the direct portals (Amazon, Apple, Applied Materials, Google, Intuit, Lumen, Meta, Microsoft, Qualcomm, Rivian, which post outside the big
platforms, plus 67 more Eightfold career sites listed in `config/eightfold_tenants.json` and
the Avature career sites listed in `config/avature_tenants.json`). Workday and
BambooHR are off by default because they are slow: Workday is POST-based and BambooHR
needs two requests per company. Turning them on is one answer during setup, and it
makes each run considerably longer.

That total is the shipped list, not a promise of that many live boards. A fair number
of them answer "no board here" on any given day — a company that moved platforms,
or one that has taken its board down. Outside Greenhouse, every slug is tried on
every run anyway: a slug with no board is recorded against that run and tried again
on the next one.

Greenhouse is the exception, because it limits how many requests you can make each
minute and counts the misses too. The 3,425 Greenhouse slugs that had no board when
last checked are skipped, so a default sweep contacts about 19,000 companies. That
list ships with the plugin and your sweeps never add to it. Each refresh rechecks
every Greenhouse slug, so a board that has come back is searched again from the next
release.

There is deliberately no skip list that learns from your sweeps. One that did could
only grow, since a board is never re-checked once it is on the list, so a company
that was briefly unreachable would be dropped for good and nothing you could see
would say so. Trying the rest every time costs requests in a phase that is
already rate-limited per board, and it means a board that comes back is picked up
on the next sweep without you doing anything.

## Where your data lives

Everything mutable — the SQLite database, your config, your results, the venv —
lives in `~/.claude/plugins/data/hireshire-hireshire/`. That directory survives
plugin updates. The install directory is replaced wholesale on every update and
holds only shipped, read-only content.

## Safety

The applier submits **real applications**, and there is exactly one gate on the
unattended kind, shipped in the safe position. (`/hireshire:apply-link` is the other
kind: one application, to the one job you send it.)

- `enable_applier: false` — the phase does not run at all.

Turn it on and every sweep opens a browser on its own and submits applications to
real employers, with no confirmation step — one job at a time, each as soon as it is
shortlisted rather than after the sweep ends. There is deliberately no rehearsal mode:
a `dry_run` setting used to fill forms without submitting, but a rehearsal left on
indefinitely is indistinguishable from a broken applier, which is what it became.

Three things still limit the blast radius. The applier sends at most
`max_per_company` applications (2 by default) to one employer in any
`company_window_hours` (72): a further job there waits under **Jobs Shortlisted**,
labelled with when the next slot opens, and is applied to on the first sweep after
that. `exclude_companies` skips employers whose
portals need an account login — those jobs go to **Needs Attention** on the overview
page, for you to apply to by hand. And the applier will not invent experience you do
not have: if a required question cannot be answered honestly from your resume, it
records an error and moves on — which lands in the same place.

**Signing in is off until you turn it on.** With `read_email_codes`, a Claude session may
read emailed codes through your own Gmail connector, which it can search but not send from
or delete. Portal passwords are typed into `applier.yaml` by you, are stored there as plain
text, and are entered by the browser without the model seeing them.

**What it typed is kept.** Every session's actions and answers are saved in the local
database, so you can check what was said in your name.

A job it could not get to at all ends up there too. When a browser session fails to
start, the job is retried on later sweeps for `backlog_hours` (72 by default, widened to
`company_window_hours` plus a day — 96 — while the company limit is on); if the
window closes with no application made, the job moves to **Needs Attention** with the
posting link, rather than sitting in your shortlist waiting for something that is no
longer coming.

## Development

```bash
claude plugin validate . --strict     # before every release
claude --plugin-dir .                 # load this repo as a plugin locally
pytest                                # the test suite
```

When a sweep misbehaves, the launcher answers the diagnostic questions without
building anything:

```bash
sh scripts/hireshire.sh --paths       # where ROOT and DATA actually resolve to
sh scripts/hireshire.sh --stop        # stop a sweep, killing the whole process tree
```

Running the engine directly from a checkout works too — with no plugin
environment variables set, everything falls back to `./data/`. Note that this is a
*separate* install from your real one: config written this way does not reach
`~/.claude/plugins/data/`, and the first such command builds a second venv under
`./data/`. Check `--paths` first if you meant to touch the real one.

```bash
python scraper.py                     # sweep the boards
python matcher.py                     # score the latest scrape
python orchestrate.py --once          # both, end to end
python scripts/discover_all.py --crawls 1 --write   # find new slugs for every board (drop --write for a dry run)
```
