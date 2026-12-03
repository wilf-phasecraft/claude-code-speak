---
name: speech-setup
description: Configure or change Claude Speech — install deps, set the Deepgram API key or a local Pocket TTS server, pick a voice and a mode (A/B/C), regenerate hooks.json, smoke test.
triggers:
  - set up speech
  - configure speech
  - change speech mode
  - install speech plugin
  - speech setup
  - change voice
  - set up voice
---

# Claude Speech — Setup Skill

You are walking the user through configuring (or reconfiguring) the Claude Speech plugin.
Be concise. One short prompt at a time. Use the Bash tool for commands and the Edit/Write
tools for files. Do NOT speak to them via the plugin during setup — that's the smoke test
at the end.

The plugin lives at `${CLAUDE_PLUGIN_ROOT}`. Per-user data and secrets live at `~/.claude/voice/`.

## Step 1 — Pre-flight

Run:

```
python3 --version
```

Confirm Python ≥ 3.10. If lower, stop and tell the user to install a newer Python.

Then:

```
python3 -c "import claude_agent_sdk" 2>/dev/null && echo OK || python3 -m pip install claude-agent-sdk
```

If it fails, fall back to `pip install claude-agent-sdk` and report the error if that also fails.

## Step 2 — Deepgram API key (optional)

Check whether `~/.claude/voice/.env` already contains `DEEPGRAM_API_KEY`. Use:

```
test -s ~/.claude/voice/.env && grep -q '^DEEPGRAM_API_KEY=' ~/.claude/voice/.env && echo HAVE || echo MISSING
```

If MISSING, ask the user:

> "Do you have a Deepgram API key? (Paste it now to enable Aura-2 voice quality,
> say 'pocket' to use the local Pocket TTS engine instead, or say 'skip' to use
> the macOS `say` fallback only.)"

If they say 'pocket', go to Step 2b.

If they paste a key, write it to `~/.claude/voice/.env`:

```
mkdir -p ~/.claude/voice
printf 'DEEPGRAM_API_KEY=%s\n' "<KEY_FROM_USER>" >> ~/.claude/voice/.env
chmod 600 ~/.claude/voice/.env
```

If they skip, set `primary_tts: "say"` in the next step's config.

## Step 2b — Pocket TTS (only if chosen)

Pocket TTS runs locally behind a `pocket-tts serve` HTTP server. Check whether one is
already up:

```
curl -sf http://localhost:8000/health && echo UP || echo DOWN
```

If DOWN, check for `uvx` with `command -v uvx`. If it is missing, tell the user to
run `brew install uv` and stop until they have. Then start the server in the
background:

```
mkdir -p ~/.claude/voice
nohup uvx pocket-tts serve > ~/.claude/voice/pocket-tts.log 2>&1 &
```

The first start downloads the model, so poll the health check every few seconds
for up to two minutes. If it never comes up, show the last lines of
`~/.claude/voice/pocket-tts.log` and stop.

Tell the user the server does not survive a reboot, and that the README has a
launchd agent that keeps it running.

Set `primary_tts: "pocket_tts"` in Step 5's config, then go to Step 3.

## Step 3 — Voice picker

If the user chose Pocket TTS, present these built-in voices instead of the Aura-2 list
and store the choice as `pocket_tts_voice`: `alba` (default), `marius`, `javert`,
`jean`, `fantine`, `cosette`, `eponine`, `azelma`. To preview one, run:

```
cd "${CLAUDE_PLUGIN_ROOT}" && python3 -c "
from scripts.tts import _synthesize_pocket_tts
p = _synthesize_pocket_tts(text='Hi, this is the voice',
                           base_url='http://localhost:8000', voice='<voice-name>')
import subprocess; subprocess.run(['afplay', str(p)])
"
```

Leave `voice` at its default; it still picks the `say` voice for the fallback.

Otherwise, present these six curated Aura-2 voices with one-liners:

