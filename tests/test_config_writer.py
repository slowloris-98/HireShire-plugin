"""Config writer tests.

/hireshire:setup never shows the user a YAML file, so these files are only ever
edited programmatically — which makes two properties load-bearing: the comments
that explain each knob must survive, and a bad value must never reach disk.
"""
from __future__ import annotations

import pytest

from hireshire import config_writer as cw
from hireshire import paths


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Point the plugin data dir at tmp so nothing touches the real install."""
    monkeypatch.setattr(paths, "DATA", tmp_path)
    monkeypatch.setattr(paths, "USER_CONFIG", tmp_path / "config")
    monkeypatch.setattr(paths, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(paths, "LOGS_DIR", tmp_path / "logs")
    cw.install_user_config()
    return tmp_path


def test_install_copies_shipped_defaults_once(data_dir):
    matcher = data_dir / "config" / "matcher.yaml"
    assert matcher.exists()

    matcher.write_text("settings: {threshold: 1}\n", encoding="utf-8")
    cw.install_user_config()
    # A second install must not clobber the user's answers — the whole reason
    # config lives in the data dir rather than the install dir.
    assert "threshold: 1" in matcher.read_text(encoding="utf-8")


def test_write_preserves_comments_and_inline_annotations(data_dir):
    cw.write_config("matcher", {"threshold": 82})
    text = (data_dir / "config" / "matcher.yaml").read_text(encoding="utf-8")

    assert "threshold: 82" in text
    # The comment on the edited line, and the block comments elsewhere, survive.
    assert "# min relevance_score (0-100) to shortlist a job" in text
    assert "recall net" in text


def test_write_rejects_non_whitelisted_fields(data_dir):
    with pytest.raises(cw.ConfigError, match="Not editable"):
        cw.write_config("matcher", {"db_path": "/etc/passwd"})


def test_the_screening_answers_start_unasked_and_are_writable(data_dir):
    """Known issue A4: setup asks these so a form's authorization, sponsorship and
    relocation questions stop ending the application. Shipped empty, because an empty
    answer is how `apply_one.md` tells "never asked" from "no"."""
    before = cw.read_config("applier")
    for key in ("work_authorized", "requires_sponsorship", "willing_to_relocate"):
        assert before[key] is None

    cw.write_config("applier", {
        "work_authorized": True, "requires_sponsorship": False,
        "willing_to_relocate": False, "linkedin_url": "https://linkedin.com/in/ada",
        "portfolio_url": "https://ada.dev",
    })
    after = cw.read_config("applier")
    assert after["work_authorized"] is True
    assert after["requires_sponsorship"] is False
    assert after["linkedin_url"] == "https://linkedin.com/in/ada"

    with pytest.raises(cw.ConfigError):
        cw.write_config("applier", {"requires_sponsorship": "maybe"})


def test_self_identification_ships_unasked_and_rejects_unknown_answers(data_dir):
    """Empty is how `apply_one.md` knows to decline; a typo must never land on disk,
    since the session would then map an answer the user never gave."""
    keys = ("gender", "race_ethnicity", "disability", "veteran_status")
    before = cw.read_config("applier")
    for key in keys:
        assert before[key] == ""
    assert before["github_url"] == ""

    cw.write_config("applier", {
        "gender": "non_binary", "race_ethnicity": "two_or_more",
        "disability": "decline", "veteran_status": "protected_veteran",
        "github_url": "https://github.com/ada",
    })
    after = cw.read_config("applier")
    assert after["gender"] == "non_binary"
    assert after["race_ethnicity"] == "two_or_more"
    assert after["veteran_status"] == "protected_veteran"
    assert after["github_url"] == "https://github.com/ada"

    with pytest.raises(cw.ConfigError):
        cw.write_config("applier", {"gender": "maybe"})
    assert cw.read_config("applier")["gender"] == "non_binary"


def test_a_postal_code_round_trips_as_a_string(data_dir):
    """Bare, `02139` and `10001` are not strings to PyYAML, which is every reader."""
    import yaml
    for code in ("02139", "10001", "SW1A 1AA"):
        cw.write_config("applier", {"postal_code": code})
        text = (data_dir / "config" / "applier.yaml").read_text(encoding="utf-8")
        assert yaml.safe_load(text)["settings"]["postal_code"] == code
        assert cw.read_config("applier")["postal_code"] == code


def test_a_resume_per_country_round_trips_and_rejects_an_unknown_country(data_dir):
    """A misspelt country would never match a job, so it has to fail at setup."""
    assert cw.read_config("applier")["resume_by_country"] == {}
    resumes = {"India": "C:/cv/India: v2.pdf", "United States": "C:/cv/us.pdf"}
    cw.write_config("applier", {"resume_by_country": resumes})
    assert cw.read_config("applier")["resume_by_country"] == resumes

    with pytest.raises(cw.ConfigError, match="Indai"):
        cw.write_config("applier", {"resume_by_country": {"Indai": "C:/cv/x.pdf"}})
    assert cw.read_config("applier")["resume_by_country"] == resumes

    cw.write_config("applier", {"resume_by_country": {}})
    assert cw.read_config("applier")["resume_by_country"] == {}


def test_the_company_limit_ships_on_and_setup_can_change_it(data_dir):
    """Setup asks for the per-company cap; the shipped default is the recommended
    option, so an install that never answers is still capped."""
    import yaml
    before = cw.read_config("applier")
    assert (before["max_per_company"], before["company_window_hours"]) == (2, 72)

    cw.write_config("applier", {"max_per_company": 1, "company_window_hours": 168})
    text = (data_dir / "config" / "applier.yaml").read_text(encoding="utf-8")
    settings = yaml.safe_load(text)["settings"]
    assert (settings["max_per_company"], settings["company_window_hours"]) == (1, 168)
    assert "at most this many applications to one company" in text

    with pytest.raises(cw.ConfigError):
        cw.write_config("applier", {"max_per_company": -1})
    assert cw.read_config("applier")["max_per_company"] == 1


def test_education_ships_unasked_and_takes_only_a_month_precision_date(data_dir):
    """The applier states these dates on real applications, so a malformed one must
    never reach disk — the session would then have to guess the month."""
    import yaml
    from hireshire.applier.config import load_applier_config
    assert cw.read_config("applier")["education"] == []

    degree = {"school": "Georgia Tech", "degree": "M.S.",
              "field": "Computer Science", "graduation": "2026-12"}
    cw.write_config("applier", {"education": [degree]})
    path = data_dir / "config" / "applier.yaml"
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["settings"]["education"] == [degree]
    assert load_applier_config(path).settings.education[0].graduation == "2026-12"

    for bad in ("2024", "May 2024", "2024-13"):
        with pytest.raises(cw.ConfigError):
            cw.write_config("applier", {"education": [{**degree, "graduation": bad}]})
    assert cw.read_config("applier")["education"] == [degree]


def test_ambiguous_strings_inside_a_record_are_quoted():
    assert isinstance(cw._quote_ambiguous([{"field": "no"}])[0]["field"],
                      cw.DoubleQuotedScalarString)


def test_a_bare_string_is_accepted_for_a_list_field(data_dir):
    """Setup asks for locations in plain English, so "united states" is the natural
    answer — and pydantic can reject that but never clean it."""
    cw.write_config("scraper", {"location_filter": "united states"})
    assert cw.read_config("scraper")["location_filter"] == ["united states"]


def test_an_empty_string_clears_a_list_field(data_dir):
    cw.write_config("scraper", {"location_filter": "  "})
    assert cw.read_config("scraper")["location_filter"] == []


def test_a_location_containing_a_comma_stays_one_entry(data_dir):
    """Splitting on commas would quietly turn one real location into two that match
    nothing."""
    cw.write_config("scraper", {"location_filter": "San Francisco, CA"})
    assert cw.read_config("scraper")["location_filter"] == ["San Francisco, CA"]


def test_the_yaml_nesting_is_rejected_and_names_the_flat_key(data_dir):
    """`{"title_filter": {"exclude_keywords": [...]}}` is the shape the field's own
    name suggests, so the error has to point at the call that works."""
    with pytest.raises(cw.ConfigError, match="flat keys") as exc:
        cw.write_config("matcher", {"title_filter": {"exclude_keywords": ["intern"]}})
    assert "'exclude_keywords'" in str(exc.value)


def test_write_rejects_unknown_phase(data_dir):
    with pytest.raises(cw.ConfigError, match="Unknown config phase"):
        cw.write_config("tuner", {"anything": 1})


@pytest.mark.parametrize("phase,patch", [
    ("matcher", {"effort": "turbo"}),          # not one of low|medium|high|xhigh|max
    ("matcher", {"threshold": "very high"}),   # not an int
    ("matcher", {"threshold": 150}),           # outside 0-100
    ("funnel", {"encoder_threshold": 85}),     # the matcher's scale, not the cosine one
])
def test_invalid_values_never_reach_disk(data_dir, phase, patch):
    path = data_dir / "config" / "matcher.yaml"
    before = path.read_text(encoding="utf-8")

    with pytest.raises(cw.ConfigError):
        cw.write_config(phase, patch)

    assert path.read_text(encoding="utf-8") == before, "a rejected patch must not write"


def test_the_sweep_interval_is_writable(data_dir):
    """The monitor cannot read `${user_config.*}`, so this value in scraper.yaml is
    the only channel from the user's answer to the sweep interval. It was missing
    from the whitelist, so setup asked the question and threw the answer away."""
    cw.write_config("scraper", {"poll_interval_hours": 6})
    assert cw.read_config("scraper")["poll_interval_hours"] == 6

    with pytest.raises(cw.ConfigError):
        cw.write_config("scraper", {"poll_interval_hours": 0})  # a continuous sweep


def test_the_funnel_has_no_key_called_threshold(data_dir):
    """Both phases write matcher.yaml and both once had a `threshold`: 0-100 for the
    LLM, 0-1 for the cosine recall net. Writing 85 into the funnel validated cleanly
    and silently rejected every job in the sweep. Distinct names prevent it."""
    with pytest.raises(cw.ConfigError, match="Not editable"):
        cw.write_config("funnel", {"threshold": 85})

    cw.write_config("funnel", {"encoder_threshold": 0.3})
    assert cw.read_config("funnel")["encoder_threshold"] == 0.3


def test_skill_documents_only_real_config_keys():
    """The setup skill lists the flat keys in a table. A rename that misses it would
    leave the skill teaching a call that fails at runtime, in front of the user."""
    import re
    skill = (paths.ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
    table = re.search(r"\| phase \| keys \|.*?\n\n", skill, re.DOTALL)
    assert table, "the phase/keys table is gone — did the skill get rewritten?"

    for line in table.group(0).splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 2 or not cells[0].startswith("`"):
            continue
        phase = cells[0].strip("`")
        assert phase in cw.PHASE_SPECS, f"SKILL.md names unknown phase {phase!r}"
        for key in re.findall(r"`([^`]+)`", cells[1]):
            assert key in cw.PHASE_SPECS[phase].fields, (
                f"SKILL.md documents {key!r} for phase {phase!r}, which is not writable"
            )


def test_skill_never_names_a_dotted_field_that_cannot_be_written():
    """The table is not the only place the skill names fields.

    `scraper.poll_interval_hours` sat in step 8 for three releases while missing from
    the whitelist, so setup dutifully tried to write the user's answer, was rejected,
    and their sweep interval silently stayed at the default. Checking only the table
    missed it because the table was right.
    """
    import re
    skill = (paths.ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")

    # `matcher.yaml` and friends are filenames, not field references.
    extensions = {"yaml", "yml", "json", "py", "md", "sh", "txt", "csv"}

    for phase, key in re.findall(r"`(scraper|matcher|funnel|applier)\.(\w+)`", skill):
        if key in extensions:
            continue
        assert key in cw.PHASE_SPECS[phase].fields, (
            f"SKILL.md tells setup to write {phase}.{key}, which write_config rejects"
        )


def test_funnel_and_matcher_share_one_file(data_dir):
    """Both phases edit matcher.yaml; writing one must not drop the other's keys."""
    cw.write_config("matcher", {"threshold": 90})
    cw.write_config("funnel", {"top_k": 42})

    assert cw.read_config("matcher")["threshold"] == 90
    assert cw.read_config("funnel")["top_k"] == 42


