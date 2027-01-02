# 0011. The Job table and deduplication

- Status: Accepted
- Date: 2026-10-21
- Ticket: CH-59, part of CH-22 (epic CH-21, step 4)
- Deciders: Sam (owner), Priya (reviewer), Nicholas (approver)

## Context

Step 4 is done when one company's postings are in the database and a rerun adds no duplicates
(PRD). ADR-0002 says the step that first needs a table creates it.

## Decision

1. **`job` table** with the PRD's fields: company, source, title, URL, first and last seen, raw
   text, structured fields (empty until step 5), status (`new`, `stale`, `closed`). Also the
   source's `external_id`, `location`, the full `raw_payload`, a `dedupe_key`, and `duplicate_of_id`.
2. **Identity is (source, external id)**, enforced by a unique constraint. A rerun updates the row
   (title, URL, text, last seen) instead of adding one.
3. **Adapters produce `NormalizedJob` and hand a complete listing to `store_jobs`.** A posting the
   source no longer lists becomes `closed` (never deleted); one that returns is reopened. Adapters
   must only pass a *complete* listing, or open jobs would be closed by mistake.
4. **Cross-source duplicates** share a `dedupe_key`: SHA-256 of the company, title, and location
   with case, spacing, and punctuation removed. The later posting points to the earliest with
   `duplicate_of_id`; ranking will show originals only.
5. `stale` is defined in the schema but set by a later ticket (reposted or open unusually long).
6. The shared `company_key` helper moved to `careerhub.core.names`.

## Amendment (CH-95, Oct 22): partial listings

A search API (The Muse) never returns every job, so its source is **partial**: `store_jobs(...,
partial=True)` does not close a job for being missing from one night's results. A partial source's
job closes only when it has not been seen for 14 days (`PARTIAL_CLOSE_DAYS`), and reopens if it
returns. An empty search from a partial source is normal, not a "glitch" (the ingest rule that keeps
jobs open and marks the source failing applies to complete listings only). Whether the API reports a
job as gone is not used yet.

The 14 days count only while Career Hub is looking (CH-315). After more than 8 days without a fetch
(`BREAK_DAYS`), they start over, so one cut-off listing after a holiday doesn't close every job it leaves out.

## Amendment (CH-244, Dec 23): reposts

A posting that closes and comes back under a new id is a new row, as before. Its card says "Reposted: the
same job was first seen on ..." when an earlier posting at the same source has the same company, title,
and place, and was last seen before the new one appeared. Titles are compared as they are now. Two open
postings with one title are two openings, so they get no note. It is worked out when a card is shown;
nothing is stored, and the order doesn't change. `stale` stays unused: age is handled in the order
(ADR-0036).

`dedupe_key` and `duplicate_of_id` stay as they were when a posting was first saved, also after its title
changes. Working links out again on every listing was tried and dropped: when the original changes, the
user's reactions and tracked status stay on a hidden row, and handled jobs come back as new. So a copy that
turns into a different job stays hidden; that is the lesser problem.

## Amendment (CH-260, Dec 23): a job the user handled stays handled

Reactions and tracked statuses belong to one row, but the user means the job. `same_job.py` adds the other
rows when Today, the Plan, Browse and the exploration pick ask what was handled:

- **Another source's posting** of the job counts as handled.
- **A repost** counts as handled when the user applied or turned the job down. A repost of a job they are
  only interested in is shown: that is good news.

Browse still lists these postings, unless "Hide jobs I reacted to or track" is on.

## Evidence

`tests/modules/jobs/test_store.py`: new, rerun, close, reopen, cross-source linking, different
titles not linked, and the database refusing a duplicate (source, external id).

## Alternatives considered

- **Merge duplicates into one row.** Loses which source listed it and its raw data.
- **Fuzzy title matching.** Risks hiding distinct roles; exact-after-normalization is predictable
  and can be loosened with evidence.

## Consequences

- Reposts under a new external id at the same source are not yet detected (later stale ticket).
- Location differences ("Boston" vs "Boston, MA") will miss duplicates; acceptable for now. (No longer: see CH-383 below.)

## Amendment (CH-316, Dec 26): every letter counts

Titles and places were compared by a-z and digits only, so "C++ Developer" and "C# Developer" were one job, and
so were any two titles in Japanese. They are now compared by the letters of any alphabet, without accents, and
C++, C# and F# are words. The upgrade gives every job its new key and frees the ones hidden as copies by mistake.

## Amendment (CH-345, Dec 30): the company's own board decides how many openings there are

A search site is slow to notice that an opening ended. Its copy no longer stands in for a closed posting while the
company's own board lists the same role in another posting with a card of its own; one job was shown twice for as
long as both stayed listed. A new posting is also paired with an open copy before a closed one.

Left: a company with two followed boards can still show a search site's stale copy beside the other board's posting,
until the search site drops it. That is rare, and hiding across boards risks hiding a job that is open.

## Amendment (CH-350, Dec 31): the same after a bad night

- A listing with an unreadable record still finds the jobs you added by link, by their address. Closing is left out on such a
  night, and so is pairing a pasted job by its title: the unreadable record may be another opening of that name.
- After a merge or a split, a posting joins an open original before a closed one, whichever source it is from.
- A tracked job counts as closed only when no copy of it that Today would show is open.

Left: when a search site lists a job again under a new id, and only then the company's board lists it, both show until the
search site's old posting closes (14 days). A search never lists everything, so "missing" doesn't mean that it ended.

## Amendment (CH-360, Dec 31): which opening a search site's posting belongs to

- When the search site had an opening before the board did, its posting is the original. It loses its card when the
  board closed its own posting of it and lists the role only in another one, unless the user tracks it.
- A search site's posting linked to one opening at a board is not a copy of the second one there. Turning down one
  opening no longer hides the other.
- A repost of a settled job is wanted again when the user puts that repost in the Tracker as one to apply to.

## Amendment (CH-361, Jan 1): the orders CH-360 left out

- When a search site had both openings first, the posting of the one that ended loses its card too. So does a second
  search's copy of it, once the first search stops listing it.
- "Done" on an Apply block settles that opening only, like a reaction does.
- After a repost you wanted, the next repost is news too, until you turn one of them down or apply.

## Amendment (CH-383, Jan 2): one place, two spellings

A job you applied to came back to Today, because The Muse wrote its place in another way than the company's board. The place in the
key is now brought to one form first (`store.first_place`): state names become codes, "United States" and "Hybrid" are left out, "Flexible /
Remote" and "Remote (US)" are "remote", and about twenty large cities get their state when it is missing. "Springfield" doesn't, as there are
many. The form is part of saved keys, so it uses fixed lists of its own, and a change of it needs a migration. Of "Hybrid | Boston,
MA" or "Remote / Canada" the part that names a place counts. The upgrade links the postings it finds to be one job, except where a board
has two with the same title: nothing says which one is meant.
