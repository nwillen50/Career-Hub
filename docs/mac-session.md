# Mac session checklist

Checks that only work on Nicholas's real Mac. Cloud sessions build everything else with test doubles
(Keychain, launchd, EventKit, notifications) and rely on CI's macOS jobs. Run these in order in a
local Claude Code session (`uname -s` prints `Darwin`). Never copy anything from
`~/Library/Application Support/CareerHub` into the repo, a PR, a log, or the board.

Record each result on the matching ticket or ADR. Tick the box when it passes.

## 0. Setup

- [ ] Before an update, make a copy (CH-264, CH-356): the first command after it upgrades the database and makes no backup
  first, and the menu-bar icon runs one every minute. Stop `hub web` (Ctrl-C) and quit the menu-bar icon, then copy the database:
  use the commands in step 8 of [`setup.md`](setup.md), up to `cd -`.
- [ ] `git pull` on `main`, then, before anything else, `uv sync --group dev --extra menubar --reinstall-package sqlcipher3` (without
  the extra, uv removes the menu-bar library again; without the last part, the database package can go missing, CH-358). If the schedule was
  installed before, run `uv run hub schedule install` again and for each job it says "Updated",
  paste both lines it prints; for one it says "Wrote", only the `bootstrap` line, which starts it. If a second line says "Bootstrap failed: 5", wait 5 seconds and run it again. Note it
  on CH-339 if that happens.
- [ ] CH-330: `uv run hub models routes` prints your routes. If it says that `settings.json` has a problem, correct the
  name it gives: before #270 a misspelled task or model name was ignored.
- [ ] CH-358: `uv run python -c "import sqlcipher3; print(sqlcipher3.sqlite_version)"` prints 3.51.3 or later. The next step opens
  your real database with it; if that fails, note the message on CH-358 and use the copy you made.
- [ ] CH-264: run `uv run hub web`. Success: Tracker and Contacts still show everything.
- [ ] `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest` all pass.

## 1. Keychain (core, ADR-0001)

- [ ] `CAREERHUB_TEST_REAL_KEYCHAIN=1 uv run pytest tests/core/test_secrets_real_keychain.py`
  passes. Success: the test creates, reads, and removes a throwaway Keychain item; a prompt may
  appear once, click Always Allow.
- [ ] `uv run hub profile show` creates the database key on first use. Success: no error, and
  Keychain Access shows one Career Hub item.

## 2. Model keys (CH-54, owned by Nicholas)

- [ ] `uv run hub models list` then `uv run hub models add <anthropic|openai|gemini>`
  (for gemini only, add `--tier free` or `--tier paid`). It asks for the key; paste it at the prompt only. Success: the key shows up in
  Keychain Access, never in `settings.json`, never printed.
- [ ] `uv run hub models routes` shows each task on the model you expect.
- [ ] `uv run hub cache clear` prints how many saved answers it deleted.

## 3. Nightly job with launchd (ADR for CH-71)

- [ ] `uv run hub schedule install` writes one `~/Library/LaunchAgents/<label>.plist` (mode 644) for each
  job (`com.careerhub.nightly`, `com.careerhub.notify` and `com.careerhub.catchup`, unless your settings turn one
  off or add one) and prints `launchctl` commands for each.
- [ ] Run each printed `launchctl bootstrap gui/<uid> <plist>` command. Success: no error. In the steps below,
  `<label>` is `com.careerhub.nightly`.
- [ ] `launchctl print gui/$(id -u)/<label>` shows the job. Then
  `launchctl kickstart gui/$(id -u)/<label>` runs it now (plug the Mac in first; on battery it skips). Success: the
  shortlist page is written, `logs/nightly.out.log` in the CareerHub data folder ends with the run's summary
  ("Sources: ...", "Shortlist: ...") without "run failed", and `nightly.err.log` has no traceback. `careerhub.log`
  stays empty when nothing went wrong.
