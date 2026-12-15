---
name: setup-voice-reader
description: Set up the Voice Reader so Claude's replies can be read aloud in Claude's own voice. Use when the user says "set up my voice reader", "set up voice reader", "publish my voice reader page", "update my voice reader page", or asks to hear replies in Claude's voice instead of the Mac voice. Not for simply turning reading on or off (that is "voice on" / "voice off").
---

# Set up the Voice Reader

The Mac voice works without any of this. This sets up the optional reader page, which speaks
replies in Claude's own voice. Each person must publish **their own** copy of the page, from
their own account: Claude's voice is only offered to the page's owner.

In the commands below, `PLUGIN` is `${CLAUDE_PLUGIN_ROOT}`. If that text was not replaced by a
path, `PLUGIN` is the folder two levels above this skill's base directory (the one holding
`scripts/` and `page/`).

## 1. Local setup

Run with Bash, with a 10-minute timeout (building the optional mic helper can take minutes):

```
python3 "PLUGIN/scripts/voice_reader.py" setup
```

It checks the Mac, registers a small local helper, `voice-reader`, in the Claude desktop app's
config (it backs that file up first), and builds an optional mic helper (replies wait while you
dictate or are on a call). If it exits with an error, tell the user the message in plain
words and stop. Remember whether its output says to quit and reopen the Claude app.

If the user only uses Claude Code in a terminal (no Claude desktop app), stop after this step:
the page needs the desktop app. Tell them the Mac voice works and to type "voice on".

## 2. Publish the user's own reader page

This needs the Artifact tools (`publish_files` or `publish_version`, `get_artifact`,
`read_declaration`, `declare_capabilities`). If they are not available in this session, say the
page can only be published from a Claude desktop app chat with Artifacts, and stop.

1. Get the page path: `python3 "PLUGIN/scripts/voice_reader.py" page-path`.
2. Read `python3 "PLUGIN/scripts/voice_reader.py" config` and look at `page_slug`.
3. If `page_slug` is set and `get_artifact` on it succeeds (the user owns it): this is an update.
   First run `python3 "PLUGIN/scripts/voice_reader.py" hold 180` (replies wait for the new page
   instead of switching to the Mac voice), then republish that slug with the page file as
   `index.html`, using the live version as `base_version` and the read mode as `shared_live` if
   it is shared. Keep its title.
4. Otherwise create a new artifact from the page file (served as `index.html`), title
   `Claude Voice Reader`, icon `speaker`. Call the artifact guide first if the tools ask for it.
   It starts private: keep it that way, never share or make it public (others get no voice).
5. Declare exactly these capabilities with `declare_capabilities` (use `read_declaration` for the
   version; after a republish, check it is still declared and declare again if not):

   ```json
   {"tts": {}, "mcp": {"servers": [{"server": "host:voice-reader", "tools": ["reader_poll"]}]}}
   ```

6. Save the slug: `python3 "PLUGIN/scripts/voice_reader.py" set-page <slug>`.

## 3. Open it and start

Give the user the page link and these steps, short and in order:

1. If setup said so: quit and reopen the Claude desktop app once (it loads the helper).
2. Open the page beside the chat you want read aloud: if this session has a tool that opens an
   artifact in the side panel, use it; otherwise tell them to click the page link in your reply
   (it opens beside the chat). Never in a web browser: Claude's voice only works in the app.
   Then press **Start**, and approve the voice-reader helper if the app asks.
3. Type `voice on` in that chat. Replies now play in Claude's voice while the panel is on screen,
   and in the Mac voice when it is hidden or closed.

If Claude's voice is not offered for their account, the page says so and replies keep using
the Mac voice. `voice status` (or `/voice-reader:voice doctor`) shows what is working.

The page needs only `tts` and `mcp`. Don't declare `desktop`: in an installed-app window
Claude's voice is not offered, so the page should stay in a chat's side panel.
