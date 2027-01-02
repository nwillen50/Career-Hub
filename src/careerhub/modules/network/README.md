# `careerhub.modules.network`

Who the user knows, and where (build step 7, epic CH-28).

| Module | What it does | Ticket | Status |
| --- | --- | --- | --- |
| `alumni` | Imports a user-provided alumni CSV into `Person` rows | CH-72 | Built |
| `people` | Find and tag people (`how_known`) | CH-72 | Built |
| `paths` | `warm_paths`: who you know at a company, strongest first, with reasons | CH-73 | Built |
| `layouts` | Reads an alumni or contact list in any common layout (CSV, TSV, Excel) | CH-100 | Built |
| `mappings` | Remembers the column mapping for each alumni file name | CH-116 | Built |
| `schools` | Which contacts share your school | CH-101 | Built |
| `schools_table` | School names, aliases, and related schools (`schools.yaml`) | CH-179 | Built |
| `interactions` | Logs contacts and follow-ups; edits how you know someone | CH-169 | Built |

LinkedIn connections are imported by `hub people import-linkedin` (`careerhub.profile.linkedin`,
CH-56, CH-231). Alumni come only from a
list you provide; nothing is scraped.

## Commands

```bash
hub people import-alumni alumni.csv --group "Your school"   # or a Group column; Name and Company
hub people find acme                    # by name or company
hub people tag 12 former manager        # how you know them
```

A person already known (same URL, email, or name at the same company) is not duplicated; the alumni
tag is added to what you wrote, never replacing it. See
[ADR-0022](../../../../docs/decisions/0022-alumni-and-tags.md).

## Warm paths

`hub paths <company>` lists who you know there, strongest first, with the reasons. Points: your own
words in `how_known` 3, an imported alumni group 2, a LinkedIn connection 1, contact in the last year
1, a recruiter title 1. See [ADR-0023](../../../../docs/decisions/0023-warm-path-rules.md).

## Alumni lists in any layout (CH-100)

`hub alumni import <file> --group "Example Physics"` (alias `hub people import-alumni`) reads CSV
(comma, semicolon, tab, or pipe), TSV, or Excel (`--sheet` to pick a sheet). Title rows above the
header are skipped, and columns are matched by synonym ("Employer", "Current Company",
"Organisation" are all the company). Only a name (or first and last name) and a company are required;
the group comes from a Group column or `--group`. Add `--preview` first: it prints how each column
was mapped (or "ignored") and how many people would be added, tagged, or skipped, with no names and no
changes. `--map company='Current Employer'` overrides one mapping. The synonym table is `SYNONYMS` in
`layouts.py`. See [ADR-0038](../../../../docs/decisions/0038-alumni-layouts.md).

## Same school (CH-101)

People can have schools (`hub people tag 12 --school "Tufts University"`, or a school column in an
alumni import). Someone at a company who went to one of *your* schools (from `profile.md` and your
accepted facts) gets "Same school: ..." and 2 points; an alumni-list member for the same school is not
counted twice. Names match loosely ("Tufts" is "Tufts University"; MIT, UMass... are built in; add
yours with `school_aliases` in `preferences.yaml`). Put `linkedin_school_slug` (for example
`tufts-university`) in `settings.json` and each shortlist card links to LinkedIn's alumni search for
that company. Career Hub only builds the link; it never visits it. See
[ADR-0039](../../../../docs/decisions/0039-same-school.md).

### Email and phone (CH-196)

The Contacts tab has Email and Phone columns, edited in place (blank clears one). Both are Sensitive: stored in the encrypted database, shown only on the local page, never sent to a model, never logged. The email gets a "Write" link (`mailto:`) that opens your own mail app; Career Hub sends nothing. An alumni import fills the email of the people it adds. For someone you already have it isn't filled in, so one you cleared stays cleared; a phone column in an import is not read yet.

### Similar school names (CH-179)

`schools_table.py` reads `schools.yaml`, a reviewed seed table (about 70 schools; the full IPEDS import is CH-199) of official names, aliases, branch campuses, and systems of separate universities. Matching tries it first, then the word rules, and your `school_aliases` win over both. A branch campus of your school (Penn State Behrend for Penn State) shows "Branch campus: Penn State" and gets 1 point; a separate university in the same system (UC Davis for UCLA) shows "Same system: University of California", 0 points, and ranks above no tie. A bare "University of California" matches no campus. An ambiguous short name such as PSU matches nothing until you settle it; `hub profile show` says which of your schools need that. See [ADR-0046](../../../../docs/decisions/0046-school-table-and-related-schools.md).

## Remembered column mappings (CH-116)

`mappings.py` saves the `--map`, `--sheet`, and `--group` given to `hub alumni import` per file name in `alumni-mappings.json` (private, header and field names only). A later import of a file with the same name uses them; flags given again win and update them; `hub alumni mappings` lists them and `hub alumni forget <file>` removes one. A header that no longer exists is a clear error, not a guess.

A quote that a CSV file opens and never closes would swallow every row after it, so such a file is refused, and the message names
the row (CH-351). The LinkedIn import does the same.
