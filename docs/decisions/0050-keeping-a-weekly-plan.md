# 0050. Keeping a weekly plan, and progress against it

- Status: Accepted (defaults flagged for Nicholas)
- Date: 2026-12-23
- Ticket: CH-241, for epic CH-29 (step 8)
- Deciders: Leo (owner), Sam (reviewer), Nicholas (approver)

## Context

The PRD's Plan tab shows "this week's plan and progress against it". ADR-0027 left progress until the
Tracker existed. The plan was worked out again on every visit, so it shifted and nothing could be marked
done.

## Decision

1. **A plan is saved only when the user presses Keep this plan** (table `plan_block`). Opening the page
   still saves nothing.
2. **A kept plan stays the same for seven days**, then the page suggests a new one.
3. **Progress** is the blocks the user marked done, plus "Apply" blocks whose job is Applied or further
   in the Tracker. A block for a job the user turned down, or whose posting
   closed, counts neither way. A message to a company counts while any of its planned jobs is
   still to do.
4. **Make a new plan** sets unfinished blocks aside and suggests again. Time finished in a
   plan kept less than seven days ago comes off the weekly budget; after that, the new week starts with all
   of it. An application marked done isn't suggested again, nor is a message to a company. One that only the
   Tracker finished comes back if the Tracker is corrected.
5. **Nothing is deleted.** Replaced blocks keep a `replaced_at` time, so plan versus actual can be
   reported later. Nothing is written to a calendar.

## Evidence

`tests/modules/plan/test_kept.py`, `tests/web/test_plan_actions.py`.

## Alternatives considered

- **Save every suggestion automatically.** Opening a page would then change data, and most suggestions
  are never followed.
- **A calendar week, Monday to Sunday.** A plan kept on Thursday would have three days.

## Consequences

A kept plan doesn't move when the calendar changes; the user makes a new plan. `hub plan` still prints a
fresh suggestion.
