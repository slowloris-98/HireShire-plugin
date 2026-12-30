from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Literal, Optional, get_args
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hireshire import oracle_tenants, paths
from hireshire.applier import limits
from hireshire.direct import tenants
from hireshire.direct.portal_locations import BY_NAME

logger = logging.getLogger(__name__)

# Self-identification answers. "" is never-asked; `config_writer` offers the rest.
Gender = Literal["", "male", "female", "non_binary", "decline"]
RaceEthnicity = Literal[
    "", "american_indian_alaska_native", "asian", "black", "hispanic_latino",
    "native_hawaiian_pacific_islander", "white", "two_or_more", "decline",
]
Disability = Literal["", "yes", "no", "decline"]
VeteranStatus = Literal["", "protected_veteran", "not_protected_veteran", "decline"]

# Which CLI drives the apply browser. Deliberately NOT `config_writer.PROVIDERS`, the
# scoring list: applying needs a CLI that can drive the Playwright MCP browser, and an
# API-key provider has no browser to drive. Empty means `claude_code`, exactly as an
# empty `matcher.provider` does.
APPLY_PROVIDERS = ("claude_code", "codex")

#: Reasoning levels the apply session accepts, the same set the judge takes.
APPLY_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def answer_options(kind: Any) -> list[str]:
    """The values a self-identification field accepts, never-asked included."""
    return list(get_args(kind))


def known_countries(v: dict[str, str]) -> dict[str, str]:
    """Refuse a country `infer_country` never answers with: a typo would never match and
    that country's jobs would quietly go out with the wrong resume."""
    unknown = sorted(set(v) - set(BY_NAME))
    if unknown:
        raise ValueError(
            f"unknown country {', '.join(unknown)}; use one of {', '.join(BY_NAME)}"
        )
    return v


class Education(BaseModel):
    """One degree, read off the resume at setup and confirmed by the user.

    `graduation` is month precision, `YYYY-MM`, because that is what forms ask for;
    a date in the future means the degree is still expected.
    """
    school: str
    degree: str
    field: str = ""
    graduation: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class ResumeProfile(BaseModel):
    """One kind of job and the resume it gets. `titles` match a job's title the way the
    title filter does: whole words, case-insensitive."""
    name: str = Field(min_length=1)
    titles: list[str] = Field(min_length=1)
    resume_path: str = Field(min_length=1)
    by_country: dict[str, str] = {}

    @field_validator("by_country")
    @classmethod
    def _known_countries(cls, v: dict[str, str]) -> dict[str, str]:
        return known_countries(v)


