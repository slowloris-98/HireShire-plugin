"""Applying to one job from its link alone.

What is pinned here, each for a failure that costs the user something real:

* one posting gets one application, whether it came by link, by sweep, or both at once;
* a session that was killed leaves a record, because nobody is watching a link;
* the do-not-apply list holds, by the link and by the page, and only `--force` lifts it;
* the last printed line is always the JSON another program is waiting for.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone

import pytest

from hireshire import paths
from hireshire.applier import links, reasons, worker
from hireshire.applier.config import ApplierConfig, ApplierSettings
from hireshire.models.job import Job, Location
from hireshire.storage.db import Database

sys.path.insert(0, str(paths.ROOT / "scripts"))

import approve  # noqa: E402
import bootstrap  # noqa: E402
import jobs_cli  # noqa: E402

LINK = "https://jobs.lever.co/acme/4f9c21a8-aaaa"
GH = "https://job-boards.greenhouse.io/acme/jobs/5338764007"
CLICK = {"type": "tool_use", "name": "mcp__playwright__browser_click", "input": {"element": "Submit"}}
TYPED = {"type": "tool_use", "name": "mcp__playwright__browser_type",
         "input": {"element": "Why Acme?", "text": "Because."}}


class _Proc:
    pid = 4242

    def __init__(self, outcome: dict | None = None, rc: int = 0, tools=(), hold=None) -> None:
        self.returncode, self._rc, self._hold, self.sent = None, rc, hold, ""
        events = [{"type": "assistant", "message": {"content": list(tools)}}]
        if outcome is not None:
            events.append({"type": "result", "structured_output": outcome})
        self._out = "\n".join(json.dumps(e) for e in events).encode()

    async def communicate(self, payload=None):
        self.sent = payload.decode()
        if self._hold:
            await self._hold()
        self.returncode = self._rc
        return self._out, b""

    def kill(self):
        pass


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A set-up install with a fake CLI: `rig.script` holds what each session answers."""
    class Rig:
        db = Database(tmp_path / "t.db")
        script: list = []
        calls: list = []
        settings: dict = {}

        def apply(self, url=LINK, force=False):
            return links.apply_link(url, force, self.db)

        def row(self, job_id):
            return next((r for r in self.db.load_applied() if r["job_id"] == job_id), None)

    rig = Rig()
    rig.script, rig.calls = [], []
    resume = tmp_path / "Resume.pdf"
    resume.write_bytes(b"%PDF")
    rig.settings = dict(first_name="Ada", email="ada@example.com", resume_path=str(resume),
                        inter_job_delay_s=0, exclude_companies=["Google"])

    async def fake_exec(*argv, **kwargs):
        nxt = rig.script.pop(0) if rig.script else _Proc({"status": "submitted"})
        rig.calls.append(nxt)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(worker.paths, "DATA", tmp_path / "data")
    monkeypatch.setattr(worker.paths, "workspace_dir", lambda: None)
    monkeypatch.setattr(links.paths, "make_run_dir", lambda stamp: tmp_path / "run")
    monkeypatch.setattr(links, "extract_resume_text", lambda p: "MAIN RESUME")
    monkeypatch.setattr(worker, "extract_resume_text", lambda p: f"TEXT OF {p.parent.name}")
    monkeypatch.setattr(links, "load_applier_config", lambda **kw: ApplierConfig(
        settings=ApplierSettings(**rig.settings)))
    (tmp_path / "run").mkdir()
    return rig


def _scraped(db, url, job_id, company="acme", title="AI Engineer", location="Pune, India"):
    now = datetime.now(timezone.utc)
    db.insert_jobs("2026-12-01T00-00-00Z", [Job(
        source="greenhouse", board_token=company, job_id=job_id, title=title,
        location=Location(name=location), absolute_url=url, updated_at=now, scraped_at=now)])


def _sweep(rig, job_id, url, company="acme"):
    """What a sweep does when it shortlists this job."""
    async def go():
        q: asyncio.Queue = asyncio.Queue()
        q.put_nowait({"job_id": job_id, "company": company, "title": "AI Engineer", "job_url": url})
        q.put_nowait(None)
        return await worker.run_apply_worker(
            q, ApplierSettings(**rig.settings), "MAIN RESUME", db=rig.db,
            run_dir=worker.paths.DATA.parent / "run", include_backlog=False)
    return asyncio.run(go())


# --- which posting a link names -----------------------------------------------------

@pytest.mark.parametrize("a, b, same", [
    (LINK, LINK + "/apply?utm_source=x&gh_src=y#form", True),
    ("http://www.acme.com/job/12", "https://acme.com/job/12/", True),
    ("https://a.com/x#/job/11111", "https://a.com/x#/job/22222", False),
    ("https://a.com/job?id=1", "https://a.com/job?id=2", False),
])
def test_one_posting_has_one_spelling(a, b, same):
    assert (links.normalise(a) == links.normalise(b)) is same


