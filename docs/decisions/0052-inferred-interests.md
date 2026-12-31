# 0052. Interests inferred from reactions

- Status: Accepted (defaults flagged for Nicholas)
- Date: 2026-12-23
- Ticket: CH-249, for epic CH-25 (step 6)
- Deciders: Sam (owner), Priya (reviewer), Nicholas (approver)

## Context

The PRD says reactions update an interest model, and that Career Hub states what it has inferred so the
user can confirm or correct it.

## Decision

1. **The model is a count, not an AI model.** A topic of `role_focus` shared by two or more jobs the user
   marked Interested or Applied is suggested, unless a stated interest already covers it.
2. **It is a question on the Profile page.** Nothing counts until the user says yes. Each topic is asked
   about once; both answers are kept in `interest_answer`.
3. **A confirmed interest is used like a stated one**, for scoring, tailoring and the exploration pick. It
   counts as a new profile item, so the next nightly run scores jobs again, as an edit to `profile.md`
   would.
4. **`profile.md` is never edited.** The Profile page lists confirmed interests and can remove them.

## Evidence

`tests/modules/jobs/test_interests.py`.

## Alternatives considered

- **Write the interest into `profile.md`.** One place for everything, but it edits a file the user wrote by
  hand, with free text below the fields.
- **Use inferred interests at once, with less weight.** The PRD wants them confirmed first.

## Consequences

`hub eval` and the web app's "Check the effect" still read `profile.md` alone.

**Changed since (noted Dec 29, 2026, CH-335):** the ranking eval and "Check the effect" also use confirmed interests and accepted facts (CH-318). The
pairs eval still reads `profile.md` alone.