def test_setup_can_write_the_generated_search_profile_and_keywords(data_dir):
    """The three artifacts setup derives from the resume all land in one file."""
    cw.write_config("matcher", {
        "include_keywords": ["designer", "brand"],
        "exclude_keywords": ["intern"],
        "search_profile_path": "profile.md",
    })
    cw.write_config("funnel", {"targets": ["product designer", "brand strategist"]})

    matcher = cw.read_config("matcher")
    assert matcher["include_keywords"] == ["designer", "brand"]
    assert matcher["search_profile_path"] == "profile.md"
    assert cw.read_config("funnel")["targets"] == ["product designer", "brand strategist"]


def test_shipped_defaults_carry_no_personal_or_role_specific_data():
    """A user hunting non-technical roles must not inherit someone else's field,
    and no real contact details may ship in the package."""
    matcher = (paths.SHIPPED_CONFIG / "matcher.yaml").read_text(encoding="utf-8")
    applier = (paths.SHIPPED_CONFIG / "applier.yaml").read_text(encoding="utf-8")
    scraper_yaml = (paths.SHIPPED_CONFIG / "scraper.yaml").read_text(encoding="utf-8")

    for leaked in ("Udayan", "udayan", "6693406033", "@gmail.com"):
        assert leaked not in matcher and leaked not in applier
        assert leaked not in scraper_yaml

    import yaml
    m = yaml.safe_load(matcher)
    assert m["title_filter"]["include_keywords"] == []
    assert m["title_filter"]["exclude_keywords"] == []
    assert m["funnel"]["encoder"]["targets"] == []

    a = yaml.safe_load(applier)
    # The applier's one gate ships in the safe position. There is no second gate:
    # `dry_run` was removed, so `enable_applier` alone decides whether real
    # applications are submitted.
    assert a["settings"]["enable_applier"] is False
    assert "dry_run" not in a["settings"]
    assert a["settings"]["email"] == ""

    # workspace_dir is the first setting whose natural value is an absolute path on
    # the packager's own machine, so it is the likeliest thing to ship by accident.
    s = yaml.safe_load(scraper_yaml)
    assert s["settings"]["workspace_dir"] == ""


