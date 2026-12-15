---
description: Turn reading replies aloud on or off for this chat, stop it, switch Mac/Claude voice, or check status
argument-hint: on | off | stop | mac | claude | status | doctor | test
---
Run this command with the Bash tool, then tell the user the result in one short sentence:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/voice_reader.py" $ARGUMENTS
```

If no argument was given, use `status`. If the user wants Claude's own voice and the status says the page is not set up, suggest saying "set up my voice reader".