@pytest.mark.parametrize("link, url, token, job_id, same", [
    ("https://acme.com/careers?gh_jid=5338764007", GH, "acme", "5338764007", True),
    ("https://other.com/careers?gh_jid=5338764007", GH, "acme", "5338764007", False),
    ("https://acme.wd5.myworkdayjobs.com/en/Site/job/NYC/AI-Engineer_R12345",
     "https://acme.wd5.myworkdayjobs.com/Site/job/NYC/AI-Engineer_R12345", "acme|wd5|Site", "R12345", True),
    ("https://x.oraclecloud.com/en/sites/CX_1/job/26017148/?mode=apply",
     "https://x.oraclecloud.com/en/sites/CX_1/job/26017148", "amex", "oracle:amex:26017148", True),
    ("https://acme.com/jobs/12", "https://acme.com/openings/12", "acme", "12", False),
])
def test_a_link_finds_a_posting_by_its_id_at_the_same_employer(link, url, token, job_id, same):
    assert links.same_posting(link, url, token, job_id) is same


@pytest.mark.parametrize("url, company", [
    (LINK, "acme"), (GH, "acme"), ("https://acme.wd5.myworkdayjobs.com/Site/job/1", "acme"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=1", "acme"),
    ("https://careers.google.com/jobs/1", "google"), ("https://www.acme.co.uk/jobs/1", "acme"),
])
def test_the_company_is_guessed_from_the_link(url, company):
    assert links.company_of(url) == company


@pytest.mark.parametrize("url", ["", "acme.com/jobs", "file:///etc/passwd", "javascript:alert(1)",
                                 "https://", "https://a.com/x y", "--force", "https://[bad"])
def test_anything_but_a_web_link_is_refused_before_a_browser_opens(rig, url):
    reply = rig.apply(url)
    assert (reply["result"], reply["retryable"], rig.calls) == ("failed", False, [])
    assert "web link" in reply["reason"]


# --- a job nobody has seen ----------------------------------------------------------

def test_an_unseen_job_is_read_applied_to_and_recorded(rig):
    rig.script = [_Proc({"status": "submitted", "title": "AI Engineer", "company": "Acme Inc",
                         "location": "San Jose, CA", "resume": "main", "screenshot": "a.png"},
                        tools=[TYPED, CLICK])]
    reply = rig.apply()
    assert reply == {
        "result": "submitted", "retryable": False, "reason": None, "title": "AI Engineer",
        "company": "Acme Inc", "location": "San Jose, CA", "resume": "main",
        "screenshot": "a.png", "session_id": 1, "url": LINK,
        "answers": [{"question": "Why Acme?", "answer": "Because."}]}
    (row,) = rig.db.load_applied()
    assert (row["status"], row["title"], row["board_token"]) == ("submitted", "AI Engineer", "acme")
    (session,) = rig.db.load_apply_sessions(job_id=row["job_id"])
    assert session["source"] == "link" and session["resume"].startswith("main: ")


def test_an_unseen_job_is_offered_every_resume_and_its_text(rig, tmp_path):
    files = {}
    for name in ("ai", "ai-india"):
        (tmp_path / name).mkdir()
        files[name] = tmp_path / name / "Resume.pdf"
        files[name].write_bytes(name.encode())
    rig.settings["resume_profiles"] = [{"name": "AI", "titles": ["ai"], "resume_path": str(files["ai"]),
                                        "by_country": {"India": str(files["ai-india"])}}]
    rig.script = [_Proc({"status": "submitted", "resume": "AI / India"})]
    assert rig.apply()["resume"] == "AI / India"
    prompt = rig.calls[0].sent
    inputs = json.loads(prompt.split("```json\n")[1].split("\n```")[0])
    options = inputs["resume_options"]
    assert [(o["name"], o["country"], o["home_address"]) for o in options] == [
        ("AI / India", "India", False), ("AI", None, True), ("main", None, True)]
    # All three are called Resume.pdf, and each copy is still its own file.
    uploads = [o["resume_path"] for o in options]
    assert [open(u, "rb").read() for u in uploads] == [b"ai-india", b"ai", b"%PDF"]
    assert inputs["resume_path"] is None and inputs["do_not_apply"] == ["Google"]
    for text in ("## Resume text: AI / India\n\nTEXT OF ai-india", "## Resume text: main\n\nMAIN RESUME",
                 "## A job sent by link"):
        assert text in prompt


def test_the_prompt_spells_the_do_not_apply_answer_exactly():
    assert f"`{reasons.DO_NOT_APPLY}`" in worker.LINK_PATH.read_text(encoding="utf-8")


# --- a job already on record --------------------------------------------------------

def test_a_scraped_job_is_applied_to_like_a_shortlisted_one(rig, tmp_path):
    india = tmp_path / "india.pdf"
    india.write_bytes(b"in")
    rig.settings["resume_by_country"] = {"India": str(india)}
    _scraped(rig.db, GH, "5338764007")
    reply = rig.apply("https://www.acme.com/careers?gh_jid=5338764007&utm_source=tg")
    assert (reply["result"], reply["title"], reply["resume"]) == ("submitted", "AI Engineer", "India")
    assert rig.row("5338764007")["status"] == "submitted"
    assert "A job sent by link" not in rig.calls[0].sent


@pytest.mark.parametrize("status, error, again", [
    ("submitted", None, False),
    ("error", reasons.SUBMIT_UNCONFIRMED, False),
    ("error", "Required question: GPA", True),
    ("excluded", reasons.HUMAN_VERIFICATION, True),
])
def test_only_a_job_that_may_have_been_sent_is_refused(rig, status, error, again):
    _scraped(rig.db, GH, "5338764007")
    rig.db.record_applied("5338764007", "acme", "", GH, "2026-12-01T00:00:00+00:00", status, None, error)
    reply = rig.apply(GH, force=True)          # --force is about the company, not this
    assert reply["result"] == ("submitted" if again else "already_applied")
    assert len(rig.calls) == int(again)


def test_the_same_link_twice_is_one_application(rig):
    assert rig.apply()["result"] == "submitted"
    assert rig.apply(LINK + "/apply?utm_source=x")["result"] == "already_applied"
    assert len(rig.calls) == 1


def test_the_same_link_twice_at_once_is_one_application(rig):
    async def both():
        job = {"job_id": "link-1", "company": "acme", "title": "", "location": "", "job_url": LINK}
        links._save(rig.db, job, LINK)
        rig.script = [_Proc({"status": "submitted"}, hold=lambda: asyncio.sleep(0.2))]
        asks = [links.LinkRequest(unseen=True), links.LinkRequest(unseen=True)]
        await asyncio.gather(*(links._run({**job, "link": a}, ApplierSettings(**rig.settings),
                                          "R", rig.db) for a in asks))
        return asks
    asks = asyncio.run(both())
    assert len(rig.calls) == 1
    assert sorted(a.already is not None for a in asks) == [False, True]


def test_a_sweep_does_not_apply_again_to_a_job_sent_by_link(rig):
    rig.apply(GH)
    _scraped(rig.db, GH, "5338764007")
    _sweep(rig, "5338764007", GH)
    assert len(rig.calls) == 1
    # One application, now under the real posting, and the link still finds it.
    (row,) = rig.db.load_applied()
    assert (row["job_id"], row["status"]) == ("5338764007", "submitted")
    assert rig.apply(GH)["result"] == "already_applied"


def test_a_sweep_still_applies_to_another_job_at_that_employer(rig):
    rig.apply(GH)
    other = "https://job-boards.greenhouse.io/acme/jobs/9999999999"
    _scraped(rig.db, other, "9999999999")
    assert _sweep(rig, "9999999999", other)["submitted"] == 1


# --- do not apply -------------------------------------------------------------------

def test_a_company_on_the_list_is_refused_by_its_link(rig):
    url = "https://careers.google.com/jobs/results/123456"
    assert rig.apply(url)["result"] == "do_not_apply"
    assert rig.calls == [] and rig.db.find_postings(["x"]) == []
    assert rig.apply(url, force=True)["result"] == "submitted"
    assert '"do_not_apply": []' in rig.calls[0].sent


def test_a_company_on_the_list_is_refused_by_its_page_and_leaves_no_record(rig):
    rig.script = [_Proc({"status": "error", "error": reasons.DO_NOT_APPLY, "company": "Google"})]
    reply = rig.apply("https://www.linkedin.com/jobs/view/4123456789")
    assert (reply["result"], reply["company"]) == ("do_not_apply", "Google")
    assert rig.db.load_applied() == []


# --- endings ------------------------------------------------------------------------

def test_a_stopped_form_says_what_it_needs(rig):
    rig.script = [_Proc({"status": "error", "error": "Required question: GPA"})]
    reply = rig.apply()
    assert (reply["result"], reply["reason"], reply["retryable"]) == (
        "needs_attention", "Required question: GPA", False)


def test_a_session_that_never_started_can_be_sent_again(rig):
    rig.script = [OSError("no claude")]
    reply = rig.apply()
    assert (reply["result"], reply["retryable"]) == ("failed", True)
    assert "no claude" in reply["reason"] and rig.db.load_applied() == []
    assert rig.apply()["result"] == "submitted"


def test_a_failed_try_puts_an_earlier_outcome_back(rig):
    _scraped(rig.db, GH, "5338764007")
    rig.db.record_applied("5338764007", "acme", "", GH, "2026-12-01T00:00:00+00:00", "error",
                          "old.png", "Required question: GPA")
    rig.script = [_Proc(rc=1)]
    assert rig.apply(GH)["retryable"] is True
    row = rig.row("5338764007")
    assert (row["error"], row["screenshot"]) == ("Required question: GPA", "old.png")


def test_a_session_that_died_after_a_click_is_not_sent_again(rig):
    rig.script = [_Proc(rc=1, tools=[CLICK])]
    reply = rig.apply()
    assert (reply["result"], reply["retryable"]) == ("needs_attention", False)
    assert reply["reason"] == reasons.SUBMIT_UNCONFIRMED
    assert rig.apply()["result"] == "already_applied"


def test_a_killed_session_leaves_a_record(rig):
    seen = []

    async def look():
        seen.extend(rig.db.load_applied())
    rig.script = [_Proc({"status": "submitted"}, hold=look)]
    rig.apply()
    assert [r["error"] for r in seen] == [reasons.SUBMIT_UNCONFIRMED]


def test_an_install_that_is_not_set_up_says_so(rig):
    rig.settings["first_name"] = ""
    reply = rig.apply()
    assert reply["result"] == "failed" and "/hireshire:setup" in reply["reason"]


def test_an_unreadable_category_resume_applies_to_nothing(rig, monkeypatch):
    rig.settings["resume_profiles"] = [{"name": "AI", "titles": ["ai"], "resume_path": "gone.pdf"}]
    monkeypatch.setattr(worker, "extract_resume_text",
                        lambda p: (_ for _ in ()).throw(OSError("missing")))
    reply = rig.apply()
    assert reply["result"] == "failed" and "resume for AI" in reply["reason"]
    assert rig.calls == []


# --- the command other programs call ------------------------------------------------

@pytest.mark.parametrize("result, code", [("submitted", 0), ("needs_attention", 0),
                                          ("already_applied", 0), ("do_not_apply", 0), ("failed", 1)])
def test_the_last_line_is_one_ascii_json_object(monkeypatch, capsys, result, code):
    asked = []
    monkeypatch.setattr(links, "apply_link", lambda url, force: asked.append((url, force)) or {
        "result": result, "session_id": 3, "reason": "Déjà — vu"})
    monkeypatch.setattr(jobs_cli, "_rebuild_reports", lambda: print("noise") or {})
    assert jobs_cli.main(["apply-link", "--url", LINK]) == code
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.isascii() and json.loads(last)["result"] == result
    assert asked == [(LINK, False)]


def test_a_database_that_will_not_open_still_answers(rig, monkeypatch):
    monkeypatch.setattr(links, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("locked")))
    assert links.apply_link(LINK)["reason"] == "locked"


