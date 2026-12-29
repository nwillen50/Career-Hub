# 0051. The daily exploration pick

- Status: Accepted (defaults flagged for Nicholas)
- Date: 2026-12-23
- Ticket: CH-242, for epic CH-25 (step 6) and Today (step 9)
- Deciders: Sam (owner), Priya (reviewer), Nicholas (approver)

## Context

The PRD adds one pick a day by default, at most two: "an adjacent role or company outside stated
preferences". Today had the section, but nothing filled it.

## Decision

1. **From jobs already scored.** The pick passed the user's filters and scored at least
   `score_tier_mid` (55). It is not one of the top five, and the user hasn't reacted to it or tracked it.
   "Outside stated preferences" means a field or company outside the usual, never a job that breaks a rule
   the user wrote.
2. **What counts as different.** First, a field (`role_focus`, read from the posting) that shares no
   telling word with the user's stated interests, the top jobs, or jobs they liked. Failing that, a
   company they haven't dealt with. The best score wins within each group.
3. **Reactions steer it.** A field turned down with the reason "field" is never picked again. A liked
   field becomes familiar, so picks move on.
4. **The nightly run saves the day's pick** (`exploration_pick`). A job is picked at most once, and Today
   says why it was chosen. The midday refresh adds none. The same job under another posting counts as
   picked. Today shows a pick that day and the next, while it still passes the filters and its deadline
   has not passed (CH-333).
5. **No pick is better than a poor one.** When nothing qualifies, Today says so.
6. `exploration_picks` (0, 1, or 2) sets how many; 0 also hides the ones already saved.

## Evidence

`tests/modules/jobs/test_explore.py`.

## Alternatives considered

- **Ask a model for something adjacent.** It would cost a call, and be hard to explain or test.
- **A random job.** Easy, but most random jobs are poor.

## Consequences

Quality depends on `role_focus`. A posting without one can only be picked for its company. Inferred
interests, shown for confirmation, are a separate ticket (CH-249).
