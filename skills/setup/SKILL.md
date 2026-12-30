---
name: setup
description: One-time guided setup for HireShire — points it at your resume, works out what roles to look for, and does the first-run downloads. Run this before start-orchestration.
---

# HireShire setup

Walk the user through configuration **conversationally**. Never show them a YAML
file, never ask them to edit one, and never ask them to open a terminal. Every
value below is written for them by `hireshire.config_writer`.

## Running engine commands

Every action in this skill is one command. Always go through the bundled launcher:
macOS has no bare `python`, and on Windows a Microsoft Store stub named `python3`
sits on PATH but does not work. The launcher resolves a real interpreter,
bootstraps the venv if needed, and re-execs inside it.

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py <subcommand> [args]
```

| what you need | subcommand |
|---|---|
| copy the default config into the data dir | `install-config` |
| create the user's job-search folder | `init-workspace "<path>"` |
| resumes already sitting in the workspace | `find-resumes "<workspace>"` |
| validate + copy their resume in | `install-resume "<file>" "<workspace>"` |
| the same, into one country's own folder | `install-resume "<file>" "<workspace>" --country "India"` |
| the same, for one kind of job | `install-resume "<file>" "<workspace>" --category "AI Engineer"` (and `--country`) |
| read the resume, to draft target roles | `resume-text "<file>"` |
| see a phase's current settings | `get <phase>` |
| see a phase's editable keys and what they mean | `field-docs <phase>` |
| write settings | `set <phase> --json '{...}'` |
| write the search profile | `write-profile --text "..."` |
| save answers the user wrote themselves | `write-voice --text "..."` |
| pull the models | `warm-models` |

**Never write Python to a file and run it.** That is what this skill used to do, and
it is why setup asked the user's permission a dozen times before showing them a
single job: Claude Code matches permission rules against the exact command string,
so a heredoc — whose body differs on every call — can never be approved once. The
subcommands above are fixed shapes and are approved automatically. If you need
something the table does not cover, prefer doing without it; a new subcommand
belongs in `scripts/setup_cli.py`, not in a temp file.

Three rules behind that, all learned the hard way:

- **Never invoke the venv interpreter yourself.** It skips `run_engine.py`, which
  is what sets `PYTHONPATH` — so `import hireshire` fails — and what pins the data
  directory. Hand-rolled `export` lines get one of the two wrong.
- **`${CLAUDE_PLUGIN_ROOT}` is fine to write. The matching CLAUDE_PLUGIN_DATA
  placeholder is not** — never put it in a command. Claude Code substitutes both
  into this file before you read it, but the data one does not resolve to the same
  directory on every interface: the Claude desktop app gets a different one from the
  terminal and the VS Code extension. A file written there lands somewhere the
  engine never looks, and nothing reports the mistake.
- **Ask for the data directory, never guess it.** One command, and it works before
  the venv exists:

  ```bash
  sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" --paths
  ```

  It prints `ROOT=<path>` and `DATA=<path>`. You rarely need it now —
  `write-profile` resolves `DATA` itself and prints where it wrote — but it is the
  one supported answer when you do.

## Step 0 — set expectations, then install

**Say this before you run anything.** The install is minutes of silence otherwise,
and a user watching a still spinner concludes the plugin has hung — which is exactly
what happened when this ran from a session hook instead:

> Setup takes about 15-20 minutes, most of it a one-time download of the models
> that decide which jobs are worth scoring. It happens now rather than in the
> middle of your first search. I'll tell you when it's done.

**Give the time, never the download size.** A number of gigabytes is not something
the user can act on — they cannot make it smaller, and it lands as a warning about
their disk rather than an answer to the only question they are asking, which is how
long they will be sitting there. State the minutes and move on. This applies
wherever the install is described, including the text `--bootstrap` prints.

Only then start the install, and say so again when it returns:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" --bootstrap
```

This is the step that downloads. It is safe to re-run: it compares the shipped
requirements against a lock file in the data directory and returns immediately when
the environment is already current, so on a warm install it costs nothing and you
can move straight on.

If a session-start message already told you dependencies are missing, that is the
same fact reaching you early — pass it to the user in your first sentence rather
than waiting until you are about to install.

Then copy the default config into the data directory. Everything after this edits
that copy, so plugin updates never overwrite their answers.

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py install-config
```

## Step 1 — where their job search lives

Ask this **before** the resume question: the resume gets copied into the folder
they pick, so it has to exist first.

This is the one answer you supply rather than the engine. **You can see the working
directory; the engine deliberately cannot** — a plugin's cwd is whatever project
the user happens to be in, so the engine reads this from config and never from cwd.
Capture it once, here.

Default to the folder this session started in. Show it and ask:

> I'll keep your job search in `<cwd>`. Your results go in
> `hireshire_run_results/`, and I'll keep a copy of your resume in
> `resume/original/`. Somewhere else? Give me the full path.

Then create the structure and record it:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
    init-workspace "<their answer, or cwd>"
```

It prints the absolute path it created. Write **that** path back:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
    set scraper --json '{"workspace_dir": "<the printed path>"}'
