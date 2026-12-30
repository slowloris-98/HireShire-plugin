"""The streaming applier: one browser session per shortlisted job, as it is shortlisted.

The apply phase used to run once, after the sweep: a single `claude -p` session was
handed the whole apply skill, rebuilt the shortlist out of `last_run.json` and recorded
its own results through Bash. None of that can consume a queue — its input was a file
written at the end of the run, and the engine never learned what it did. So a job
shortlisted in minute three waited for the other ~15,000 employers before anything
applied to it.

Now `orchestrate._track_results` hands each shortlisted job to `run_apply_worker` the
moment it is recorded. The browser is still driven by Claude through the plugin's
Playwright MCP — forms differ per employer and the questions need a model that has
read the resume — but each session applies to exactly one job and returns a
structured `ApplyOutcome`, which the engine records itself.

Three rules shape this file:

* **One application at a time.** Each session opens its own browser and shares the
  subscription with the scorer's calls, so the worker drains the queue serially with
  `inter_job_delay_s` between launches.
* **A verdict is recorded; a failure to launch is not.** `submitted` and `error` are
  outcomes about the job and go to the `applied` table, which retires it. So is
  `excluded`, which no session produces: the employer's portal needs an account login,
  so the answer is the same on every future sweep and the user has to do it by hand. A
  session that never got going — the CLI missing, a non-zero exit — writes nothing, so
  the backlog (`Database.load_pending_applications`) retries it on a later sweep. That
  matters because the matcher retires a judged job: without the backlog, a broken MCP
  server would lose a whole sweep's shortlist for good.
* **The backlog's window closes, and that is recorded too.** `backlog_hours` is
  measured against `scored_at`, which never advances, so a job whose sessions keep
  failing to launch stops being retried after ~18 sweeps at a 4-hour poll. It used to
  stop silently: still shortlisted, no `applied` row, sitting under Jobs Shortlisted
  for good as though the applier would still get to it. `EXPIRED_STATUS` is the
  terminal record that says otherwise, and it is written on the window, never on a
  count of failures — see the constant.
* **A location skip is a verdict too, and is the one that retires a job without an
  `applied` row.** The posting page states a location outside `location_filter`, which
  will read the same on every future sweep, so `Database.mark_not_shortlisted` clears
  `shortlisted` and the backlog stops seeing it. No `applied` row, because there is
  nothing for the user to do — it belongs under Jobs Filtered, not Needs Attention.
* **Never apply twice.** A timeout, or a clean exit with an unreadable result, may
  come *after* the submit click, so those are recorded as `error` with a message
  telling the user to check — the one case where the job is retired on something other
  than a verdict, because the alternative is a second application to the same
  employer. The records are re-read before every launch, so a job recorded by
  anything else since the queue was built is not applied to twice either.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Literal, Optional

from pydantic import BaseModel

from hireshire import claude_cli, codex_cli, paths
from hireshire.applier import limits, links, reasons, trace
from hireshire.applier.config import ApplierSettings
from hireshire.applier.sessions import ApplySession, UnreadableResult, make_session
from hireshire.direct.locations import infer_country
from hireshire.matcher.resume import extract_resume_text
from hireshire.matcher.title_filter import title_matches
from hireshire.storage.db import Database, get_db

logger = logging.getLogger(__name__)

#: The per-job instructions each apply session follows.
PROMPT_PATH = Path(__file__).resolve().parent / "apply_one.md"

#: Added after them when the session can sign in (`ApplierSettings.signs_in`).
SIGN_IN_PATH = PROMPT_PATH.with_name("sign_in.md")

#: Added when the job is a link nobody has read yet (`links.LinkRequest.unseen`).
LINK_PATH = PROMPT_PATH.with_name("link.md")

SECRET_NAME = trace.SECRET_NAME

#: Stands in `apply_one.md` for however the running session names the browser tools.
#: `build_prompt` substitutes it; nothing may reach a model unsubstituted.
TOOL_PREFIX_TOKEN = "{{TOOL_PREFIX}}"

#: Consecutive launch failures before the worker stops launching for the rest of the
#: sweep. A missing Playwright MCP server or a logged-out CLI fails every job the same
#: way; there is nothing to learn from the fourth attempt.
BREAKER_LIMIT = 3

#: How long a killed session gets to hand over the output it had already written.
_DRAIN_S = 10.0

#: Why an excluded employer never becomes an application. Recorded as the `error` of
#: an `excluded` row and printed verbatim under the overview's Needs Attention
#: section. The same label a session reports for a verification code or a sign-in
#: gate — every label lives in `reasons`.
EXCLUDED_REASON = reasons.HUMAN_VERIFICATION

#: The `applied` status written when the backlog's window closes on a job that never
#: got an application. Not a status any session returns: the applier is recording that
#: it has run out of chances, so the job stops reading as work still to come.
#:
#: **The trigger is the window closing, never a count of failures.** A session that
#: fails to launch says nothing about the job — known issue S2 is a host where every
#: `claude` launch failed at once — so counting them would retire a whole sweep's
#: shortlist for a transient fault, which is the direction the deferral-versus-verdict
#: rule exists to prevent. `backlog_hours` already bounds the retrying; this only makes
#: the moment it stops visible.
EXPIRED_STATUS = "expired"


def expired_reason(hours: int) -> str:
    """The one line Needs Attention prints for a job the backlog gave up on.

    One of the fixed labels in `reasons`, phrased as what the user can still do.
    """
    return reasons.expired(hours)

#: The `skip_reason` written onto the match row when the posting page states a location
#: the user does not accept. A VERDICT: same page, same `location_filter`, same answer
#: on every future sweep, so the job is retired rather than re-driven.
#:
#: Unlike `exclude_companies` this writes no `applied` row, and the difference is
#: deliberate. An account-login portal is something the user can go and do by hand, so
#: it belongs under Needs Attention. A job in the wrong country is not — there is
#: nothing for them to do about it — so it is un-shortlisted into Jobs Filtered
#: instead, where it reads as what it is: judged, scored, and out of scope.
LOCATION_SKIP_REASON = "location_mismatch"


class ApplyOutcome(BaseModel):
    """What one apply session reports back, as its `--json-schema` result."""

    status: Literal["submitted", "error", "skipped_location"]
    screenshot: Optional[str] = None
    error: Optional[str] = None
    #: On a `skipped_location`, the location text the page stated. Recorded on the
    #: match row so the overview page can say which location was rejected, rather
    #: than leaving the user to reopen the posting to find out.
    location: Optional[str] = None
    #: Read off the page for a job sent by link, which has nothing on record (`link.md`).
    title: Optional[str] = None
    company: Optional[str] = None
    resume: Optional[str] = None


class ApplyLaunchError(RuntimeError):
    """The session failed before it could reach a verdict about the job.

    Not recorded, so the job stays pending and the backlog retries it.
    """


class BrowserUnavailable(ApplyLaunchError):
    """The session ran, cleanly, but never had its browser tools.

    A deferral like every other `ApplyLaunchError` — nothing is recorded, the job stays
    shortlisted and the backlog retries it — and a subclass only so `handle` can note
    *when* it happened without parsing a message. The note is what lets the overview
    say a shortlisted job is being retried rather than merely queued; it changes
    nothing about whether it is retried.

    Still counted by the breaker, because three in a row means the host is not
    producing browsers and the remaining jobs should not each pay for a session to find
    that out again.
    """


class CLIStartFailure(ApplyLaunchError):
    """The host refused to start the CLI at all — the session never ran.

    Still a deferral, and still counted by the breaker: on the sweep that produced
    this, every launch failed, and not counting them would have driven a browser
    session per shortlisted job against a host that could start nothing. The distinct
    type is only so the breaker's message can name the stale console and the cure
    instead of leaving the user looking at their login. `scorer.CLILaunchError` is the
    same idea on the scoring side.
    """


#: The `claude -p` subprocess driving a browser, while one is running; None otherwise.
_apply_proc: "asyncio.subprocess.Process | None" = None


def terminate_apply_subprocess() -> None:
    """Kill the apply subprocess and the browser under it, if one is running.

    Tree-wide, because `claude -p` spawns the browser itself — killing only the CLI
    would leave a Playwright process sitting on a half-filled application form.

    Never raises: the callers are a timeout and a cancellation, both already on their
    way out.
    """
    proc = _apply_proc
    if proc is None or proc.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            # Its own console too: on a stale console this kill could not launch
            # either, so a timed-out session's browser outlived the sweep.
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                **claude_cli.own_console_kwargs(),
            )
        else:
            # Children first, then the process itself — the same order and the same
            # reasoning as `bootstrap.stop()`. `pkill -P` never signals the parent.
            subprocess.run(
                ["pkill", "-KILL", "-P", str(proc.pid)], capture_output=True, text=True
            )
            proc.kill()
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("Could not terminate the apply subprocess (pid %s)", proc.pid)


@dataclass(frozen=True)
class SessionDirs:
    """Where an apply session runs, where its files go, and the resume it uploads."""

    cwd: Path
    out_dir: Path
    resume_path: Path


def session_dirs(resume_path: Path, run_dir: Path, slot: str = "") -> SessionDirs:
    """Pick the apply session's working directory, and a resume path it may upload.

    `out_dir` is **this run's** `applied/` folder, beside the CSV, JSON and dashboard
    the same sweep writes. It used to be one folder shared by every sweep, which left
    the user's only record of each submitted form in a pile with no way to tell which
    run it came from. `run_dir` is whatever `paths.make_run_dir` returned, so the
    fallback when no workspace is usable — `DATA/results/<YYYY-MM-DD>/<stamp>/applied` —
    follows the same rule and there is only one layout.

    `cwd` is a different question. Playwright MCP refuses to upload a file outside the
    client's roots, and Claude Code's root is the session's cwd; setup puts the resume
    in the workspace, so a session that ran under DATA failed every form that required
    a resume, with nothing submitted. So cwd is the workspace whenever it actually
    contains `out_dir` — which is the real invariant, since the server also refuses to
    *write* outside the roots. It can fail to hold with a workspace configured: if
    `make_run_dir` fell back to DATA (the folder went missing, or is unwritable), the
    run's own folder is not under the workspace any more, and then the session runs in
    `out_dir` itself. A resume still outside `cwd` is copied in.

    `out_dir` is meant to hold screenshots only, so browser-server output is cleared
    from it here: a `.browser/` a killed session never got to delete, and the loose
    snapshots and console logs from before the scratch dir existed. That reaches only
    this run's folder now — an earlier sweep's leftovers stay in that sweep's folder,
    which is where its screenshots are anyway.

    `slot` is a subfolder for that copy, when one session is offered several resumes that
    may share a file name.
    """
    out_dir = run_dir / paths.APPLIED_DIRNAME
    out_dir.mkdir(parents=True, exist_ok=True)
    ws = paths.workspace_dir()
    cwd = ws if (ws is not None and ws.is_dir()
                 and out_dir.resolve().is_relative_to(ws.resolve())) else out_dir
    _clear_browser_output(out_dir)

    upload = resume_path
    if not resume_path.resolve().is_relative_to(cwd.resolve()):
        upload = out_dir / slot / resume_path.name
        upload.parent.mkdir(exist_ok=True)
        src = resume_path.stat()
        if not (upload.exists() and upload.stat().st_size == src.st_size
                and upload.stat().st_mtime == src.st_mtime):
            shutil.copy2(resume_path, upload)
    return SessionDirs(cwd=cwd, out_dir=out_dir, resume_path=upload)


#: Under `out_dir`: the browser server's own output, one subdirectory per session.
SCRATCH_DIRNAME = ".browser"

#: What the browser server writes into `--output-dir` unasked: a `page-*.yml` for
#: every snapshot, a `console-*.log` for the page's console.
_LEGACY_OUTPUT = ("page-*.yml", "console-*.log")


def _clear_browser_output(out_dir: Path) -> None:
    """Delete browser-server output from `out_dir`, leaving screenshots alone."""
    shutil.rmtree(out_dir / SCRATCH_DIRNAME, ignore_errors=True)
    for pattern in _LEGACY_OUTPUT:
        for f in out_dir.glob(pattern):
            try:
                f.unlink()
            except OSError:
                pass


def _job_country(location: str) -> str | None:
    """The one country a job's location names, or None for no country or several."""
    named = {infer_country(part) for part in re.split(r"[|;/]", location)} - {None}
    return named.pop() if len(named) == 1 else None


