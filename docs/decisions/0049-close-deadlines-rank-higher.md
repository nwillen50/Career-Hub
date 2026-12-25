# 0049. A close deadline moves a job up a little

- Status: Accepted (defaults flagged for Nicholas)
- Date: 2026-12-23
- Ticket: CH-243, for epic CH-25 (step 6)
- Deciders: Sam (owner), Priya (reviewer), Nicholas (approver)

## Context

The PRD ranks by fit, odds, and urgency. ADR-0016 and ADR-0017 left urgency and odds for when their
inputs existed. Deadlines are read from postings now. Nothing yet says how likely an answer is.

## Decision

1. **Urgency is an ordering bonus**, the mirror image of the age penalty in ADR-0036. A job whose
   deadline is at most `urgent_within_days` (default 7) days away gains `urgency_bonus_points`
   (default 5 of 100) in `ranked_jobs`. The stored fit score never changes.
2. **Days are the user's days** (the `timezone` setting), and today counts. A deadline that has passed
   adds nothing. Since CH-291 such a job also comes after the others, because boards often keep
   listing it. It is still never hidden.
3. **The card says so** in the same muted line as the age: "The application deadline is in 3 days, so
   it ranks a little higher".
4. **Odds stay out** until there are outcomes to learn from. Recruiting timelines stay out: no source
   states them.

## Evidence

`tests/modules/jobs/test_urgency.py`.

## Alternatives considered

- **Sort by deadline first.** A poor match closing tomorrow would push out a good one.
- **A bonus that grows each day.** Harder to explain on a card, for little gain.

## Consequences

Two jobs less than 5 points apart can swap when one is about to close. Browse still sorts by the plain
score.
