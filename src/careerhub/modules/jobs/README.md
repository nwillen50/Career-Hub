# `careerhub.modules.jobs`

Discover postings and keep one row per job (build step 4, epic CH-21).

| Module | What it does | Ticket | Status |
| --- | --- | --- | --- |
| `store` | `NormalizedJob`, `store_jobs`: upsert, close missing, link duplicates | CH-59 | Built |
| `sources` | Propose, approve, reject, disable sources; `require_approved` | CH-61 | Built |
| `extract` | `JobFields` and `extract_and_save`: posting text into structured fields | CH-62 | Built |
| `careers_page` | `track_company`: follow a company and find its board from its own careers page | CH-188 | Built (the web button is CH-198) |
| `rank_evals` | `run_ranking_eval`: labeled postings through the whole pipeline | CH-68 | Built |
| `todo` | `undecided_jobs` (the ones on Today) and `jobs_to_prepare` (tailoring): ranked jobs that still need you | CH-291 | Built |
| `tailoring` | `tailor_job`: what to lead with, gaps, resume edits (notes only) | CH-75 | Built |
| `rank_pairs` | `run_pair_eval`: two postings that differ in one way (an unlisted skill, pay) and how their scores compare | CH-175 | Built |
| `scoring` | `score_job`, `ranked_jobs`: rubric scores with explanations | CH-67 | Built |
| `tries` | `limited_tries`: a job no model can score, or write notes for, is asked weekly, not nightly | CH-319 | Built |
| `filters` | Hard filters (companies, title words, locations, salary) with reasons | CH-66 | Built |
| `believable` | Leaves out pay and graduation dates a model misread, for filters, scores, and pages | CH-228 | Built |
| `evals` | `run_extraction_eval`: per-field accuracy against hand-checked postings | CH-63 | Built |
| `greenhouse` | Fetch a company's public board; `hub ingest greenhouse` | CH-60 | Built |
| `lever` | Same for Lever (`api.lever.co`); `hub ingest lever` | CH-93 | Built |
| `ashby` | Same for Ashby (`api.ashbyhq.com`), with stated pay added to the text; `hub ingest ashby` | CH-94 | Built |
| `muse` | The Muse search (partial listing; shortlist says "via The Muse"); `themuse` sources | CH-95 | Built |
| `manual` | `hub add-job <url>`: a link from an ATS, or any site with pasted text | CH-96 | Built |
| `robots` | Reads robots.txt as RFC 9309 says: groups put together, the longest rule wins, `*` and `$` | CH-357 | Built |
| `never` | The sites that are never requested (LinkedIn, Handshake), and how an address is read | CH-267 | Built |
| `find_boards` | `hub targets find-boards`: guess each followed company's board, verify by name, propose a source (on demand only) | CH-112 | Built |
| `ingest`, `adapters` | The shared fetch-and-store routine and the adapter registry | CH-93 | Built |
| `targets` | The list of companies you follow (`hub targets`) | CH-97 | Built |
| `places` | Location text into city, region, and country; no model call | CH-120 | Built |
| `several` | `looks_like_several`: one line that names two places or companies, for the rules form and the conversation | CH-338 | Built |
| `visa` | Work-visa flags for jobs abroad (advice only) | CH-122 | Built |
| `age` | How old a posting is and how close its deadline is, for the small ranking nudges (ADR-0036, ADR-0049) | CH-81, CH-243 | Built |
| `rounds` | Which deadline counts when a posting has several rounds or a priority date | CH-366 | Built |
| `reactions` | Interested, not interested, applied; undo | CH-140 | Built |
| `same_job` | The other postings of a job (another source, a repost), so a handled job stays handled | CH-260 | Built |
| `explore` | The daily exploration pick, outside the usual matches (ADR-0051) | CH-242 | Built |
| `interests` | Interests suggested by reactions, used once confirmed (ADR-0052) | CH-249 | Built |
| `applications` | Applications you track, saved views, CSV export | CH-142 | Built |
| `labeling` | Label postings great, okay, or no for the ranking eval | CH-201 | Built |

