# Voice Reader for Claude Code

Hear Claude's replies read aloud on your Mac, one chat at a time.

- **Mac voice, right away.** Type `voice on` in a chat. Every finished reply in that chat is read
  aloud with the Mac's built-in voice.
- **Claude's own voice (optional).** Say `set up my voice reader`. Claude publishes your own
  private reader page; open it beside the chat and press Start. Replies then play in Claude's
  voice, with pause, back, replay, speed, volume and a seekable progress bar. If the page is
  hidden or closed, the Mac voice takes over, so no reply is lost.

Replies queue up and never cut each other off. Code blocks and links are skipped. While a
microphone is in use (dictation, a call) the reply waits (optional helper, see Requirements).

## Requirements

- macOS, with the **Claude desktop app** (Code tab) or Claude Code in a terminal.
- **Python 3.8+** as `python3`. Check with `python3 --version`. If macOS offers to install the
  developer tools, accept, or install Python from python.org.
- Optional: Apple's Command Line Tools (`xcode-select --install`) for the "wait while the mic is in
  use" helper. Without them everything else works.
- Claude's own voice needs the Claude desktop app and an account where Anthropic offers the page
  voice. It may be off for some accounts; then the Mac voice is used.

## Install

In a terminal:

```bash
claude plugin marketplace add victortondee/claude-voice-reader
```

```bash
claude plugin install voice-reader@claude-voice-reader
```

Or inside a Claude Code terminal session, type
`/plugin install voice-reader --marketplace victortondee/claude-voice-reader` and follow the
prompts (add the marketplace, user scope).

In the Claude desktop app: click **+** next to the prompt box, then **Plugins**, add the
marketplace `victortondee/claude-voice-reader`, then add `voice-reader`. If you don't see that
menu, use the two terminal commands above; the app picks the plugin up too.

Start a new chat after installing so the plugin's hooks load.

## Use