@dataclass(frozen=True)
class Resume:
    """One PDF a job may be sent with, and what the session needs to know about it."""

    path: Path
    text: str
    label: str = "main"
    #: Set when it is one country's own, so the main resume's address is not sent with it.
    country: str | None = None
    #: The titles this one is for; empty for the main resume and its country versions.
    titles: tuple[str, ...] = ()


def load_resumes(settings: ApplierSettings, main: Path, main_text: str) -> list[Resume]:
    """Every resume the settings name, category ones first, in the order they are tried.

    Raises `ValueError` naming the first unreadable one. The caller applies to nothing
    then: an application sent with the wrong resume stays sent.
    """
    def read(raw: str, label: str, country: str | None, titles: tuple[str, ...]) -> Resume:
        path = paths.resolve_data(raw)
        try:
            return Resume(path, extract_resume_text(path), label, country, titles)
        except Exception as exc:  # noqa: BLE001 - pdfplumber raises its own types
            raise ValueError(f"the resume for {label} is unusable ({exc})") from exc

    found = []
    for p in settings.resume_profiles:
        titles = tuple(p.titles)
        found += [read(raw, f"{p.name} / {c}", c, titles) for c, raw in p.by_country.items()]
        found.append(read(p.resume_path, p.name, None, titles))
    found += [read(raw, c, c, ()) for c, raw in settings.resume_by_country.items()]
    return [*found, Resume(main, main_text)]


