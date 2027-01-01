# `careerhub.web`

Pages Career Hub shows the user: the static nightly shortlist page, and the local web app
(`hub web`, on 127.0.0.1 only, FastAPI with server-rendered pages and HTMX bundled as a file;
ADR-0043).

| Module | What it does | Ticket | Status |
| --- | --- | --- | --- |
| `shortlist` | The nightly shortlist page: top 5 jobs with explanations | CH-69 | Built |
| `app` | The web app: routes, session link, Origin and CSRF checks, the tabs | CH-138 | Built |
| `today` | Today: top jobs, follow-ups due, deadlines this week, last run | CH-139 | Built |
| `job_detail` | One job: summary, visa flag, score breakdown, people you know there | CH-141 | Built |
| `tracker_view` | Tracker: applications, saved views, inline edits, CSV export | CH-142, CH-157 | Built |
| `people_view` | Contacts and Interactions tabs | CH-171 | Built |
| `plan_view` | Plan: suggested blocks, or the kept plan with progress | CH-143, CH-241 |
| `plan_actions` | Plan's buttons: keep a plan, mark a block done, make a new plan | CH-241 | Built |
| `status_view` | System status: runs, sources, spending, models, readiness, what waits on you | CH-144 | Built |
| `browse_view` | Browse tab: every open job (scored first, then those not scored yet), search, filters (score, company, place, mode, age, source, reactions, removed-by-filters), sort, paging, group by place ; `/browse/label` (`modules/jobs/labeling.py`) labels postings one at a time into `evals/ranking.yaml` | CH-187, CH-200, CH-201 | Built |
| `add_job` | `/add-job`: add a job by link, with the rules of `hub add-job` | CH-247 | Built |
| `source_actions` | Approve, reject, or stop using a job source from System status | CH-240 | Built |
| `profile_view` | Profile tab: what Career Hub knows about you, readiness, rubric, and facts waiting for Accept or Reject | CH-195 | Built |
| `profile_form` | `/profile/you`: edit `profile.md` in a form; mistakes beside their field, a warning before jobs are scored again | CH-298 | Built |
| `rules_form` | `/profile/rules`: edit the rules in `preferences.yaml`, with the code of `profile_form` | CH-298 | Built |
| `setup_view` | Get started page: each setup step, checked live | CH-203 | Built |
| `answers` | Gives the page that answers a form an address, so Back and reload can show it | CH-370 | Built |
| `plain` | Text a model wrote without its Markdown marks, and its first sentence | CH-367 | Built |
| `localtime` | Shows stored UTC times in your timezone | CH-193 | Built |
| `assets` | The bundled stylesheet and fonts (nothing is loaded from the web) | CH-105 | Built |
| `grouping` | Group by place (country, then city) on Today and the Tracker | CH-121, CH-170 | Built |
| Conversation panel | Questions, and proposals for preferences, rubric, and sources (Accept or Reject) | CH-158 to CH-161 | Built |

`hub shortlist build` writes `shortlist/index.html` in the data folder; bookmark it. The page is
static (no scripts, no external requests), escapes everything from postings, and links only to
http(s) addresses. See [ADR-0019](../../../docs/decisions/0019-shortlist-page.md).

## What a card shows

Each job card shows its score on the color of its tier, a one-sentence reason (with the full explanation and criteria
table folded away), the people you know there, tailoring notes when there are any, and small muted
lines at the bottom:

- **Posting age** ("Posted 3 days ago", with "older than 3 weeks" past the `stale_after_days`
  setting; older postings rank slightly lower, never hidden), ADR-0036. "First seen" when the source gives no date.
- **"via The Muse"** when the posting came from The Muse, which asks for credit.
- **"Same school"** on a contact who went to your school, and, when you set `linkedin_school_slug`,
  an **alumni search link** (built only; Career Hub never requests LinkedIn), ADR-0039.
- The internship ordering note when you set an internship penalty.

## Who to contact