- [ ] The job works with the laptop locked and without a terminal open (the Keychain item allows
  the job's Python).
- [ ] `launchctl bootout gui/$(id -u)/<label>` removes it cleanly. Then run its `bootstrap` line again, or no night runs.

## 4. Apple Calendar through EventKit (CH-83, ADR-0040)

- [ ] Set `"use_apple_calendar": true` in `settings.json`. In the Terminal app, not in the Claude app, run
  `uv run hub plan`. The macOS calendar permission prompt shows on first use. Allow it, then run it again. Success:
  both plans avoid the same busy times. To be asked again: `tccutil reset Calendar com.apple.Terminal` (without the
  name, every app loses its permission).
- [ ] Success: suggested blocks avoid your real busy times; event titles are never printed or
  stored (free/busy only).
- [ ] After the menu-bar icon is set up to start at login (below), with no `hub web` running, choose **Open Today** and
  open Plan. Note on CH-339 whether it reads your calendar, says that it can't, or the page stops working
  (`ls ~/Library/Logs/DiagnosticReports | grep -i python`). The icon's Python may not be allowed to ask. If so, open
  Plan from `uv run hub web` in Terminal.
- [ ] Check which EventKit access call exists on this macOS version
  (`requestFullAccessToEventsWithCompletion_` on macOS 14 and later). Record the result in
  ADR-0040.

- [ ] CH-322: with the Birthdays or a holiday calendar on in Apple Calendar, open Plan. Success: a day with a birthday or
  holiday still gets suggested blocks. If a whole day is empty, note which calendar it was.

## 5. End to end on real data

- [ ] Fill in About you and your rules on the Profile page, press **Use the starter criteria**, and put your
  resume in `inputs/resume/` in the CareerHub data folder (not the repo). Then
  `uv run hub profile ready`. Success: it says "Scoring is on".
- [ ] Put LinkedIn's `Connections.csv` in `inputs/linkedin/` and run
  `uv run hub people import-linkedin` (CH-231). Success: it says how many people it added, they
  appear on the Contacts tab, and a second run adds none.
- [ ] Import an alumni list (`hub people import-alumni <file> --group "Your school" --preview` first).
- [ ] Approve one source (`hub sources list`, `hub sources approve <id>`), then
  `uv run hub ingest greenhouse --company <board>`.
- [ ] `uv run hub nightly`, then open the shortlist page. Check explanations, warm paths, and the
  weekly plan make sense.
- [ ] `uv run hub profile facts` (or the Profile page) now shows what that run read from your resume. Accept or
  reject it. The next run scores the jobs again with those facts.
- [ ] After the nightly run, `uv run hub backup list` shows a backup. Then
  `uv run hub backup restore <that file> --to ~/Desktop/ch-restore-test`. Success: it says the
  integrity check passed and the row counts match, and your live data is untouched. Don't run the
  command it prints; it is for a real restore. Delete the test folder afterwards. This is
  the once-per-release restore test in CONTRIBUTING.md.

## 6. The local web app and attention (CH-138 to CH-147)

- [ ] `uv run hub demo` makes `~/Library/Application Support/CareerHubDemo` and prints a link. Success:
  every page shows the "Demo data" strip, about 30 invented jobs are in Browse, the best few on Today, and
  nothing in `~/Library/Application Support/CareerHub` changed. `hub demo --reset` rebuilds it.

- [ ] `uv run hub web` prints a link like `http://127.0.0.1:8765/?t=...`. Open it in your browser.
  Success: Today opens with your real top jobs; Plan, Tracker and System status open; a page
  loaded from any other address (try `http://localhost:8765/today` without the token) says to
  open the link.
- [ ] On Today, press Interested on a job. Success: the card is replaced by a note with Undo; the
  job is gone from Today after a reload and is in the Tracker as Interested.
- [ ] System status shows your models and this month's spend.
- [ ] CH-334: in Safari, move along the main tabs with Option-Tab. Success: a light outline shows where you are. On
  Contacts, type `someone at example` as an email and press Save. Success: the reason shows under that field.
- [ ] `uv run hub attention --json` prints the counts the menu-bar icon will show (counts only).
- [ ] Open Script Editor, run `display notification "test"` once and allow notifications. macOS shows Career Hub's
  banner in Script Editor's name, and hides it without a word if that isn't allowed.
- [ ] `uv run hub attention --notify` shows one banner on this Mac and a second run the same day
  shows nothing. Check whether clicking it can open Today without a signed app (CH-33 spike); if
  not, the menu-bar icon alone is the fallback.
- [ ] The menu-bar helper (CH-146's Mac half): an icon with the count, "!" before the
  count after a failed run, and the menu items "Open Today" and "Quit".

## 7. Schedule and the later web tabs

- [ ] CH-165: set `"midday_refresh_on": true` in settings.json, run `uv run hub schedule install`,
  and check it wrote both `com.careerhub.nightly.plist` and `com.careerhub.refresh.plist` and
  started nothing. Start the refresh: paste its `bootstrap` line, or both lines if it
  says "Updated". Success: at
  12:30 the System status tab shows a `refresh` run, and the shortlist page
  updates without new scores.
- [ ] CH-233: `uv run hub schedule install` also writes `com.careerhub.notify.plist`. If it isn't loaded yet (section 3), paste its
  `bootstrap` line. Then run `launchctl kickstart gui/$(id -u)/com.careerhub.notify`.
  Success: one banner says what is waiting; a second kickstart the same day shows nothing. Only one is shown a day:
  if there was one today already (section 6, or at 08:15), first delete `attention-notified.json` in the CareerHub
  data folder. With nothing waiting there is no banner.
  `"morning_notification_on": false` in settings.json leaves the job out next time.
- [ ] CH-171: on the Contacts tab, your real LinkedIn contacts appear; edit "how you know them"
  for one person who also has an `alumni:` tag. Success: the tag stays. Log a contact with a
  follow-up date for today; it shows on Today and clears when you press Done.
- [ ] CH-168: set `ghost_after_days` low (for example 1) on a copy of your data and check an old
  Applied application becomes Ghosted after `hub nightly`, and changing it back sticks.

## 8. Needs open web access (not a Mac, but not possible from the cloud sandbox either)

- [ ] CH-126: check Y Combinator's terms and robots rules for the public company directory, and run
  `hub targets find-boards` on a sample of 30 YC companies. The cloud sandbox cannot reach
  ycombinator.com, so the spike could not be done overnight.

## 9. Later

- [ ] School job board saved-search emails (CH-129, then CH-128): forward one sample alert email
  (names removed) so the parser can be written against the real layout.

## Catch-up of a skipped night (CH-181)

- [ ] Run `uv run hub schedule install`, then, for the nightly and the catch-up jobs, paste both lines if
  it says "Updated", or only the `bootstrap` line if it says "Wrote". Do this check before 08:00, or first set `catchup_until` in
  `settings.json` to a time later today (and take it out again afterwards). Unplug the Mac and run `uv run hub nightly --if-plugged-in`.
  Success: it prints "Skipped: the Mac is on battery power", and System status shows
  "Skipped on battery at ...; no catch-up has run yet."
- [ ] Plug the Mac in before the cutoff (`catchup_until`, default 08:00) and wait up to 30 minutes
  (or run `uv run hub nightly --catch-up` yourself). Success: one full run happens, and System
  status says "Skipped on battery at ..., caught up at ...". Run `--catch-up` again: it says
  "nothing to do".

## Menu-bar helper (CH-191)

- [ ] `uv sync --extra menubar`, then `uv run hub menubar`. Success: an icon with a number appears in
  the menu bar; hovering shows words like "2 follow-ups due, 3 new top jobs". After a failed nightly
  run the text starts with "!".
- [ ] Choose **Open Today** from its menu with no `hub web` running. Success: your browser opens
  Today. Choose it again: the same page opens and no second server starts. With `hub web` already
  running in a terminal, a window says to use that
  window's link (CH-339).
- [ ] Set `"menubar_on": true` in `settings.json`, run `uv run hub schedule install`, paste the
  `bootstrap` line for `com.careerhub.menubar` (both lines if it says "Updated"), then log out and in. Success: the icon is
  there without a terminal. Quit from its menu: it stays quit until the next login.
- [ ] CH-275: rest the pointer on the icon for a second, a minute after it starts. Success: the words
  appear. Quit from its menu, then open `http://127.0.0.1:8765` in a browser. Success: nothing
  answers, because the icon stops the server it started.
- [ ] Note in the CH-33 spike whether a notification can be posted from this Python process.

## Model checks and the log (CH-209)

- [ ] `uv run hub models check` prints OK for each model with a key, or the short reason
  (`HTTP 401 (key rejected)`, `HTTP 400 (often no credit)`, ...). No key or prompt text appears.
- [ ] After `uv run hub nightly`, `~/Library/Application Support/CareerHub/logs/careerhub.log`
  exists (mode 600) and names any skipped model with its reason, and has no emails or keys.

## First big run: filters and pacing (CH-216)

- [ ] Run `uv run hub nightly` on your real data. Success: "filtered out N" in the summary
  counts every job your rules removed (those ruled out by title, company or place are never sent to a model), and
  the rest are read target companies first.
- [ ] If a free model hits its daily cap, the summary says so ("N jobs wait for tomorrow: a model's
  daily limit was reached") and the next night picks them up. Compare the cap with
  your Google AI Studio dashboard; the catalog's 12 per minute and 500 per day are estimates, so
  correct `catalog.json` if they differ.
- [ ] CH-376: with Ollama running and a job read by it, `ollama ps` shows a context of 8192 or more
  ([`model-setup.md`](model-setup.md), step 3). With 4096, long postings are cut without a word.
- [ ] Run `uv run hub nightly` a second time the same day (CH-220, CH-222). Success: the second run
  starts from the first run's request count (failed requests included) instead of zero; the count
  starts over at midnight Pacific, when Gemini's daily quota resets.
- [ ] In `careerhub.log`, a model skipped for the daily cap appears once per run with its reason,
  not once per posting; the run summary still counts every posting that waits.

## Evals and odd input (CH-227 to CH-232)

- [ ] `uv run hub models check` says OK for Gemini. (Before CH-227 a working Gemini key could show as
  failed, because its tiny test call was used up by thinking.)
- [ ] Label about 30 postings (Browse, "Label postings"), then run `uv run hub eval`. Success: it says
  how many model calls it will make and asks first; each eval prints a result and the cost is shown.
  Run it again: it says "same as the last run" and costs nothing.
- [ ] After a night with Gemini on a paid key, compare that night's cost in System status with Google's
  bill. CH-227 counts Gemini's thinking tokens at the output price.
- [ ] After `uv run hub nightly`, look in the summary for "could not be read and were skipped". A few are
  normal; if one company skips most of its postings, its format has changed, so file a bug.

## After a run that was cut off, and two apps at once (CH-258, CH-262)

- [ ] Start `uv run hub nightly`, close the terminal window partway, and wait two minutes. Success: the menu-bar
  text starts with "!", Today says the run was cut off, and System status lists it as "cut off". The next
  full run clears it.
- [ ] Open `hub web`, then `hub demo --port 8766` in the same browser. Success: both stay signed in.
- [ ] With a Tracker page open, stop `hub web` (Ctrl-C) and press Save. Success: a bar says "Not saved" and
  VoiceOver reads it out.

## Buttons that send a plain form (CH-248)

- [ ] In Safari (and Chrome, if you use it), press **Follow** on a job, **Keep this plan** on Plan, and
  **Approve** on System status. Success: each one works. Before CH-248, Chrome showed "Request refused".

## Keyboard shortcuts (CH-239)

- [ ] On Today, press `j` twice, then `i`. Success: the second card is marked Interested and stays in
  focus; `j` goes to the next one. `x` opens the reasons, Enter picks the first.
- [ ] With VoiceOver on, the card is read out when `j` moves to it. If the keys clash with VoiceOver, the
  "Turn keyboard shortcuts off" button stops them.

## Copy buttons on Contacts (CH-204)

- [ ] In `hub web`, open Contacts. Point at one email: only its copy icon appears (not the phone's).
  Click it, paste somewhere: the exact email. "Copied" shows for about 2 seconds.
- [ ] Tab to a phone value: its copy icon appears; press Enter; paste. With VoiceOver on, "Copied" is read out.

## Runs, sleep and the morning notification (CH-274, CH-275, CH-277)

- [ ] While `uv run hub nightly` works in one window, run it again in another. Success: the second says "A
  run is already in progress", and `pmset -g assertions` lists `caffeinate` until the first one ends.
- [ ] Set the wake time from step 7 of [`setup.md`](setup.md), leave the Mac plugged in with the lid open,
  and let it sleep. Success: in the morning, System status shows a run that started at 02:00 and
  finished. Try one night with the lid closed too, and note on CH-277 whether it ran.
  Also run `pmset -g log | grep -E ' (Wake|DarkWake|Sleep) ' | tail -30`. There must be no Sleep between the wake and the
  end of the run. If there is, note it on CH-339: the Mac fell asleep again before the run began.
  Count the DarkWake lines too, and look at `pmset -g assertions` during a run: `PreventSystemSleep` must be 1 (CH-381).
- [ ] CH-381, after `hub schedule install`: `xattr ~/Library/LaunchAgents/com.careerhub.*.plist` prints no
  `com.apple.quarantine`; macOS 27 refuses files that have it. If it does, run
  `xattr -d com.apple.quarantine <file>` and start the job again.
- [ ] CH-381: note the name that System Settings, General, Login Items & Extensions shows for the jobs, and that it is on.
  With the icon on, check System Settings, Menu Bar as well.
- [ ] CH-381: note what `readlink -f .venv/bin/python` prints. When it changes, macOS asks for the Keychain again:
  run `uv run hub attention` and choose Always Allow before the next night.
- [ ] CH-323: open the Mac on battery after 08:00, without having plugged it in. Success: the notification, the icon's
  tooltip and Today all say that last night's run was skipped on battery. Run `uv run hub nightly`: the line on Today is gone.
- [ ] Shut the lid on battery before 02:00 and open it, plugged in, after 08:15. Success: one
  notification, about last night's run, once that run has finished.
- [ ] Change `nightly_run_time`, run `uv run hub schedule install`, and paste the two commands it prints for
  that job. Success: `launchctl print gui/$(id -u)/com.careerhub.nightly` shows the new hour. Note what
  the first command says when the job isn't loaded.

## Your real resume and calendar (CH-266, CH-268, CH-270)

- [ ] After the first run that reads your resume, open Profile. Success: every job, school and skill of
  yours is there, and none is run together or cut. If something is missing, note its format on CH-270
  (never the text).
- [ ] After 8 p.m., with an all-day busy event today, run `uv run hub plan`. Success: nothing is suggested
  for tonight.

## Calendar names and two tabs (CH-287, CH-288)

- [ ] CH-326: if you use `calendar_files`, open Plan with your real exported calendar. Success: no line says that some
  events can't be read. If one does, note which app the file came from (never an event's text).

- [ ] With `use_apple_calendar` on, put a name that doesn't exist in `apple_calendars` and open Plan. Success:
  a warning names it. Put the right name back: the warning goes and your events are avoided.
- [ ] Open the Tracker in two tabs. Change a status in one, then save a next step in the other. Success: both
  changes are kept.

## Your first real nights (CH-305)

- [ ] After the first full run, open Today. Success: no US job says you need a work visa for the United States
  once "Working in the United States" is answered in your rules.
- [ ] Mark one job Interested and open Plan. Success: applying to it is in the plan before jobs you didn't choose.
- [ ] After updating, open the app once before the next night (CH-307). Success: Today, Tracker and Contacts show
  what they showed before, and no job is listed twice.

## Editing your profile in the app (CH-298)

- [ ] On Profile, press **Edit** beside About you, add a skill and save. Success: `profile.md` has it, your
  comments are still there, and a `profile.md.before-...` copy sits beside it. If jobs were scored before,
  the page first says that the next run scores them again.
- [ ] With VoiceOver on, clear your name and press Save. Success: it lands on the name box and reads the
  mistake. Nothing was saved.
- [ ] Press **Edit** beside your rules, add a place and save. Success: the place is in `preferences.yaml`, your
  comments and the settings the form doesn't show are still there.
- [ ] CH-314: with VoiceOver on and jobs scored before, add an interest and press Save. Success: it reads "Not
  saved yet" and what changed, and nothing was saved until you press Save again.
- [ ] CH-313: paste a job page from LinkedIn while signed in (Browse, "Add a job by link"), then open the job.
  Success: your name and the people it lists show as "[name]" and "[contact]", and the description is whole.
- [ ] CH-318: after the first `uv run hub nightly`, look at the summary. Success: about as many jobs are scored as
  passed your filters, only a few "could not be understood or scored", and `careerhub.log` doesn't repeat "reply had
  no usable text". Open three scored jobs: the reasons should fit the posting (Claude is asked for low effort).
- [ ] CH-356: with the schedule installed, open the Mac on a morning after a normal night. Success: the notification says nothing about
  a run that did not start. If it does although System status shows last night's run, note both times on CH-356.

## Back, and a refused change (CH-362)

- [ ] In Safari, open Tracker, open an Interested job from it, press **Applied**, then Back. Success: the Tracker says Applied. (Checked in
  Chromium only; Safari keeps pages in its own way.)
- [ ] On Contacts, type "call me" as a phone number and press Save. Success: the reason is under the phone box, and VoiceOver reads it.

## Real postings and real boards (CH-366, CH-368)

- [ ] On System status, open the link of each approved job board. Success: each is the company you follow. Look closely at
  companies with an everyday word as their name ("Form", "Rise", "Pearl"). If one is a stranger's, press **Stop using**.
- [ ] After a full run, open Browse, show the filtered-out jobs, and read the reasons of about 20. Success: each one really is ruled
  out by your rules. If a good job is there, note its wording (not its company) on CH-366.
- [ ] Open a job you have on a company's own careers site, copy its address and add it under Browse, "Add a job by link". Success: it
  opens the job you already have.

## Real models, files and places (CH-376, CH-383, CH-385)

- [ ] `uv run hub models check` after the update. Success: each model you have a key for answers. The cheap OpenAI model and the free Gemini
  one have new names since January, and only this shows that they are right.
- [ ] If your resume is LaTeX or a PDF printed from a browser, save it again so that its file changes, run `uv run hub nightly`, and read
  what it found on the Profile page. Success: employers, schools and dates are whole, and each date is at its own job.
- [ ] Count the jobs in Browse before and after the update. A few less is right: a job that two sites list with its place spelled
  differently is one now. Open one you applied to. Success: it doesn't show again on Today.
