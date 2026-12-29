# exercise-coach-tui

Supplementary TUI for [ai-health](https://github.com/difflabai/ai-health) — an interactive terminal workout companion with voice coaching.

[ai-health](https://github.com/difflabai/ai-health) generates your workout plans; this tool walks you through each set with a Rich TUI — rest timers, timed holds, progress tracking, and voice cues.

## Creating a cassette

The coach reads structured JSON "cassette" files that describe a workout session. Use the [`exercise-coach.skill`](https://github.com/difflabai/exercise-coach-tui/blob/master/exercise-coach.skill) to generate a cassette from your workout plan:

1. [Download the skill](https://github.com/difflabai/exercise-coach-tui/raw/master/exercise-coach.skill) and install it in Claude Code, or in claude.ai (Settings → Capabilities → Skills) — the latter is how the companion [ai-health](https://github.com/difflabai/ai-health) flow runs
2. Ask Claude to create a cassette for your workout — it will output JSON (the skill validates it with [`validate.py`](skills/exercise-coach/scripts/validate.py) before presenting it)
3. Download it and press Enter in `coach` (see [Today's workout](#todays-workout)), or paste the JSON

You can use the [ai-health](https://github.com/difflabai/ai-health) project to guide your exercises — it generates personalised workout plans that the skill can convert into cassettes.

The skill's source lives unpacked in [`skills/exercise-coach/`](skills/exercise-coach/); the `.skill` archive is built from it with `python scripts/build_skill.py` (CI fails if the two drift apart).

## Install

```bash
uv tool install git+https://github.com/difflabai/exercise-coach-tui
# or: pipx install git+https://github.com/difflabai/exercise-coach-tui
```

Or run straight from a clone:

```bash
pip install rich
python coach.py workout.json
```

## Usage

```
coach workout.json
```

Or without a file:

```
coach
```

### Today's workout

If a cassette dated today is in `~/Downloads` and you have not done it yet, `coach` shows its title, and Enter starts it. Pasting a workout at the same prompt works as well. A pasted cassette starts by itself at its last brace; end a pasted text workout with an empty line.

**Watch mode** needs even less. Leave it running:

```
coach --watch            # or: coach --watch ~/some/folder
```

It waits for a workout to be downloaded and chimes when one arrives. Enter starts it. When you are done, it is logged, copied, posted if you set that up, and the coach goes back to waiting. `v` pastes instead, `x` declines an offer, `q` or Ctrl-C leaves.

Both look in `~/Downloads` and in `inbox/` in the data directory, or where `cassette_dirs` in the [settings](#settings) says. They only read: no file is moved or deleted.

### Keys

Each screen shows its keys at the bottom. The ones worth knowing:

| Key | |
| --- | --- |
| Enter | Go on: ready, set done, end the rest |
| `0`-`9` | On a set: you did another number than planned. Above the target is a beat, below it a failure |
| `f` | Failed: asks how many |
| `d` | On a setup screen: already did it. Records the whole exercise as planned |
| `e` | During a rest or on a setup screen: fix the last set, or with another `e` an earlier one. On the finish screen: fix any set |
| `s` `b` `j` | Skip, back, jump to any exercise or set |
| `p` | Pause |
| `m` `-` `+` | Mute, volume |
| `c` `t` `x` | On the finish screen: copy the log, post it, do not post it |
| Ctrl-Z | Suspend; `fg` continues |
| Ctrl-C | Stop. Progress is saved, and the next `coach` offers to resume |

### When you are done

The workout is saved before the finish screen opens. The log of the main part, without warmup and cooldown, is copied to the clipboard by itself, as a code block ready to be pasted into a chat; `auto_copy = false` in the [settings](#settings) turns that off. Correcting a set with `e` corrects the saved workout and copies the log again. For the first second or so Enter does nothing there, so tapping through the last sets does not close it; the key line names Enter once it works, after three seconds at the latest.

```
Goblet Squat              3[2]×10 - failed at 8 on set 3, hit 12 on set 2 | 24 kg
Plank                     2[1]×40s - failed at 31s on set 2
Row                       (skipped) | 50 lbs
```

### Posting to Mattermost

```
coach --setup-mattermost
```

asks for the link of a channel (such as `https://chat.example.com/team/channels/training`) and for a personal access token or an incoming webhook URL, and checks them (a webhook with a test message, if you agree). From then on `t` on the finish screen posts the log. If you chose posting by itself, a countdown runs there first: `x` stops it, Enter posts at once.

- Only finished workouts are posted by themselves: not one you stopped, not one played with `--only`, and not one where you skipped more than half of the sets.
- If posting fails, the workout is kept and posted the next time you train, or with `coach --sync`. A late one is posted under the day it is from.
- If the app is stopped in the middle of a post, nobody knows whether it arrived. The next `coach` tells you to look, shows the log once more when you are done training, and does not post it again by itself.
- `coach --share` copies the last finished workout again and offers to post it.

The token or webhook URL is stored in `~/.config/exercise-coach/mattermost_token`, readable only by you, together with the server it is for; no other server gets it. `EXERCISE_COACH_MATTERMOST_TOKEN` in the environment takes its place. The rest is in `config.toml` next to it:

```toml
[mattermost]
url = "https://chat.example.com"
team = "team"
channel = "training"
auto_post = true
countdown_seconds = 8
```

To stop it from posting by itself, set `auto_post = false`; `t` still posts. To change the server, the team or the channel, run the setup again: it looks up what belongs to the new one. To remove it all, delete the `[mattermost]` table and the token file.

### Workout format

```
Exercise Name 3x12 | 55 lbs
Plank 3x40s | BW
```

`<sets>x<reps>` for rep-based, `<sets>x<seconds>s` for timed holds. Optional `| weight` after.

### Options

```
--rest N     Rest seconds between sets. Text workouts default to 75; JSON
             cassettes keep their own rest values unless --rest is passed
             explicitly (an explicit --rest 75 also overrides).
--volume N   Master volume 0-100 for this run (overrides the saved setting)
--mute       Start muted (captions still show everything the voice would say)
--no-buddy   Turn off Rep, the coach in the corner, for good (--buddy: back on)
--quiet      Muted and without Rep, for this run only
--only X     Play one exercise, by name or number, and exit
--watch DIR  Wait for workouts to arrive in DIR (default: see Today's workout)
--resume     Resume the last workout without prompting
--reset      Discard saved progress and exit
--log        Print current saved progress and exit
--share      Copy the last finished workout again, and offer to post it
--sync       Post the workouts that could not be posted before
--setup-mattermost
             Choose where finished workouts are posted
```

### Volume

One master volume (default 70%) covers both the chimes and the voice, with a hard mute on top:

- **Keys, on every screen:** `-` / `+` (or `=`) step the volume by 10%, `m` toggles mute — a hard mute that also cuts off any speech or chime already playing. The current level shows at the right of the progress bar (`🔊 70%`, or `🔇` when muted).
- **Flags:** `--volume N` (0-100) and `--mute` set the level for one run without touching the saved setting.
- **Persistence:** key changes are saved to `config.toml` (see below), so your level sticks between sessions.

Muting never mutes the experience: captions keep showing every coaching line, so the TUI stays fully usable with sound off.

### Resume

Progress auto-saves on every completed set and on Ctrl-C. Re-run the same workout to pick up where you left off, or paste another one at the question to play that instead. If all sets were done but the workout could not be saved (a full disk, a crash at the wrong moment), the next `coach` saves it and says so. In watch mode the screen says that it is not saved yet, and the next try comes before the next workout.

### Data files

- `~/.local/share/exercise-coach/` (or below `$XDG_DATA_HOME`): saved progress (`.workout_state.json`), finished workouts that could not be saved yet (`.unsaved_*.json`), the session log (`workout_log.txt`), the history behind "last time" (`history.jsonl`), the workout `--share` knows (`last_workout.json`), and what is still to be posted (`mattermost_outbox.json`). Files from older versions that sat next to `coach.py` are moved there automatically on first run.
- `~/.config/exercise-coach/` (or below `$XDG_CONFIG_HOME`): [settings](#settings) (`config.toml`) and the Mattermost token (`mattermost_token`).
- `~/.cache/exercise-coach/voice/` (or below `$XDG_CACHE_HOME`): rendered speech, at most 50 MB. Safe to delete.

### Settings

`config.toml` needs none of these. The values shown are the defaults:

```toml
auto_copy = true                  # copy the log when a workout is done
cassette_dirs = ["~/Downloads", "~/.local/share/exercise-coach/inbox"]  # [] turns this off
rest_default = 75                 # rest in seconds when the workout names none
voice = "en_US-ryan-high.onnx"    # the piper voice to prefer
```

The coach itself writes `volume`, `muted`, `buddy`, `[paces]` (how long your sets take, for the time left) and `[mattermost]` there. It keeps keys that you add, but not comments. If the file is not valid TOML, it is copied to `config.toml.bad` before it is written again.

## Voice

Coaching cues use, in order: [piper](https://github.com/rhasspy/piper) (if `piper` and `aplay` or `afplay` are on PATH and a voice model is found), macOS `say`, then `espeak-ng`/`espeak`. With no voice at all, the captions still show every line.

### Piper setup (Linux)

```bash
pip install piper-tts

# Grab the recommended voice (ryan/high — punchier than lessac for coaching cues)
mkdir -p ~/piper-voices && cd ~/piper-voices
wget https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ryan/high/en_US-ryan-high.onnx
wget https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ryan/high/en_US-ryan-high.onnx.json

# Smoke-test
echo "the velcro cat approaches" | piper -m ~/piper-voices/en_US-ryan-high.onnx -f out.wav && aplay out.wav
```

The coach prefers `en_US-ryan-high.onnx` if present; otherwise it picks the first `.onnx` it finds in `~/piper-voices/` or `~/.local/share/piper-voices/`. To pin a specific voice, set `PIPER_MODEL=/path/to/voice.onnx`. Browse other voices at [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices).

### When the voice is wrong or missing

- **`! backup voice`** at the top right: piper is installed but failed, so the next voice speaks. The reason is printed when the coach ends, such as `piper: it stopped with exit code 1`. Run the smoke test above to see piper's own error. If piper itself does not start, reinstall `piper-tts`. The coach tries piper again after a minute and at the next workout, and lines it has rendered before are still spoken in its voice.
- **`! no voice`**: no voice program is installed, or each one failed. The reason is printed as well.
- **Neither, but silent**: look at the volume at the bottom right. `m` turns mute off.

## License

[AGPL-3.0-or-later](LICENSE), matching the rest of the [ai-health](https://github.com/difflabai/ai-health) ecosystem.
