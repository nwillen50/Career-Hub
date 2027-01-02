# `careerhub.profile`

Who the user is and what they want (build step 3, epic CH-18). Everything here is Personal data.

| Module | What it does | Ticket | Status |
| --- | --- | --- | --- |
| `models` | `ProfileDoc`, `Preferences`, `HardConstraints`, `Timeline` | CH-55 | Built |
| `files` | Finds and reads `profile.md` and `preferences.yaml` | CH-55 | Built |
| `edit` | Changes a profile file for the user: keeps comments and a copy, never overwrites a newer file | CH-298 | Built |
| `linkedin` | Imports `Connections.csv` into `Person` and `Company` rows | CH-56 | Built |
| `rubric` | `rubric.yaml`: versioned criteria, weights, descriptions; writes the starter one when asked | CH-57 | Built |
| `inputs` | Finds the LaTeX resume and the transcript PDF | CH-57 | Built |
| `profile` | `load_profile()` assembles everything; `format_profile()` prints it | CH-57 | Built |
| `documents` | Reads the text of a resume or transcript: PDF, Word, LaTeX, text | CH-90 | Built |
| `pdf_order` | Reads two kinds of PDF page in order: dates a browser drew first, and terms side by side | CH-387 | Built |
| `extract` | Resume and transcript into facts for you to review | CH-91 | Built |
| `facts` | Accept or reject those facts; scoring uses only accepted ones | CH-110 | Built |
| `eligibility` | Your highest degree, graduation date, and work authorization | CH-113 | Built |
| `readiness` | Whether the profile is complete enough to switch scoring on | CH-102 | Built |
| `changes` | Whether a profile edit is big enough to score jobs again | CH-115 | Built |
| `redact` | Removes your name and contact details from text before a model sees it | CH-107 | Built |
| `addresses_abroad` | French, German and British street addresses, for `redact` | CH-313 | Built |
| `contact_names` | Other people's names: every form one is written in, and removing them | CH-308, CH-313, CH-319 | Built |
| `evals` | `run_profile_eval`: how well made-up resumes and transcripts are read | CH-110 | Built |

## Files (in the data folder, `profile/`)

`profile.md`: YAML front matter between `---` lines, then free text.

```markdown
---
name: Jane Sample
education:
  - {school: Example University, degree: BS Computer Science, graduation: 2027-05-01}
skills: [Python, SQL]
interests: [machine learning]
---
Anything else Career Hub should know.
```

`preferences.yaml`:

```yaml
hard_constraints:
  locations: ["Boston, MA"]     # empty means anywhere
  remote_ok: true     # fully remote jobs pass from anywhere
  hybrid_ok: true     # hybrid jobs pass only in one of your locations
  onsite_ok: true     # onsite jobs pass only in one of your locations
  min_salary_usd: 90000
  excluded_companies: [Acme]
  excluded_title_words: [senior, vice president]   # a phrase matches only as a phrase
timeline: {earliest_start: 2027-06-01}
weekly_time_budget_hours: 6
company_aliases: {"Old Name Labs": "New Name"}   # optional; loops are rejected
```

A missing file gives `None` (the caller reports it). A malformed file raises `ProfileFileError`
naming the wrong *fields*, never their values. Unknown keys are errors, so typos aren't ignored.
See [ADR-0008](../../../docs/decisions/0008-profile-files.md).

## LinkedIn import

`hub people import-linkedin [file]` (`import_connections(session)`) reads `inputs/linkedin/Connections.csv` (an unzipped LinkedIn data
export; the notes lines before the header row are skipped). People are matched by profile URL, or
by name and company, so re-importing adds no duplicates. It refreshes only title and company,
and fills in an email where none is saved (one you corrected stays; a blank cell never
erases anything on someone from your alumni list); your notes and "how I know them" are never touched, and nobody is deleted. A missing file
returns `ImportReport(found=False)`. No scraping: the export is the supported path (PRD).

## `hub profile show`

Run `uv run hub profile show`. It prints the parsed profile, the rubric, which resume and
transcript files were found, how many LinkedIn people are imported, and a "Missing" list. It never
prints resume or transcript text. Missing inputs don't stop it; an invalid file does (exit code 1).
`rubric.yaml` looks like:

```yaml
version: 1
criteria:
  - {name: field, weight: 3, description: The work matches the fields I want.}
```

See [ADR-0009](../../../docs/decisions/0009-profile-assembly.md).

## Preferences added by CH-113