Each job lists up to two people you know at the company (from `hub paths` rules, ADR-0023) with the
reasons, or says that you don't know anyone there yet. Names, titles, and reasons are escaped like
all page text. Your own `how_known` notes appear in the reasons, so the page stays in the private
data folder.

## Demo mode

`create_app(..., banner=text)` shows `text` in a strip above the top bar on every page. `hub demo`
(see `careerhub/demo.py`) uses it to label invented data "Demo data". Nothing else in the web app
knows about the demo: it reads the demo folder the same way it reads the real one.

Job cards on Today and Browse have a "Follow <company>" button (CH-198): it posts to `/jobs/<id>/track`, the same as the Job detail button, and makes network calls only when pressed.

The app sends `Referrer-Policy: same-origin`. With `no-referrer`, browsers send `Origin: null` with a plain
form and the Origin check refuses it (CH-248). Other sites still get no referrer.

Job cards have keyboard shortcuts (CH-239): bundled `static/shortcuts.js`. `j` and `k` move, `i`, `x` and `a`
react to the card in focus. They are off while typing, and a button on the page turns them off (kept in
the browser). The page tests check the markup; the script itself was checked in Chromium by hand.

When a card's or the Tracker's button is refused (the session ended) or the server doesn't answer, the bundled
`static/problems.js` shows "Not saved" and what to do in the `#problem` bar (CH-254). Typed text stays.

Contacts has a copy button beside each email and phone (CH-204): bundled `static/copy.js`, shown per value on hover or keyboard focus, hidden without JavaScript.

The Get started page (CH-203, `/get-started`, reachable from the Profile tab) lists setup steps 1 to 7 with a live done / not done check and the command or file that fixes each. The link `hub web` prints lands there until steps 1 to 7 are done; Today is never blocked, and the page changes nothing. Data: `setup_view.py`, built on the System status data.

## Pages left open, double clicks, slow answers (CH-287)

- A table row posts every field it shows. Each comes with a hidden `was_` copy, and `drop_unchanged`
  removes the ones the user didn't edit, so an old tab never undoes a newer change. Give any new
  editable row the same hidden fields.
- Saving one row swaps only that row (`hx-select`), so typing in the others stays. Give a row's controls ids,
  or the keyboard focus is lost after the swap (CH-309).
- Browse's page links carry `as_of`: jobs reacted to since page 1 was built keep their place, so none is skipped.
- An action pressed twice must do its work once: adding a job holds a lock, keeping a plan holds a
  lock, and the same contact logged within 10 seconds is one contact.
- Work that waits for a model or a website runs in a thread (a plain `def` route, or
  `run_in_threadpool`), so the other pages keep answering.

## Forms that edit a file (CH-298)

`profile_form` fills its boxes from the file and posts the file's version back. A box left as shown is never
written, so comments and layout stay. If the file is a different one by then, nothing is saved. The boxes and
messages come from `templates/form_fields.html`; the writing is `profile/edit.py`. See
[ADR-0053](../../../docs/decisions/0053-editing-the-profile-in-a-form.md).

Seen by whole journeys in a browser (CH-354): when a stopped source hides ranked jobs and nothing else is left, Today says so. Without
JavaScript, a refused change shows the Tracker again with the reason and what was typed. The note after Undo has the reaction
buttons. "Anywhere" is refused as a place, because an empty box means that.

A box that was refused says why right under it, is marked for a screen reader, and gets the focus, which also scrolls it into
view in a wide table (CH-362). Chromium puts ticked boxes and lists back on Back, even ones you never touched, over what another page saved
since; the Tracker, Contacts and the rules form turn that off with `autocomplete="off"`. Typed text in the Profile forms still comes back.

A page that answers a sent form can't be shown again by a browser: Back gave an error page and the typed text was lost. So every such page
gets an address of its own (`?shown=...`, `answers`), kept in memory for that session only (CH-370). In tests, `client.post` follows it.