class ApplierSettings(BaseModel):
    # A rejected value is quoted in pydantic's message, which is logged and relayed by
    # setup, and this model holds passwords.
    model_config = ConfigDict(hide_input_in_errors=True)

    # The single gate. True means the applier fills and SUBMITS real applications
    # after each pipeline run, unattended. There is no rehearsal mode: `dry_run` was
    # removed because a permanent rehearsal is indistinguishable from a broken
    # applier, which is what it turned out to be in practice.
    enable_applier: bool = False
    matches_dir: str = "matches"
    runs_dir: str = "scraped"
    db_path: str = "hireshire.db"
    resume_path: str = ""  # the user's own resume PDF; set by /hireshire:setup
    # Country name -> the resume uploaded for a job in that country alone; every other
    # job gets `resume_path`. Uploads only: matching always reads `matcher.resume_path`.
    resume_by_country: dict[str, str] = {}
    # A resume per kind of job, tried in order; a title no profile matches gets the two
    # settings above. Empty means one kind of resume, the default.
    resume_profiles: list[ResumeProfile] = []
    inter_job_delay_s: float = 10.0
    # One application's browser session is abandoned after this long. Recorded as an
    # error rather than retried: by then the form may already have been submitted.
    apply_timeout_s: float = 900.0
    # Each sweep also applies to jobs shortlisted this recently that have no
    # `applied` row — how a session that failed to launch gets retried, since the
    # matcher never streams a judged job twice.
    backlog_hours: int = 72

    # At most `max_per_company` submitted applications to one company (board_token)
    # per `company_window_hours`; 0 turns the cap off. A job over the cap is held, not
    # retired: it stays shortlisted and the backlog retries it every sweep until a
    # slot frees. See `hireshire/applier/limits.py`.
    max_per_company: int = Field(default=limits.DEFAULT_MAX_PER_COMPANY, ge=0)
    company_window_hours: int = Field(default=limits.DEFAULT_WINDOW_H, ge=0)

    # Companies whose application forms sit behind an account login, so the
    # applier cannot complete them. Matched case-insensitively against a job's
    # board_token. Their tuned resumes are still generated for manual use.
    # `load_applier_config` always adds every direct portal: the user's copy of
    # `applier.yaml` survives updates and never receives a shipped default, so this
    # list only ever needs the user's own additions.
    exclude_companies: list[str] = []

    # Let the Claude session read emailed codes through the user's Gmail connector and sign
    # in to portals. Off: nothing about the session changes. `codex` ignores it.
    read_email_codes: bool = False
    # Site -> password, typed into applier.yaml by the user and never asked for or printed
    # by setup, so it is not in `config_writer`. An empty one means "already signed in".
    # Use `password_for`, never this directly: a session gets its own site's, by name only.
    portal_passwords: dict[str, str] = Field(default={}, repr=False)

    @field_validator("portal_passwords", mode="before")
    @classmethod
    def _text_passwords(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v or {}
        if any(not isinstance(p, (str, type(None))) for p in v.values()):
            # `0123` is read as the number 83, so it cannot be put back.
            raise ValueError("put every password in portal_passwords in quotes")
        return {str(site).strip().lower(): p or "" for site, p in v.items()}

    @property
    def signs_in(self) -> bool:
        return self.read_email_codes and self.provider in ("", "claude_code")

    def password_for(self, url: str) -> tuple[str, str] | None:
        """`(site, password)` for the longest saved site this link belongs to."""
        host = (urlsplit(url).hostname or "").lower()
        sites = [s for s in self.portal_passwords if host == s or host.endswith("." + s)]
        site = max(sites, key=len, default=None)
        return (site, self.portal_passwords[site]) if site else None

    # DERIVED, never user-set: copied from `scraper.location_filter` by
    # `load_applier_config`, and `applier.yaml` must not carry it. The apply session
    # re-checks the location because the scraper matched board metadata
    # (`job.location.name` plus `offices`) while the posting page may render something
    # shorter — `Arlington, VA, United States` scraped, `Arlington, VA` on the page.
    # There is one list so the two gates cannot disagree about what the user accepts.
    # Empty means no check at all, the same as the scraper.
    location_filter: list[str] = []

    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""
    # Read off the resume at setup and confirmed by the user; empty when it has none.
    linkedin_url: str = ""
    github_url: str = ""
    portfolio_url: str = ""  # personal site or portfolio, not GitHub
    # A string, never an int: `02139` keeps its zero and non-US codes fit. Asked at
    # setup; empty means never asked.
    postal_code: str = ""
    # One free-text line, asked beside postal_code at setup; empty means skipped.
    street_address: str = ""
    # Every degree with its graduation month, confirmed by the user at setup. The
    # session may state these dates; it may never invent one. Empty means never asked.
    education: list[Education] = []

    # Screening answers the resume cannot give, asked once at setup. None means the
    # user was never asked — an install predating these — and `apply_one.md` falls
    # back to its old defaults for authorization and sponsorship.
    work_authorized: Optional[bool] = None
    requires_sponsorship: Optional[bool] = None
    willing_to_relocate: Optional[bool] = None

    # Voluntary self-identification (the US EEO section), asked at setup and never
    # inferred from the name or the resume. "" means never asked, and the session then
    # declines — the same answer it gave before these existed.
    gender: Gender = ""
    race_ethnicity: RaceEthnicity = ""
    disability: Disability = ""
    veteran_status: VeteranStatus = ""

    @field_validator("resume_by_country")
    @classmethod
    def _known_countries(cls, v: dict[str, str]) -> dict[str, str]:
        return known_countries(v)

    @field_validator("disability", mode="before")
    @classmethod
    def _bare_yes_no(cls, v: Any) -> Any:
        # 0.15.0's writer emitted a bare `disability: no`, which PyYAML (YAML 1.1)
        # reads as False; the file then failed to load and auto-apply went off for the
        # whole sweep. Read the bool back as the word it was written as.
        if isinstance(v, bool):
            return "yes" if v else "no"
        return v

    # Question or fact -> the user's own answer, for what a resume cannot settle: target
    # pay per country, start date, non-compete, GPA. Asked once at setup, each skippable.
    standing_answers: dict[str, str] = {}

    generate_cover_letter: bool = True

    # Which CLI drives the browser for each application. Empty means `claude_code`, so
    # an install predating this keeps the session it already had. There is NO runtime
    # failover between the two, mirroring `matcher.make_backend`: a provider that
    # cannot be built blocks the applier for the sweep, which leaves every job
    # shortlisted for the backlog — a deferral, never a verdict about the job.
    provider: str = ""
    # No default, the same rule as `matcher.model`: setup pins one from
    # `setup_cli.py codex-check`, and `codex` with an empty model raises rather than
    # guessing. The `claude_code` session passes it only with `read_email_codes` on.
    model: str = ""
    effort: str = "low"

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, v: str) -> str:
        # Unset must mean claude_code while a TYPO must fail loudly — the two cannot be
        # allowed to collapse into each other. A rejected value fails `ApplierSettings`,
        # which `run_apply_worker` turns into the blocked deferral above; falling back
        # instead would silently apply on a CLI the user did not choose.
        if v and v not in APPLY_PROVIDERS:
            raise ValueError(
                f"provider must be one of {', '.join(APPLY_PROVIDERS)} (or empty)"
            )
        return v

    @field_validator("effort")
    @classmethod
    def _known_effort(cls, v: str) -> str:
        if v not in APPLY_EFFORTS:
            raise ValueError(f"effort must be one of {', '.join(APPLY_EFFORTS)}")
        return v