`preferences.yaml` also takes `also_qualified_fields: [...]` (fields you count as your own),
`internship_rank_penalty: 1` (0 to 10; ranks internships lower without changing scores), and
`work_authorization: us_citizen | work_authorized | needs_sponsorship` (so jobs that require US
citizenship can be checked; unset, they are only marked uncertain). `eligibility.py` reads your
highest degree and expected graduation date from `profile.md` and your accepted facts. A degree it
can't read (write "BBA" or "Bachelor of ...", not only the subject) may be your highest, so then no job is
filtered for its degree. A US citizen or someone authorized to work there can always work in the US,
whatever `work_rights` says.

## The other preferences

| In `preferences.yaml` | What it does | Without it |
| --- | --- | --- |
| `hard_constraints.location_aliases: {"New York, NY": ["the city"]}` | Other names postings use for one of your places, added to the built-in ones | Only the built-in ones |
| `hard_constraints.hide_no_visa_abroad: true` | Hides a job in a country where you can't already work, only when its posting says it won't sponsor a visa | Shown, with a flag |
| `timeline.latest_start: 2027-09-01` | With `earliest_start`, when you want to start; scoring reads both | Not considered |
| `school_aliases: {"Tufts University": ["Jumbo U"]}` | Other names for a school, so its alumni count as yours | Only the school table |

A line left empty (`locations:`) counts as not set.

## Reading documents (`documents.py`)

`read_document(path)` returns a document's text, format, page count, and problems. It reads `.tex`,
`.pdf`, `.docx`, `.txt`, and `.md` anywhere, and `.doc`, `.rtf`, `.odt` on a Mac (through
`textutil`). `.pages` and scanned PDFs come back with a problem that says what to do. It never
raises on a bad file and never quotes the document in a problem. `inputs/resume/` and `inputs/transcript/`
each take one file of any supported type. A LaTeX resume may be split into several files (`\input{sections/work}`):
they are put in place, and only files inside the resume's folder are read (CH-336). See [ADR-0030](../../../docs/decisions/0030-document-reader.md).

## Text sent to models (`redact.py`)

Anything of the user's own that goes into a Personal-tier prompt (profile text, resume, and later
profile extraction) passes through `personal_text`: emails, links, and phone numbers become
`[email]`, `[link]`, `[phone]`, and the name becomes `[name]`. Names match whole words only. "O'Brien" matches with any
apostrophe or none, "Sample, Jane" and "Nicholas (Nick) Willen" match by their parts, and a two-letter
nickname ("TJ") only with the same capitals (CH-306). "Müller" and "Mueller" are one name. Labelled birth dates
and SSN-shaped numbers go too. In a question, and in a page pasted as a job, full names are
removed: your contacts' ("[contact]") and yours, with a middle name, a nickname, or the last name first. A pasted
page loses emails, phone numbers, links to LinkedIn profiles and your usernames too (CH-348). In a question a contact's first name alone goes wherever it has a
capital letter ("Is Priya a good referral?", CH-333), except inside a longer name ("San Francisco"). One that is also a word, a city or a month goes only where the
sentence is about a person ("ask Grace"), and one that is part of a saved company's name stays where it may be the
company ("How is Harvey?"). Without the capital, "is priya a good referral" is not caught.
A bare last name ("Professor Raman") stays, and so does a birth date a PDF puts more than one line below its heading. A username made of
your name ("jsample99") goes. A domain with a capital ("Booking.com") is an employer and stays, unless it has your
name in it. List
nicknames and handles in `profile.md` front matter under `aliases:` (for example `["Nick",
"nwillen50"]`) and they are removed too.

Two more rules hold for everything personal (CH-319):

- **No name in `profile.md`, nothing is sent.** With the name blank or still "YOUR NAME", there is
  nothing to look for, so the nightly run reads no resume or transcript, and scores nothing. `hub eval`
  skips the ranking and the pairs, and a question or "Check the effect" asks for your name first (CH-324).
  A page you pasted isn't read either until your name is there, because it may show it (CH-348).
- **Your contacts' full names are removed from the whole prompt** (`request_without_contacts`), also
  where they stand in About, a rubric line, or your resume's references. Pasted pages are cleaned
  again each night, because contacts are often imported after the first jobs are pasted.
  They go after your whole name and address, which may hold one ("48 Grace Hill Road"), and before the single
  parts of your name, or "Maya Lindqvist" would be left as "[name] Lindqvist". The evals
  score in a scratch database, so they take the contacts from yours, and clean every posting they read (CH-324).

`redact.redact_public_contacts` is for postings from a board (CH-374): a recruiter's email, phone, LinkedIn profile, and a name
beside one. Labelled IDs ("Passport No: ...") are removed from your own text and from pasted pages too.