An adapter turns its feed into `NormalizedJob`s and calls `store_jobs(session, source, jobs)` with
the source's **complete** listing. A rerun adds no duplicates; postings that disappear are marked
`closed`, not deleted; the same job at two sources is linked with `duplicate_of_id`.
See [ADR-0011](../../../../docs/decisions/0011-job-table-and-dedupe.md).

## Sources and approval

Sources start `proposed`. Only `approve_source` (via `hub sources approve <id>`) makes one usable,
and fetching code must call `require_approved` first. Commands: `hub sources list`,
`hub sources add <kind> <name> <url>`, `hub sources approve|reject|disable <id>`.
See [ADR-0012](../../../../docs/decisions/0012-source-approval.md).

## Lever

`hub sources add lever Acme https://jobs.lever.co/acme`, then `hub sources approve <id>`, then
`hub ingest lever --company acme`. An address on Lever's European site
(`https://jobs.eu.lever.co/acme`) sets `"region": "eu"` in the source's config (CH-340). Same rules as Greenhouse: a failed fetch changes nothing, and an empty listing for
a board that had jobs is treated as a glitch. The nightly run fetches every approved source whose
kind is in `adapters.ADAPTERS`. The response shape was built from Lever's public documentation
(not checked against a live board from the build environment; see the PR).

## Ashby

`hub sources add ashby Acme https://jobs.ashbyhq.com/acme`, approve, then
`hub ingest ashby --company acme`. When a posting states a salary, a "Compensation" line is added to
its text so extraction and the salary filter see it. Unlisted postings are skipped. Shape built from
Ashby's public documentation (not checked against a live board from the build environment).

## The Muse

`hub sources add themuse "The Muse" https://www.themuse.com --level "Entry Level" --category
"Software Engineering" --pages 3` (also `--location`), then approve it. It is a **partial** source: jobs missing from tonight's search stay open and
close only after 14 days unseen. Every job keeps its Muse address and the page credits "via The
Muse". The nightly run searches it with the other sources. See ADR-0010 and ADR-0011's amendment.

## Add a job by link

One link is one job (CH-256): adding a saved link again finds the job, and under another title it is refused with
the name it has. Text that isn't a web address is refused.

