# `careerhub`

| Module | What it does | Ticket |
| --- | --- | --- |
| `cli` | The `hub` command (run `hub` with no arguments for every command): profile, sources, ingest, targets, add-job, companies, models, cache, people and alumni, plan, shortlist, nightly, schedule | CH-57 to CH-112 |
| `catchup` | Decides whether to run a night that was skipped on battery | CH-181 |
| `power` | Whether the Mac is plugged in; keeps it awake during a run | CH-163, CH-277 |
| `menubar` | `hub menubar`: the menu-bar icon and Open Today (Mac only) | CH-191 |
| `evalrun` | `hub eval`: every eval in one command, compared with the last run | CH-232 |
| `demo` | `hub demo`: the web app on invented data in its own folder | CH-192 |
| `schedule` | Renders and writes the launchd job (`hub schedule install`); the user starts it | CH-71 |
| `pipeline` | `run_nightly`: ingest, understand, prioritize, write the page, back up | CH-70 |
| `modules/attention` | The count and error state the menu-bar icon shows | CH-146 |
| `modules/notify` | The one morning notification | CH-147 |
| `modules/conversation` | The Conversation panel: questions about ranked jobs | CH-158 |
| `modules/proposals` | Preference changes suggested in a conversation, applied only on Accept | CH-159 |
| `modules/rubric_proposals` | The same for rubric changes | CH-160 |
| `modules/source_proposals` | The same for job sources, saved as proposed | CH-161 |
| `modules/rubric_effect` | "Check the effect": the ranking eval before and after a rubric change | CH-172 |

`hub nightly` is what the scheduler runs. Problems in one source or job don't stop the others: a
posting that can't be read is skipped and counted, and the backup runs even if the page can't be
written (CH-229). The log names an unexpected error and its line, never its message, which may quote a
posting. The
run is marked failed only when nothing useful happened (every source failed, or the page couldn't
be written). See [ADR-0020](../../docs/decisions/0020-nightly-run.md).

## Scheduling (needs a Mac to finish)

`hub schedule install` writes one file for each job in `~/Library/LaunchAgents` (`com.careerhub.nightly`,
`.notify` and `.catchup` by default, `.refresh` and `.menubar` when switched on) and prints the `launchctl`
commands; it starts none of them. See
[ADR-0021](../../docs/decisions/0021-launchd-schedule.md).

A light midday job is available too: `hub refresh` fetches sources, reads new postings with free or
local models only, filters, and rewrites the shortlist page (no scoring, tailoring or backup). Set
`midday_refresh_on` to `true` (time: `midday_refresh_time`, default 12:30) and run
`hub schedule install` to write `com.careerhub.refresh.plist`; starting it is still your call.
