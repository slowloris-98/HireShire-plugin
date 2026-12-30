"""What one apply session did, small enough to keep for every application.

A raw session is ~630 KB, almost all of it page snapshots. What a quality check or a
"what did it tell them?" question needs is the few KB the agent *wrote*: each browser
action with the exact text it entered, the errors it hit, and its own messages. Page
snapshots, email contents, the standing prompt and the model's private reasoning are
dropped, and any saved portal password is replaced before the text goes anywhere.

Pure functions over the CLIs' own event streams, so nothing here costs a model call.
They read partial streams too: a timed-out session is the one whose trace matters most.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Iterator

#: The model answering in the outcome schema. The row's own columns hold that.
_OUTCOME_TOOL = "StructuredOutput"
_ERROR_CHARS = 300

#: What a session types in place of a portal password. The browser server reads the real
#: one from a file and enters it (`--secrets`), so the model never holds it.
SECRET_NAME = "PORTAL_PASSWORD"


def _events(stdout: bytes) -> Iterator[dict]:
    for line in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _text(content: Any) -> str:
    """A tool result's text, whether it is a string or a list of content blocks."""
    if isinstance(content, list):
        content = " ".join(b.get("text") or "" for b in content if isinstance(b, dict))
    return " ".join(str(content or "").split())[:_ERROR_CHARS]


def claude(stdout: bytes) -> dict:
    """The trace of a `claude -p --output-format stream-json` run."""
    out: dict = {"model": None, "tokens_in": None, "tokens_out": None, "cost_usd": None,
                 "steps": []}
    steps = out["steps"]
    for event in _events(stdout):
        kind = event.get("type")
        if kind == "system" and event.get("model"):
            out["model"] = event["model"]
        elif kind == "result":
            usage = event.get("usage") or {}
            out["tokens_in"] = sum(usage.get(k) or 0 for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            out["tokens_out"] = usage.get("output_tokens")
            out["cost_usd"] = event.get("total_cost_usd")
        elif kind in ("assistant", "user"):
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and kind == "assistant":
                    if (block.get("text") or "").strip():
                        steps.append({"say": block["text"].strip()})
                elif block.get("type") == "tool_use" and block.get("name") != _OUTCOME_TOOL:
                    steps.append({"tool": (block.get("name") or "").rsplit("__", 1)[-1],
                                  "input": block.get("input") or {}})
                elif block.get("type") == "tool_result" and block.get("is_error"):
                    steps.append({"error": _text(block.get("content"))})
    return out


def codex(stdout: bytes, model: str = "") -> dict:
    """The trace of a `codex exec --json` run. Its stream carries no cost or model."""
    out: dict = {"model": model or None, "tokens_in": None, "tokens_out": None,
                 "cost_usd": None, "steps": []}
    steps = out["steps"]
    for event in _events(stdout):
        if event.get("type") == "turn.completed":
            usage = event.get("usage") or {}
            out["tokens_in"] = usage.get("input_tokens")
            out["tokens_out"] = usage.get("output_tokens")
        item = event.get("item")
        if event.get("type") != "item.completed" or not isinstance(item, dict):
            continue
        if item.get("type") == "agent_message":
            steps.append({"say": item.get("text") or ""})
        elif item.get("type") == "mcp_tool_call":
            steps.append({"tool": item.get("tool") or "", "input": item.get("arguments") or {}})
            if item.get("error"):
                err = item["error"]
                steps.append({"error": _text(err.get("message") if isinstance(err, dict) else err)})
    return out


def redact(value: Any, secrets: Iterable[str]) -> Any:
    """`value` with every occurrence of a secret replaced, however deeply nested."""
    secrets = [s for s in secrets if s]
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[password]")
        return value
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: redact(v, secrets) for k, v in value.items()}
    return value


def answers(steps: Iterable[dict]) -> list[dict]:
    """The text entered into the form, as `{question, answer}`. A field typed twice
    keeps its last text, which is what was submitted."""
    found: dict[str, str] = {}
    for step in steps:
        args = step.get("input") or {}
        if step.get("tool") == "browser_type":
            fields = [(args.get("element") or args.get("ref") or args.get("target"), args.get("text"))]
        elif step.get("tool") == "browser_fill_form":
            fields = [(f.get("name"), f.get("value")) for f in args.get("fields") or []
                      if isinstance(f, dict)]
        else:
            continue
        for question, answer in fields:
            if answer == SECRET_NAME:
                continue
            found[str(question or "?")] = str(answer if answer is not None else "")
    return [{"question": q, "answer": a} for q, a in found.items()]