def test_a_yes_no_answer_survives_the_engines_own_reader(data_dir):
    """ruamel writes YAML 1.2, where `no` is a string, so it emitted `disability: no`
    bare — and every engine reader is PyYAML (YAML 1.1), which reads that as False.
    The applier settings then failed to load and auto-apply went off for the sweep.
    Read back through `load_applier_config`, the reader that failed, not `read_config`."""
    from hireshire.applier.config import load_applier_config

    cw.write_config("applier", {"disability": "no"})
    path = data_dir / "config" / "applier.yaml"
    assert 'disability: "no"' in path.read_text(encoding="utf-8")
    assert load_applier_config(path).settings.disability == "no"


@pytest.mark.parametrize("word", ["yes", "no", "on", "off", "null", "1.0", "~"])
def test_strings_yaml_1_1_would_retype_are_quoted(data_dir, word):
    """Not only the disability answer: a title keyword `on` or `off` would be
    retyped the same way, so the writer asks PyYAML about every string it writes."""
    import yaml

    cw.write_config("matcher", {"exclude_keywords": [word, "senior"]})
    raw = yaml.safe_load((data_dir / "config" / "matcher.yaml").read_text(encoding="utf-8"))
    assert raw["title_filter"]["exclude_keywords"] == [word, "senior"]