def pick_resume(resumes: list[Resume], settings: ApplierSettings, title: str,
                location: str) -> Resume:
    """The resume for one job: its category from the title, then the job's country.

    The country matters more. A category with no file for a country that has its own main
    resume gives way to that one, because the header must not name the wrong country.
    """
    country = _job_country(location)
    category = next((tuple(p.titles) for p in settings.resume_profiles
                     if title_matches(title.lower(), p.titles)), ())
    by_key = {(r.titles, r.country): r for r in reversed(resumes)}
    return (by_key.get((category, country)) or by_key.get(((), country) if country else None)
            or by_key.get((category, None)) or resumes[-1])


def _safe_name(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", raw)


def scratch_dir(dirs: SessionDirs, job: dict) -> Path:
    """Where one session's browser server writes its automatically named files.

    Playwright MCP saves every page snapshot as a `page-*.yml` and the console as a
    `console-*.log` in `--output-dir`, whether or not anything asks for them — 204
    snapshots and 20 logs beside 7 screenshots on one sweep. The session may read those
    snapshots while it fills the form, so they live here until it has exited and its
    outcome is recorded, then `run_apply_worker` deletes the directory. Under `out_dir`,
    and therefore under `cwd`, because the server refuses to write outside its roots.
    """
    return dirs.out_dir / SCRATCH_DIRNAME / _safe_name(str(job.get("job_id") or "unknown"))


def _secret_file() -> Path:
    # Under DATA, outside the folder the session may read files from.
    return paths.DATA / ".portal_secret"


def _write_secret(password: str) -> None:
    """Leave this session's password for the browser server, or no file at all."""
    path = _secret_file()
    path.unlink(missing_ok=True)
    if password:
        quote = next((q for q in "'\"`" if q not in password), None)
        if quote is None or "\n" in password:
            raise ApplyLaunchError("the saved password for this site cannot be passed on")
        path.touch(mode=0o600)
        path.write_text(f"{SECRET_NAME}={quote}{password}{quote}\n", encoding="utf-8")


def _lock_file(handle, lock: bool) -> bool:
    """Take or drop the operating system's lock on an open file. It dies with the process,
    so a killed sweep never leaves the browser locked."""
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK if lock else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB if lock else fcntl.LOCK_UN)
    except OSError:
        return False
    return True


@contextlib.asynccontextmanager
async def browser_lock():
    """One application at a time on this machine, whichever process it belongs to.

    Held over the "already applied?" check as well as the session, so the same job sent
    twice at once is applied to once.
    """
    paths.DATA.mkdir(parents=True, exist_ok=True)
    with open(paths.DATA / "browser.lock", "a+b") as handle:
        while not _lock_file(handle, True):
            await asyncio.sleep(1)
        try:
            yield
        finally:
            _lock_file(handle, False)


def _mcp_server(output_dir: Path, signs_in: bool = False) -> dict:
    """The shipped browser server's definition, with its output sent to `output_dir`.

    The one reader of `.mcp.json`, so the two providers cannot drift on the server's
    command or its version pin. `--output-dir` only covers files the server names
    itself; an explicit filename resolves against the root instead, which is why the
    prompt hands the model an absolute `screenshot_path` — and why the screenshot lands
    in `out_dir` while everything else lands in the per-session `scratch_dir`.
    """
    config = json.loads((paths.ROOT / ".mcp.json").read_text(encoding="utf-8"))
    server = config["mcpServers"]["playwright"]
    server["args"] = [*server.get("args", []), "--output-dir", str(output_dir)]
    if signs_in:
        # A profile of our own, so a sign-in lasts however the working folder changes.
        server["args"] += ["--user-data-dir", str(paths.DATA / "browser_profile")]
        if _secret_file().exists():
            server["args"] += ["--secrets", str(_secret_file())]
    return config


def _mcp_config(output_dir: Path, signs_in: bool = False) -> str:
    """`_mcp_server` as the JSON string `claude -p --mcp-config` takes."""
    return json.dumps(_mcp_server(output_dir, signs_in))