def test_claude_code_always_asks_before_applying_to_a_link():
    assert "apply-link" not in approve._SUBCOMMANDS["scripts/jobs_cli.py"]


def test_a_session_start_records_where_the_plugin_is_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "DATA", tmp_path / "data")
    monkeypatch.setattr(bootstrap, "rescue_stranded_data", lambda: None)
    monkeypatch.setattr(bootstrap, "is_current", lambda: True)
    assert bootstrap.check() == 0
    assert (tmp_path / "data" / "install_root.txt").read_text(encoding="utf-8") == str(bootstrap.ROOT)


def test_a_link_skipped_for_its_location_is_not_left_looking_sent(rig):
    rig.script = [_Proc({"status": "skipped_location", "location": "London"})]
    reply = rig.apply()
    assert reply["result"] == "needs_attention" and reply["reason"]
    assert rig.db.load_applied() == []


def test_a_waiting_link_gets_its_turn_between_a_sweeps_jobs(rig, monkeypatch):
    """The pause between applications used to be taken while holding the lock."""
    held = []

    async def nap(_s, real=asyncio.sleep):
        held.append(lock.locked)
        await real(0)

    class lock:
        locked = False

        async def __aenter__(self):
            lock.locked = True

        async def __aexit__(self, *_):
            lock.locked = False

    monkeypatch.setattr(worker, "browser_lock", lock)
    monkeypatch.setattr(worker.asyncio, "sleep", nap)
    rig.settings["inter_job_delay_s"] = 10

    async def go():
        q: asyncio.Queue = asyncio.Queue()
        for n in ("11111", "22222"):
            url = f"https://acme.com/jobs/{n}"
            _scraped(rig.db, url, n)
            q.put_nowait({"job_id": n, "company": "acme", "title": "x", "job_url": url})
        q.put_nowait(None)
        await worker.run_apply_worker(q, ApplierSettings(**rig.settings), "R", db=rig.db,
                                      run_dir=worker.paths.DATA.parent / "run", include_backlog=False)
    asyncio.run(go())
    assert len(rig.calls) == 2 and held == [False]
