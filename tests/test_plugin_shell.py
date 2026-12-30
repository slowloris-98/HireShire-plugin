"""Plugin manifest and shell tests.

These catch the class of mistake that only shows up on a clean install, where
nobody is watching: a manifest that fails to load, a skill whose name does not
produce the command users were told to type, or a path written into the install
directory, which is replaced wholesale on every plugin update.
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

from hireshire import paths

ROOT = paths.ROOT
sys.path.insert(0, str(ROOT / "scripts"))
SKILLS = ("setup", "start-orchestration", "mark-applied", "apply-link")


def _json(rel: str):
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def test_plugin_manifest_is_valid_and_versioned():
    m = _json(".claude-plugin/plugin.json")
    # The name is the invocation namespace: `hireshire` is what makes the
    # documented `/hireshire:setup` work.
    assert m["name"] == "hireshire"
    # An explicit version means users update on a bump instead of on every commit.
    assert m["version"].count(".") == 2


def test_the_plugin_declares_no_monitors():
    """Dropped in 0.2.4. Plugin monitors are experimental and are skipped on hosts
    where the Monitor tool is unavailable, so the orchestration skill's promise that
    sweeps had started was sometimes false and it had no way to notice. The skill now
    starts the sweeper itself, as a background task it can see."""
    m = _json(".claude-plugin/plugin.json")
    assert "monitors" not in m
    assert "monitors" not in m.get("experimental", {})
    assert not (ROOT / "monitors").exists()


def test_marketplace_points_at_this_repo():
    mk = _json(".claude-plugin/marketplace.json")
    entry = next(p for p in mk["plugins"] if p["name"] == "hireshire")
    # Self-hosting: the plugin IS the repo root.
    assert entry["source"] == "./"


def test_session_start_hook_probes_but_never_installs():
    """The hook blocks the user's first turn, so it must stay fast.

    It used to run `--bootstrap`, which meant a fresh install spent ~4 minutes
    downloading ~2 GB before the user could be told anything — and the warning that
    explains the wait lives in the setup skill, which cannot run until the hook
    finishes. The download belongs to the skill; the hook only reports.
    """
    hooks = _json("hooks/hooks.json")["hooks"]["SessionStart"]
    cmd = hooks[0]["hooks"][0]
    assert cmd["type"] == "command"
    assert "--check" in cmd["command"]
    assert "--bootstrap" not in cmd["command"], "the hook must not install"
    assert cmd.get("timeout", 0) >= 900


def test_the_plugin_declares_no_session_end_hook():
    """This hook is not merely unused — it must never come back.

    It fired for *every* Claude Code session ending on the machine, including the
    short-lived `claude -p` sessions the scorer spawns to score a batch, and it stopped
    whatever the status file named. An ownership check was added and did not save it:
    on a host that does not publish `CLAUDE_PID` the sweeper recorded no owner, the
    check's null-owner fallback returned "yes, stop it" for every ending session, and a
    fresh user's sweep died on its first scoring call — 60 s in, exit code 1, no
    traceback, on every sweep path including `--once`.

    The sweep is uncoupled from sessions now and bounds its own runtime instead. Anyone
    reintroducing "stop the sweep when the session ends" has to delete this test first,
    which is the point of it.
    """
    assert "SessionEnd" not in _json("hooks/hooks.json")["hooks"]


def test_the_launcher_never_passes_a_shell_pid_to_the_watchdog():
    """This shipped once and killed a healthy sweep 60 seconds in.

    `--monitor` used to export `$$` and `$PPID` for the sweep's watchdog to poll. Git
    Bash is MSYS and MSYS keeps its own pid namespace, so those are not Windows pids —
    `ps` reports PID 1684 for a shell Windows calls WINPID 14072 — while the watchdog
    polls them with Win32 `OpenProcess`, which knows only Windows pids. It read two
    meaningless numbers as dead and stopped the sweep on its first tick.

    The session pid comes from `CLAUDE_PID` in the environment now. Nothing about the
    session may be sourced from the shell again.
    """
    sh = (ROOT / "scripts" / "hireshire.sh").read_text(encoding="utf-8")
    dispatch = sh.split('case "$1" in', 1)[1]
    # Comments are stripped: the file explains this bug at length on purpose, and the
    # assertion is about what the script *runs*, not what it documents.
    code = "\n".join(
        line for line in dispatch.splitlines() if not line.lstrip().startswith("#")
    )
    for forbidden in ("HIRESHIRE_SHELL_PID", "HIRESHIRE_CLI_PID", "$PPID"):
        assert forbidden not in code, (
            f"{forbidden} is an MSYS pid on Windows and must not reach the watchdog"
        )


def test_check_mode_cannot_install_anything():
    """`check()` may recover stranded data and report, nothing else."""
    import bootstrap

    called: list[str] = []
    original_env, original_run = bootstrap.venv.EnvBuilder, bootstrap.subprocess.run
    bootstrap.venv.EnvBuilder = lambda *a, **k: called.append("venv")  # type: ignore[assignment]
    bootstrap.subprocess.run = lambda *a, **k: called.append("pip")    # type: ignore[assignment]
    try:
        assert bootstrap.check() == 0
    finally:
        bootstrap.venv.EnvBuilder, bootstrap.subprocess.run = original_env, original_run

    assert called == [], f"check() must not build or install, but ran {called}"


def test_the_launcher_exposes_its_read_only_modes_separately():
    sh = (ROOT / "scripts" / "hireshire.sh").read_text(encoding="utf-8")
    assert "--check)" in sh and "--bootstrap)" in sh and "--monitor)" in sh
    # The two questions a skill must ask rather than assume: where DATA is, and whether
    # a sweep is already running. See the tests below for both.
    assert "--paths)" in sh
    # --stop is the counterpart to --monitor, and the only deliberate way to end a
    # sweep now that nothing reaps one automatically.
    assert "--stop)" in sh
    # There is no --status and no --session-end: both served a session-scoped teardown
    # that killed sweeps on hosts which do not publish CLAUDE_PID.
    assert "--status)" not in sh
    assert "--session-end)" not in sh
    # The permission guard runs before the venv exists, so it is a launcher mode
    # rather than an engine entrypoint. See tests/test_approve.py.
    assert "--approve)" in sh
    # --sweep is one cycle of --monitor, and it is what the OS scheduler entry runs.
    assert "--sweep)" in sh


@pytest.mark.parametrize("mode", ["paths", "stop"])
def test_the_read_only_modes_answer_without_building_anything(mode):
    """Both run before the venv can be assumed — `--paths` is the first thing every
    skill asks, and `--stop` has to work on a machine whose install is half-finished."""
    import bootstrap

    called: list[str] = []
    original_env, original_run = bootstrap.venv.EnvBuilder, bootstrap.subprocess.run
    bootstrap.venv.EnvBuilder = lambda *a, **k: called.append("venv")  # type: ignore[assignment]
    bootstrap.subprocess.run = lambda *a, **k: called.append("pip")    # type: ignore[assignment]
    try:
        assert getattr(bootstrap, mode)() == 0
    finally:
        bootstrap.venv.EnvBuilder, bootstrap.subprocess.run = original_env, original_run

    assert called == [], f"--{mode} must answer a question, not build anything"


def test_the_orchestration_skill_does_not_promise_a_session_scoped_sweep():
    """The claim it used to make is now false, and stating it would be the same class
    of failure as announcing a sweep that was not running.

    A sweep no longer ends with the session: there is no `SessionEnd` hook and no
    watchdog. It ends on `--stop` or when the shell task is killed, and the skill has to
    say so, because the natural assumption runs the other way and auto-apply submits
    real applications unattended. It also has no runtime bound any more, so promising
    one would be the same failure in the other direction.
    """
    text = (ROOT / "skills" / "start-orchestration" / "SKILL.md").read_text(encoding="utf-8")
    assert "--status" not in text, "there is no --status to ask"
    assert "--stop" in text, "the user must be told how to end it"
    assert "24-hour" not in text and "24h" not in text, (
        "there is no runtime bound; the skill must not promise one"
    )


def _shell_blocks(text: str) -> str:
    """The ```bash fences only. Prose is exempt on purpose: the skills state these
    rules by naming the thing they forbid, and a check over the whole file would fail
    on its own instructions."""
    out, inside = [], False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            inside = line.strip().startswith(("```bash", "```sh"))
            continue
        if inside:
            out.append(line)
    return "\n".join(out).lower()


@pytest.mark.parametrize("skill", SKILLS)
def test_no_shell_fence_hides_inside_a_list_item(skill):
    """A fence opened as `- ```bash` does not start with a backtick once stripped, so
    `_shell_blocks` above — and the approval check in tests/test_approve.py — never
    see inside it. That is not hypothetical: it hid half of setup's commands from the
    check that proves they will not prompt the user."""
    text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith(("- ```", "* ```", "+ ```")):
            pytest.fail(f"{skill}:{n} de-list this fence so the checks can read it")


@pytest.mark.parametrize("skill", SKILLS)
def test_no_skill_runs_a_command_that_detaches_a_process(skill):
    """A session that improvised `nohup … & disown` left a sweeper running after the
    session closed — while telling the user it would stop with the session. Anything
    the plugin starts has to be a child of the session that started it."""
    blocks = _shell_blocks((ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8"))
    for detach in ("nohup", "disown", "setsid", "start /b"):
        assert detach not in blocks, (
            f"{skill}: background it through the harness, not by detaching ({detach})"
        )


def test_the_setup_skill_asks_for_selectable_options():
    """Left to judgment, the same skill text produced tappable options in some runs and
    a wall of numbered prose in others."""
    text = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
    assert "AskUserQuestion" in text


def _setup_step(n: int) -> str:
    """The body of one numbered question in the setup skill, lowercased."""
    text = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
    start = re.search(rf"^{n}\. \*\*", text, re.M)
    end = re.search(rf"^{n + 1}\. \*\*", text, re.M)
    assert start and end, f"setup question {n} is gone — was the skill renumbered?"
    return text[start.start():end.start()].lower()


def test_setup_drafts_seniority_exclusions_and_makes_the_user_confirm_them():
    """`exclude_keywords` is the only value setup writes that cannot be taken back.

    A title-gate drop is a verdict, not a skip: `title_excluded` is not in
    `_RETRYABLE_SKIP_REASONS`, so the job lands in `seen_jobs` and is never
    reconsidered on a later sweep — removing the keyword afterwards does not bring it
    back. It is invisible too, because title rejections are kept out of the `matches`
    table on purpose and surface only as a merged "dropped by the free gates" count. So
    one over-broad term — `staff`, which is the *junior* rung in accounting and nursing,
    or `lead`, which is Lead Generation Specialist — silently deletes a slice of the
    user's own market for the life of the install.

    Left to judgment the skill wrote an empty list in most runs, which is the opposite
    failure: a mid-level candidate spending a capped per-run scoring budget on VP and
    director postings the encoder cannot tell apart from their own title. The skill has
    to do both — draft the list from the band it reads off the resume, and get one
    explicit tap before writing it.
    """
    step = _setup_step(6)

    assert "exclude_keywords" in step
    # Drafted from a ladder, not guessed...
    assert re.search(r"seniority ladder|seniority band|rungs? above", step), (
        "the seniority ladder is gone — setup is back to guessing the exclusions"
    )
    # ...and only ever looking upward.
    assert re.search(r"never auto-add|never add[^.]{0,80}junior", step), (
        "the exclude-upward-only rule is gone; junior terms must never be auto-added"
    )
    # Matching is whole-word, but a rung word is still a whole word in another field's
    # ladder — `manager` still deletes Account Manager — so the over-reach pass stays.
    assert "whole-word" in step or "whole word" in step, (
        "the skill no longer states the matching rule; it must not imply substring"
    )
    assert re.search(r"over-reach|too broad|over-broad", step), (
        "the over-reach safety pass is gone"
    )
    # Nothing is stemmed, so one drafted word covers exactly one string. Excluding
    # "intern" without also writing interns/internship/internships leaves Summer
    # Internship Program in the sweep — the rule has to draft them, not warn about them.
    assert "internships" in step and "interns" in step, (
        "the spelling-expansion rule is gone; a term now covers only itself"
    )
    # Bare rung words beat phrases: "staff engineer" misses Staff ML Engineer. What
    # keeps that safe is the profession check, not a qualifying noun.
    assert re.search(r"bare word|draft the bare", step), (
        "the bare-word rule is gone — setup is back to drafting phrases"
    )
    assert re.search(r"in their field|their profession|their own field", step), (
        "the profession check is gone, which is the only thing making bare words safe"
    )
    # And the confirmation turn, which is what makes a permanent write survivable.
    assert "askuserquestion" in step, "the exclusions must be confirmed, not assumed"
    assert re.search(r"permanent|does not come back|never comes back", step), (
        "the user has to be told the drop is permanent before they approve it"
    )


@pytest.mark.parametrize("skill", SKILLS)
def test_no_skill_substitutes_the_data_placeholder(skill):
    """Claude Code expands this placeholder in skill content, and it does NOT expand
    to the same directory on every interface: the terminal and the VS Code extension
    get `data/hireshire-hireshire`, the Claude desktop app gets `data/hireshire-inline`.

    A skill that writes there is writing somewhere the engine never reads, and nothing
    reports it — a setup run in the desktop app put the generated search profile in the
    wrong directory, which silently disabled the reranker for every later sweep. The
    launcher's `--paths` is the one supported answer.

    `${CLAUDE_PLUGIN_ROOT}` is deliberately still allowed: it is the install directory
    on all three, and every skill uses it to reach the launcher.
    """
    text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    assert "${CLAUDE_PLUGIN_DATA}" not in text, (
        f"{skill}: ask `hireshire.sh --paths` instead of substituting the placeholder"
    )


@pytest.mark.parametrize("skill", SKILLS)
def test_no_skill_names_a_file_the_engine_stopped_writing(skill):
    """The dashboard, the matching report and the all-jobs CSV are gone. A skill
    still naming one would send the user at a path nothing writes — the same class
    of failure as a skill stating a runtime fact it never asked for, and just as
    quiet, because a missing local file produces no error until someone opens it.

    Note the case: the live pages are `Dashboard_Lifetime.html` and
    `Dashboard_<stamp>.html`, and the comparison below is deliberately
    case-sensitive so those do not trip a guard aimed at the deleted `dashboard.html`.
    """
    text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    for gone in ("dashboard.html", "latest_matching.html", "_matching.html",
                 "latest_matching_html", "matching_html", "dashboard_html",
                 "_results_all_jobs.csv", "all_jobs_csv",
                 "HireShire Match Report"):
        assert gone not in text, f"{skill}: nothing writes {gone} any more"


def test_every_launch_path_goes_through_the_one_launcher():
    """Interpreter discovery is solved in exactly one place. Two platform traps
    make that worth enforcing: macOS has no bare `python` (Apple removed
    /usr/bin/python in 12.3), and Windows ships a Microsoft Store stub named
    python3.exe that exists on PATH, prints an ad and exits non-zero — so
    `command -v python3` picks the broken one while the real `python` sits next
    to it."""
    hook = _json("hooks/hooks.json")["hooks"]["SessionStart"][0]["hooks"][0]["command"]

    assert "hireshire.sh" in hook
    assert "python" not in hook, "interpreter choice belongs in the launcher"


def test_launcher_probes_by_execution_not_by_existence():
    sh = (ROOT / "scripts" / "hireshire.sh").read_text(encoding="utf-8")
    # Ignore comments — they discuss `command -v` precisely to explain the trap.
    code = "\n".join(
        line for line in sh.splitlines() if not line.lstrip().startswith("#")
    )
    assert "command -v" not in code, "existence checks pick the Windows Store stub"
    assert "sys.version_info" in code, "must confirm the candidate actually runs"
    # python3 first so macOS resolves; python next so Windows does.
    assert "python3 python py" in code


@pytest.mark.parametrize("skill", SKILLS)
def test_skills_never_hardcode_a_bare_python(skill):
    text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("python ", "python\t", '"$PY"')):
            pytest.fail(f"{skill}: bypasses the launcher -> {stripped[:70]}")


def test_venv_interpreter_path_branches_by_platform():
    import bootstrap

    posix = bootstrap.venv_python(pathlib.Path("/tmp/v"))
    assert posix.name in ("python", "python.exe")
    # The branch exists at all — the actual value depends on the host we run on.
    assert "Scripts" in str(posix) or "bin" in str(posix)


def test_the_permission_guard_is_wired_to_pretooluse():
    """Setup used to open a permission dialog for nearly every command it ran, so a
    first-time user approved a dozen prompts before seeing a single job. The hook is
    what removes them; without it, the fixed-argv CLI buys nothing."""
    entries = _json("hooks/hooks.json")["hooks"]["PreToolUse"]
    matchers = [e.get("matcher", "") for e in entries]

    assert "Bash" in matchers
    for entry in entries:
        cmd = entry["hooks"][0]["command"]
        assert "approve.sh" in cmd
        assert "python" not in cmd, "interpreter choice belongs in the launcher"


def test_no_browser_tool_is_routed_to_the_guard():
    """The Playwright matcher served `/hireshire:apply`, which is gone. Every browser
    action a user's own session takes now prompts; the sweep's apply sessions run
    under `--permission-mode auto` and never consult this hook."""
    for entry in _json("hooks/hooks.json")["hooks"]["PreToolUse"]:
        assert "playwright" not in entry.get("matcher", "")


def test_the_shipped_skills_are_exactly_the_four_we_mean_to_ship():
    """`/hireshire:find-jobs` and `/hireshire:apply` were removed and must not come
    back: a recurring sweep scrapes, matches and applies, and setup is the one-time step
    before it. `/hireshire:mark-applied` is not a third route into the pipeline — it only
    records an outcome the user reached by hand, which nothing else can do.
    `/hireshire:apply-link` is not the old `apply` either: that re-ran the shortlist by
    hand, while this takes one link the user chose, on any site."""
    shipped = sorted(p.name for p in (ROOT / "skills").iterdir() if p.is_dir())
    assert shipped == sorted(SKILLS)


@pytest.mark.parametrize("skill", SKILLS)
def test_no_skill_writes_python_to_a_file_and_runs_it(skill):
    """Claude Code matches permission rules against the exact command string, so a
    heredoc — whose body differs every call — can never be approved once. That is
    what made setup ask a dozen times. Fixed-argv subcommands replaced it; this
    keeps the pattern from creeping back."""
    blocks = _shell_blocks((ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8"))
    for pattern in ("cat >", "<<'eof'", "<<eof", "tee "):
        assert pattern not in blocks, (
            f"{skill}: add a subcommand to scripts/setup_cli.py instead of {pattern!r}"
        )


def test_mcp_server_is_portable():
    """The source repo hardcoded an absolute Windows npx.cmd path."""
    mcp = _json(".mcp.json")["mcpServers"]["playwright"]
    assert mcp["command"] == "npx"
    assert "@playwright/mcp@latest" in mcp["args"]


@pytest.mark.parametrize("skill", SKILLS)
def test_every_skill_has_frontmatter_with_a_matching_name(skill):
    text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\n")
    front = text.split("---", 2)[1]
    assert f"name: {skill}" in front, "frontmatter name drives the command name"
    assert "description:" in front


def test_no_mutable_state_is_written_into_the_install_dir():
    """ROOT is replaced on every update. Anything written there is lost."""
    for p in (paths.DB_PATH, paths.RESULTS_DIR, paths.USER_CONFIG):
        assert paths.DATA in p.parents or p == paths.DATA, f"{p} must live under DATA"


def test_results_leave_the_data_dir_only_for_a_folder_the_user_chose():
    """Results are the one artifact allowed outside DATA — they belong to the user.

    The rule they must still obey is the one above: never inside ROOT, which is
    replaced wholesale on update. With no workspace configured the fallback keeps
    them in DATA, which is what installs predating the setting continue to do.
    """
    from hireshire import workspace

    assert paths.results_root() == paths.RESULTS_DIR
    assert paths.DATA in paths.RESULTS_DIR.parents

    with pytest.raises(workspace.WorkspaceError):
        workspace.init_workspace(paths.ROOT / "hireshire_job_search")


def test_requirements_exclude_the_dropped_heavy_dependencies():
    reqs = (ROOT / "requirements-core.txt").read_text(encoding="utf-8").lower()
    for dropped in ("browser-use", "fastapi", "uvicorn", "langgraph",
                    "langchain", "pdfminer", "sse-starlette"):
        assert dropped not in reqs
    # The reranker must not add a package — CrossEncoder ships inside this one.
    assert "sentence-transformers" in reqs


def test_setup_asks_which_cli_applies_inside_the_auto_apply_branch():
    """The apply-provider question belongs to question 11, not a question of its own.

    Asked outside that branch it would run `codex-check` for users who never enabled
    the applier and write a setting with no effect. It also has to reuse the two command
    shapes `scripts/approve.py` already recognises — a new subcommand would widen a
    security boundary for a question `set applier` already answers.
    """
    text = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")

    question = text.index("**Which CLI drives the browser**")
    assert text.index("How many applications may go to one company?") < question, \
        "the apply-provider question escaped question 11's auto-apply branch"
    # The one that writes the gate, which is the call the answer joins — not the
    # resume-path write far earlier in the skill.
    writes_the_gate = text.index('set applier --json \'{"enable_applier": true')
    assert question < writes_the_gate, "the answer is written before it is asked"

    # It must say the choice is independent of the scoring backend, or a user who picked
    # Codex for scoring will assume this followed.
    assert "separate choice" in text[question:question + 400]
    # And it must not offer to sign the user in: the browser sign-in is theirs to do.
    # Whitespace-normalised, because the prose is wrapped and a phrase spans lines.
    tail = " ".join(text[question:writes_the_gate].split())
    assert "Do not run either for them" in tail
    for command in ("scripts/setup_cli.py codex-check", "set applier --json"):
        assert command in text


def test_every_provider_branch_writes_its_own_provider_key():
    """A provider a branch offers but never writes leaves the previous one in place.

    These config files live in the data directory and survive, so setup is editing what
    the last run left behind rather than filling in a blank form. A branch that only
    *talks about* its provider therefore breaks switching **back**: the user is told they
    are on Claude while the file still says codex. It shipped that way twice — question
    10's claude_code and API-key branches never wrote `provider` at all, and question
    11's claude_code branch did not either — so this is checked over the ```bash blocks,
    where the writes actually live, and not over the prose that describes them.

    Scoring is the half with teeth: `ClaudeCodeBackend` passes `matcher.model` to
    `claude -p` and validates nothing, so a Codex model left behind there fails every
    scoring call in the sweep. Hence `model` is required alongside `provider`.
    """
    text = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
    blocks = _shell_blocks(text)

    for phase, provider, needs_model in (
        ("matcher", "claude_code", True),
        ("matcher", "codex", True),
        ("matcher", "openai", True),
        ("applier", "claude_code", False),
        ("applier", "codex", True),
    ):
        writes = [
            line for line in blocks.splitlines()
            if f"set {phase} --json" in line and f'"provider": "{provider}"' in line
        ]
        assert writes, f"{phase}.provider = {provider} is offered but never written"
        if needs_model:
            assert any('"model"' in line for line in writes), \
                f"{phase}.provider = {provider} is written without a model"


def test_every_scoring_branch_writes_skip_llm():
    """Same rule as the provider key above, for the switch that turns scoring off.

    Question 10 offers "no LLM scoring" as a fourth backend, so `skip_llm` is now a key
    setup *sets* rather than one it leaves alone — and these files survive re-runs. A
    branch that does not write it breaks switching **back**: a user who picked scraping
    only and then re-runs setup to pick Claude is told scoring is on while the file
    still says `skip_llm: true`, and every sweep keeps shortlisting unjudged jobs.

    The none branch has to write a coherent `provider` and `model` too, so that
    flipping the switch back by hand does not strand a Codex model under claude_code.
    """
    text = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
    blocks = _shell_blocks(text)

    scoring_writes = [
        line for line in blocks.splitlines()
        if "set matcher --json" in line and '"provider"' in line
    ]
    assert scoring_writes, "question 10 writes no provider at all"
    for line in scoring_writes:
        assert '"skip_llm"' in line, \
            f"a scoring branch writes provider without skip_llm: {line.strip()}"

    off = [line for line in scoring_writes if '"skip_llm": true' in line]
    assert off, "no branch turns scoring off; the scraper-only option is unreachable"
    for line in off:
        assert '"model"' in line, \
            "the no-scoring branch must still pin a model for switching back"


def test_the_no_scoring_branch_turns_auto_apply_off():
    """Nothing has judged these jobs, so unattended applying to that shortlist is off —
    and written, not left to the default, since a user may have had it on before."""
    text = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")

    assert "skip_llm" in text
    assert '"enable_applier": false' in _shell_blocks(text), \
        "the scraper-only branch never writes the applier gate off"


def test_turning_auto_apply_on_writes_resume_by_country():
    """Written even when empty, or a user going back to one resume keeps the old map."""
    text = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
    (gate_on,) = [line for line in _shell_blocks(text).splitlines()
                  if '"enable_applier": true' in line]
    assert '"resume_by_country": {}' in gate_on


def test_setup_says_an_unwritten_setting_keeps_its_old_value():
    """The reason those writes exist. Without it a later edit reads them as redundant —
    every value is already the default on a fresh install — and drops them again."""
    text = " ".join((ROOT / "skills" / "setup" / "SKILL.md")
                    .read_text(encoding="utf-8").split())

    assert "A key you do not write keeps its old value." in text
    assert "survive updates and re-runs" in text