def _mcp_overrides(output_dir: Path) -> list[str]:
    """`_mcp_server` as the `-c mcp_servers.playwright.*` pairs `codex exec` takes.

    Codex configures MCP servers through config rather than a file, so the same server
    reaches it as TOML overrides. Three of them are not optional:
    `default_tools_approval_mode="approve"` is the only value that pre-approves the
    server's tools — with `approval_policy="never"` and nothing else, every browser
    call is denied, measured on the first navigate — and the startup timeout covers
    `npx` fetching the package on a first run. Paths go through `codex_cli.toml_path`,
    because a Windows path separator inside a basic TOML string is read as an escape
    and would fail to parse.
    """
    server = _mcp_server(output_dir)["mcpServers"]["playwright"]
    args = ", ".join(codex_cli.toml_path(a) for a in server.get("args", []))
    return [
        "-c", f"mcp_servers.playwright.command={codex_cli.toml_path(server['command'])}",
        "-c", f"mcp_servers.playwright.args=[{args}]",
        "-c", "mcp_servers.playwright.startup_timeout_sec=120",
        "-c", 'mcp_servers.playwright.default_tools_approval_mode="approve"',
    ]


def _screenshot_name(job: dict) -> str:
    raw = f"{job.get('company') or 'job'}-{job.get('job_id') or 'unknown'}"
    return _safe_name(raw) + ".png"


VOICE_INTRO = """
## The applicant's own writing

Real answers and notes by the applicant, word for word. Read them for how this person
thinks and sounds: what they notice first, what they have opinions on, what they admit.
Write as they would on a good day. A true story here may be used where it fits. Never
reuse a sentence or a joke from it, never copy its typos, and where it disagrees with the
resume text above, the resume is right.

"""


def build_prompt(job: dict, settings: ApplierSettings, dirs: SessionDirs,
                 resume_text: str, tool_prefix: str = "") -> str:
    """The shared per-job instructions, plus this job's inputs and how to finish.

    `tool_prefix` is how the session about to run names the browser tools, and it is
    substituted into `apply_one.md` rather than forked into a second copy of it:
    Claude Code namespaces them `mcp__playwright__*` while Codex exposes the bare
    names. Everything else in that file — the no-fabrication rules, the bot-question
    rule, the location rule, the Needs Attention labels — must stay in one place.
    """
    inputs = {
        "job": {
            "job_id": job.get("job_id"),
            "title": job.get("title"),
            "company": job.get("company"),
            "job_url": job.get("job_url"),
        },
        "applicant": {
            "first_name": settings.first_name,
            "last_name": settings.last_name,
            "email": settings.email,
            "phone": settings.phone,
            "linkedin_url": settings.linkedin_url,
            "github_url": settings.github_url,
            "portfolio_url": settings.portfolio_url,
            "postal_code": settings.postal_code,
            "street_address": settings.street_address,
            "education": [e.model_dump() for e in settings.education],
            "work_authorized": settings.work_authorized,
            "requires_sponsorship": settings.requires_sponsorship,
            "willing_to_relocate": settings.willing_to_relocate,
            "standing_answers": settings.standing_answers,
            "self_identification": {
                "gender": settings.gender,
                "race_ethnicity": settings.race_ethnicity,
                "disability": settings.disability,
                "veteran_status": settings.veteran_status,
            },
        },
        # The user's own list, copied from `scraper.location_filter` — see
        # `ApplierSettings.location_filter`. The session re-checks the location
        # because the scraper read board metadata and the session reads the rendered
        # page; there is one list so the two cannot disagree. Empty means no check.
        "accepted_locations": settings.location_filter,
        "resume_path": str(dirs.resume_path),
        "screenshot_path": str(dirs.out_dir / _screenshot_name(job)),
        "generate_cover_letter": settings.generate_cover_letter,
        # The model has no clock: degree status ("pursuing" vs "completed") is read against this.
        "today": date.today().isoformat(),
    }
    rules = PROMPT_PATH.read_text(encoding="utf-8")
    resumes = "## Resume text\n\n" + resume_text + "\n"
    link = job.get("link")
    if link and link.unseen:
        rules += "\n\n" + LINK_PATH.read_text(encoding="utf-8")
        inputs["resume_path"] = None
        inputs["do_not_apply"] = link.do_not_apply
        inputs["resume_options"] = [
            {"name": r.label, "titles": r.titles, "country": r.country, "resume_path": path,
             "home_address": r.country is None} for r, path in link.options]
        resumes = "\n".join(f"## Resume text: {r.label}\n\n{r.text}\n"
                            for r, _ in link.options)
    if settings.signs_in:
        rules += "\n\n" + SIGN_IN_PATH.read_text(encoding="utf-8")
        login = settings.password_for(job.get("job_url") or "")
        inputs["portal_login"] = (
            {"site": login[0], "email": settings.email, "password": SECRET_NAME}
            if login and login[1] else None)
    try:
        voice = (paths.DATA / paths.VOICE_FILENAME).read_text(encoding="utf-8").strip()
    except OSError:
        voice = ""        # optional: setup only writes it when the user gave samples
    return (
        rules.replace(TOOL_PREFIX_TOKEN, tool_prefix)
        + "\n\n## How to finish\n\n"
        "Return the outcome as your structured result. Do not run shell commands and "
        "do not record the application anywhere — HireShire records it from your "
        "result.\n\n"
        "## This job\n\n```json\n" + json.dumps(inputs, indent=2) + "\n```\n\n"
        + resumes
        + (VOICE_INTRO + voice + "\n" if voice else "")
    )