```

`init-workspace` creates `resume/original/` and `hireshire_run_results/` if they
are missing, so a folder they made thirty seconds ago and left empty is fine. It
refuses a folder inside the plugin's own directories — those are wiped on update —
and tells them why.

Say once, plainly: **this is recorded, so results land there even if they later
launch Claude Code from somewhere else.** Re-running `/hireshire:setup` is how they
move it; results already written stay where they are.

## Step 2 — the questions

Ask these **conversationally and in small groups** — two or three at a time, not
as a ten-item form. Confirm what you understood before writing.

**Use `AskUserQuestion` for every question below that has a small set of sensible
answers**: locations, posting age, match threshold, jobs per run, job boards, scoring
backend, scoring effort, poll interval, auto-apply, the company limit, which CLI applies,
and the title-exclusion list you draft in question 6. This skill already names a
default or a recommendation for almost all of them — put that option first and mark it
recommended. The user gets one tap instead of typing, and "Other" is always there for anyone who wants something else, so
offering options never narrows what they can say.

Three answers stay free text, because they are open-ended and a menu would constrain
them: the path to their resume, the correction to the target roles you drafted in
question 6, and the years of experience you read off the resume in question 7 — that
one is a number to accept or correct, not a choice between options. Question 6 is the
one step that uses both: the roles come back in the user's own words, and the title
exclusions — which cannot be undone — get their own tappable confirmation before
anything is written.

### How to write a value

`set <phase> --json '{...}'` takes **flat keys**, never the YAML nesting. The names
below are the keys; where they sit in the file is the writer's business. One `set`
can carry several keys for the same phase — batch a group of answers into one call
rather than one call per question:

| phase | keys |
|---|---|
| `scraper` | `location_filter`, `exclude_companies`, `max_age_hours`, `enabled_platforms`, `poll_interval_hours`, `workspace_dir` |
| `matcher` | `threshold`, `provider`, `model`, `effort`, `skip_llm`, `resume_path`, `search_profile_path`, `include_keywords`, `exclude_keywords` |
| `funnel` | `targets`, `top_k`, `rerank_min_score` |
| `applier` | `enable_applier`, `provider`, `model`, `effort`, `resume_path`, `resume_by_country`, `resume_profiles`, `first_name`, `last_name`, `email`, `phone`, `linkedin_url`, `github_url`, `portfolio_url`, `postal_code`, `street_address`, `education`, `work_authorized`, `requires_sponsorship`, `willing_to_relocate`, `gender`, `race_ethnicity`, `disability`, `veteran_status`, `standing_answers`, `max_per_company`, `company_window_hours`, `exclude_companies`, `read_email_codes` |

So it is `set matcher --json '{"exclude_keywords": [...]}'` — **not**
`'{"title_filter": {"exclude_keywords": [...]}}'`, which is rejected.

Four things that trip people up:

- **A key you do not write keeps its old value.** These files live in the plugin's data
  directory and survive updates and re-runs, so this skill is editing whatever the last
  run left behind — it is not filling in a blank form. That matters most when the user is
  *changing* an answer: write every key the answer covers, including the ones whose value
  is the default, or a setting they just changed will stay as it was with nothing saying
  so. The provider questions below say exactly which keys that means.
- `matcher` and `funnel` are two whitelists over the *same* `matcher.yaml`. Writing
  one never disturbs the other, but the phase has to match the key.
- List keys (`location_filter`, `enabled_platforms`, `include_keywords`,
  `exclude_keywords`, `targets`) want a **list**, even for one item. A bare string
  is wrapped for you, but write the list.
- `field-docs <phase>` prints the live keys and what they mean. Use it if this table
  and the code ever disagree.

1. **Resume** → `matcher.resume_path`, and the same path to `applier.resume_path`.

   Look in the workspace first. A PDF already sitting in `resume/original/` means
   the documented flow worked — offer it by name and confirm rather than asking for
   a path.

   ```bash
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       find-resumes "<workspace>"
   ```

   On a re-run it may also print files from country folders such as `resume/india/`
   (question 11). Offer the one `get applier` shows as `resume_path`, if it is listed.

   Otherwise ask for the file and install it:

   ```bash
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       install-resume "<their path>" "<workspace>"
   ```

   It prints the copy's path. Write that to both phases:

   ```bash
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       set matcher --json '{"resume_path": "<printed path>"}'
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       set applier --json '{"resume_path": "<printed path>"}'
   ```

   It validates with `extract_resume_text` **before** copying, so a scanned PDF
   fails now — while they can still pick another file — rather than three minutes
   into the first run, and it leaves nothing behind in their folder when it does.
   Then it copies the file into `resume/original/` so the whole search is one
   directory. It never overwrites: same name, different contents gets a numbered
   suffix.

   **Write the path it returns**, which is the copy's, not the one they typed.

2. **Locations** → `scraper.location_filter`, a **list**. Case-insensitive substring
   match, so `["united states"]`, `["remote"]`, `["london", "berlin"]` all work. One
   location is still a list. Empty list means everywhere.

3. **Posting age, in hours** → `scraper.max_age_hours`. Offer **6 hours
   (recommended)**, 12 hours and 24 hours, in that order; "Other" takes any number of
   hours, and an answer given in days is multiplied by 24. It has to be wide enough to
   cover the gap between sweeps — see question 9, which checks the two together.

4. **Match threshold, as a number from 0 to 100** → `threshold` on the **`matcher`**
   phase. Offer numbers — 75 recommended, plus a couple either side — and let "Other"
   take any value they prefer. **Never offer word-based tiers** like "strict" or
   "relaxed": the setting is a number, the user should see the number they are
   choosing, and a label hides how much a step actually moves the filter.

   The funnel has its own `encoder_threshold` — a 0-1 cosine recall net, an unrelated
   setting that setup must never touch. It is deliberately loose; raising it throws
   away the differently-worded jobs the reranker exists to catch.

5. **A ceiling on jobs scored per run** → `top_k` on the **`funnel`** phase.
   Default 150. Present it as a safety limit, not as how jobs get chosen — the
   cross-encoder cutoff does that, and it is not a setup question.
   - On a **Claude subscription** these calls draw on the **same allowance as
     their own Claude chat** — a rolling 5-hour window plus a weekly one. Say this
     plainly; a user who does not know it will be surprised when a sweep eats into
     their conversations.
   - On a **ChatGPT plan through Codex** it is the same trade: the calls draw on
     their plan's Codex usage limits, shared with their own Codex use.
   - On a **paid API key** it is a straight cost dial and can go higher.

   Jobs that arrive after the ceiling is reached stay eligible for the next run, so
   this is safe to raise later. Do not ask about `rerank_min_score`: it is a raw
   model logit with no meaning a user could reason about, and
   `scripts/calibrate_cutoffs.py` derives it from real runs once they have some.

6. **Target roles.** This single step is what makes the plugin work for any field,
   and it is the main defence against missing jobs that are a real fit but worded
   differently.

   **Draft first, then ask.** By this point their resume is installed and readable:

   ```bash
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       resume-text "<the installed path>"
   ```

   Read it and settle **two** things before you draft anything: what they do, and
   **which rung of their field's ladder they are actually on**. The rung is what makes
   the exclusion list below correct, and nothing else in setup gives it to you — the
   number in question 7 is about the *posting's* stated minimum and never looks at a
   title at all.

   Then propose concrete target roles and let them correct you:

   > From your resume this looks like mid-level Account Management / Customer
   > Success in SaaS — individual contributor, no direct reports. Is that the target,
   > and is there anything you'd rule out — industries, a specialisation you're done
   > with?

   That is a far better question than asking cold, and it is faster for them. Ask this
   one as free text — the useful answer is a correction in their own words, which no
   menu can anticipate. And if a question turns out to have only one real answer, state
   it as an assumption and move on rather than inventing a second option to pad it out
   into a choice. That is a rule against fake choices, not against offering real ones.

   Then generate three things from their answer *and* the resume text:

   - `exclude_keywords` (phase `matcher`) — title words never worth an LLM call. Draft
     these from the seniority ladder below, plus anything the user ruled out. **Never
     leave this empty by default, and never fill it by guessing**: it is the one value
     in this step that cannot be taken back.
   - `targets` (phase `funnel`) — an **exhaustive** list of adjacent and synonymous
     **job titles** they are qualified for. Aim for dozens. This is a recall net;
     over-inclusion is cheap and under-inclusion loses jobs permanently.
   - `search_profile_path` (phase `matcher`) — a dense ~200-word "ideal candidate"
     profile. Describe the **underlying transferable skills**, in the vocabulary
     employers use, not just the literal nouns on the resume — "React" should also
     appear as "component-based UI development" and "frontend state management".
     This text is the reranker's query and is what closes the vocabulary gap.

     `write-profile` puts it in the right directory and prints where it landed, so
     you never name `<DATA>` yourself and there is nothing to `ls` afterwards. That
     matters: a run whose profile went to the wrong directory does not fail — the
     reranker simply has no query, the cross-encoder is skipped, and the LLM budget
     is spent on unranked jobs. The only symptom is one
     `search_profile_path set but not found` line in the log.

   `include_keywords` is optional: leave it empty unless the user wants a hard
   keyword requirement. An empty include list means the semantic gate decides, which
   is usually what they want. It matches whole words on the same rule as the
   exclusions, so `include: ["engineer"]` does not admit Engineering Manager. If they
   do want one, **check it against the exclusions first — exclude wins.** The title is
   tested against the exclusions *before* the include fast-pass is considered, so
   `include: ["senior engineer"]` alongside `exclude: ["senior"]` does not fast-pass
   anything; it drops everything.

   **The seniority ladder.** The recall net cannot do this part for you: "Senior
   Software Engineer" and "Software Engineer" are nearly the same string, so the
   encoder scores them alike, and the cross-encoder reads a description written for
   much the same work. Seniority is the one distinction the free gates cannot make,
   which is why it has to be a keyword rule — not a way to save money, a way to stop a
   capped per-run budget being spent two rungs above the user's head.

   Every field has the same ladder; only the words change. Place the user on it from
   the most responsible title they have actually **held**, not one they are aiming at,
   and read scope — reports, budget, who signs off — rather than the noun alone.

   | rung | what it is |
   |---|---|
   | 0 | trainee, student, apprentice, new grad |
   | 1 | individual contributor, no qualifier on the title |
   | 2 | experienced IC — the first "promotion word" in that field |
   | 3 | expert IC or first-line manager of a single team |
   | 4 | department head, several teams or a function |
   | 5 | executive — the function's name sits in the title with a chief or vice |

   **Exclude upward only.** Draft one term for each rung *above* theirs, spelled the
   way their field spells it. **Never auto-add junior, intern, entry-level, trainee,
   apprentice or co-op terms** — those rungs are below them, they are cheap to skim
   past, and a career changer who took a pay cut wants exactly those postings.
   Below-band terms go in only when the user names them.

   *Worked example — software, ~4 years, titles "Software Engineer" then "Software
   Engineer II":* rung 1. Above them: `"senior"`, `"sr"`, `"staff"`, `"principal"`,
   `"director"`, `"vice president"`, `"vp"`, `"head of"`. Every rung word stands
   alone here because in software each one genuinely *is* a promotion — Staff Engineer
   sits above Senior — and the bare form is what catches Staff ML Engineer and Staff
   Data Scientist without anyone having to enumerate the specialisations.

   *Worked example — registered nurse, 5 years, med-surg floor:* also rung 1, and the
   list comes out completely different from the same rule. Above them: `"nurse
   manager"`, `"director of nursing"`, `"chief nursing"`. Note what is **not** there:
   `"staff"` is this user's own rung — Staff Nurse *is* the job — so unlike the
   software case it is not a seniority word at all and is left out entirely rather
   than qualified. `"manager"` is bare in software and phrased here for the same
   reason, since Case Manager and Office Manager are not nursing promotions.
   `"charge nurse"` is a shift role rather than a rung, and Nurse Practitioner is a
   different licence rather than a promotion — a credential the user does not hold is
   not a seniority exclusion, and it only goes in if they ask.

   **When the band is ambiguous, resolve it upward.** A career change, a long contract
   stretch, or a two-person startup where they were "Head of Growth" at three years
   all read as two rungs at once. Take the higher one, say which two you were choosing
   between, and let them settle it — the same posture as the number in question 7. The
   errors are not symmetric: a band read one rung too high leaves a few over-ambitious
   postings in the pool, which costs some scoring budget and nothing else, while a
   band read one rung too low permanently deletes the promotion they were applying
   for.

   **That asymmetry governs every choice below.** A term that is too narrow costs one
   extra scoring call. A term that is too broad silently deletes a slice of their
   market for the life of the install: a title-excluded posting is dropped before it
   is scored, is kept out of the results table on purpose, and is never reconsidered
   on a later sweep even if the keyword is removed. When in doubt, leave the term out —
   the cost of omitting one is a few scoring calls, and it is recoverable.

   **So check every term for over-reach.** The filter is a case-insensitive
   **whole-word** test over the job **title** and nothing else — no stemming, no
   description. `"intern"` drops Intern and leaves Internal Tools Developer alone.
   Phrases work too and are matched literally, punctuation and all — `"head of"`,
   `"manager, engineering"` — though the rules below say to prefer a single word.

   **A word is still a word in another field's title.** `"lead"` no longer matches
   Lead Generation Specialist or Leadership Development Partner, but it does still
   match **Team Lead** and **Tech Lead** — and `"manager"` still deletes Account
   Manager, Product Manager and Case Manager. The rung words below are dangerous
   because they are *genuinely those words* in someone else's ladder, and whole-word
   matching does nothing about that.

   Three rules follow, and together they cover almost every case.

   - **Draft the bare word.** `"staff"`, not `"staff engineer"`. `"principal"`, not
     `"principal engineer"`. One word catches every specialisation at that rung —
     Staff Engineer, Staff ML Engineer, Staff Software Engineer, Staff Data Scientist
     — where a phrase catches the one you thought of and silently misses the rest.
     Reach for a phrase only when no single word carries the rung on its own: `"head
     of"`, because a bare `"head"` means nothing by itself.

   - **The word has to mean a rung *in their field*.** This is the test that makes the
     bare word safe, and it is where the whole danger now sits. Before drafting a
     word, ask what it means at *this user's* level in *their* profession. If it is
     their base rung rather than a promotion, it is not a seniority word for them at
     all and does not belong in the list in any form — draft their field's real rung
     words instead. `"staff"` is two rungs up for a software engineer and is the job
     itself for a Staff Nurse, and the traps below are all this same shape.

   - **Expand every term to every spelling a posting would actually use.** Nothing is
     stemmed and nothing is expanded for you, so each spelling is a separate keyword
     and a term you write once covers exactly one string. `"intern"` becomes
     `"intern"`, `"interns"`, `"internship"`, `"internships"`. `"vice president"`
     becomes `"vice president"` and `"vp"`. `"senior"` becomes `"senior"` and `"sr"`.

     Bound it by what employers write, or the list fills with strings no posting
     contains. Job titles are overwhelmingly singular, so `"staff"` needs no
     `"staffs"` and `"director"` needs no `"directors"`. The forms that really do
     appear are abbreviations, and the nouns naming a *programme or cohort* —
     internship, apprenticeship, residency, fellowship — which is exactly the
     `"intern"` family above.

     Two abbreviations are worth knowing exactly, because both used to need defensive
     spellings and no longer do. `"sr"` is safe: it misses SRE, and it already covers
     **both** `Sr Engineer` and `Sr. Engineer`, since the period is not a word
     character — so **never draft `"sr."` as a separate term**. `"vp"` is safe too and
     misses AVP, a *mid-level* title in banking. But an abbreviation never replaces
     the spelled-out form: postings write both, so both go in.

   The same expansion applies to `include_keywords` on the rare occasion the user asks
   for one — an include list that omits a spelling drops jobs rather than admitting
   them, which is the more expensive direction to get wrong.

   **The traps, which are the evidence for that second rule.** Each of these is a
   perfectly good bare exclusion in one field and deletes the user's own job in
   another, so it is the profession — never the word — that decides whether it goes
   in:

   - `staff` is the junior IC rung in accounting, nursing, law and journalism — Staff
     Accountant, Staff Nurse, Staff Attorney, Staff Writer. Excluding it bare deletes
     the user's own job.
   - `senior` is a *client group* in care work: Senior Care Coordinator, Senior Living
     Advisor, Senior Services Manager.
   - `director` is a craft title in film, TV and design — Art Director, Creative
     Director, Director of Photography — and in a small nonprofit an Executive
     Director runs four people.
   - `principal` runs a school in education and means partner in law, consulting and
     architecture.
   - `manager` is the IC title in sales, product, projects and social work: Account
     Manager, Product Manager, Case Manager.
   - `partner` is an IC in HR and marketing: HR Business Partner, Partner Marketing
     Manager.
   - `head` still matches Head of Household, though no longer Headhunter. `"head of"`
     is the spelling that means the rung.
   - `lead` still matches Team Lead, Tech Lead and Lead Engineer — which may be the
     rung they mean — but no longer Lead Generation or Leadership. If what they mean is
     "no people management", exclude the management nouns instead.

   `intern` is the clearest worked example of the expansion rule. It is now safe to
   write plainly — it drops Intern without touching Internal Auditor or International
   Sales — but it covers **only** that one string. A user who says "no internships"
   gets all four terms, `"intern"`, `"interns"`, `"internship"`, `"internships"`,
   because a posting titled *Summer Internship Program* contains none of the other
   three. The ladder never adds any of them on its own: those rungs are below the
   user's, and they go in only if the user asks for it.

   **Last check before the list reaches the user: run the exclusions against your own
   `targets`.** Lowercase both. If any exclusion appears as a whole word inside any
   target title, one of the two is wrong, and you have written a filter that deletes
   the recall net you built in the same breath. Fix it first.

   **Then confirm the list with `AskUserQuestion`** — not a rhetorical "sound good?".
   Show the drafted terms in full, on one line, say which model drafted them — you
   are whatever model this session is running, and a user on a small one should know
   to read the list twice — and state the consequence in one sentence.

   **Group the spelling variants** so expansion does not turn that line into a wall:
   write `senior (+ sr)` and `intern (+ interns, internship, internships)` rather than
   six loose words. Grouping is presentation only — every string shown is written, and
   none is hidden, which is what the permanence warning below depends on.

   > Drafted by <the model you are running as> from your resume. These are permanent:
   > a posting whose title contains one of these words is dropped before it is scored,
   > never appears in your results or in any "why was this skipped" list, and does not
   > come back if you remove the word later.

   Offer four outcomes, with the drafted terms named in the first:

   - **Use these** (recommended) — name the actual terms: "Skip senior (+ sr), staff,
     principal, director, vice president (+ vp), head of."
   - **Keep the next rung up** — "Drop `senior` from the list so Senior <role>
     postings still get scored." Offer this whenever they are not already on the top
     rung: the rung immediately above them is the one they may be promoted into, and
     it is the term most likely to be regretted.
   - **Exclude more** — "Name any titles, seniorities or specialisations to add."
   - **No title exclusions** — "Score whatever the recall net returns. Rules nothing
     out, spends more of the per-run budget."

   Those are four genuinely different outcomes, which is what makes them options
   rather than padding; "Other" is for the user who wants to hand you an edited list
   in their own words.

   If they edit, their answer is a request and not a keyword list. Run all three rules
   over whatever they say, expansion included — this is the path that matters most for
   it, since below-band terms only ever arrive here. "No internships" becomes
   `"intern"`, `"interns"`, `"internship"`, `"internships"`, not the one word they
   said. Then re-run the over-reach test and the `targets` check — "no lead roles"
   becomes `"tech lead"` and `"team lead"`, never `"lead"` — then state the final list
   back in one line and write it. **Do not ask a second time**; one confirmation is
   the deal and a second is an interrogation. If the answer leaves the list empty,
   write the empty list and say so plainly: nothing is filtered on title, and every
   posting the recall net returns is eligible for scoring.

   **Show all three back before you write anything** — the targets and the profile to
   edit freely in conversation, the exclusions through the confirmation above. Then:

   ```bash
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       write-profile --text "<the ~200-word profile>"
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       set matcher --json '{"exclude_keywords": [...], "search_profile_path": "profile.md"}'
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       set funnel --json '{"targets": [...]}'
   ```

