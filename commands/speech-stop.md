---
description: Stop any audio Claude Speech is currently playing or has queued for this session.
---

Stop any in-flight Claude Speech audio for the current session. The plugin's
playback is per-session, so we need to clear the queue and SIGTERM the player
process (and its `afplay` child) for this Claude Code session id.

The session is the active one recorded by the `UserPromptSubmit` hook, which
has just fired for this command; state-file modification time is not a proxy
for it, as other windows write their own state files. The command also
silences this turn's `Stop` hook so the confirmation below is not itself
spoken.

Run this Bash command and report the result back to the user:

```bash
python3 -c "
import sys
sys.path.insert(0, '${CLAUDE_PLUGIN_ROOT}')
from scripts import state
from scripts.playback import stop_and_silence_turn
sid = state.get_active_session()
if sid is None:
    print('No active voice session found.')
else:
    stop_and_silence_turn(sid)
    print(f'Stopped voice for session {sid}.')
"
```

Reply briefly to the user with whatever was printed (e.g. "Stopped voice for
session abc123." or "No active voice session found."). Do not add commentary.
