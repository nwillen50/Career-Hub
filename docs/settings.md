# Settings

Career Hub reads its settings from `~/Library/Application Support/CareerHub/settings.json`. The file
is optional: a setting you leave out keeps its default. Write only the ones you want to change:

```json
{
  "timezone": "America/New_York",
  "monthly_budget_usd": 10,
  "midday_refresh_on": true
}
```

A misspelled name or an impossible value stops the command with a message naming the setting, so a
typo never silently does nothing. API keys are never stored here (they live in the Keychain). What you
want in a job (places, pay, excluded companies) isn't here either: that is `preferences.yaml`.

`tests/test_docs_in_step.py` fails if a setting is missing from this page or its default is wrong.

## Your day and calendar

| Setting | Default | What it does |
| --- | --- | --- |
| `timezone` | `"America/New_York"` | Your timezone, for every time shown, working hours, and calendars |
| `calendar_files` | `[]` | Calendar files (`.ics`) whose busy time the weekly plan avoids; only times are read |
| `use_apple_calendar` | `false` | Also read busy time from the Mac's Calendar app (asks your permission) |
| `apple_calendars` | `[]` | Which Calendar-app calendars count, by name; empty means all. A name that matches none is reported on the Plan tab |

## Nightly and midday runs

Run `hub schedule install` again after changing `nightly_run_time`, `nightly_require_power`,
`midday_refresh_on`, `midday_refresh_time`, `morning_notification_on`,
`morning_notification_time`, or `menubar_on`, then paste the commands it prints: macOS keeps the old
times until a job is reloaded. It also removes the file of a job you switched off.

| Setting | Default | What it does |
| --- | --- | --- |
| `nightly_run_time` | `"02:00"` | When the nightly run starts (24-hour local time) |
| `nightly_require_power` | `true` | Run at night only while the Mac is plugged in |
| `catchup_until` | `"08:00"` | A night skipped on battery isn't caught up after this time |
| `midday_refresh_on` | `false` | Also schedule the light midday refresh |
| `midday_refresh_time` | `"12:30"` | When the midday refresh starts |
| `morning_notification_on` | `true` | Also schedule the one morning notification (nothing shows if nothing is waiting) |
| `morning_notification_time` | `"08:15"` | When the morning notification shows |
| `menubar_on` | `false` | Also start the menu-bar icon at login |
| `source_retries` | `2` | Extra tries for a job source after a network or server problem |
| `backup_keep` | `7` | Backups kept: this many of the newest, and the last one of each of this many days |
| `log_level` | `"INFO"` | Detail in the log file: `DEBUG`, `INFO`, `WARNING`, or `ERROR` |

## The shortlist and web app

| Setting | Default | What it does |
| --- | --- | --- |
| `web_port` | `8765` | The port `hub web` uses, always on this Mac only |
| `exploration_picks` | `1` | Jobs outside your usual matches that Today shows each day: 0, 1, or 2 |
| `shortlist_group_by` | `"rank"` | Order of the shortlist page: `"rank"`, or `"place"` for a heading per country and city |
| `score_tier_high` | `75` | Scores at or above this get the green bubble |
| `score_tier_mid` | `55` | Scores at or above this get the brass bubble |
| `stale_after_days` | `21` | A posting older than this ranks slightly lower (never hidden) |
| `stale_penalty_points` | `5.0` | Points out of 100 an old posting loses; `0` turns this off |
| `urgent_within_days` | `7` | A job whose deadline is this close ranks slightly higher |
| `urgency_bonus_points` | `5.0` | Points out of 100 a close deadline adds; `0` turns this off |
| `linkedin_school_slug` | `null` | The last part of `linkedin.com/school/<name>`, for a link to alumni at each company |
| `ghost_after_days` | `30` | Days without news before an Applied application becomes Ghosted (at most 3650) |

## Closed jobs

| Setting | Default | What it does |
| --- | --- | --- |
| `empty_listing_backstop_nights` | `3` | Nights in a row a board must list nothing before its unchecked jobs close |
| `listing_drop_share` | `0.5` | If a board loses more than this share of its jobs in one night, they are checked, not closed |

## Scoring and suggestions

| Setting | Default | What it does |
| --- | --- | --- |
| `profile_min_skills` | `1` | Skills your profile needs before scoring can be switched on |
| `score_typo_distance` | `2` | A profile item changed by more letters than this counts as new and scores jobs again |
| `score_free_text_change_percent` | `5.0` | Percent of the words in About or your resume facts that must change to score jobs again |
| `proposal_repeat_days` | `90` | Days before a change you declined may be suggested again |
| `declined_keep_days` | `30` | Days a declined suggestion stays on the Declined list |

## Models and cost

[`model-setup.md`](model-setup.md) walks through a typical setup; the
[router README](../src/careerhub/llm/README.md) explains the last three.

| Setting | Default | What it does |
| --- | --- | --- |
| `monthly_budget_usd` | `20.0` | Most to spend on cloud models in a calendar month; past it, only reading and scoring postings go on, to a ceiling ([ADR-0020](decisions/0020-nightly-run.md)) |
| `cache_ttl_days` | `30` | Days a saved model answer is kept after its last use |
| `providers` | `[]` | Your own models, beyond the built-in ones |
| `preset_overrides` | `{}` | Changes to a built-in model: its id, address, prices, or request limits. With another model and no prices, the catalog's price for that model is used, or the dearest of that company, so the budget still holds (CH-328) |
| `model_routes` | `{}` | Which models each task tries, in order. The tasks are `extract`, `score`, `tailor`, `profile_extract` and `chat`; another name is refused (CH-330) |