7. **Years of experience.** You already have the resume text from the step above, so
   read a number out of it and make them confirm it — one short question, in the same
   turn as the draft above if that reads naturally:

   > From your resume I read about **4 years** of professional experience. I'll use
   > that to skip postings asking for meaningfully more — correct me if it's off.

   **Propose, never assume.** Every drop this setting causes is relative to this one
   number, in every future sweep, and a value two years low silently discards two
   years' worth of legitimate jobs with no error anywhere. If the resume is ambiguous
   — a career change, a long gap, freelance work — say what you are unsure about and
   let them settle it. Count professional experience, not education.

   This is not the seniority band from question 6, and the two never touch. The band
   is about words in the *title* and drops the posting for good; this number is
   compared against the minimum the *posting* states in plain text ("5+ years", "3-7
   years"), and that gate deliberately refuses to infer years from a seniority word —
   a "Senior" posting naming no number is kept. Getting one right does not cover for
   the other being wrong.

   Write it only once they have confirmed:

   ```bash
   sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
       set funnel --json '{"experience_enabled": true, "candidate_years": 4}'
   ```

   What to tell them if they ask what it does: postings state a minimum in plain text
   ("5+ years", "3-7 years"), it is read directly with no model and no cost, and
   anything within six months of the bar still counts as a match. It never rejects
   them for having *too much* experience, and the ~quarter of postings that state
   nothing are always kept.

   If they would rather not filter on this at all, write
   `'{"experience_enabled": false}'` and move on — do not argue the point.

8. **Which job boards** → `enabled_platforms` (phase `scraper`), a list. Present as
   a time trade-off, not a list of vendor names:

   > The default sweep covers the faster job boards. Turning on the two slower
   > board types searches many more employers, but each run takes considerably
   > longer.

   Default is `greenhouse`, `ashby`, `lever`, `gem`, `direct`, `oracle`, `pinpoint`, `rippling`; the slower two are
   `workday` and `bamboohr`. Do not quote employer counts, and do not quote a specific
   multiplier for the extra time — nobody has timed it yet. Say "considerably
   longer" until a real timed run exists.

9. **How often to re-run**, in hours → `poll_interval_hours` on the **`scraper`**
   phase. Offer **3 hours (recommended)**, 2 hours and 4 hours, in that order; "Other"
   takes any number of hours. This is what `/hireshire:start-orchestration` sweeps on;
   the monitor cannot read `${user_config.*}`, so this value is the only way the user's
   answer reaches it.

   **Check it against the posting age from question 3.** The age cutoff is fixed when a
   sweep starts, and the wait only begins once a sweep finishes, so the gap between two
   sweeps is the poll interval *plus* the sweep itself — which can take up to about an
   hour. If poll interval + 1 hour is longer than the posting age, postings published in
   between are never seen. When that happens, raise `max_age_hours` to at least poll
   interval + 2 hours, rounded up to the next of 6, 12 or 24, and tell the user you did
   and why. Extra sweeps are cheap: jobs an earlier sweep already judged are skipped, so
   a shorter interval adds scraping time, not scoring calls.

10. **Scoring backend** → `matcher.provider`.
   - **Their Claude subscription** (`claude_code`) — the default, and the reason
     this plugin exists. No API key, no per-job cost. Then ask for `model` and
     `effort` (low / medium / high / xhigh / max; low is the default and usually
     enough).

     Write all three, not just the ones they changed — this is the branch whose `model`
     the engine passes to `claude -p`, so a Codex model left over from a previous run
     would fail every scoring call in the sweep:

     ```bash
     sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py set matcher --json '{"provider": "claude_code", "model": "<model>", "effort": "low", "skip_llm": false}'
     ```

     This model judges jobs during a sweep and nothing else. It has no bearing on the
     exclusions, targets or profile drafted in question 6 — those are written by
     whichever model is running this setup conversation, which is why that list gets
     confirmed before it is written. The same holds for the Codex option below.
   - **Their ChatGPT plan, through the Codex CLI** (`codex`). No API key either.
     First check it can work:

     ```bash
     sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py codex-check
     ```

     It prints JSON with `installed`, `logged_in` and `models`. If `installed` is
     false, tell them to install Codex; if `logged_in` is false, tell them to run
     `codex login` in their own terminal and sign in with ChatGPT. Do not run either
     for them — the sign-in opens a browser and is theirs to do. Re-run the check
     once they say it is done, and offer the other options if they would rather not.

     When both are true, ask which model to use, offering only the `models` entries
     it printed (by `name`), and then `effort`, offering only that model's
     `efforts` list, with low as the default. Pin both — never leave `model` as a
     Claude name, the engine refuses it for this provider:

     ```bash
     sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py set matcher --json '{"provider": "codex", "model": "<model>", "effort": "low", "skip_llm": false}'
     ```
   - **An API key** (`openai` etc.) — tell them to put the key in their
     environment and install `requirements-byo-key.txt` into the plugin venv. Write the
     provider and a model for it, for the reason above:

     ```bash
     sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py set matcher --json '{"provider": "openai", "model": "<model>", "skip_llm": false}'
     ```
   - **No LLM scoring** (`skip_llm`) — offer this last, and only as itself: pick it
     if they want the **scraping side only**. HireShire sweeps the boards and collects
     the jobs that match, for them to read themselves; nothing judges them, and no
     Claude allowance, ChatGPT plan or API key is used.

     Write `skip_llm` along with a coherent `provider` and `model`, so the file is left
     in a state where turning scoring back on by hand works:

     ```bash
     sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py set matcher --json '{"skip_llm": true, "provider": "claude_code", "model": "claude-sonnet-5", "effort": "low"}'
     ```

     Lead with what this mode **is**, not with what it lacks. Sweeps run as normal and
     the results CSV and dashboard fill up as usual — only the judging step is skipped.
     Jobs are chosen by the funnel on their own machine: the title keywords from
     question 6, the encoder, and the cross-encoder reading each full description
     against their profile.

     Then tell them the three things that actually change:

     - **Every job passing the funnel is shortlisted**, so `threshold` stops applying
       and the shortlist will be longer than a judged sweep's.
     - `funnel.rerank.min_score` becomes the only quality dial. Raising it is how they
       tighten the shortlist; `scripts/calibrate_cutoffs.py` cannot help them pick a
       value, because it derives one from scored postings.
     - The dashboard shows an em dash in the LLM column and carries no rationales —
       the judge's reasoning is the only prose on that page.

     Say that scoring can be turned on later by re-running this setup.

11. **Auto-apply?** → `applier.enable_applier`. Default to **no**, and only turn it
    on if they ask for it. If yes, gather two things before writing anything.

    **If question 10 chose no LLM scoring, do not ask this.** Write the gate off and
    say why in one line — they chose the scraping side only, and nothing has judged
    these jobs, so submitting real applications to that shortlist unattended is off.
    Tell them auto-apply becomes available again if they re-run setup with scoring on.

    ```bash
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py set applier --json '{"enable_applier": false}'
    ```

    Write the key rather than leaving it to the default: these files survive re-runs,
    so a user who had auto-apply on and has now switched to scraping only must
    actually have it turned off.

    **Contact details and links, read off the resume.** You already have its text
    from question 6. Pull out first name, last name, email, phone, a LinkedIn URL, a
    GitHub URL and one portfolio-type URL (personal site, portfolio). Show them back on one
    line and let the user correct them, as free text; do not ask for each one
    separately. Leave a link empty when the resume has none, and never construct
    one from their name: a guessed URL on a real application points at a stranger.

    Ask for their **ZIP / postal code** (`postal_code`) and **street address**
    (`street_address`, one line) in the same line. Many forms require them and a resume
    rarely shows them. Propose either only if the resume states it; never work it out
    from a city. Either may be skipped: write `""` for a skipped one. Write both as
    strings, leading zeros kept.

    **A resume per country.** Only when the locations from question 2 cover more than
    one country. Name those countries and ask, with `AskUserQuestion`, whether to use
    the **same resume for all of them (recommended)** or a **different one for some**.
    For "different", ask which countries and for the PDF for each, as free text, then
    install each into its country's own folder:

    ```bash
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
        install-resume "<their path>" "<workspace>" --country "India"
    ```

    The resume from question 1 stays the main one, and matching always uses it. Ask which
    country it is for. If that is one country, install it the same way with that country,
    and write the printed path to both phases, replacing the `resume/original/` one:

    ```bash
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
        set matcher --json '{"resume_path": "<printed path>"}'
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
        set applier --json '{"resume_path": "<printed path>"}'
    ```

    If it serves several countries, leave it where it is.

    Write `resume_by_country` in the call below as `{"<country>": "<printed path>"}`,
    with only the countries that differ, by full English name ("India", "United
    States"). Write `{}` when they use one resume or search one country, so an answer
    from an earlier setup does not linger.

    If they gave any, tell them in one sentence: a posting that lists several countries
    gets the main resume, and applications sent with a country's own resume leave the
    street address and ZIP blank, because those belong with the main one. In a second,
    tell them the files can share a name, any copy in `resume/original/` that moved to a
    country folder is no longer used, and they can update a resume later by replacing the
    file in its folder.

    **A resume per kind of job, optional.** Ask once, with `AskUserQuestion`: "Use a
    different resume for different kinds of jobs?" Options: **No, one resume
    (recommended)** and **Yes**. For no, write `"resume_profiles": []` in the call below,
    so an earlier answer does not linger.

    For yes, propose up to three categories from the `targets` drafted in question 6, each
    with the title words that decide it, and let them edit both. The words match whole
    words in a job's title, so check each one the way question 6 checks exclusions. The
    most general category needs no entry: a job no category matches gets the main resume.
    Order matters, because the first match wins. Put the category whose words are most
    specific first ("solutions engineer" before "ai").

    Then ask for a PDF per category, and per category **and** country if they gave
    country resumes above, and install each one:

    ```bash
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
        install-resume "<their path>" "<workspace>" --category "AI Engineer" --country "India"
    ```

    Drop `--country` when their main resume serves several countries, and otherwise use
    the country question 1's resume is for. Write the printed paths as
    `"resume_profiles": [{"name": "AI Engineer", "titles": ["ai", "machine learning"],
    "resume_path": "<printed path>", "by_country": {"India": "<printed path>"}}]`, with
    `by_country` holding only the countries that also appear in `resume_by_country`.

    Tell them two things: a category with no PDF for a job's country uses that country's
    main resume, and jobs are still scored against the main resume alone.

    **Education and graduation dates, read off the resume and confirmed.** List every
    degree the resume shows, one per line: school, degree, field, graduation month and
    year. For example:

    > - University of Michigan — B.S. Computer Science — **May 2024**
    > - Georgia Tech — M.S. Computer Science — **Dec 2026 (expected)**
    >
    > Are these right? Forms ask for the graduation month, so correct any I got wrong.

    **Propose, never assume**, as with years of experience in question 7. Call out
    anything you are unsure of, such as a year with no month, "Expected", a date
    range, or no date at all, and ask for exactly that. The applier states these dates
    on real applications, so a date the user has not confirmed is not written: leave that
    degree out rather than guess its month. One confirmation, as elsewhere; do not ask a
    second time. Store each as `{"school", "degree", "field", "graduation"}` with
    `graduation` as `YYYY-MM`. A future month is how "expected" is recorded. If the resume
    shows no degree, write `[]`.

    **Three screening questions, as one `AskUserQuestion` call.** Forms ask these
    constantly, the resume never answers them, and an unanswered required one used to
    stop the application:

    - Authorized to work in the country or countries they are applying in? → `work_authorized`
    - Will they need visa sponsorship, now or in future? → `requires_sponsorship`
    - Open to relocating for a role? → `willing_to_relocate`

    Each is yes/no. Offer no recommended option, because only the user knows the
    answer.

    **Four self-identification questions, as a second `AskUserQuestion` call.** Most
    US forms end with a voluntary EEO section. Say first, in one sentence, that these
    are optional, never affect which jobs are found or how they are scored, and are
    used only to fill that section; "Prefer not to say" is always a fine answer. Offer
    no recommended option, and never pre-fill or guess any of these from the resume or
    the user's name. Map each answer to the stored value:

    | question | options → value |
    |---|---|
    | Gender → `gender` | Male → `male`, Female → `female`, Non-binary → `non_binary`, Prefer not to say → `decline` |
    | Race/ethnicity → `race_ethnicity` | Asian → `asian`, Black or African American → `black`, Hispanic or Latino → `hispanic_latino`, White → `white` |
    | Disability → `disability` | Yes → `yes`, No → `no`, Prefer not to say → `decline` |
    | Veteran status → `veteran_status` | Protected veteran → `protected_veteran`, Not a protected veteran → `not_protected_veteran`, Prefer not to say → `decline` |

    `AskUserQuestion` holds four options at most, so race/ethnicity offers the four
    above and the question text says to use "Other" for anything else, including
    prefer not to say. Map what they type there: American Indian or Alaska Native →
    `american_indian_alaska_native`, Native Hawaiian or Other Pacific Islander →
    `native_hawaiian_pacific_islander`, two or more races → `two_or_more`, prefer not to
    say → `decline`. If what they type fits none of these, write `decline`.

    **Facts a resume cannot settle → `standing_answers`.** Forms stop on these when
    nobody has answered them. Read what the resume already shows, then ask for the rest
    in **one free-text message**, saying that any of it can be skipped and that a skipped
    one leaves a form that requires it under Needs Attention:

    > A few facts forms ask for. Answer what applies, skip the rest:
    > 1. Work status in each country you're applying in (citizen, visa and until when)
    > 2. Any non-compete, relatives at companies you'd apply to, government role, or
    >    criminal record a form should know about
    > 3. Target pay per country
    > 4. Earliest start date
    > 5. City, phone and address in each country, if you have more than one
    > 6. GPA, driver's licence, years with your main skills, largest data volume handled

    Store what they give as short entries, `{"<fact>": "<their answer>"}`, naming the
    country in the key where it matters: `{"Target pay (India)": "40 LPA", "Work status
    (United States)": "F-1 OPT until Aug 2027", "Non-compete": "None"}`. Their words
    only. Never fill one in from the resume without showing them, and leave a skipped
    fact out rather than writing a guess or "N/A". On a re-run, start from the entries
    `get applier` shows and write the whole map back, because this key is replaced whole.

    **Their own voice, optional.** Written answers sound like a person when there is a
    person to sound like. Ask:

    > Paste two to four answers you wrote yourself on past applications, typos and all.
    > Or give me rough notes: a hard decision you made, something that went wrong and
    > what you learnt, and what you want to work on next.

    Save what they send **word for word**, and never fix, shorten or improve it:

    ```bash
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
        write-voice --text "<their words, unchanged>"
    ```

    Escape any `"`, `$` or backtick in their words, so the shell passes them through as
    typed. It replaces the earlier file, so on a re-run ask whether they want to change it and
    skip the command if not. If they have nothing to give, move on.

    **The company limit, as one more `AskUserQuestion` call.** Ask:

    > How many applications may go to one company? Employers notice a flood of
    > applications from one person, so HireShire spaces them out. Extra jobs at that
    > company wait under Jobs Shortlisted and go out once a slot frees up.

    | option | `max_per_company` | `company_window_hours` |
    |---|---|---|
    | 2 every 3 days (Recommended) | 2 | 72 |
    | 1 per week | 1 | 168 |
    | 3 every 3 days | 3 | 72 |
    | No limit | 0 | 72 |

    For "Other" ("5 a week"), map it to a whole number of applications and a window in
    hours (`5`, `168`). If what they typed cannot be read that way, ask once more; do
    not guess. If they pick **No limit**, say in one sentence that every shortlisted
    job at one employer will then go out in the same sweep.

    **Companies never to apply to** → `exclude_companies`. Ask as free text: "Any
    companies HireShire should never apply to for you? Their jobs still show on the
    dashboard." Start from the list `get applier` shows, and add or remove only what they
    say. This key is replaced whole, so when it changes write the full list in a call of
    its own (`set applier --json '{"exclude_companies": [...]}'`); when it does not, leave
    it out. Some names are there because their portal needs an account; keep those unless
    the user wants to sign in to that portal (below).

    **Which CLI drives the browser** → `applier.provider`. This is a separate choice
    from the scoring backend in question 10; they do not have to match.

    - **Their Claude subscription** (`claude_code`) — the default. Nothing more to ask,
      but it is still written: `"provider": "claude_code"` is in the `set applier` call
      below, and it has to stay there. Leaving it out keeps whatever the last run left in
      the file, so a user moving *back* from Codex would be told they were on Claude
      while the sweep went on using Codex.
    - **Their ChatGPT plan, through the Codex CLI** (`codex`). First check it can work,
      with the same command question 10 uses:

      ```bash
      sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py codex-check
      ```

      It prints JSON with `installed`, `logged_in` and `models`. If `installed` is
      false, tell them to install Codex; if `logged_in` is false, tell them to run
      `codex login` in their own terminal and sign in with ChatGPT. Do not run either
      for them — the sign-in opens a browser and is theirs to do. Re-run the check once
      they say it is done, and offer `claude_code` if they would rather not.

      When both are true, ask which model to use, offering only the `models` entries it
      printed (by `name`), and then `effort`, offering only that model's `efforts`
      list, with low as the default. Pin both — never leave `model` as a Claude name,
      the engine refuses it for this provider:

      ```bash
      sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py set applier --json '{"provider": "codex", "model": "<model>", "effort": "low"}'
      ```

      A call of its own, rather than editing the long `set applier` below: these three
      keys are the ones that change when the user switches, and burying them in that
      JSON is how the default got left unwritten in the first place. Run it after the
      call below, so it wins.

    **Emailed codes and sign-ins** → `read_email_codes`. Only when they chose
    `claude_code`; with `codex`, write `false` and skip the question. Ask with
    `AskUserQuestion`, default **no**:

    > Some employers email a code or want an account before they accept an application.
    > HireShire can handle those by reading the code from your Gmail. It can search and
    > read your mail during an application. It cannot send or delete anything.

    If yes: Gmail has to be connected to Claude (claude.ai → Settings → Connectors) with
    the same address they gave above, so ask them to confirm both. Then ask which Claude
    model should apply, and pin `model` and `effort`, because this kind of session does
    not read their own Claude settings. Suggest `opus` and `high`.

    For portals that need an account, **never ask for a password, and never accept one in
    this conversation**. Say this instead, with the real path from `--paths`: "If you want
    it to sign in to sites like Workday, open `<DATA>/config/applier.yaml` yourself and
    add your password under `portal_passwords`. The note above that line shows how.
    Without one, those jobs go to Needs Attention." That file is the only place it is
    kept, as plain text. If they paste a password here anyway, do not save or repeat it,
    and suggest they change it.

    If question 10 already ran `codex-check` in this conversation, reuse what it
    printed rather than running it again. Say nothing about whether Codex is installed
    or signed in until that command has told you.

    Once they have heard the warning below, write it all in one call, alongside the
    gate:

    ```bash
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py \
        set applier --json '{"enable_applier": true, "provider": "claude_code", "first_name": "...", "last_name": "...", "email": "...", "phone": "...", "linkedin_url": "...", "github_url": "...", "portfolio_url": "...", "postal_code": "02139", "street_address": "", "resume_by_country": {}, "resume_profiles": [], "education": [{"school": "...", "degree": "B.S.", "field": "Computer Science", "graduation": "2024-05"}], "work_authorized": true, "requires_sponsorship": false, "willing_to_relocate": false, "gender": "decline", "race_ethnicity": "decline", "disability": "decline", "veteran_status": "decline", "standing_answers": {}, "max_per_company": 2, "company_window_hours": 72, "read_email_codes": false}'
    ```

    Tell them what the applier does with the rest, in two sentences: essay questions
    ("why do you want to work here?") are written from their resume, the job
    description and any answers of their own they gave you; a question about a tool the resume does not show is answered **yes**,
    citing the closest tool it does show. Anything it still cannot answer lands under
    **Needs Attention** on the dashboard, with the reason.

    And say plainly, before writing the setting:

    > Each sweep will open a browser on its own the moment a job is shortlisted and
    > **submit real applications** to real employers, with no confirmation step. There
    > is no rehearsal mode. The only way to stop it is to set `enable_applier` back to
    > false.

    Do not soften that. It used to be guarded by a second `dry_run` gate that filled
    forms without submitting; that gate is gone, so `enable_applier: true` means
    applications go out from the very first sweep.

12. **Tailored resumes?** → `matcher.tune_resume`. Skip this question entirely when
    `skip_llm` is true, and write `{"tune_resume": false}`. Otherwise offer it,
    default **no**:

    > For each job that makes the shortlist, HireShire can build a one-page resume
    > that leads with your most relevant experience and projects. It only picks from
    > your own bullet points, word for word; it never writes new ones. If auto-apply
    > is on, that resume is the one uploaded. You can give it a longer "master" file
    > with everything you have done, including projects your resume leaves out.

    If they say no, write `{"tune_resume": false}` and move on. If yes, ask for the
    master file's path (any PDF, DOCX or Markdown) or use the resume they already
    gave. Read it, then **write** `<workspace>/resume/master.json` with the Write tool,
    using this exact shape:

    ```json
    {"name": "...", "contact": [{"text": "City, ST"}, {"text": "me@x.com", "url": "mailto:me@x.com"}],
     "summary": "...",
     "entries": [{"id": "acme", "kind": "work", "title": "...", "org": "...", "location": "...",
                  "dates": "Nov 2020 – Jul 2024", "tech": "", "link": "",
                  "bullets": [{"id": "acme-1", "text": "..."}]},
                 {"id": "proj", "kind": "project", "title": "...", "tech": "Python, AWS",
                  "dates": "...", "link": "https://github.com/...", "bullets": [...]}],
     "skills": [{"label": "Languages", "items": ["Python", "SQL"]}],
     "education": [{"degree": "...", "school": "...", "location": "...", "dates": "May 2020"}]}
    ```

    Copy every bullet's text **exactly as written**, character for character, and
    wrap only the phrases the document itself shows in bold in `**...**`. Never
    reword, merge, split or add a bullet. Ids are short, unique and lowercase. Then
    tell them, in plain words, how many jobs and projects you found and list their
    titles (never show the JSON), and run:

    ```
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py install-master "<workspace>/resume/master.json"
    ```

    It checks the file and turns tuning on. If it prints an error, fix the file and
    run it again. Tailored PDFs land in `<workspace>/resume/tailored/`.

    Then ask which AI builds the tailored resumes, and write **both** keys in every
    branch:

    - **Same as scoring** (default; offer it only when `matcher.provider` is
      `claude_code` or `codex`) → `{"tune_provider": "", "tune_model": ""}`.
    - **Their Claude subscription** → `{"tune_provider": "claude_code", "tune_model":
      "sonnet"}`, or `"haiku"` if they want it cheaper.
    - **Their ChatGPT plan (Codex)** → run `codex-check` exactly as in step 10, and if
      it is installed and logged in, pin one of its `models`: `{"tune_provider":
      "codex", "tune_model": "<model>"}`. If not, offer the other options instead.

    ```
    sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py set matcher --json '{"tune_provider": "<provider>", "tune_model": "<model>"}'
    ```

## Step 3 — warm the models

Do this before declaring setup finished, so the download happens while the user
still expects to be waiting:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/setup_cli.py warm-models
```

Both are imported lazily by the engine, so without this the first
sweep would stall mid-run while they download. The bi-encoder gates
job titles; the cross-encoder reads each survivor's full description and decides
which are worth scoring. The cross-encoder is loaded partway through a sweep, which
is the worst possible moment to discover it is missing — hence warming it now.

## Step 4 — offer a recurring schedule (optional, opt-in)

`/hireshire:start-orchestration` runs as a shell task of a Claude Code session, and
closing Claude Code does not reliably keep it going or reliably stop it. If the user
wants sweeps that do not depend on a session at all, offer an OS scheduler
entry running:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" --sweep
```

via `schtasks` (Windows), `launchd` (macOS) or `cron` (Linux). In the scheduler
entry use the venv interpreter's **absolute path** plus `scripts/run_orchestration.py
--once` rather than the launcher — a scheduled task runs with a minimal environment
and may not have `sh` or the same PATH.

Point it at `scripts/run_orchestration.py --once`, **not** `orchestrate.py --once`.
The former records its pid, so `--stop` can reach it and a manual sweep will not start
a second writer alongside it; the latter records nothing. Nothing about a Claude Code
session is involved either way, which is what a scheduled run needs — it has no session
behind it, and the plugin no longer asks for one.

This is a real change to their system. **Print the exact command and get explicit
confirmation before running it**, and tell them how to remove it afterwards.
Never register it silently.

## Finishing

Summarise what you configured in plain language — locations, how selective, how
many jobs per run, which boards, what happens next — and tell them to run
`/hireshire:start-orchestration`, which sweeps straight away and then on their poll
interval. Warn that the first sweep is the slowest, because the job
database starts empty and every posting is new.

Name the workspace and show them where the first CSV will appear:

> Everything lives in `<workspace>`. Your resume is in `resume/original/` (name the
> country folders instead if question 11 used them), and
> after the first search you'll find `hireshire_run_results/<date>/<date>_<time>/`
> with the results CSV in it.