class ApplierConfig(BaseModel):
    settings: ApplierSettings


def _scraper_location_filter() -> list[str]:
    """`scraper.location_filter`, read straight out of the user's YAML.

    Never raises: an applier that cannot find the list simply does not check the
    location, which is what an empty list means everywhere else. Same trade as
    `hireshire.reporting.data._matcher_settings`, and it reads the YAML directly
    rather than going through `config.load_config`, which would also parse the
    company slug lists the applier has no use for.

    A bare string becomes a one-item list and blanks are dropped, mirroring
    `config_writer._as_str_list` — setup writes this field through that path, but an
    install predating it may have a hand-edited value.
    """
    try:
        raw = yaml.safe_load(
            paths.config_file("scraper.yaml").read_text(encoding="utf-8")
        ) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.debug("Could not read scraper.yaml for the location filter: %s", exc)
        return []
    value: Any = (raw.get("settings") or {}).get("location_filter") or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


#: Portals with their own scraper module that are Eightfold underneath: an open form.
_EIGHTFOLD_PORTALS = {"appliedmaterials", "lumen", "qualcomm"}


def _direct_portals(settings: ApplierSettings) -> list[str]:
    """The shipped direct-portal names, read from ROOT so a release that adds one
    reaches every install. Every one of them sits behind an account login or a code.

    A session that signs in can do the Eightfold and Oracle ones, so they are left out
    then, and so is a login portal whose site has an entry in `portal_passwords`.

    Never raises: an unreadable list leaves `exclude_companies` as the user wrote it.
    Read whether or not the direct board is enabled — the backlog can still hold
    jobs from a sweep made while it was.
    """
    try:
        value = json.loads(
            (paths.SHIPPED_CONFIG / "direct_companies.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("Could not read direct_companies.json for the exclusions: %s", exc)
        value = []
    portals = [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else []
    if settings.signs_in:
        labels = [part for site in settings.portal_passwords for part in site.split(".")]
        return [p for p in portals if p.lower() not in _EIGHTFOLD_PORTALS
                and not any(label.startswith(p.lower()) for label in labels)]
    # The data-file Eightfold tenants are direct portals too, excluded the same way
    # as the four tenants that have modules. The Oracle Recruiting Cloud employers are
    # excluded too: guest apply there asks for an emailed code, which would end every
    # session in Needs Attention anyway. Each file is read on its own, so one
    # unreadable file does not drop the others' names.
    return portals + tenants.tokens() + oracle_tenants.tokens()


def _with_direct_portals(settings: ApplierSettings) -> list[str]:
    """The user's own exclusions in order, then every direct portal not already named in
    any case. The user's always hold: nothing above can lift one of them."""
    companies = settings.exclude_companies
    merged = list(companies)
    seen = {c.strip().lower() for c in companies}
    for portal in _direct_portals(settings):
        if portal.lower() not in seen:
            seen.add(portal.lower())
            merged.append(portal)
    return merged


def load_applier_config(path: str | Path | None = None, *,
                        direct_portals: bool = True) -> ApplierConfig:
    """The user's applier settings. `direct_portals=False` leaves `exclude_companies` as
    the user wrote it, for a job they sent themselves."""
    path = Path(path) if path is not None else paths.config_file("applier.yaml")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.MarkedYAMLError as exc:
        # The parser's own message quotes the line, which may be a password.
        line = exc.problem_mark.line + 1 if exc.problem_mark else "?"
        raise ValueError(f"{path.name} line {line} is not valid YAML") from None
    settings = ApplierSettings(**raw.get("settings", {}))
    # Overwritten, not defaulted: whatever `applier.yaml` happens to carry loses to
    # the live scraper setting, because there is only one list and the scraper owns it.
    settings.location_filter = _scraper_location_filter()
    # Unioned, not defaulted: a shipped default never reaches a user's existing copy,
    # which is how an install predating `amazon` kept driving Amazon's login wall.
    if direct_portals:
        settings.exclude_companies = _with_direct_portals(settings)
    return ApplierConfig(settings=settings)
