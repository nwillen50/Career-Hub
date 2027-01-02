# 0016. Hard filters and the Assessment table

- Status: Accepted
- Date: 2026-10-21
- Ticket: CH-66, part of CH-26 (epic CH-25, step 6)
- Deciders: Sam (owner), Priya (reviewer), Nicholas (approver)

## Context

Step 6 requires that "filters never drop a 'great' posting" and that scores store their
explanation, model, and prompt version (CH-26). Hard constraints come from `preferences.yaml`.

## Decision

1. **`assessment` table**, one row per job (unique `job_id`), created now with the filter result
   and the score columns that CH-67 fills (`fit_score`, `explanation`, `model_used`,
   `prompt_version`, `rubric_version`). Odds and urgency (in the PRD's entity) are added when
   something computes them.
2. **Filters are pure code** (no model): excluded companies, excluded title words (whole words;
   an entry of several words matches only as that phrase, CH-224; a level offered beside an early one the user didn't
   exclude, such as "Intern/New Grad", is only noted, CH-311),
   locations by city or remote, minimum salary against the top of the listed range.
3. **Reject only on facts we have.** A missing location or salary is recorded under `uncertain`
   and the job passes. So is a fact that the posting's own words put in doubt: a graduation year it
   never states, "BS/MS" read as a master's, or "U.S. person" read as citizens only (CH-311). Every rejection stores a plain-English reason in `filter_results`.
4. **Extracted locations take priority** over the listed one; remote jobs pass the location rule
   only when `remote_ok` is true.
5. Reruns overwrite the job's row, so changing preferences re-filters cleanly.

## Evidence

`tests/modules/jobs/test_filters.py`: each rule, whole-word matching, remote handling, unknown
facts pass (the "never drop a good job" rule), and one saved row per job.

## Alternatives considered

- **Treat unknown as fail.** Drops good jobs whenever extraction is incomplete.
- **Delete filtered jobs.** The user couldn't see or dispute them; rows are kept with reasons.

## Consequences

- Ranking (CH-67) scores only jobs where `filter_passed` is true and the job is open and not a
  duplicate; the ranking eval (CH-68) checks that no labeled "great" posting is filtered out.
- City matching is simple (substring of the city name); it can be refined with the evals.

**Changed Dec 30, 2026 (CH-346).** The posting's own words now also put these answers of the model in doubt, so the job is shown
with a note: a master's is enough for "MS or PhD"; "or equivalent experience", even when the model missed it; plain lists such as
"BS, MS, PhD". A date in January hides a graduate of that year only when the posting says it about graduating.

**Changed Dec 31, 2026 (CH-349).** A posting that no model has read gets no assessment from its listed place, beyond what `prefilter`
rules out: when reading was paused, jobs were hidden that the next night would have shown. The visible copy of a job is judged by the
places of all its open copies. "Class of 2027" with no month is shown, with a note, to those who graduate from July 2026 on.

## Amendment (CH-366, Jan 1): one reading of a posting is not enough to hide a job

A model returns one value where a posting gives several. These are now shown with a note instead of hidden:

- **Pay by state.** The range read is below your minimum, but the posting lists another dollar range that reaches it.
- **A degree that is only preferred**, in the sentence, under a heading such as "Preferred qualifications", or offered
  beside yours with fewer years ("BS with 1+ years", "MS with 0+ years").
- **"Class of 2027" with another end** ("by August 2027"), if you graduate from July 2026 on.
- **The end of a term**: a fall term ends in December, and "spring semester 2027" counts like "Spring 2027".

Each needs clear words in the posting. A dollar range counts as pay only when it is no wider than twice its low end and its
sentence isn't about grants, budgets, insurance, customers, commission or a senior role. A heading such as "Preferred
qualifications" ends at the next heading. "Class of 2027" doesn't cover "Spring 2027" or "between January and June 2027". In
doubt the posting's requirement counts, as before.

A first round or a priority deadline is the deadline until it passes. Then the next round the posting gives takes its place. If
all have passed, the last one is the deadline. If the posting gives no other date, there is none, because the job is still
open. Only a date whose own words are about applying can take that place, never a start date, an interview or a graduation. This is looked at each night, without a model call (`rounds.py`).

## Amendment (CH-371, Jan 1): other places, currencies and ways to work

- **A state as the wanted place** takes the well-known cities that boards write alone ("Boston" for Massachusetts). A city
  whose state isn't said ("Springfield") is shown with a note.
- **Pay in another currency** counts as not known. Nothing is converted, and it isn't shown as dollars.
- **"Full consideration by December 15", "review of applications begins"** are first dates, like a priority deadline.
- **Two ways to work.** A model has one word for "hybrid or fully remote". When the posting offers fully remote, or calls a job
  hybrid that was read as onsite, it is shown with a note.
- **"This is a fully remote position" in the text** sends a job to the model although the board lists the head office elsewhere. That
  costs a reading, and is the exception to ruling out by the listed place.
- **The usual ITAR paragraph**, which ends in "or be eligible to obtain the required authorizations", is shown with a note to someone who
  needs sponsorship.

## Amendment (CH-372, Jan 2): what the rules of CH-371 took too far

- "CAD" beside a tool, a skill or a comma is the software, not Canadian dollars. Sums in millions are not pay.
- "Full consideration by December 15" is the end when the posting accepts nothing after it and gives no later date.
- "Hybrid work is not available" denies as much as "this is not hybrid". Only an authorization offered beside citizenship
  ("or be eligible to obtain") counts as the ITAR paragraph; a clearance doesn't.
- Well-known cities abroad, such as Prague and Taipei, are not "maybe in California".

## Amendment (CH-373, Jan 2): more words for a first day, and nights without a model

- "Priority will be given to applications received by December 15" and "we begin reviewing applications on December 15" are first
  days. So are "early applications", and a round named behind its date: "December 1 (Round 1), January 12 (Round 2)".
- "1 December" is a date without its year too. "12/1" isn't read: it may be January 12.
- A first day that has passed is seen every night, also when no model answers or the budget is used up.
- A question is sent with today's date. After the month you graduate in, models and the Profile page are told "graduated". That
  alone scores no job again.
