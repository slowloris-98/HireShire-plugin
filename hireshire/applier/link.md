## A job sent by link

The applicant sent this link themselves and nobody has read the posting yet, so the title,
the company and the resume are yours to settle. Where this section disagrees with the
steps above, this section wins.

- **Reach the employer's own form.** When the page only describes the job, or is a job
  board's copy of it, follow its apply link to the employer's site. That is not a redirect
  away from the posting. When the page lists several jobs or none, the outcome is `error`
  with `Not a job posting`.
- **Read the job title, the company and the location** before filling anything in. Report
  them as `title`, `company` and `location`, as the page words them, whatever the outcome.
- **Check `do_not_apply` next.** When the company is on it, under any spelling or as its
  parent company, fill in nothing. The outcome is `error` with exactly
  `On your do-not-apply list`.
- **Then choose one resume from `resume_options`**, by the job title first and the job's
  country second:
  1. The options are in order. Take the first one whose `titles` holds a whole word or
     phrase of the job title, and keep every option with that same `titles` list. When
     none does, keep the options whose `titles` list is empty.
  2. Of those, use the one whose `country` is the country this job is in. If there is none
     but an option with an empty `titles` list has that country, use that one.
  3. Otherwise, and whenever the job names no country or several, use the kept option
     whose `country` is null.
- The chosen option's `resume_path` is the file to upload, and the resume text below with
  its `name` is the only one to answer from. Report that `name` as `resume`.
- When its `home_address` is false, treat `postal_code` and `street_address` as empty.
