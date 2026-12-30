# Applying to a link from another program

HireShire can apply to one job from nothing but its link. In Claude Code that is
`/hireshire:apply-link <link>`. This page is for any other program on the same computer,
such as a chat bot's helper.

**It submits a real application, with no confirmation step.** Whoever can send a link to
your program can apply to jobs in the user's name, so check who is asking first.

## Calling it

1. Read the install folder from `~/.claude/plugins/data/hireshire-hireshire/install_root.txt`.
   Read it every time, because the folder changes with each update. The file appears the
   first time Claude Code starts after updating to 0.48.0.
2. Run this with Python 3.10 or later, passing the link as **one argument** and never
   through a shell:

   ```
   python <install_root>/scripts/run_engine.py scripts/jobs_cli.py apply-link --url <link>
   ```

```python
import json, subprocess, sys
from pathlib import Path

data = Path.home() / ".claude/plugins/data/hireshire-hireshire"
root = (data / "install_root.txt").read_text(encoding="utf-8").strip()
done = subprocess.run(
    [sys.executable, f"{root}/scripts/run_engine.py", "scripts/jobs_cli.py",
     "apply-link", "--url", link],
    stdout=subprocess.PIPE, text=True, encoding="utf-8")
lines = done.stdout.strip().splitlines()
reply = json.loads(lines[-1]) if lines else None
```

- Only `http` and `https` links are accepted. The link can be to any site.
- `--force` applies even when the company is on the user's do-not-apply list. It never
  applies twice to the same job.
- Progress is written to stderr.

## The reply

The **last line of stdout** is one JSON object, in ASCII. The same keys are always there.

| Key | Meaning |
|---|---|
| `result` | One of the five values below |
| `retryable` | `true` only when nothing can have been submitted, so sending it again is safe |
| `reason` | One line for the user, or `null` |
| `title`, `company`, `location` | The job, as far as it is known |
| `resume` | Which resume was sent, such as `AI Engineer / India`. `main` is the user's main one |
| `screenshot` | A file on this computer showing the filled form, or `null` |
| `session_id` | The row in HireShire's `apply_sessions` table, or `null` when no browser opened |
| `url` | The link that was sent |
| `answers` | What was typed: `[{"question": "…", "answer": "…"}]`. It includes personal details such as the phone number |

| `result` | Meaning | Exit code |
|---|---|---:|
| `submitted` | The site confirmed the application | 0 |
| `needs_attention` | The user has to finish it, or check whether it went through | 0 |
| `already_applied` | It was sent before, or may have been. Nothing was opened | 0 |
| `do_not_apply` | The company is on the user's list. Nothing was filled in | 0 |
| `failed` | It did not run | 1 |

**No JSON line** means the command was killed or HireShire could not start. Do not send
the link again on your own: show the user stderr and let them decide.

## What to plan for

- **Time:** allow at least 15 minutes, and longer when a sweep is running. Applications go
  one at a time on a computer, so a second link waits for the first.
- **Do not kill it to save time.** A stopped run is recorded as `Submit not confirmed —
  check before reapplying`, because the form may already have been sent.
- **The computer** has to be awake and signed in, since a real browser window opens. The
  same user must be signed in to Claude Code.
- **Screenshots** are local files, so a remote caller has to send the file itself.
- **After an update** the first call may install new dependencies, which takes a few minutes.
- **Saved passwords** are matched to the link that was sent. If a company page forwards to
  a sign-in portal on another site, send the portal's own link.
