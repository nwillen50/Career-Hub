# `careerhub.modules.plan`

Free time and the weekly time budget become suggested work blocks (build step 8, epic CH-29).

| Module | What it does | Ticket | Status |
| --- | --- | --- | --- |
| `freebusy` | `Interval`, `FreeBusySource`, `merge`, `free_windows`, `daily_windows` | CH-76 | Built |
| `ics` | `IcsCalendar`: busy time from an exported calendar file | CH-76 | Built |
| `weekly` | `plan_week`, `build_tasks`: suggested blocks inside the time budget | CH-77 | Built |
| `suggest` | `suggest_week`: settings, calendar files, and the shortlist into a plan | CH-77 | Built |
| `kept` | Keeps a plan for seven days and works out progress against it (ADR-0050) | CH-241 | Built |
| `apple` | Busy times from the Mac's Calendar app (times only) | CH-83 | Built |

Only *when* you are busy is read from a calendar: event titles, places, and attendees are never read
or kept. An event that can't be read is left out, and Plan says so (CH-326). One whose end or repeat rule can't be read is counted
as far as it can be, with the same warning (CH-351). Events that wrongly share one UID, as in some timetables, all count. Put the path of an exported `.ics` file in the `calendar_files` setting and your
`timezone` (for example `"America/New_York"`) in `settings.json`. Live Google and Outlook sync
needs app registration (CH-30). See [ADR-0026](../../../../docs/decisions/0026-free-busy-from-calendar-files.md).

## The weekly plan

`hub plan` suggests work blocks for the next seven days: apply to the top jobs (90 minutes) and
message someone you know there first (30 minutes), soonest deadline first, in your free time, within
the `weekly_time_budget_hours` in `preferences.yaml`, and never more than half the budget on one day.
Jobs you marked Interested get the budget before jobs that are only ranked; within it, the soonest deadline
comes first (CH-315). It only suggests: nothing is put on a calendar or sent. Tasks that don't fit are listed with the
reason. See [ADR-0027](../../../../docs/decisions/0027-weekly-plan.md).

In a plan you keep, a message is done once you log a contact with someone at that company (CH-384).
A message to someone is left out when the Tracker says you reached out about a job at that company, or
when any contact with someone there was logged in the last 30 days (CH-288).

Jobs in your Tracker that you haven't applied to are planned first, those closing within a week before the
others, also when they have no score. The best ranked jobs fill what is left (CH-296).

## Apple Calendar (CH-83)

Set `use_apple_calendar: true` in `settings.json` (and optionally `apple_calendars: ["Home"]`; empty
means all) and the plan avoids times your Mac's Calendar app shows as busy. To include Google or
Outlook calendars, add the account in System Settings > Internet Accounts with Calendars turned on.
macOS asks for permission once; allow the terminal (or app) you run `hub` from under Privacy &
Security > Calendars. Career Hub reads only each event's start, end, all-day flag, availability, and
status (never the title, notes, place, link, or attendees), skips events marked free and cancelled
ones, and falls back to your `.ics` files with a clear message if access is denied. Mac only. See
[ADR-0040](../../../../docs/decisions/0040-apple-calendar.md).

Over several weeks (CH-352): a block stays, and an Interested job keeps its place, while any posting of the job is open. A kept
deadline is shown by the date the posting states, whatever your timezone is now. When the week's time is too short for a message
and its application, the application goes first.
