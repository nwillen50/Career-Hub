# Evals

Hand-checked data that measures whether a model task is accurate. An eval gates every change to
its prompt or model (PRD, "Evaluation and quality").

## `hub eval`

Runs every eval below that has a file, prints each result with what changed since the last run, and
the cost. Reading and scoring postings count as essential calls, so they may go past the monthly budget
up to its ceiling (ADR-0020). It says roughly how many model calls it will make and asks first. It changes no job or
score; the numbers for the next comparison go in `evals/results.json` in your data folder.

It uses your own file from `evals/` in the data folder when there is one (`extraction.yaml`,
`ranking.yaml`, `pairs.yaml`, `profile.yaml`), and otherwise the files here. The ranking eval runs only
on your own labels. It exits with 1 when an eval stops or fails: a great posting filtered out, more
than one "no" in the top 10, a posting that couldn't be scored, or a pair that breaks its rule.

## `extraction/`

- `sample.yaml`: three made-up postings in the file format, used by the tests.
- `real.yaml` (to come, CH-65): about 20 real, public postings that Nicholas has hand-checked.

Format (see the comment at the top of `sample.yaml`): a list of `cases`, each with `id`, `company`,
`title`, `location`, the posting `text`, and `expected` answers for `level`, `locations`,
`visa_sponsorship`, and `deadline`.

Optional expected values (CH-98): `degree_required`, `equivalent_experience_ok`, and
`work_authorization` are scored only for cases that state them.

Scoring (`careerhub.modules.jobs.evals`): `level`, `visa_sponsorship`, and `deadline` must match
exactly (no deadline expected means none found); `locations` must match as a set, ignoring case,
spacing, and order. A case the model can't answer validly counts as wrong on every field.

```python
from careerhub.modules.jobs.evals import load_cases, run_extraction_eval

report = run_extraction_eval(
    router, load_cases(Path("evals/extraction/real.yaml")), ["cheap", "strong"]
)
print(report.summary())
```

`hub eval` runs this with the models in your settings (see below).

## `ranking/`

- `sample.yaml`: three made-up labeled postings. `real.yaml` (CH-7, Nicholas) will hold about 30.
- Each case: `id`, `company`, `title`, `location`, `text`, `label` (`great`, `okay`, or `no`), and a
  one-line `reason`. An unquoted `no` is fine.
- Passing means no `great` posting is filtered out and at most one `no` is in the top 10. Also
  reported: how often label pairs are in the right order, and the mean score per label.

## `profile/`

`sample.yaml`: made-up resumes and transcripts with the facts a good reading must find (GPA,
skills, schools, organizations, course codes). `careerhub.profile.evals.run_profile_eval` reports
the share of expected items found per field and lists the misses.

### Labeling postings in the web app (CH-201)

On Browse, "Label postings for the ranking checks" (`/browse/label`) shows open jobs you have not
reacted to or labeled, one at a time, best score first, with Great, Okay, and Not a fit buttons and
an optional one-line reason. Each label is written to `evals/ranking.yaml` in your data folder, the
file the ranking eval and "Check the effect" read. A label is not a reaction. Your
own comments in it are kept.

### Your own labeled postings and "Check the effect" (CH-172)

Put your labeled postings (the `ranking/sample.yaml` format) in `evals/ranking.yaml` inside your
data folder. After you accept a rubric change in the Conversation panel, "Check the effect" runs
the ranking eval with the old and the new rubric on them and shows the filter eval, the top-10
eval, and the ordering share side by side. It says roughly how many model calls first, and only
runs when you press the button. About 30 labeled postings make the numbers mean something.

### Paired ranking eval (CH-175)

`ranking/pairs.yaml` holds made-up pairs of postings that differ in one way (`close`: scores within
`points` of each other, for a skill the profile does not list; `a_higher`: `a` leads `b` by at
least `points`, for pay). `careerhub.modules.jobs.rank_pairs.run_pair_eval` scores both sides in a
scratch in-memory database and reports each gap. The model also gets your preferences and accepted resume
facts, as at night, so the pay pair is only fair with a minimum pay between its two (CH-346). Run it with real models after any change to the
scoring prompt or rubric.

The ranking eval orders postings as Today does, so `internship_rank_penalty` counts (CH-359). "Check the effect" compares the rubric
without one change and with it, whatever you accepted later.