def test_ordinary_strings_are_not_quoted():
    """Only what PyYAML would retype gets forced quotes, so an ordinary answer keeps
    whatever style the line already had and a one-key edit stays a one-line diff."""
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString

    for plain in ("female", "https://github.com/ada", "united states", ""):
        assert not isinstance(cw._quote_ambiguous(plain), DoubleQuotedScalarString)
    assert isinstance(cw._quote_ambiguous("no"), DoubleQuotedScalarString)
    assert [type(v) for v in cw._quote_ambiguous(["on", "senior"])] == [
        DoubleQuotedScalarString, str]


def test_the_applier_provider_offers_only_the_clis_that_can_drive_a_browser(data_dir):
    """Applying needs a CLI that can drive the Playwright browser, so the applier's
    enum is deliberately shorter than the matcher's — an API-key provider has no
    browser to drive, and writing one would leave the applier unbuildable every sweep.
    """
    cw.write_config("applier", {"provider": "codex", "model": "gpt-5.6-terra",
                                "effort": "low"})
    text = (data_dir / "config" / "applier.yaml").read_text(encoding="utf-8")
    # Quoted, because the shipped value is `""` and ruamel keeps the style it found.
    assert cw.read_config("applier")["provider"] == "codex"
    assert cw.read_config("applier")["model"] == "gpt-5.6-terra"
    assert "Codex model, pinned at setup" in text, "the explaining comment was lost"

    with pytest.raises(ValueError):
        cw.write_config("applier", {"provider": "openai"})
    # Still fine for the judge, which does not need a browser.
    cw.write_config("matcher", {"provider": "openai"})


def test_the_applier_ships_with_no_provider_pinned(data_dir):
    """Empty means claude_code. It has to be a real pydantic default rather than a
    shipped value, because a user's applier.yaml lives in DATA and never receives a
    shipped default — the same lesson as `exclude_companies` and `amazon`."""
    from hireshire.applier.config import load_applier_config

    settings = load_applier_config(data_dir / "config" / "applier.yaml").settings
    assert settings.provider == "" and settings.model == ""
    assert settings.effort == "low"
