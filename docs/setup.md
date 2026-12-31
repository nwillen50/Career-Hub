# Set up Career Hub

From nothing to your first shortlist, on a Mac. Plan about 30 minutes, plus the time the first run
needs to read postings. `uv run hub web` shows the same steps under **Get started** and ticks them off
as you go.

Want to look around first? `uv run hub demo` opens the app on invented data and touches nothing of
yours.

## 1. Install

You need macOS and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/nwillen50/Career-Hub.git
cd Career-Hub
uv sync --group dev
uv run hub web
```

If you use the menu-bar icon, write `uv sync --group dev --extra menubar` here and after every update:
without it, uv removes the icon's library again.

Open the link it prints. macOS may ask to use the Keychain; choose **Always Allow**. This makes your
encrypted database, in `~/Library/Application Support/CareerHub`. Its key is only in your Keychain (the
`database-key` item under `CareerHub`): without it, neither the database nor its backups can be opened, so
move that item along if you ever change Macs. Leave this running and open a second
terminal window for the next steps.

## 2. Add a model

Follow [`model-setup.md`](model-setup.md): a free Gemini key reads public postings, and Claude Haiku
scores them against your profile. Then check that they answer:

```bash
uv run hub models check
```

## 3. Describe yourself

In the app, open **Profile**:

1. Press **Edit** beside About you: your name (so it can be removed before a model reads your resume),
   school, graduation date, skills and interests.
2. Press **Edit** beside your rules: places, how you would work, lowest pay, words that rule a job out.
3. Press **Use the starter criteria**. They say what makes a job a good fit, and how much each part counts.

These are saved as plain files, which you can also edit by hand. To see them, and to make the folders for the
next step:

```bash
HUB="$HOME/Library/Application Support/CareerHub"
mkdir -p "$HUB/profile" "$HUB/inputs/resume" "$HUB/inputs/transcript" "$HUB/inputs/linkedin"
open "$HUB"
```

| File in `profile/` | What it holds | Example |
| --- | --- | --- |
| `profile.md` | About you | [profile.md](examples/profile.md) |
| `preferences.yaml` | Your rules, and the weekly plan's settings | [preferences.yaml](examples/preferences.yaml) |
| `rubric.yaml` | The criteria and their weights. Change these in the file | [rubric.yaml](examples/rubric.yaml) |

Every option is in the [profile README](../src/careerhub/profile/README.md).

## 4. Add your documents

| Put this | In this folder of `CareerHub` |
| --- | --- |
| Your resume (PDF, Word, LaTeX, or text; not a scan). For LaTeX, the whole folder, with the main file named `main.tex` | `inputs/resume/` |
| Your transcript, if you like | `inputs/transcript/` |
| LinkedIn's `Connections.csv` (Settings, Data privacy, Get a copy of your data) | `inputs/linkedin/` |

```bash
uv run hub people import-linkedin
uv run hub profile ready
```

The first reads who you know at each company. The second says what is still missing, then switches
scoring on.

## 5. Choose where jobs come from

```bash
uv run hub targets add "Company Name"
```

This follows a company and looks for its public job board.

On the **System status** page, press **Approve** beside each board you want. Nothing is fetched before
that. You can also paste any job's link under **Browse**, "Add a job by link".

## 6. Run it

```bash
uv run hub nightly
```

Then open **Today**. If the list is empty, System status says why under "Problems from the last run".

The nightly run also reads your resume and transcript. Accept or reject what it found on the
**Profile** page. The run after that scores your jobs again with those facts, which costs a few cents.

## 7. Let it run by itself

```bash
uv run hub schedule install
```

It writes the scheduled jobs and prints the commands that start them. Career Hub never starts them
for you.

The jobs run from this folder. If you move or rename it, run `uv run hub schedule install` again and paste
the commands it prints. Don't keep it in Documents, Desktop or Downloads: macOS may stop a background job
from reading those.

At night the Mac must be **plugged in, with the lid open**. It may be asleep if you let it wake
itself just before the run (once; it asks for your Mac password, and Career Hub never changes this
for you):

```bash
sudo pmset repeat wakeorpoweron MTWRFSU 01:58:00
```

To undo it: `sudo pmset repeat cancel`.

That is two minutes before the default run time; use yours if you changed `nightly_run_time`. It
replaces any other repeating wake time you have set; `pmset -g sched` shows it. Without it, a
missed run starts when you next open the Mac (not if the Mac was shut down: then run `uv run hub nightly`).
On battery the run is skipped, and Today says so; it is made up for if you plug the Mac in before 08:00. While a run works, Career Hub keeps the Mac from going
to sleep on its own. [`settings.md`](settings.md) lists the times and every other
setting.

## 8. Update it later

The first command after an update changes the database to the new version, and the menu-bar icon runs one every
minute. So copy the database first, while no nightly run is working. Stop `hub web` (Ctrl-C), quit the menu-bar icon, and then
(with the icon, add `--extra menubar` to the `uv sync` line):

```bash
cd "$HOME/Library/Application Support/CareerHub"
copy="before-update-$(date +%Y%m%d-%H%M%S)" && mkdir "$copy" && cp -p careerhub.db* "$copy/"
cd -
git pull
uv sync --group dev --reinstall-package sqlcipher3
uv run hub web
```

Then, in a second terminal window, run `uv run hub schedule install` again and paste what it prints under each job: both lines after
"Updated", only the first after "Wrote". Run nothing else between `git pull` and `uv sync`: `uv run` would put
the new database package beside the old one, and the next `uv sync` would then remove both. The line above also repairs that.

Each update makes a new folder, because an old copy's `-wal` file beside a
newer copy would spoil it. Delete the old ones when all is well.