`hub add-job <url>` works for any link. A Greenhouse, Lever, or Ashby posting address is fetched
through its public API. For LinkedIn, Handshake, or any other site the page is **never requested**:
give `--company` and `--title` (or let them be read from the link's own text), and if the job is
already known or on a company board you have an approved source for, that copy is used; otherwise
paste the description with `--text-file <file>` or on stdin. Manual jobs are never closed by Career
Hub. See [ADR-0034](../../../../docs/decisions/0034-add-a-job-by-link.md).

## Target companies

`hub targets import docs/seeds/engine-resident-companies.yaml` adds The Engine's 137 resident
companies (public list) to `targets.yaml` in your data folder, all **disabled**; importing again
changes nothing and never touches a company you already have. `hub targets list` shows them;
`hub targets enable <name>` / `disable <name>` follow or stop following one;
`hub targets enable-matching` follows the ones whose sectors match your interests in `profile.md`
(whole words: "robotics" matches "AUTONOMOUS SYSTEMS / ROBOTICS"). Matching uses each company's first-listed
sector; a later sector counts only when the interest names it (the same words, or two or more words all in it), so
"AI" does not switch on every biotech that also lists AI (CH-215). It prints `matched: <why>` per company,
`--preview` lists them and changes nothing, and `hub targets disable --matched-on <date>` (printed after a run)
undoes that run without touching companies you followed by hand. `hub targets find-boards` then looks for
each followed company's job board. A board counts as the company's own only when its postings
name the company; their addresses don't count, because they hold the name that was guessed. A board you reject is let go, and the
right one is looked for (CH-357). A name that loses a general word in the search ("Form Energy", looked for as "form") needs the whole
name in the postings, or that word written as a name; otherwise the command says "Unsure" (CH-368).

## When a board lists no jobs

If a board that had open jobs suddenly lists none, Career Hub asks the system about up to three of
those jobs by address (Greenhouse and Lever). If all are "not found", the company really closed them
and they close here too, with a line in the nightly summary. If any is still there, or the check
fails, it is treated as a glitch and the jobs stay open. Ashby has no such address, so after
`empty_listing_backstop_nights` (default 3) empty nights in a row its jobs close anyway.
See [ADR-0035](../../../../docs/decisions/0035-closed-vs-glitch.md).

When you stop using a source, its jobs leave Today, the Plan and Browse, except the ones in your Tracker.
Approving it again brings them back (CH-261).

## Greenhouse

`hub sources add greenhouse Acme https://boards.greenhouse.io/acme`, then
`hub sources approve <id>`, then `hub ingest greenhouse --company acme`. A failed fetch changes
nothing (jobs are never closed by a bad answer) and marks the source `failing`.
See [ADR-0013](../../../../docs/decisions/0013-greenhouse-adapter.md).

## Extraction

`extract_and_save(session, router, job, routes=["cheap", "strong"])` asks a model (prompt
`prompts/extract_job_v3.md`) for level, locations, remote, visa sponsorship, deadline, and more,
validates the answer, and saves it in `job.structured_fields` with the prompt version. A job already
extracted with this version is skipped. See
[ADR-0014](../../../../docs/decisions/0014-job-extraction.md).

A posting is somebody else's text. `clean_posting` keeps a title on one line (at most 500 characters) and a location
to 2,000, and `render` takes the signs off a "=== POSTING END ===" inside a value, so a posting can't leave the block
the prompt marks as data. A posting date before 2000 counts as none, and yearly pay over $2 million, or with a top over
ten times its minimum, as misread (CH-326).

## Extraction evals

An odd optional value in the model's answer ("$85,000", a deadline of "2027-05", 12 skills) is fixed, or
dropped to unknown, so it doesn't lose the job; a wrong choice still makes the model try again (CH-230).

`run_extraction_eval(router, load_cases(path), routes)` measures accuracy for level, locations,
visa sponsorship, and deadline and lists every miss. File format and scoring rules:
[`evals/README.md`](../../../../evals/README.md). The real hand-checked set is CH-65 (Nicholas).

## Hard filters

`assess_filters(session, job, preferences.hard_constraints)` saves an `Assessment` with
`filter_passed` and `filter_results` (`reasons` for a rejection, `uncertain` for facts it couldn't
check). A job is rejected only when a known fact breaks a rule; missing information passes, and so does
pay that can't be yearly dollars or dates that contradict each other (CH-225). `believable` decides
that in one place, so such values aren't scored, shown, or used in the conversation either; the saved
answer keeps them (CH-228). Graduation windows are compared by month. If an edited posting can't be
read again, today's rules still run on the facts it already has. See
[ADR-0016](../../../../docs/decisions/0016-hard-filters-and-assessment.md).

`prefilter(session, job, constraints)` (CH-216) runs before extraction, with no model: only an
excluded company, an excluded title word, or a listed place outside every wanted place (and not
remote/hybrid/anywhere, or missing) rule a job out. It saves the failing `Assessment` with
`prefiltered: true`, and the nightly run never sends that posting to a model. Anything unsure
goes on to extraction. Places are compared by `places.place_key`, so "St. Louis" matches "Saint
Louis" and "Winston-Salem" matches "Winston Salem" (CH-223). If a preference change means a job is
no longer ruled out, the saved rejection is cleared at once, even if no model can read the job yet.

## Scoring

`score_job(session, router, job, profile_doc, rubric, routes)` has the model rate each rubric
criterion (0 to 10) and explain; the code computes the 0-100 fit score and saves it on the job's
`Assessment` with the model, prompt version, and rubric version. Only filtered-in jobs are scored.
`ranked_jobs(session)` lists open, original jobs best first. See
[ADR-0017](../../../../docs/decisions/0017-rubric-scoring.md).

## Ranking evals

`run_ranking_eval(router, load_labeled(path), doc, rubric, constraints, extract_routes,
score_routes)` runs great/okay/no labeled postings through extraction, filters, and scoring in a
scratch in-memory database and reports whether the PRD rule holds (no great filtered out, at most
one "no" in the top 10). See [ADR-0018](../../../../docs/decisions/0018-ranking-eval.md) and
[`evals/README.md`](../../../../evals/README.md).

## Tailoring notes

For each shortlisted job (nightly, if a `tailor` route and `inputs/resume` exist) a model writes
notes: what to lead with, gaps to address, resume edits to consider. Notes only; nothing is edited or
sent. The resume goes to the model as plain text with emails, links, and phone numbers removed, and
only to providers allowed to see Personal data. See
[ADR-0024](../../../../docs/decisions/0024-tailoring-notes.md).

## Looser matching (CH-87)

Excluded title words match the exact word (rejects the job) and also plurals, endings and
abbreviations: "intern" also sees "interns" and "internship", "senior" sees "Sr.", "manager" sees
"Mgr". Those looser hits never filter a job out: they are listed as *uncertain* with the words
involved ("'sr' in the title looks like your excluded word 'senior'"). "Internal" is not "intern".
An entry of several words ("vice president") matches only as that phrase, never one of its words
alone (CH-224); if punctuation splits it in the title, the job is only flagged. A comma, semicolon,
"|", or a "/" with spaces around it separates entries. An entry like "senior/staff" is one phrase; a
title with only one side is flagged. "&" and "and" are the same word. "C++" and "C#" are not the letter C, and
accents are ignored. Entries in other scripts (such as Japanese) are not matched yet.
When a place gives its city and its state or country, the city is compared and the rest must agree, so
"Rochester, New York" isn't New York City (CH-295). Your city also counts after a street, an office name or
another city ("HQ - New York, NY"), with its own state beside it, and a region that isn't a known state
("Suffolk County") never rules a place out (CH-302). A list of cities with commas counts for each of them, and
"SoHo, New York" or "Headquarters, United States" is read before anything is decided (CH-304). Any other text is searched for the city's name.
Built-in metro names (NYC, Manhattan, SF, Bay Area, DC...) and your own `location_aliases` in
`preferences.yaml` count too, as whole words only; yours count in any state.

A place or title that is only written vaguely never hides a job (CH-290): a job the board lists as remote,
in "United States" or at "Multiple locations" passes with a flag, an office only the board names counts,
"Boston" covers Cambridge, Somerville and Brookline, MA, and "Technical Staff" isn't the level "staff".

A wanted "MA" is every place listed with that state ("LA" and "DC" are the cities), and "Seattle area" or "Greater Chicago" the city (CH-349). An office that only
another source's copy of the job lists counts too, and a job read as hybrid passes with a flag when the board also lists
"Remote". A job no model has read yet is ruled out only by what `prefilter` is sure of; otherwise it waits. "Class of 2027"
passes with a flag for someone who graduates in the second half of 2026, unless the posting itself says January 2027.

## Posting age (CH-81)

Each card on the shortlist ends with one muted line, such as "Posted 24 days ago" (past
`stale_after_days`, default 21: "..., older than 3 weeks"). The age is the source's posting date when
its record has one (`age.py` lists the fields), otherwise the day Career Hub first saw the job. An
old posting is ordered slightly lower (`stale_penalty_points`, default 5 of 100) but keeps its score
and is never hidden. See [ADR-0036](../../../../docs/decisions/0036-posting-age.md).

## Scoring v2 (CH-114)

Scoring (`score_job_v3.md`) sees every extracted fact except nice-to-have skills ("unknown" stays
unknown), your preferences (locations, remote, salary, start window), and your degree, expected
graduation, and `also_qualified_fields`. It treats new grad, entry level, associate, and 0 to 2
years as equal, counts adjacent fields, and scores internships like any job. Nice-to-have skills
cannot change a score; they go to the tailoring notes instead. `hub profile show` suggests a
"qualifications" rubric criterion if yours has none (it never edits the file).

## Eligibility filters (CH-113)

Besides the constraints above, three eligibility rules can filter a job, each with its reason:
the **degree level** it requires (above your highest completed or in-progress degree, unless it
accepts equivalent experience, which only makes it "uncertain"), a **graduation window** that
excludes your expected graduation date, and **US citizenship** if you set `work_authorization` in
`preferences.yaml` to something other than `us_citizen`. A clearance is always only "uncertain".
Degree *field* and job *level* (new grad, entry, internship) never filter. `internship_rank_penalty`
(0 to 10, default 0) ranks internships a little lower without changing their score, and the page
says so. `also_qualified_fields` lists fields you count as your own (used by scoring, CH-114).

## Places (CH-120)

`places.py` reads location text ("Munich, DE", "Remote - EU") into city, region, and an ISO
country code, with no model call. Unreadable text keeps its original and an unknown country;
`DE`/`CA`-style codes are read as a US state unless the city is a well-known foreign one. The
location filter now also matches by country, so a preference of "Germany" matches "Berlin,
Germany" and "Munich, DE". Decision (flagged for Nicholas): places are parsed when needed rather
than stored in a new column, so there is no migration and no re-extraction; the parser is cheap
and deterministic. CH-121 (grouping) and CH-122 (work-visa flags) can use `parse_places` directly.

### find-boards safeguards (CH-213)

A one-word guess left after dropping words from a longer name ("Quantum Machines" to `quantum`) is never tried,
a board counts as the company's only if every distinctive word of the name appears in it, and a board already
held by one target is listed as uncertain for any other target instead of being proposed twice.

When a job board doesn't answer, the search says so instead of "No board found", and it stops at once when none
answers, as with no internet (CH-256).

`hub targets find-boards` prints a first line with the longest it could take, then "Checking <name> (3 of 44)..."
and the result for each company (CH-214). Ctrl-C keeps the boards found so far.

## Deadlines and closings (CH-296)

- A deadline written without a year ("by February 1") is saved as the first such day after the posting date,
  or as one that had just passed: a board's posting date can be an edit made after the deadline (CH-303). When an
  edited posting still gives the same day, its year stays too, for 180 days. A day more than 180 days before the
  job was first seen is not meant: one posted last fall and still open in December closes next January (CH-327). A start year the text doesn't give isn't used.
  A year the posting states is believed. Before this, a guess of last year sent the job to the end of every
  list. Deadlines saved with that guess are corrected once, on the next run, without a model.
- A posting too long for a model keeps its last lines, where a source's pay, work mode and contract are; scoring
  keeps them too (CH-345).
- When the company's own board has closed a job and the search site's list no longer has it, its copy there
  closes the same night instead of after 14 days. While the search site still lists it, the copy stands in
  (ADR-0025), unless the board has another open posting of the same role with its own card (CH-345).
  That holds too when the search site had the job first, unless you track it (CH-360).
- The Tracker says when a posting you haven't applied to has closed.

## More than one Muse search (CH-310)

A source is known by its address. For a second search, end the address with a name for it, for example
`hub sources add themuse "Muse data" "https://www.themuse.com/#data" --category "Data Science"`. Adding other
options to an address that is already saved changes nothing, and the command says so.

## Certain before hiding (CH-311)

A model's reading can be slightly wrong, so a job is only noted, never hidden, when the posting itself casts
doubt: a graduation window whose year isn't in the text, a bachelor's named as an alternative to a higher degree,
"U.S. person" or "permanent resident" for someone authorized to work, and a title that offers an early level
beside an excluded one ("Intern/New Grad", "Engineer I/II"). Criterion names in a score count without the weight
or punctuation a model copied along. Lever's own pay fields are read, as Ashby's are.

Since CH-312 also: levels joined by commas or dashes ("I, II, III", "Junior - Senior"), a place that names your
city after a country, an office or another city ("United States - New York"), a graduation year only when the
sentence is about graduating, and an office listed beside "Remote" when you turned remote off. The visa note
uses the listed place when the text names only a city.
