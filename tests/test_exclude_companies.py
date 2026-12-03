"""`scraper.exclude_companies`: companies dropped before any request is made."""
import json

import pytest

from hireshire import config as config_mod
from hireshire import paths


@pytest.fixture
def shipped(tmp_path, monkeypatch):
    (tmp_path / "greenhouse_companies.json").write_text(
        json.dumps(["spacex", "stripe"]), encoding="utf-8")
    (tmp_path / "workday_companies.json").write_text(
        json.dumps(["acme|wd5|site", "globex|wd1|jobs"]), encoding="utf-8")
    monkeypatch.setattr(paths, "SHIPPED_CONFIG", tmp_path)
    return tmp_path


def _load(tmp_path, extra=""):
    yaml_path = tmp_path / "scraper.yaml"
    yaml_path.write_text(
        "settings:\n  enabled_platforms: [greenhouse, workday]\n" + extra, encoding="utf-8")
    return config_mod.load_config(yaml_path)


def test_excluded_companies_are_never_loaded(shipped):
    cfg = _load(shipped, "  exclude_companies: [' SpaceX ', acme]\n")
    assert [c.greenhouse_token for c in cfg.greenhouse_companies] == ["stripe"]
    assert [c.workday_token for c in cfg.workday_companies] == ["globex|wd1|jobs"]


def test_no_key_excludes_nothing(shipped):
    cfg = _load(shipped)
    assert len(cfg.companies) == 4