- `aura-2-thalia-en` — clear, confident, energetic American female (default)
- `aura-2-orion-en`  — approachable American male
- `aura-2-luna-en`   — friendly young-adult American female
- `aura-2-zeus-en`   — deep, trustworthy American male
- `aura-2-pandora-en` — smooth, calm British female
- `aura-2-asteria-en` — knowledgeable, energetic American female

Ask: "Which voice would you like? (Or paste any other Aura-2 model id, e.g.
`aura-2-callista-en`.)" Default to `aura-2-thalia-en`.

If the user wants to preview voices and Deepgram is configured, synthesize a 5-word
preview for each candidate by running:

```
cd "${CLAUDE_PLUGIN_ROOT}" && python3 -c "
import os
from scripts.tts import _synthesize_deepgram
p = _synthesize_deepgram(text='Hi, this is the voice', voice='<voice-id>',
                         api_key=os.environ['DEEPGRAM_API_KEY'],
                         speech_rate=1.0, max_chars=2000)
import subprocess; subprocess.run(['afplay', str(p)])
"
```

(Substitute `<voice-id>` per candidate.)

## Step 4 — Mode picker

Ask: "Which mode?

- **A (default)** — Claude speaks only the final response of each turn (deterministic,
  hook-driven).
- **B** — Same as A, plus deterministic short cues before every tool call
  ('running this', 'reading', 'looking that up', etc.) via a hook-driven
  PreToolUse event. Both end-of-turn and pre-tool speech are fully
  hook-driven; nothing depends on Claude remembering to narrate.
- **C** — Final response plus distinct alerts when Claude needs your attention.

(A is the safe default — silent for tool work. B is more 'alive' with
audible cues for every tool call. Try A first if you're unsure.)"

## Step 5 — Write config.json

Build the config object based on the user's picks and write to `~/.claude/voice/config.json`
(create the directory if needed; it survives plugin updates, unlike the plugin directory):

```json
{
  "enabled": true,
  "mode": "<A|B|C>",
  "voice": "<chosen-voice-id>",
  "primary_tts": "<deepgram, pocket_tts or say>",
  "fallback_tts": "say",
  "rewrite": false,
  "speech_rate": 1.0
}
```

If the user chose Pocket TTS, also add `"pocket_tts_voice": "<chosen-voice-name>"`.

## Step 6 — Regenerate hooks.json

Run:

```
cd "${CLAUDE_PLUGIN_ROOT}"
python3 -c "from scripts.hooks_gen import write; from scripts.config import config_path; \
from pathlib import Path; import json; cfg = json.load(open(config_path())); \
write(mode=cfg['mode'], out_path=Path('hooks/hooks.json'))"
```

Verify by `cat hooks/hooks.json` and confirming the expected events are present
for the chosen mode.

## Step 7 — Smoke test

Synthesize and play "Voice setup complete. I'm ready to talk." through the same
pipeline the hooks would use:

```
cd "${CLAUDE_PLUGIN_ROOT}" && python3 -c "
from scripts import tts
p = tts.synthesize(\"Voice setup complete. I'm ready to talk.\")
print('audio:', p)
import subprocess; subprocess.run(['afplay', str(p)])
"
```

Ask: "Did you hear that?" If they heard the wrong voice (e.g. `say` when they
expected Aura or Pocket TTS), check `~/.claude/voice/voice.log` for the fallback reason and
surface it.

## Step 8 — Reload notice

Tell the user:

> "Run `/reload-plugins` in this Claude Code session to pick up the new hook
> registration. After that, every turn from Claude will be spoken aloud."

## Re-running

If the user invokes this skill again, skip steps that are already done unless they
explicitly want to change them. Common shortcuts:

- "change voice" → jump to Step 3 + 5 + 6.
- "change mode" → jump to Step 4 + 5 + 6.
- "rotate key" → jump to Step 2 only.
- "use pocket tts" → jump to Step 2b + 3 + 5 + 6 + 7.
- "mute voice" → set `enabled: false` in `~/.claude/voice/config.json` (skip hooks regen).
