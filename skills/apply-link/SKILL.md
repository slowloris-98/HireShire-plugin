---
name: apply-link
description: Apply to one job the user gives a link to, on any site, by opening a browser and submitting a real application. Only when the user asks to apply to that link.
---

# Apply to a job link

Takes one link, picks the resume, fills in the form and **submits a real application**.
There is no preview, so run it only when the user has asked to apply to this link. If
they only shared a link, or asked what you think of the job, do not run it.

## Step 1 — start it

One link per run. Put the link in single quotes, exactly as the user gave it. If it
contains a single quote or does not start with `http://` or `https://`, ask for the
right link instead.

Run this as a **background** task, because one application can take 15 minutes or more,
and longer when a sweep is in the middle of another one:

```bash
sh "${CLAUDE_PLUGIN_ROOT}/scripts/hireshire.sh" scripts/jobs_cli.py apply-link --url '<link>'
```

Tell the user it has started and that a browser window will open. For several links,
start the next one when the last has finished.

## Step 2 — report

The last line it prints is one JSON object. Go by its `result`:

| `result` | Tell the user |
| --- | --- |
| `submitted` | It was submitted: the title, the company, which resume, and the screenshot path |
| `needs_attention` | It stopped, with the `reason` word for word, and the link to finish it by hand |
| `already_applied` | It was not sent again, with the `reason` |
| `do_not_apply` | The company is on their do-not-apply list, and nothing was filled in |
| `failed` | It did not run, with the `reason`. When `retryable` is true it is safe to try again |

If there is no JSON line, say that it ended without an answer and show its last lines. Do
not run it again until the user has checked whether the application went through.

Show the `answers` it gave only if the user asks for them.

**Do-not-apply companies.** The same command with `--force` at the end applies anyway. Add
it only when the user says so after hearing that the company is on their list.