`redact.transcript_text` is for transcripts: it also removes student ID numbers, birth dates,
SSN-shaped numbers, and street addresses before contacts and the name. `hub profile show` reports
only each document's format, page count, and character count, plus any reader problems.

## Understanding the documents (`extract.py`)

The nightly run (when a `profile_extract` route exists) reads the current resume and transcript with
a Personal-tier model after redaction, and saves what it found as **pending** facts, keyed by the
file's hash so an unchanged file is never read twice. Nothing counts until the user accepts it
(review commands: CH-110). See [ADR-0031](../../../docs/decisions/0031-profile-extraction.md).

### Reviewing facts (`facts.py`)

`hub profile facts` lists what was read; `hub profile facts accept <n|all>` or `reject <n>` decides.
Accepted facts (newest per document) are added to the profile text for scoring and tailoring, after
redaction; what you typed in `profile.md` wins. See
[ADR-0032](../../../docs/decisions/0032-accepting-extracted-facts.md).

## Readiness (`readiness.py`)

Scoring and tailoring stay off until `hub profile ready` passes its checklist (education with an
expected graduation, at least 1 skill (`profile_min_skills`, ADR 0044), interests or About, a readable resume, a
`preferences.yaml` (its places may be empty: anywhere), a rubric; accepted resume facts count). `hub profile ready --off` switches it off
again while you make big changes. Until it is on, `hub nightly` still ingests, reads, and filters, and
the shortlist page says what is missing. See [ADR-0037](../../../docs/decisions/0037-profile-readiness.md).

## The weekly plan's settings (`plan:` in `preferences.yaml`)

Every field is optional; these are the defaults, and `hub plan` shows which values are yours:

```yaml
plan:
  apply_minutes: 90        # time set aside per application (10 to 480)
  outreach_minutes: 30     # per outreach message (5 to 240)
  daily_share: 0.5         # most of the weekly budget one day may take (0 to 1)
  min_gap_minutes: 30      # free gaps shorter than this are ignored
  tasks_per_plan: 5        # how many shortlisted jobs the plan covers (1 to 20)
  working_hours:
    start: "09:00"         # 24-hour HH:MM, every day...
    end: "21:00"
    weekdays:              # ...unless a weekday says otherwise (mon..sun); one with only a start keeps the usual end
      sat: {start: "11:00", end: "17:00"}
      sun: off             # a day off: nothing is planned
```

Bad values are rejected with the field name (never the value). The working window has one source of
truth: nothing else has its own default hours.


## Re-scoring only for meaningful changes (CH-115)

`changes.py` keeps a private snapshot of the profile as of the last scoring run
(`profile/scored-snapshot.json`). Scoring and tailoring re-run only when it has changed
meaningfully: a list item (skill, school, location, date) added, removed, or changed by more than
`score_typo_distance` letters (default 2), or at least `score_free_text_change_percent` (default 5)
of the words in About or the accepted resume facts changed since the snapshot (a typo fixed in a word
doesn't count). Small edits add up.
`hub profile show` says whether the next run will re-score and why; `hub score --all` forces it, and
removes saved model answers so every job gets a new one. Any change to `rubric.yaml` also counts, with
or without a new `version` (CH-285).

The snapshot holds only what a model would be sent (it goes through `personal_text`: no name, email,
phone, or link), is written whole-or-not-at-all, and its epoch starts at the current time so a lost
file never reuses an old epoch. Numbers and dates in a line, and short or symbol-different skills
(`R`/`Go`, `C`/`C++`/`C#`), are never treated as typos. Nor is a short word in a longer line: `BS Physics` to
`MS Physics`, or `Portland, OR` to `Portland, ME`, scores again (CH-329). The first nightly run after this change
scores and tailors existing jobs once more, because the input hash now carries the epoch.
One decisive edit inside a long About or facts text waits until the 5 percent is reached;
`hub score --all` forces it sooner.

Accepted facts take at most 3,000 characters of a prompt. When there are more, projects, courses and each
job's points are shortened; education, GPA, skills and awards come first. The pages where you review
facts show all of them.

## Education from the resume (CH-212)

Prompt `profile_extract` v2 reads graduation as the end of the date range as written ("Aug. 2023 -- May 2027
(Expected)" gives "May 2027") and sets `level` to "bachelor" for an undergraduate college that lists
concentrations instead of a degree name. `parse_graduation` turns "May 2027", "2027-05", "Spring 2027" (May) and
"Fall 2026" (December) into the first of the month; a year alone or an unreadable string stays missing.
Accepted education facts now satisfy the readiness check and feed the eligibility filters (profile.md wins), and
`hub profile show` counts accepted facts, marking them "(from your resume)".
