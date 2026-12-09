"""The master resume: every entry and bullet the user has, structured once by setup.

Bullets are the user's own words and are never rewritten — the tuner picks them by
id and the renderer copies their text. `**bold**` spans are the only markup.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, model_validator


class Link(BaseModel):
    text: str
    url: str = ""


class Bullet(BaseModel):
    id: str
    text: str


class Entry(BaseModel):
    id: str
    kind: Literal["work", "project"]
    title: str
    org: str = ""
    location: str = ""
    dates: str = ""
    tech: str = ""
    link: str = ""
    bullets: list[Bullet]

    @model_validator(mode="after")
    def _unique_bullets(self) -> "Entry":
        ids = [b.id for b in self.bullets]
        if len(ids) != len(set(ids)):
            raise ValueError(f"entry {self.id!r} repeats a bullet id")
        return self


class SkillRow(BaseModel):
    label: str
    items: list[str]


class Education(BaseModel):
    degree: str
    school: str = ""
    location: str = ""
    dates: str = ""


class Master(BaseModel):
    name: str
    contact: list[Link] = []
    summary: str = ""
    entries: list[Entry]
    skills: list[SkillRow] = []
    education: list[Education] = []

    @model_validator(mode="after")
    def _unique_entries(self) -> "Master":
        ids = [e.id for e in self.entries]
        if len(ids) != len(set(ids)):
            raise ValueError("two entries share an id")
        return self

    def entry(self, entry_id: str) -> Entry | None:
        return next((e for e in self.entries if e.id == entry_id), None)

    def to_text(self) -> str:
        """Plain text of everything, for the judge and the skills evidence check."""
        lines = [self.name, " | ".join(c.text for c in self.contact), self.summary]
        for e in self.entries:
            lines.append(" — ".join(x for x in (e.title, e.org, e.location, e.dates) if x))
            if e.tech:
                lines.append(f"Tech: {e.tech}")
            lines += [f"- {b.text.replace('**', '')}" for b in e.bullets]
        lines += [f"{r.label}: {', '.join(r.items)}" for r in self.skills]
        lines += [" — ".join(x for x in (d.degree, d.school, d.dates) if x) for d in self.education]
        return "\n".join(x for x in lines if x)


def load_master(path: str | Path) -> Master:
    return Master.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))
