# 0053. Editing the profile in a form

- Status: Accepted (defaults flagged for Nicholas)
- Date: 2026-12-25
- Ticket: CH-298, for epic CH-31 (step 9)
- Deciders: Leo (owner), Sam (reviewer), Nicholas (approver)

## Context

The user couldn't change their profile in the app. The PRD now asks for a form that writes the same plain
files (CH-299). Those files can also be edited by hand, hold comments, and decide whether jobs are scored
again, which can cost money.

## Decision

1. **The files stay the only copy.** The form reads the file when it opens and changes only the fields that
   were edited (`core/yamlfile.py`), so comments, notes and fields it doesn't show stay.
2. **A save names the version it started from** (a hash of the file). If the file is different by then,
   nothing is written and the form says so. There is no "save anyway". After Back or a reload, the browser may put
   typed text back into a newly read form; saving that is the user's choice, and the copy keeps the old text.
3. **The old file is kept beside the new one**, as `profile.md.before-<local time>`, like an accepted proposal.
4. **A warning before the cost.** If the change makes the next run score jobs again, the first Save only says
   so and the second one saves. It isn't asked when that run would score them again anyway.
5. **Lists are typed one per line or with commas.** A comma inside brackets doesn't split. An item already in
   the file stays whole. Places and companies are one per line only: "Boston, MA" and "Acme, Inc." have commas.
   A line that looks like several ("Boston, New York, Austin") is a mistake beside the field, not one place (CH-314).
6. **Nicknames and usernames are in the form too**, because they are removed before a model reads the resume
   and someone who starts with the form would not know about them otherwise.
7. **The starter rubric is written only when the user presses its button**, and never over a file. ADR-0009
   turned down writing it unasked.

## Evidence

`tests/profile/test_edit.py` (the writer), `tests/web/test_profile_form.py` and
`tests/web/test_rules_form.py` (the forms).

## Alternatives considered

- **Merge field by field when the file changed.** Friendlier, but a wrong merge would be hard to notice.
- **Keep the profile in the database.** Safer writes, but the user could no longer read or edit it as text.
- **Scripts for adding rows and live checks.** The form works without them, and the page rules stay strict.

## Consequences

Comments can still be lost in rare cases: a file that has the same key twice or shares a list with `&` and `*`
is rewritten without them, and so are comments inside a `[ ... ]` list that is edited. The copy keeps them.

Copies add up in the `profile/` folder; nothing deletes them. The rubric and `settings.json` are still edited
by hand.