async def apply_one(job: dict, settings: ApplierSettings, dirs: SessionDirs,
                    resume_text: str, session: ApplySession,
                    captured: list[bytes] | None = None) -> ApplyOutcome:
    """Run one apply session and return what it reported.

    The session's raw output is appended to `captured` however it ends, so the caller
    can keep a trace of it.

    Raises `ApplyLaunchError` when the session never reached a verdict. A timeout or
    an unreadable result is *returned* as an `error` outcome instead, because by then
    the form may already have been submitted — see the module docstring.
    """
    global _apply_proc
    prompt = build_prompt(job, settings, dirs, resume_text, session.tool_prefix)

    # Everything provider-independent lives here and is written exactly once: the
    # prompt, the scratch dir, the timeout, the teardown, and which endings are a
    # deferral rather than a verdict. Only the argv and how the answer is read differ,
    # and those are `hireshire.applier.sessions` — including why the prompt goes on
    # stdin rather than in argv, for both CLIs.
    #
    # It runs in the user's workspace — see `session_dirs` — and never in the sweep's
    # own working directory, ROOT: every plugin update replaces that, and it is outside
    # the roots the browser server may upload the resume from. The session's
    # `scratch_dir` reaches the browser server through its argv, and the caller deletes
    # that directory once the outcome is recorded.
    scratch = scratch_dir(dirs, job)
    try:
        scratch.mkdir(parents=True, exist_ok=True)
        if settings.signs_in:
            _write_secret((settings.password_for(job.get("job_url") or "") or ("", ""))[1])
        proc = await asyncio.create_subprocess_exec(
            *session.argv(scratch, dirs),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=session.env(),
            cwd=str(dirs.cwd),
            **claude_cli.own_console_kwargs(),
        )
    except OSError as exc:
        raise ApplyLaunchError(f"could not start the apply session: {exc}") from exc

    _apply_proc = proc
    # A task and `asyncio.wait`, not `wait_for`: that one cancels `communicate`, which
    # throws away everything a timed-out session had printed.
    talk = asyncio.ensure_future(proc.communicate(prompt.encode("utf-8")))
    try:
        done, _ = await asyncio.wait({talk}, timeout=settings.apply_timeout_s)
        timed_out = not done
        if timed_out:
            terminate_apply_subprocess()
            done, _ = await asyncio.wait({talk}, timeout=_DRAIN_S)
    except asyncio.CancelledError:
        # The sweep is being torn down. An orphaned session would go on submitting
        # an application nobody is watching.
        terminate_apply_subprocess()
        talk.cancel()
        raise
    finally:
        _apply_proc = None

    if not done or (timed_out and talk.exception()):
        talk.cancel()
        stdout = stderr = b""
    else:
        stdout, stderr = talk.result()
    if captured is not None:
        captured.append(stdout)
    if timed_out:
        return ApplyOutcome(
            status="error",
            # It may have timed out after the submit click, so the label warns.
            error=reasons.SUBMIT_UNCONFIRMED,
        )

    if proc.returncode != 0:
        # A non-zero exit is a DEFERRAL for either CLI: the session never reached a
        # verdict about the job, so nothing is recorded and the backlog retries it. The
        # session reads the reason out of its own stream — `claude` hides it in the
        # envelope's `is_error`/`result`, `codex` in a `turn.failed` event — which is
        # what fixed the night of nine `exited 1` deferrals that logged their token
        # counts and nothing else.
        detail = session.exit_detail(stdout, stderr, proc.returncode)
        if claude_cli.is_launch_failure(proc.returncode):
            raise CLIStartFailure(detail)
        raise ApplyLaunchError(detail)

    try:
        outcome = session.parse(stdout)
    except UnreadableResult as exc:
        # A VERDICT, not a deferral: the session exited cleanly, so it may already have
        # clicked submit. Recorded as an `error` telling the user to check, because the
        # alternative is a second application to the same employer.
        logger.error("Unreadable apply result for %s: %s", job.get("job_id"), exc)
        return ApplyOutcome(
            status="error",
            error=reasons.SUBMIT_UNCONFIRMED,
        )

    # A session that never got its browser tools is a DEFERRAL, not a verdict, and this
    # is the one clean exit that is. It reached no verdict about the job: with no
    # browser it cannot have opened the posting, let alone clicked submit, so the
    # no-double-apply rule that makes every other clean ending a verdict has nothing to
    # protect here. Recording it was expensive in both directions — the job was retired
    # permanently on a fact about the *session*, and because the model writes the cause
    # as free text (three wordings on one install) the rows did not group, so the scale
    # of it was invisible on the page. Raising re-uses the launch-failure path exactly:
    # nothing is recorded, `stats["deferred"]` counts it, the breaker counts it, and
    # `load_pending_applications` hands the job back next sweep.
    #
    # Measured on codex-cli 0.160.1: the MCP tools are present and callable, but the
    # model sometimes concludes they are absent without looking (3 of 6 identical runs).
    # `apply_one.md` tells it to search first, which took that to 6 of 6; this is the
    # backstop for when it does not, and it must stay a deferral however the prompt
    # performs. No retry counter: `backlog_hours` bounds it, and counting a host-level
    # fault would retire a whole sweep's shortlist.
    if outcome.status == "error" and reasons.short_label(
        outcome.status, outcome.error
    ) == reasons.BROWSER_UNAVAILABLE:
        raise BrowserUnavailable(
            f"the apply session reported no browser tools: {outcome.error}"
        )
    return outcome