| Type in a chat | What happens |
| --- | --- |
| `voice on` | Read this chat's replies aloud (Claude confirms in one line, which you hear) |
| `voice off` | Stop reading this chat |
| `voice stop` | Silence the reply being read and drop the queue; voice stays on |
| `voice status` | What is on, whether the page is live, what is queued |
| `mac voice` | Use only the Mac voice in every chat (handy if Claude's voice hiccups) |
| `claude voice` | Back to Claude's voice while the reader page is open and started |
| `replay` | Read this chat's last reply again, in the current voice (also `repeat`, `say it again`). Claude answers just "Replaying." (not read aloud) |
| `set up my voice reader` | Publish your own reader page for Claude's voice (once; again to update it) |

The phrases work only as the whole message, so ordinary messages are never caught. The same
controls exist as a command: `/voice-reader:voice on|off|stop|mac|claude|status|doctor|test`.

### Claude's voice, step by step

1. Say `set up my voice reader` in the chat you want read aloud. Claude runs the local setup
   (about a minute) and publishes your page.
2. If setup says so, **quit and reopen the Claude app** once (it loads the small local helper).
3. Open the page **beside the chat**: Claude opens it in the side panel, or click the page link in
   Claude's reply. Don't open it in a web browser: Claude's voice only works inside the app.
4. Press **Start** on the page, and approve the `voice-reader` helper if the app asks.
5. Type `voice on` in that chat.

Keep the panel on screen: the page pauses when its chat is hidden, and the Mac voice reads
instead. Don't share the page; other people get no voice from your copy and should install the
plugin themselves.

### Settings

Ask Claude, or type the command, for example:

```
/voice-reader:voice config rate 220
```

`/voice-reader:voice config` alone shows them all. After setup there is also a copy of the command
line at `~/.claude/voice-reader/bin/voice_reader.py`, so in a terminal:
`python3 ~/.claude/voice-reader/bin/voice_reader.py config voice Samantha`.

| Key | Default | Meaning |
| --- | --- | --- |
| `voice` | system voice | Mac voice name (list them with `say -v '?'`; `default` resets it) |
| `rate` | `195` | Mac voice speed, words per minute (90 to 360) |
| `max_chars` | `3000` | Longest reply read, in characters (200 to 10000) |
| `page` | `true` | Hand replies to the reader page when it is live (`mac voice` sets it to `false`) |
| `all_chats` | `false` | Read every chat without `voice on` |

The page has its own voice, speed and volume settings.

## Troubleshooting

Type `voice status` in the chat, or `/voice-reader:voice doctor` for a full check. Common answers:

- **Nothing is spoken.** Check `voice status` says this chat is on, and the Mac isn't muted. Try
  `/voice-reader:voice test`. Hooks load in chats started after the install.
- **The page says it can't reach the voice-reader helper.** Say `set up my voice reader` again,
  then quit and reopen the Claude app.
- **The page says Claude's voice isn't available.** It is off for this account or this view; the
  Mac voice keeps working. Open the page beside a chat in the app, not in a browser.
- **Replies use the Mac voice although the page is open.** The panel was hidden (another chat
  was in front), or Claude's voice didn't start; the page retries, then asks for a tap.

## How it works

- A **Stop hook** (`scripts/speak_hook.py`, async) reads the finished reply from the chat's
  transcript, cleans it (no code, links, markdown or `say` commands) and queues it.
- A **waiter** per reply (`scripts/speak_wait.py`) waits its turn and for an idle mic, then hands
  the reply to the reader page if it is live, or runs `say`.
- A **local helper** (`scripts/speak_reader_mcp.py`, an MCP server with one tool, `reader_poll`) is
  how the page picks replies up. Setup copies it to `~/.claude/voice-reader/bin/` and adds a
  `voice-reader` entry to the Claude desktop app's `claude_desktop_config.json`.
- A **prompt hook** (`scripts/voice_toggle.py`) handles `voice on/off/stop/status`, `mac voice` /
  `claude voice`, and `replay` (it queues the last reply again; Claude answers just "Replaying.", which the Stop
  hook skips, so nothing is read twice).

State, flags and logs are in `~/.claude/voice-reader/` (`.reader.log` has a line per reply).

## Uninstall

Do these in order, while the plugin is still installed:

1. If you published a reader page, ask Claude to delete it (or use the artifact's menu).
2. Undo the setup and delete the plugin's data:

   ```
   /voice-reader:voice uninstall --purge
   ```

   This removes the `voice-reader` entry from the desktop app's config (after a backup), the
   helper copy, and `~/.claude/voice-reader/` (flags, logs, settings). It lists the backups of
   the desktop config it made over time (`claude_desktop_config.json.bak-voice-reader-*`, next to
   that file); delete them when you no longer need them.
3. Remove the plugin and its marketplace:

   ```bash
   claude plugin uninstall voice-reader@claude-voice-reader
   ```

   ```bash
   claude plugin marketplace remove claude-voice-reader
   ```

4. Quit and reopen the Claude app.

Already removed the plugin first? Open
`~/Library/Application Support/Claude/claude_desktop_config.json`, delete the `"voice-reader"`
entry under `mcpServers`, then delete the folder: `rm -rf ~/.claude/voice-reader`.

## Privacy and security

- Everything stays on your Mac. The plugin makes no network calls and has no telemetry. Reply
  text goes only to the Mac's `say` command or to your own reader page in the Claude app.
- Reply text is handed between the plugin's parts in private files (readable only by you), not
  on command lines. The reader page keeps your last 10 replies in its own storage for replay.
- Hooks only act on chats you switched on, never block or change a prompt, and always exit
  cleanly. Chat ids are checked before they are used as file names. `[[...]]` voice commands in
  reply text are removed, so a reply can't mute or stall the voice.
- Setup changes one thing outside `~/.claude/voice-reader/`: its own `voice-reader` entry in
  `claude_desktop_config.json`, after a timestamped backup, keeping the file's permissions. It
  never touches an entry of that name that isn't its own.
- `voice stop` and the automatic clean-up only end processes the plugin started.
- The local helper's one tool is visible to Claude chats on your Mac; its description tells
  chats not to call it, and the worst a stray call can do is skip or quieten (never mute) a reply.

## License

MIT
