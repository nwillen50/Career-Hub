# 0020. The nightly run, and a ceiling on essential spending

- Status: Accepted
- Date: 2026-10-21
- Ticket: CH-70, part of CH-27 (epic CH-25, step 6)
- Deciders: Sam (owner), Priya (reviewer), Nicholas (approver)

## Context

Milestone A needs one command that does the night's work and leaves a readable page, even when
parts fail. PRD: a failed nightly run shows on the page; spending stays within the monthly budget.

## Decision

1. **`hub nightly` = `run_nightly`**: fetch every approved Greenhouse source; extract, filter, and
   score every open, non-duplicate job that needs it (reruns skip finished work); write the
   shortlist page; back up the database. Recorded as a `run_log` row (step `nightly`).
2. **Keep going.** A failed source, a job the model can't answer for, a missing key, or a missing
   route is counted in `problems` and skipped; the other work and the page still happen. Missing
   profile files or routes skip only the stages that need them.
3. **The run is `failed` only when nothing useful happened:** every approved source failed, or the
   page can't be written. That status is what the page shows as "The last nightly run failed".
4. **The page and backup are written after the run is recorded**, so the page shows this run's
   outcome and finish time, and the backup includes the run log. (A first draft wrote them
   before and showed stale status; a test now covers it.)
5. **Budget ceiling.** Extraction and scoring are `essential`, so a budget stop on non-essential
   calls alone would never limit them. Essential cloud calls now also stop, at **2x the monthly
   budget** (`ESSENTIAL_CEILING`), so spending has an upper limit that matches the PRD's "stays
   within the user's budget" more closely. When it is hit the run pauses model work, writes the
   page, and says so. This amends ADR-0006. Reading and scoring pause separately, so a free or local
   model keeps reading new postings after a paid one has stopped scoring (CH-263).
6. Problems are short lines with type names and counts: no posting, profile, or response text.

**Changed Dec 24, 2026 (CH-274): one run at a time.** The nightly run, the catch-up and the midday
refresh hold a file lock (`run.lock` in the data folder) while they work; a second one stops at once.
A database row can't do this job: after a crash it stays "running", and after the Mac slept a live
run looks dead. The system ends a file lock with its process, so neither can happen. The morning
notification waits for the lock, because launchd starts missed jobs together when the Mac wakes.

**Changed Dec 27, 2026 (CH-319): a job that keeps failing is not paid for every night.** When every
model's answer about a job is unusable, nothing is saved, so each night asked and paid again. After
three nights, scoring and tailoring notes for that job wait about a week between tries. The tries
are kept with the job's extracted facts, so there is no migration. A changed posting, profile,
rubric or list of models is asked at once. An outage, a quota or the budget never counts. Reading
is left as it was: a job that was never read can't be ranked at all, and reading usually costs
nothing. It is never given up for good, because a model that has a bad week may recover.

**Changed Dec 31, 2026 (CH-353): a night every model refused has failed.** When there were jobs to read or to score, none could be,
and every model on that route refused the user (a rejected key, an empty account, a model id that doesn't exist), the run is `failed`.
The sources, the page and the backup are as before. Such a night was `succeeded`, so the icon and the morning notification said
nothing, and it could go on for weeks. An outage, a daily quota and the budget don't count: they pass by themselves.
A resume or transcript that no model can read waits like a job (CH-319), with its tries in `document-tries.json`.

## Evidence

`tests/test_pipeline.py`: the whole pipeline against a mock Greenhouse board and a mock local model
server; rerun does nothing new; every source failing marks the run failed and the page says so;
one bad source doesn't stop another; model failures, missing models, missing profile, budget
ceiling; and the command. `tests/llm/test_cost.py` covers the ceiling.

## Alternatives considered

- **Fail the run on any problem.** One flaky company board would blank the page every morning.
- **Mark core calls non-essential so the budget limits them.** Would stop the shortlist at the
  budget instead of 2x; a ceiling keeps the core running a bit longer but still bounded. Nicholas
  can tighten the factor.

## Consequences

- Scheduling (CH-71) only has to run `hub nightly`.
- Lever and Ashby sources are not run yet (no adapters).

**Changed Dec 27, 2026 (CH-323).** Three changes, so that a lost night is told or saved:

- A Mac that just woke may not be online. Until the first job board answers, the nightly run waits 30 seconds
  and tries the next one, at most 10 times. The midday refresh doesn't wait.
- A run that needs the lock and doesn't hold it is over at once. For an hour it was taken for a working one,
  and the morning's only notification was about the night before.
- A night skipped on battery shows on Today, on the icon's tooltip and in the notification until a run. When the
  data can't be opened (no key), the notification says that. A Mac opened on battery after the cutoff still isn't
  caught up later that day (CH-275): it is now said, with what to do.