async def run_apply_worker(
    in_q: asyncio.Queue,
    settings: ApplierSettings,
    resume_text: str,
    *,
    run_dir: Path,
    db: Database | None = None,
    include_backlog: bool = True,
    on_progress: Callable[[dict[str, int]], None] | None = None,
    run_id: str | None = None,
) -> dict[str, int]:
    """Apply to each job put on `in_q` until the `None` sentinel. Returns the tallies.

    Jobs are pipeline records: `job_id`, `title`, `company`, `job_url`. The backlog of
    recent shortlisted jobs that were never applied to is worked through first — its
    screenshots land in `run_dir` with the rest, because that is the sweep that applied
    to them, whichever sweep first shortlisted them.

    Never raises for a single job, and always drains `in_q` to the sentinel — even
    once the breaker has tripped — so the producer is never left holding the queue
    and a failure here cannot end the sweep it is part of.
    """
    db = db or get_db()
    stats = {"submitted": 0, "error": 0, "skipped_location": 0,
             "excluded": 0, "deferred": 0, "expired": 0, "held": 0}
    excluded = {c.strip().lower() for c in settings.exclude_companies}
    attempted: set[str] = set()
    state = {"consecutive": 0, "tripped": False, "launched": False}
    # Widened past `backlog_hours` while the per-company cap is on, so a job held on
    # the day it was scored is still in the backlog when its slot frees. One number for
    # both loaders below, which must partition the shortlist exactly.
    backlog_h = limits.backlog_window_hours(settings)

    resume_path = paths.resolve_data(settings.resume_path) if settings.resume_path else None
    blocked = None
    dirs: SessionDirs | None = None
    session: ApplySession | None = None
    if resume_path is None or not resume_path.exists():
        blocked = f"resume not found at {settings.resume_path or '(not set)'}"
    else:
        try:
            dirs = session_dirs(resume_path, run_dir)
        except OSError as exc:
            blocked = f"could not prepare the apply directory ({exc})"
    resumes: list[Resume] = []
    if not blocked:
        try:
            resumes = load_resumes(settings, resume_path, resume_text)
        except ValueError as exc:
            blocked = str(exc)
    if not blocked:
        try:
            session = make_session(settings)
        except (EnvironmentError, ValueError) as exc:
            # A missing `codex`, an empty or Claude-named `applier.model`, or a typo in
            # `applier.provider`. Blocked, and therefore a DEFERRAL: no `applied` rows,
            # no expiry pass, every job left shortlisted for the next sweep's backlog.
            # There is deliberately no failover to the other CLI — see `sessions`.
            blocked = f"apply provider unavailable ({exc})"
    if blocked:
        logger.error("Applier: %s — not applying to anything this sweep.", blocked)
    else:
        # Which CLI is about to drive the browser, once per sweep. The matcher has always
        # printed its provider and model; the applier printing nothing is what let a
        # stale `applier.provider` — a user who switched to Codex and thought they had
        # switched back — run a whole sweep with nobody able to tell.
        logger.info("Applier: driving the browser with %s", session.label)

    async def keep_trace(job: dict, from_backlog: bool, started: str, resume: str,
                         captured: list[bytes], status: str, error: str | None) -> None:
        """Save what a session did. Never raises: the outcome matters, this is a record."""
        link = job.get("link")
        try:
            # The model is never given a password; this is for the day that changes.
            kept = trace.redact(session.trace(b"".join(captured)),
                                settings.portal_passwords.values())
            if link:
                link.steps = kept["steps"]
            session_id = await asyncio.to_thread(db.record_apply_session, {
                **kept,
                "board_token": job.get("company") or "", "job_id": job["job_id"],
                "started_at": started, "ended_at": datetime.now(timezone.utc).isoformat(),
                "source": "link" if link else "backlog" if from_backlog else "sweep",
                "provider": settings.provider or "claude_code",
                "resume": resume, "status": status, "error": error,
            }, kept["steps"])
            if link:
                link.session_id = session_id
        except Exception:  # noqa: BLE001
            logger.warning("Could not keep the session trace for %s", job.get("job_id"),
                           exc_info=True)

    async def handle(job: dict, from_backlog: bool) -> None:
        job_id = job.get("job_id")
        if not job_id or job_id in attempted:
            return
        attempted.add(job_id)
        company = job.get("company") or ""
        title = job.get("title") or ""

        # A Workday token is `google|wd5|gocjobs`; the list says `google`.
        if {company.strip().lower(), company.split("|")[0].strip().lower()} & excluded:
            # Not a failure, but a verdict all the same: that portal needs an account
            # login, so no sweep can ever complete this job. Recording it is what puts
            # it under the overview's Needs Attention section rather than leaving it
            # under Shortlisted looking like work the applier still has to do — and
            # what takes it out of the backlog, which otherwise re-queued and
            # re-dropped it every sweep for `backlog_hours` with only a log line.
            # Checked before `blocked`: an exclusion holds whatever happened to the
            # resume or the breaker.
            stats["excluded"] += 1
            log = logger.debug if from_backlog else logger.info
            log("Apply manually: %s — %s %s", company, title, job.get("job_url"))
            await asyncio.to_thread(
                db.record_applied, job_id, company, title, job.get("job_url") or "",
                datetime.now(timezone.utc).isoformat(), "excluded", None,
                EXCLUDED_REASON,
            )
            return
        if blocked or state["tripped"]:
            stats["deferred"] += 1
            if job.get("link"):
                job["link"].failed = blocked
            return
        # Before taking the lock, not under it: the pause is also when a link sent during
        # a sweep gets its turn.
        if state["launched"] and settings.inter_job_delay_s > 0:
            await asyncio.sleep(settings.inter_job_delay_s)
        state["launched"] = False
        async with browser_lock():
            await launch(job, from_backlog)

    async def launch(job: dict, from_backlog: bool) -> None:
        """The part of `handle` that may open a browser. Runs under `browser_lock`."""
        job_id, company, title = job["job_id"], job.get("company") or "", job.get("title") or ""
        # `(board_token, job_id)`, which is the posting's key: a bare id is not
        # unique across boards, so an id-keyed check could read another
        # employer's application as this one's and skip a job never applied to.
        link = job.get("link")
        records = await asyncio.to_thread(db.load_applied)
        prior = next((r for r in records
                      if (r["board_token"], r["job_id"]) == (company, job_id)), None)
        if prior and not link:
            return
        earlier = links.already_sent(job, records)
        if earlier and link:
            link.already = earlier["error"] or f"already applied on {earlier['applied_at'][:10]}"
            return
        if earlier:
            # Sent by link before a sweep found it. The record moves to the real posting,
            # so it counts once; the trace stays under the link's own id.
            await asyncio.to_thread(
                db.record_applied, job_id, company, title, job["job_url"],
                earlier["applied_at"], earlier["status"], earlier["screenshot"], earlier["error"])
            await asyncio.to_thread(db.decline_job, earlier["job_id"])
            logger.info("Already applied by link: %s — %s", company, title)
            return
        if limits.enabled(settings):
            # The per-company cap, re-read before every launch for the same reason
            # the records above are: a submission earlier in this sweep must count. A hold is
            # a deferral — "this employer had two applications this week" changes with
            # time — so nothing is written and the backlog hands the job back next sweep.
            now = datetime.now(timezone.utc)
            key = limits.company_key(company)
            stamps = await asyncio.to_thread(
                db.recent_submissions, limits.window_start(settings, now).isoformat(), key)
            until = limits.hold_until(stamps.get(key, []), settings, now)
            if until is not None:
                stats["held"] += 1
                log = logger.debug if from_backlog else logger.info
                log("Holding: %s — %s (company limit: %d in %dh; retried after %s)",
                    company, title, settings.max_per_company,
                    settings.company_window_hours, until.isoformat(timespec="minutes"))
                return

        state["launched"] = True

        async def put_back() -> None:
            """Undo the note below, once it is certain nothing was sent."""
            was = prior or dict.fromkeys(("applied_at", "status", "screenshot", "error"))
            await asyncio.to_thread(
                db.record_applied, job_id, company, title, job["job_url"],
                was["applied_at"], was["status"], was["screenshot"], was["error"])

        logger.info("Applying: %s — %s", company, title)
        started = datetime.now(timezone.utc).isoformat()
        captured: list[bytes] = []
        # The session's snapshots and console logs are deleted only once it has exited
        # and its outcome is written: it may read them while filling the form, and
        # nothing after that does. `ignore_errors`, because on Windows a just-killed
        # browser can still hold a file, and tidying up is never worth a job.
        try:
            try:
                resume = pick_resume(resumes, settings, title, job.get("location") or "")
                sent = f"{resume.label}: {resume.path}"
                # Per job, not `dirs`: a same-named resume copied in for an earlier job
                # would otherwise be the one uploaded.
                job_dirs = session_dirs(resume.path, run_dir)
                # The stored address goes with the main resume, not a country's own.
                job_settings = settings if resume.country is None else settings.model_copy(
                    update={"postal_code": "", "street_address": ""})
                # The resume tuner's PDF for this job, when it made one; same out_dir.
                # Built from the main resume, so a country's or a category's own wins.
                tailored = Path(job.get("resume_pdf") or "")
                if resume.label == "main" and job.get("resume_pdf") and tailored.is_file():
                    try:
                        job_dirs = session_dirs(tailored, run_dir)
                        sent = f"tailored: {tailored}"
                    except OSError as exc:
                        logger.warning("Tailored resume unusable, using the original: %s", exc)
                if link and link.unseen:
                    link.options = [
                        (r, str(session_dirs(r.path, run_dir, str(i)).resume_path))
                        for i, r in enumerate(resumes)]
                    job_dirs, job_settings, sent = dirs, settings, "not chosen"
                if link:
                    # Nothing retries a link but the person, who cannot see a session that
                    # was killed. So until this one ends, assume it went through.
                    await asyncio.to_thread(
                        db.record_applied, job_id, company, title, job["job_url"], started,
                        "error", None, reasons.SUBMIT_UNCONFIRMED)
                outcome = await apply_one(job, job_settings, job_dirs, resume.text, session,
                                          captured)
            except ApplyLaunchError as exc:
                await keep_trace(job, from_backlog, started, sent, captured, "deferred", str(exc))
                stats["deferred"] += 1
                state["consecutive"] += 1
                if link and link.may_have_submitted():
                    link.outcome = ApplyOutcome(status="error",
                                                error=reasons.SUBMIT_UNCONFIRMED)
                elif link:
                    link.failed = str(exc)
                    await put_back()
                logger.warning(
                    "Apply session failed for %s — %s (will retry next sweep): %s",
                    company, title, exc)
                if isinstance(exc, BrowserUnavailable):
                    # Note WHEN, never how many times — see the column's comment in
                    # `db.py`. Nothing else about this branch changes: no status is
                    # written, so the job stays in the backlog and is retried exactly
                    # as it was. A failed note costs a sub-line on a page, so it must
                    # not cost the sweep.
                    try:
                        await asyncio.to_thread(
                            db.record_apply_deferral, job_id, company,
                            datetime.now(timezone.utc).isoformat(),
                        )
                    except Exception:  # noqa: BLE001
                        logger.debug("Could not note the deferral for %s", job_id,
                                     exc_info=True)
                if state["consecutive"] >= BREAKER_LIMIT:
                    state["tripped"] = True
                    # When the host would not start the CLI, say so and say what fixes
                    # it: the generic line sends the user to their login instead.
                    host = (f" {claude_cli.STALE_CONSOLE_HELP}"
                            if isinstance(exc, CLIStartFailure) else "")
                    logger.error(
                        "Applier: %d apply sessions failed in a row — not launching any "
                        "more this sweep. Nothing was recorded; those jobs stay pending "
                        "and are retried next sweep.%s Last error: %s",
                        BREAKER_LIMIT, host, exc,
                    )
                return
            state["consecutive"] = 0
            if link:
                link.outcome = outcome
                if link.unseen:
                    resume = next((r for r in resumes if r.label == outcome.resume), None)
                    sent = f"{resume.label}: {resume.path}" if resume else sent
                link.resume = resume.label if resume else None

            if link and (outcome.error == reasons.DO_NOT_APPLY
                         or outcome.status == "skipped_location"):
                await put_back()
            elif outcome.status == "skipped_location":
                # A verdict, so the job is retired — but by un-shortlisting it, not by
                # an `applied` row. It used to be counted and dropped, which left it
                # shortlisted with no application, so `load_pending_applications`
                # re-queued it every sweep for the whole `backlog_hours` window: one
                # browser session each time to re-read a location that cannot change,
                # up to ~36 times, while it sat under Jobs Shortlisted as though the
                # applier still had it to do.
                stats["skipped_location"] += 1
                where = outcome.location or "unstated"
                logger.info("Skipped (location): %s — %s — page says %s",
                            company, title, where)
                rows = await asyncio.to_thread(
                    db.mark_not_shortlisted, job_id, LOCATION_SKIP_REASON,
                    outcome.location,
                )
                if not rows:
                    logger.warning(
                        "No shortlisted match row to retire for %s — %s; it may be "
                        "re-queued from the backlog.", company, title)
            else:
                # `from_backlog` is recorded here and nowhere else: this is the only
                # writer that can produce a `submitted` row, and the Jobs Applied
                # section is the only place the fact is shown. The `excluded` write
                # never reaches that section, and the expiry pass is backlog-only by
                # definition, so the flag would say nothing there.
                await asyncio.to_thread(
                    db.record_applied, job_id, company, title, job.get("job_url") or "",
                    datetime.now(timezone.utc).isoformat(), outcome.status,
                    outcome.screenshot, outcome.error, from_backlog=from_backlog,
                )
                stats[outcome.status] += 1
                logger.info("Applied (%s): %s — %s%s", outcome.status, company, title,
                            f" — {outcome.error}" if outcome.error else "")
            # After the outcome is written, so nothing here can cost an application.
            await keep_trace(job, from_backlog, started, sent, captured, outcome.status,
                             outcome.error)
        finally:
            with contextlib.suppress(OSError):
                _secret_file().unlink(missing_ok=True)
            scratch = scratch_dir(dirs, job)
            shutil.rmtree(scratch, ignore_errors=True)
            if scratch.exists():
                # `ignore_errors` swallowed something, and on Windows that is almost
                # always a live process still holding a file in there — a browser the
                # session did not close. Upstream playwright-mcp#1568: ending the
                # client kills the MCP server and leaves Chrome running, because Chrome
                # ignores SIGINT and SIGTERM. We cannot reach it: `apply_one` has
                # already exited, so its descendants are reparented and unreachable by
                # that pid, which is why `terminate_apply_subprocess` is not called
                # here — it would return immediately. So this is the MEASUREMENT for
                # known issue A8, not a fix: it turns an unknown into a dated, greppable
                # record, and A8 says what to build once there is a count.
                logger.warning(
                    "Could not clear the session scratch folder for %s — %s (%s); "
                    "usually a browser the session did not close is still holding it",
                    company, title, scratch,
                )
            try:
                scratch.parent.rmdir()          # only succeeds once it is empty
            except OSError:
                pass
        if on_progress:
            on_progress(dict(stats))

    async def safely(job: dict, from_backlog: bool) -> None:
        try:
            await handle(job, from_backlog)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one job is never worth the sweep
            logger.exception("Applier failed on job %s", job.get("job_id"))
        # The overview's applier bar counts every job this sweep queued, whatever
        # happened to it: an excluded company, a deferral or a location skip writes
        # no `applied` row, and counting rows instead would hold the bar short. The
        # backlog belongs to earlier sweeps' shortlists, so it is left out.
        if run_id and not from_backlog:
            await asyncio.to_thread(db.bump_progress, run_id, apply_handled=1)

    if include_backlog and not blocked:
        since = datetime.now(timezone.utc) - timedelta(hours=backlog_h)
        try:
            backlog = await asyncio.to_thread(db.load_pending_applications, since.isoformat())
        except Exception:  # noqa: BLE001
            logger.exception("Could not load the apply backlog")
            backlog = []
        if backlog:
            logger.info("Applier: %d pending job(s) from earlier sweeps", len(backlog))
        for job in backlog:
            await safely(job, from_backlog=True)

    while True:
        job = await in_q.get()
        if job is None:
            break
        await safely(job, from_backlog=False)

    # The backlog's other end, and deliberately after the drain: the breaker's state is
    # only known once this sweep has tried. Gated on the same three things, each of
    # which would make the record a lie —
    #   `include_backlog`: a caller that opted out of the backlog is not asking this
    #     worker to retire anything it was never going to reach;
    #   `blocked`: a missing resume or an unwritable apply directory is the install's
    #     problem, not the job's;
    #   `tripped`: no session on this host could start, which is the S2 failure. A
    #     machine that launched nothing has learnt nothing about these jobs.
    # No `bump_progress`: the applier bar's total is `apply_queued`, this sweep's own
    # stream, and these jobs belong to earlier sweeps — the same reason the backlog is
    # left out of it. `shortlisted` is left alone too, exactly as an excluded company
    # leaves it: the job stays in the shortlist tile and moves from the lifetime bar's
    # "not yet applied" share to its "need attention" share.
    if include_backlog and not blocked and not state["tripped"]:
        before = datetime.now(timezone.utc) - timedelta(hours=backlog_h)
        try:
            gone = await asyncio.to_thread(
                db.load_expired_applications, before.isoformat()
            )
        except Exception:  # noqa: BLE001 - never worth the sweep, same as the backlog
            logger.exception("Could not load the expired shortlist")
            gone = []
        reason = expired_reason(backlog_h)
        for job in gone:
            job_id = job.get("job_id")
            # Cannot overlap today — anything handled this sweep is either inside the
            # window or already has an `applied` row — but it makes this pass unable
            # to contradict a verdict written minutes ago, whatever the clock does.
            if not job_id or job_id in attempted:
                continue
            try:
                await asyncio.to_thread(
                    db.record_applied, job_id, job.get("company") or "",
                    job.get("title") or "", job.get("job_url") or "",
                    datetime.now(timezone.utc).isoformat(), EXPIRED_STATUS, None,
                    reason,
                )
            except Exception:  # noqa: BLE001
                logger.exception("Could not retire the expired job %s", job_id)
                continue
            stats["expired"] += 1
            logger.debug("Gave up on %s — %s %s", job.get("company"), job.get("title"),
                         job.get("job_url"))
        if stats["expired"]:
            # A warning, because it is the only notice an unattended user gets that
            # the applier has stopped trying — the page says the rest.
            logger.warning(
                "Applier: gave up on %d job(s) never applied to within %dh — they are "
                "under Needs Attention on the overview page, to apply to by hand.",
                stats["expired"], backlog_h,
            )

    logger.info(
        "Applier done: %d submitted, %d error, %d skipped for location, "
        "%d at excluded companies, %d held by the company limit, "
        "%d deferred to a later sweep, %d given up on",
        stats["submitted"], stats["error"], stats["skipped_location"],
        stats["excluded"], stats["held"], stats["deferred"], stats["expired"],
    )
    return stats
