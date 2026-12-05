# pan

`pan` is a Slack-driven laptop coding-agent orchestrator. You `@pan` a task from Slack (or your
phone); a thin always-on gateway authenticates you, adds a fast `:eyes:` reaction and appends the
raw request to an on-disk inbox (it decides nothing about the work). A filesystem watcher nudges a
persistent orchestrator Claude session (the pan desk), which drains the inbox, reads what you meant, and acts
through `pan` commands that hold the safety rules; it runs each new task as its own
Claude session in an isolated git worktree and its own herdr-core (`hc`) terminal. Each Slack thread
is tied to the session it started, so follow-ups in that thread go to the same session (a reply
without `@pan` reaches pan only in a thread pan is already working in; in any thread not currently
tied to a session or just started with `@pan`, mention `@pan`); say so in your own words to start a
new session, send to a named one, list, check, untie or close. When a session starts,
the thread gets one status message that pan keeps editing as the session works; the session asks
questions and reports progress in its Plannotator Inbox thread, whose link only you see. Slack hears
more when you write `@pan check`, or when the request said "reply in slack" (its answer is then
posted at every turn end). See [What Slack shows](#what-slack-shows).

Telegram is a second way in: a direct message to your own pan bot works like a Slack thread, with
a reply chain in place of the thread. See [Telegram](#telegram).

The gateway and watcher are the two always-on processes (plus the Telegram gateway when Telegram
is set up); everything else runs on demand.

## Requirements

- macOS (the always-on layer is launchd/`pmset`-specific; the gateway itself is portable).
- [`uv`](https://docs.astral.sh/uv/) for install and dependency management.
- herdr-core (`hc`) on `PATH`, the terminal runtime that keeps the orchestrator and workers alive
  (the Herdr app is optional and only for watching them), plus `git` and the `claude` CLI.
- [herdrmap](https://github.com/KaranjotVendal/herdrmap) on `PATH`: pan reads which sessions form
  a project (an orchestrator and its streams) from it. See [Project map](#project-map-herdrmap).
- A Slack workspace where you can create an app.

## Install

`pan` is installed as a `uv` tool so the `pan` binary lands on your `PATH`:

```sh
command -v pan || uv tool install .
command -v herdrmap || uv tool install git+https://github.com/KaranjotVendal/herdrmap
```

Run the quality gates during development with `uv run` (never `uv run` the finished CLI — use the
installed `pan` binary):

```sh
uv run ruff check && uv run ruff format --check && uv run ty check && uv run pytest -q
```

## Configure

### 1. Create the Slack app

Create a new Slack app **from an app manifest** and paste `slack/manifest.yaml`. It declares the
app an agent (`agent_view`, `code_channels`), requests the scopes pan uses (`app_mentions:read`,
`chat:write`, `reactions:read`, `reactions:write`, the `*history` scopes to read thread replies
and DMs, and `assistant:write` and `code_channels:manage` for the agent features), subscribes to
`app_mention`, `message.channels`, `message.im` and the agent events (`agent_session_stopped`,
`app_home_opened`, `app_context_changed`, `agent_session_title_changed`; the gateway acknowledges
the ones pan does not use yet and drops them), turns interactivity on for buttons and enables
Socket Mode, so no public URL is needed behind your laptop's NAT. A DM reaches pan only from a
person whose allowlist entry covers that DM's channel (`"*"`), like any other message. Install the app to your workspace, then collect two tokens:

- the **bot token** (`xoxb-...`) from *OAuth & Permissions*, and
- an **app-level token** (`xapp-...`, scope `connections:write`) from *Basic Information → App-Level
  Tokens* — this one is required for Socket Mode.

### 2. Store the tokens

Tokens are kept out of the config file, in `~/.pan/credentials.json` written at mode `0600` (this is
the deliberate, portable alternative to the macOS keychain). Never pass them any other way:

```sh
pan config set-token   # prompts (hidden) for the bot token and the app token
```

### 3. Write the config

Config is JSON at `~/.config/pan/config.json` and contains **no secrets**. A minimal config:

```json
{
  "slack": { "socket_mode": true },
  "orchestrator": {
    "terminal": "pan-desk",
    "cwd": "~/.pan/desk"
  },
  "users": {
    "U_YOURID": { "channels": ["*"] }
  },
  "paths": {
    "inbox": "~/.pan/inbox",
    "threads": "~/.pan/threads.json",
    "credentials": "~/.pan/credentials.json"
  }
}
```

- `orchestrator.terminal` is the hc terminal name of the pan desk, your persistent orchestrator
  Claude session (default `pan-desk`; a config that sets another name, such as the old default
  `pan-orchestrator`, keeps working); `orchestrator.cwd` is the folder it runs in: a folder of its
  own outside any repo (for example `~/.pan/desk`), so the desk never loads a repo's developer
  guide or that repo's Claude memory; `pan up` writes the desk's instructions there as `AGENTS.md`
  (see `pan up` below). It reads the orchestrating skill installed with pan, by absolute path, which is outside that folder, so
  `orchestrator.command` must let it read that file without a prompt (for example through the
  session's permission mode or `--add-dir <pan install folder>`). `pan up` creates it under that name, so nothing needs pasting after
  a restart. Optional: `orchestrator.command` (default `["claude"]`) is the program it starts with,
  and `orchestrator.app_space` is a Herdr app space id (from `herdr-app ls`): when set, each worker
  appears as a tab in that space; when absent, workers stay hidden (watch any of them with
  `hc attach <terminal>`). pan never creates spaces.
- Sessions follow the session naming convention used by the person's other agent sessions. A
  session pan starts is named `<repo> <topic> stream` (for example `pan date-today stream`):
  `<repo>` is the repo folder's name and `<topic>` the desk's `--stream`, normalized to lowercase
  a-z 0-9 - _ (a short id when nothing usable is left). Claude starts with `-n "<that name>"`, the
  label the Plannotator Inbox shows, and the status message, the private details and the Inbox
  thread show it. Its hc terminal is `<repo>-<topic>-stream` (within hc's 32 characters: the
  topic is cut first; a repo name too long to leave 8 topic characters is cut in the hc name
  only), its branch `<topic>`, and its worktree `<repo>-worktrees/<topic>` beside the repo (a repo
  at `~/dev/pan` gives `~/dev/pan-worktrees/<topic>`). A topic already taken by a live terminal, a
  branch or a folder gets `-2`, `-3`, ..., the first free in all three. `pan send --to`, `pan
  relay` and `pan read` take the session name or the topic alone as well as the hc name or
  address; a topic two sessions share (two repos' `date-today`) is refused as ambiguous, like a
  shared Herdr label.
- `orchestrator.worktree_base` (optional, legacy) is the one folder older pan versions put every
  worktree in. New sessions do not use it; keep it set while threads from before still have
  worktrees there, so `pan done` may remove them. `~` expands.
- `orchestrator.default_repo` (optional) is the repo a session starts in when the request names
  no project or repo (`pan spawn` without `--repo`); `pan done` also looks there for a session's
  branch when its worktree folder is gone. Set it when the desk runs outside a repo, as with
  `orchestrator.cwd` above: without it, `pan spawn` uses the folder it runs from, the desk's own
  folder, which is not a git repo, so every start without `--repo` fails (exit 15). `~` expands.
- `orchestrator.parent` (optional) is an hc terminal name or address, typically your home-base
  session: `pan up` starts the desk under it (`hc run --parent <parent> --outlive-parent
  --no-notify`). The desk keeps running if that session ends, hc types no notes about the desk
  into it, and the desk sends it only one-line `blocked` or `error` milestones (`hc send <parent>
  "<status>: pan desk - <short reason>"`), never message text. Requests that are not about a
  session (what to work on, starting a new project, priorities across projects) are answered in
  the thread as ones for your home base. When the parent is not live at `pan up`, the desk starts
  with no parent and a warning is logged; a desk already running is left where it is. Without it,
  the desk runs with no parent (`--no-parent`), as before. Workers never have a parent.
- A config from before herdr-core (with `orchestrator.pane_id`) is rejected with a message naming
  the keys that replace it.
- `project_map` is no longer read: pan always gets its project map from herdrmap. A config that
  still has it loads, with a warning naming the key; delete it.
- `users` is your sender allowlist keyed by Slack user id; a mention from anyone not listed is
  dropped before it reaches the inbox. `channels: ["*"]` allows all channels.
- `share` is no longer read: `pan share` is removed (share links to the Telegram bot instead). A
  config that still has it loads, with a warning naming the key; delete it.
- `slack.agent_sessions` (default `false`): also show Slack's own agent session status in each
  thread (see [What Slack shows](#what-slack-shows)). Leave it off for a workspace or app
  without agent sessions; off, pan behaves exactly as before.
- Run `pan config show` to print the resolved config with the credentials masked.

### Project map (herdrmap)

pan does not work out projects itself. Whenever it needs the map (`pan sessions`, `pan send
--project`, proposing a project) it runs `herdrmap map --json --attention none
--no-extras` (read-only, at most 20 seconds) and reads its output: each project's label, its orchestrator and
streams, and every session's role, parent, branch and goal. pan knows `version` 1 to 4 and reads
them silently. herdrmap is alpha and bumps the version often, so a newer version is read anyway,
with one warning line ("newer than pan knows"); it fails like any other unreadable map only if
the keys pan reads are missing or changed. A version below 1, or one that is not a whole number,
is refused. herdrmap names a
session's agent from the program actually running in it, so pan trusts its roles.

If herdrmap is not installed, fails, takes longer than 20 seconds or prints a map pan cannot read,
pan logs one warning line saying why and carries on as if there were no projects:

- `pan sessions` still lists every session, all standalone (`project` null).
- `pan send --to <name>`, follow-ups and new sessions work as usual: they never need the map.
- `pan send --project`, `pan propose --project-candidate` and `pan confirm` with a project chosen
  refuse with exit 40 and an error that says herdrmap is unavailable and why; nothing is sent or
  asked, and an open question stays as it is.

## Telegram

Telegram is optional. It runs as its own always-on process, `pan telegram-gateway` (launchd agent
`com.pan.telegram`), next to the Slack gateway, so either can restart without the other and a
Telegram-only setup needs no Slack tokens. pan accepts messages only from one Telegram user, the
owner, in their private chat with pan's bot.

### Set it up

1. In Telegram, open @BotFather, send `/newbot`, give it a name and a username ending in `bot`, and
   copy the token it gives you. Make a bot for pan alone: only one process may read a bot's
   messages. Optionally use `/setjoingroups` to keep it out of groups (pan ignores groups anyway).
2. Store the token (hidden prompt). It goes into `~/.pan/credentials.json` at mode `0600`, next to
   the Slack tokens, which are kept:

       pan config set-telegram-token

3. Find your numeric Telegram user id: send the bot any message, then run

       pan telegram whoami

   It reads the bot's waiting messages once and prints only the ids of the people who sent them;
   it accepts none of them (the gateway still gets them all later). Run it before the gateway is
   running, since only one process may read the bot's messages.
4. Add your id to `~/.config/pan/config.json`:

   ```json
   "telegram": { "owner_user_id": 123456789 }
   ```

5. Run `pan service install`; `pan service status` then shows `com.pan.telegram` loaded. Without
   the `telegram` key or the token, `pan service install` leaves the Telegram agent out, says why
   in one line, and removes one left from an earlier install. The same holds for the Slack
   gateway without the Slack tokens, so a Telegram-only setup installs no Slack agent.

### What it does

- Your first message to the bot starts a request: pan adds an eyes reaction and the orchestrator
  handles it as it would a Slack mention. The request is that first message; pan's status message
  is sent as a reply to it and edited in place as the session works, waits and finishes.
- A plain message (not a reply) continues your latest request, like a follow-up in a Slack
  thread: "check", "done", "yes" to pan's question, a new instruction. After `done`, your next
  message starts a new request.
- `new: <text>` starts a new request (as `@pan new:` does in Slack), even while another is going.
- Swipe-reply to any message of an older request (pan's status, an answer, or one of your own) to
  reach that request instead. A reply to a message pan no longer knows (older than 30 days) starts
  a new request.
- Answers come only when you ask, as in Slack: `check`, or "reply here" in the request.
- `help`, `/help` and `/start` get the help text at once, from the gateway itself.
- The bot's menu (the button next to the message box, or typing `/`) lists `/new`, `/check`,
  `/done`, `/sessions` and `/help`; the Telegram gateway sets it for your chat only each time it
  starts (a failure is logged and the gateway runs on). A command stands for the words you would
  type: `/new <request>` is `new: <request>`, `/check` is `check`, `/done` is `done`, `/sessions`
  is `sessions`, also written `/check@<bot username>` and in any letter case. Text after the
  command is kept as typed (`/done --discard` is `done --discard`), and a photo's or file's
  caption is read the same way. `/new` with nothing after it gets "Write the request after
  /new." and reaches nothing. Other `/` commands go to pan as typed.
- pan's question ("Send this to ...?" or "Which session?") comes with buttons: `Yes` and `No` for
  one session, `1`, `2`, ... and `None` for several (also when pan asks again). A tap counts
  exactly as typing `yes`, `no`, `none` or the number in that request: the buttons go away and the
  question gains a "You picked: ..." line. A tap on a question pan no longer asks (already
  answered, expired, or older than the reply index's 30 days), or a second tap on one, only shows
  "This question has closed." Typing the answer still works as before.
- Type commands without `@pan` (every message in the chat is to pan): `done --discard`, `check`.
  A leading `@pan` or `@<bot username>` is ignored, so `@pan done --discard` works too, and pan's
  own replies write commands the way you type them here, for example `send "done --discard"`.
- A photo or a file (up to 20 MB) is downloaded to `~/.pan/attachments/<request>/` (folder
  mode 0700, file mode 0600, the file's own name made safe, or `photo-<message id>.jpg`), and the
  orchestrator gets your caption followed by one `Attached file: <path>` line, so the session can
  open it. A larger file gets "That file is over 20 MB; send a link instead.", and a failed download
  "I couldn't download that file; please send it again."; neither reaches pan. An album is taken as
  separate messages, one per photo or file. `pan done` deletes the request's attachments (but only
  unties a session pan did not start, which may still use them); `pan stop` and `forget` keep
  them; a folder older than 30 days is deleted when the Telegram gateway starts and every 6 hours
  after, unless its request is still tied to a running session.
- A voice note, audio, video, video note or sticker gets one reply: "Voice notes and videos aren't
  supported yet; send text, a photo or a file." Other messages (locations, polls) are ignored.
- Messages from anyone else, and any group chat, are dropped without a reply.
- Messages sent while the Mac was asleep or off arrive when the gateway is back (Telegram keeps
  them for 24 hours).
- A session's answer is formatted: bold, italic, strikethrough, code, code blocks (with their
  language), links, quotes (folded when longer than 12 lines), headings as bold lines, bullets
  as "•" and tables as a monospace block. If Telegram refuses a formatted part, pan sends that
  part again as plain text, so nothing is lost. Everything else pan sends (status, notices,
  questions, session lists) is plain text: names and text from you or a session are shown as
  typed. Long messages are split under Telegram's limit (4096, counted as Telegram counts); a
  code block or quote cut between parts is closed and reopened. Local paths are
  cut to their last part, as in Slack, except in the
  private details and the sessions list: the chat is already private to you. A private chat has
  no message links, so the sessions list has none.

### One thread per request (Threaded Mode)

Optional. In @BotFather, open your bot, then Bot Settings, and turn on Threaded Mode (let users
create threads). Restart the Telegram gateway (`pan service install`, or let launchd restart it);
it reads the setting once at start (getMe's `has_topics_enabled`) and logs whether topics are on.
With it off, or when the setting cannot be read, everything above holds unchanged.

With Threaded Mode on, Telegram opens a new thread for each new chat you start with the bot, and
pan treats each thread as one request:

- Your first message in a thread starts the request; every later message there continues it,
  whether plain, a swipe-reply, a photo or file with a caption, or a menu command. The "latest
  request" rule and `new:` are not used inside a thread: `new: ...` there reaches pan as typed.
  Start a new chat (a new thread) for a new request.
- pan sends everything for that request (status, answers, questions with their buttons, and the
  gateway's own replies such as help) into the thread; the status message is still edited in
  place.
- Telegram's "thread created" message is not a request: pan only remembers the thread's name.
- `done` closes the request as before and renames the thread "Done: <its name>" (or "Done: pan
  request" when pan never saw the name), cut to Telegram's 128 characters; a failed rename is only
  logged. A later message in the same thread starts a new request there.
- A message outside any thread (an older client, or one from before Threaded Mode was on) is
  handled as above, without threads.

The orchestrator passes the chat as `--channel tg:<chat id>` to the same commands it uses for Slack;
`tg:` is how pan tells a Telegram chat from a Slack channel. A request that is a thread has the
id `topic-<thread id>` (`--thread topic-<thread id>`); any other request the id of its first
message. Bot API request URLs, file download
URLs included, carry the token, so pan keeps the `httpx` and `telegram` loggers at WARNING, cuts
the token out of anything they print, and logs only an error's type; a rejected token stops the
gateway with exit 44 and "polling failed: InvalidToken". Attachments are logged by kind and size
only.

## Start the orchestrator

    pan up

`pan up` is idempotent and safe to run any time. It starts the pan desk (the orchestrator Claude
session) in its hc terminal, under `orchestrator.parent` when that is set and live, if it is not running (a fresh session that drains the inbox once on boot), marks workers
whose terminals are gone as `failed`, and wakes an orchestrator that is already running so any
backlog in the inbox is drained. Before that, on every run, it writes the desk's instructions
(`src/pan/desk/AGENTS.md`, installed with pan) into `orchestrator.cwd` as `AGENTS.md`, creating
the folder private (mode 0700) when missing, so an upgrade reaches the next desk started there.
They say who the desk is and fence off what is not its job (the Plannotator Inbox, building pan,
orchestrating projects, cross-project decisions); how to handle a message stays in the
orchestrating skill. An `AGENTS.md` there that pan did not write (its first line is not pan's
marker comment) is never overwritten: `pan up` leaves it, logs a warning and says the
instructions were not written. herdr-core restores no agents after a Mac reboot, so run `pan up`
after one, or install the LaunchAgents below (`pan service install`) to do it at login. A worker lost
to a reboot keeps its worktree; a follow-up in its thread can reopen it there (`pan reopen`).

The boot brief and every wake name the installed orchestrating skill (`SKILL.md`) and its version
(a short hash of the file). To test a branch, run `uv tool install <checkout> --force` and then
`pan service install`: the restarted watcher's next wake carries the new version, and the running
orchestrator reads the branch's skill again before it drains.

## Run always-on (launchd)

Two LaunchAgents keep the gateway and watcher up across sleep/wake, each `KeepAlive=true` and
`RunAtLoad=true` (three with the Telegram gateway, `com.pan.telegram`, installed only when the
config has `telegram` and the Telegram token is saved). A gateway whose tokens are missing is not
installed (it would only restart forever): `pan service install` prints one line saying which and
why, and removes one left from an earlier install. A config file that exists but cannot be read
fails the install with exit 11 and changes nothing. A third (`com.pan.up`) runs `pan up` once at login and is retried by launchd only
if it fails (for example while the hc core is not reachable yet). Install all three, so pan starts by
itself after a login or reboot:

    pan service install     # write ~/Library/LaunchAgents/com.pan.{gateway,watcher,up}.plist and load them
    pan service status      # per agent: plist installed, loaded, pid, last exit code
    pan service uninstall   # unload them and delete the plists (the hard off switch)

`install` fills each template with your home directory and the absolute path of the `pan` on your
`PATH` (falling back to `~/.local/bin/pan`, where `uv tool install` puts it), creates `~/.pan/logs`
for the agents' output (`<name>.out.log`, `<name>.err.log`), and loads the agents with `launchctl
bootstrap gui/<uid>` in the order gateway, telegram (when configured), watcher, up. Running it again reinstalls (each loaded
agent is booted out first), so run it again after moving the `pan` install. The plists set `PATH` to
include `~/.local/bin`, where the herdr-core installer puts `hc`, since launchd's default `PATH` does
not.

Manual fallback: the templates ship in the package at `src/pan/launchd/`, with a `<PAN_HOME>`
placeholder for your home directory and `<PAN_BIN>` for the `pan` executable:

```sh
mkdir -p ~/Library/LaunchAgents ~/.pan/logs
for svc in gateway watcher up; do
  sed -e "s|<PAN_HOME>|$HOME|g" -e "s|<PAN_BIN>|$(command -v pan)|g" \
    "src/pan/launchd/com.pan.$svc.plist.template" > "$HOME/Library/LaunchAgents/com.pan.$svc.plist"
  launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.pan.$svc.plist"
done
```

For interactive debugging instead of launchd, run them in hc terminals: `hc run --bg --no-parent
--name pan-gateway pan gateway` (and the same for the watcher).

### Lid-closed execution

The intended lid-closed story is the proven `caffeinate` + `pmset disablesleep 1` pattern, engaged
**only on AC power and only while at least one worker is active**, so the machine is never forced
awake for nothing. It is **not built yet**, so pan does not hold the machine awake today — keep the
lid open, or expect the machine to sleep.

## CLI

`pan` is a Typer toolbelt; the two long-runners are launchd-supervised, the rest are one-shot:

| Command | What it does |
| --- | --- |
| `pan gateway` | Run the always-on Bolt Socket Mode gateway (blocking). With `slack.agent_sessions` on it also sends Slack `processing` again for every working session at start and every 45 minutes. |
| `pan telegram-gateway` | Run the always-on Telegram gateway: long polling for the owner's messages to pan's bot (blocking). Exit 11 without the config's `telegram` section, 12 without the bot token. |
| `pan telegram whoami` | Print the user ids that sent pan's bot a message, for `telegram.owner_user_id`. Accepts none of the messages. |
| `pan watcher` | Run the inbox watcher that nudges the orchestrator (blocking). |
| `pan service install\|uninstall\|status` | Install and load, remove, or inspect the gateway, telegram, watcher and up LaunchAgents (macOS). A gateway without its tokens (Telegram also without its config) is not installed, with one line saying why. |
| `pan config set-token` | Write the Slack tokens into `~/.pan/credentials.json` at mode 0600 (prompts), keeping the Telegram token. |
| `pan config set-telegram-token` | Write the Telegram bot token into the same file (hidden prompt), keeping the Slack tokens. |
| `pan config show` | Print the resolved config, credentials masked, and whether the Telegram token is set. |
| `pan inbox drain --json` | Atomically drain the inbox, emitting each item (with `mentioned`: false for a reply without `@pan`) with its cleaned text (mention, client signature and phone punctuation removed), its thread's tie and pan's open `pan propose` question in the thread. A reply from the requester after the question marks it answered and records its text, which `pan confirm --choice` needs. Every drained item is also kept for 24 hours (at most 1000) in `~/.pan/drained.jsonl`, so `--item` can find what the person typed. |
| `pan up` | Start the orchestrator if needed, mark lost workers failed, wake it (idempotent). |
| `pan spawn --thread … --task … --channel … [--stream …] [--repo …] [--thread-reply]` | Create worktree + hc terminal + worker, named `<repo> <topic> stream` from `--stream` (see the config notes on session names); tie the thread to it; post the thread's status message and send the Inbox thread to the requester only. With `--thread-reply` (the message was a reply inside a Slack thread) the brief names the channel and thread ts and tells the session to read the whole thread first with its own Slack read-thread tool (`slack_read_thread`), only to read. A task that links to a post on X gets a paragraph telling the session to read it through X's own embed service (cdn.syndication.twimg.com), then the public mirror api.fxtwitter.com, since x.com needs a login. |
| `pan reopen --thread … --task … [--item …] [--reply-in-slack]` | Reopen a finished or lost worker in its worktree, continuing its conversation; the thread's status message says Working again. `--reply-in-slack` switches the thread to posting answers in Slack. A thread from X (its record, or the `--item` pan drained) exits 35. |
| `pan threads get --thread …` | Print a thread's `ThreadRecord` as JSON. |
| `pan threads set --thread … --status …` | Set a thread's `ThreadRecord` status. |
| `pan post --thread … --channel … --text …` | Post in the thread (Slack) or chat (`--channel tg:<chat id>`, Telegram), in parts when long, through that source's single egress. `pan slack-post` is kept as a hidden alias. |
| `pan status --thread …` | Report a worker's live status (from its hc terminal). |
| `pan sessions [--json] [--show <address,…> --thread … --channel … --requester …]` | List every live hc terminal with the last thing each was asked, marking pan-owned ones and status drift. With `--show` and the three thread options, send the requester alone the sessions at those addresses (the orchestrator's pick, in its order, at most 5), each with its state and a link to its thread. Each session's project, role, branch and goal come from herdrmap; when it is unavailable every session is listed as standalone, after one warning line. Exit 32: the private message failed, and nothing was posted. |
| `pan check --thread … --channel …` | Bring the thread's status message up to date, post the tied session's latest answer as its own message (its transcript's last answer, or its screen lines; nothing when there is neither), and send its Inbox thread and terminal to the requester only. |
| `pan send --thread … --channel … [--to <name> --item …] --task … [--reply-in-slack]` | Send a task to a live session (pan's own or one of yours) and tie the thread to it; post the thread's status message (Working) and send the Inbox thread to the requester only. `--to` must match exactly (address, name, or Herdr label or space) and appear, as a whole word or phrase in any letter case, in the person's message pan drained as `--item <item id>` (the requester's newest in this thread; a later message from someone else does not count); otherwise nothing is sent and it exits 28. A thread from X exits 35. Without `--to`, send a follow-up to the thread's tied session. `--reply-in-slack` switches the thread to posting answers in Slack (on a follow-up it stays on for the thread; leaving it off never turns it off). A busy session (or one whose state pan cannot read, except a brand-new Claude session that has not answered yet) is refused with "<name> is busy; try again, or @pan check"; nothing is typed. |
| `pan send --thread … --channel … --project <project> --task … --requester … --item …` | Send the task to a project's orchestrator instead of a session. `<project>` must name exactly one project (its label in any letter case, or its orchestrator's exact address or name) and appear in the person's message (`--item`), else nothing is sent and it exits 28. pan types the task once, under a short neutral header ("From Slack, for the <project> project (a request the person confirmed; reply in your own thread, nothing goes back to Slack):"; "From Telegram" in a Telegram chat), with no pan commands, thread ids or links, and posts "Sent to <orchestrator>; it will answer in its own thread." The orchestrator answers in its own Inbox thread; nothing comes back to Slack or Telegram, and the thread is not tied, so its next message starts fresh. Busy and waiting orchestrators are refused as for any send (exit 26 or 23). Exit 40: herdrmap is unavailable, so pan sees no projects; nothing is sent. Not with `--to`; `--reply-in-slack` has no effect here. |
| `pan propose --thread … --channel … --to … --task … --requester … --item … [--candidate <address> …]` | After `pan send` exits 28: ask in the thread whether to send the task to the proposed live session ("Send this to <session>? Reply yes.") or which of up to three ("Which session? Reply 1, 2 or 3"), storing the question. Candidates that are not live terminal addresses are dropped; with none left it says no session matches. Types nothing. `--item` must be the requester's newest message pan drained in the thread, else nothing is asked and it exits 28; a thread from X exits 35. `--project-candidate <orchestrator address>` (up to 3, not with `--candidate`) proposes projects instead, after `pan send --project` exited 28: "Send this to the <project> project? Reply yes."; confirming sends the task plainly to that project's orchestrator as `pan send --project` does. Exit 40: only projects were proposed and herdrmap is unavailable; nothing is asked. |
| `pan confirm --thread … --channel … --choice <yes\|1-3>` / `--cancel` | Act on the requester's reply to that question, as the orchestrator read it: send the stored task to the chosen session (still live, same name) and tie the thread (for a chosen project, send it plainly to its orchestrator and tie nothing, as `pan send --project` does), or drop the question and post "Not sent.". `--choice` exits 34, sending and posting nothing, until the drain has seen the requester reply in the thread since pan last asked, when that reply declines ("no", "none of those"), when `yes` is chosen but the reply is not a plain yes (a yes word with at most "please", "thanks", "go ahead" or "that one" after it), or when a number is chosen but the reply does not start with it ("2", "2 please", "#2"). Re-asking, and refusing a busy or waiting session, clear the reply and count as asking again. A question stays open 30 minutes from when pan last asked; one stored before pan kept the requester is never answered and expires. Exit 40: the choice is a project and herdrmap is unavailable; nothing is sent, and the question and its answer stay open, so the same `pan confirm` works once herdrmap does. |
| `pan forget --thread … --channel …` | Untie the thread from its session (never stops it); say so in the thread. |
| `pan done --thread … --channel … [--discard --item …]` | Close the thread's session: remove its terminal, its worktree and its branch, mark it done and untie the thread. Keeps everything (exit 29) while the worktree has uncommitted files or the branch unpushed commits, and refuses while the session is working (exit 26) or waiting on a prompt (exit 23), unless `--discard`. `--discard` needs `--item`: the thread requester's newest message pan drained in this thread, exactly `done --discard` (a phone's `—discard` counts); otherwise nothing is touched and it exits 33. Exit 30: a git cleanup failed (retry with `done`); exit 31: a folder pan never removes. A session pan did not start is only untied. See [Closing a session](#closing-a-session). |
| `pan relay <target> <message> --thread … --channel … --item …` | Send a message into a live terminal (address, name, or Herdr app label). The target must be named in the sender's newest message in the thread (`--item`), else exit 28; a thread from X exits 35. |
| `pan read <target> [--full]` | Print a terminal's recent output, or the full transcript. |
| `pan stop --thread …` | Kill switch: kill and remove the worker's terminal, mark the thread FAILED and edit its status message to Stopped. Refuses for a session pan did not start: it only unties the thread. |
| `pan interrupt --thread … --channel … --item …` | Press the stop key in the thread's tied session (Slack's Stop button, or a typed `interrupt`): it stops its current step and stays open, the thread stays tied, the status message says Finished and pan posts "Interrupted <name>; the session is still open." A busy session is interrupted too. Never removes the terminal or the worktree. `--item` must be the thread requester's newest message pan drained in this thread and exactly `interrupt`; otherwise nothing is pressed, pan posts "Only the person who started this session can interrupt it." and it exits 45. A thread from X exits 35; a session pan did not start exits 25; a session with no live terminal exits 22; a thread with no tied session exits 14; each says so in the thread. |
| `pan hook stop` / `pan hook notification` | Claude Code worker hooks: mark the thread idle / blocked and edit its status message to Finished / Waiting for you (with the prompt's text); the stop hook also posts the answer, alone, when the request said "reply in slack". Only a prompt waiting on the person (a permission prompt) marks blocked; the idle reminder Claude Code sends after a minute changes nothing. |
| `pan hook inbox-link` | Claude Code worker PostToolUse hook on the Inbox tool (records the session's Inbox thread id and link). |
| `pan hook session-start` | Claude Code worker SessionStart hook (records the session id and transcript path). |

When pan cannot use the `--item` given to `send --to`, `propose`, `relay` or `done --discard`, it
posts "I couldn't act on that message; please send the request again." in the thread.

## What Slack shows

pan keeps a thread readable for everyone in the channel:

- **One status message per thread**, edited in place: *Working* (with the task, cut short), *Waiting
  for you* (a prompt waits at the terminal), *Finished* (the turn ended), *Closed* (`@pan done`) or
  *Stopped* (the session failed or was stopped). Small grey text under it names the session, how
  long the task has run and when the status was last updated (in each reader's own time zone). If
  the message was deleted or cannot be edited, pan posts a new one.
- **The answer as its own message**, sent as the session wrote it in a Slack `markdown` block, so
  Slack renders its Markdown itself (headings, tables, task lists, code blocks with their
  language, links), with no session name, Inbox link or "has finished" line around it. Its first
  line is the notification text. Answers over 11,500 characters are split into numbered parts
  ("(1/2)"), a code block cut between parts being closed and opened again. If Slack refuses the
  block, that part is posted the old way, converted to Slack's own format, so no answer is lost.
  The same answer is never posted twice: `@pan check` after a reply-in-Slack turn only updates
  the status. pan's other messages (status, help, private details, short lines) keep Slack's
  own format.
- **Private details only to you.** The session's Plannotator Inbox thread (its link is on your
  machine, so it means nothing to colleagues), its name and the terminal address arrive as a
  message only the requester can see, when the session starts and on `@pan check`. pan never puts
  a `localhost` link in a normal message.
- **Refusals stay one short line**: busy, waiting on a prompt, not found.
- **Buttons on pan's question.** "Send this to ...? Reply yes." comes with `Yes` and `No`
  buttons, "Which session?" with `1`, `2`, ... and `None`. A tap counts exactly as typing `yes`,
  `no`, `none` or the number in the thread: the buttons go away and the question gains a
  "@you picked 2" line. Only the person pan asked can tap (anyone else sees "Only the person who
  asked can answer this.", privately); a tap on a question that is answered, expired or replaced
  by a newer one, or a second tap, sees "This question has closed." Asking again after an unclear
  reply stays a plain line, and typing the answer still works as before. The buttons need
  interactivity on in the Slack app, which `slack/manifest.yaml` sets (over Socket Mode, so no
  request URL).

- **Slack's own session status** (with `slack.agent_sessions` on). Under the thread Slack shows
  the session's state natively, next to pan's status message: *Working* (`processing`, with a
  Stop button) while the session works, `suspended` while it waits for you, `active` once the
  turn is over or the session was stopped (the thread stays tied), and `closed` after `@pan done`.
  pan sets it with `agents.sessions.setStatus` on every status change, best effort: a failure is
  only logged and never holds up the status message. Slack drops `processing` after an hour, so
  the gateway sends it again every 45 minutes for sessions still working.
- **Stop interrupts, it does not end the session.** Pressing Slack's Stop button reaches pan as
  the word `interrupt` from you in the thread (only from someone on the allowlist, in a tied
  thread). pan presses the session's stop key (Escape in Claude Code), so it stops its current
  step and stays open: send a follow-up to carry on, or `@pan done` to close it. Only the person
  who started the session can interrupt it. Typing `interrupt` does the same.

- **No local paths in public posts.** Every message and status edit pan posts in a thread has
  paths under `/Users`, `/home` or `~` and `file://` URLs cut to their last part (`.../pan-7`),
  in code too. A path continues past a space only after a folder name with no file extension
  and into a run holding a `/` that starts no new path or URL (`/Users/me/My Project/x.py` becomes
  `.../x.py`). A link to a local file shows only its label; web links and mentions keep their
  target with paths cut from their label. The private
  details sent only to you are not cut.

These use `chat:write` only (posting, editing and ephemeral messages); no new scope is needed.

Exit codes of the `pan` commands: 10 unauthorized sender, 11 config missing, 12 credentials, 13
inbox, 14 thread not found, 15 spawn, 16 terminal host, 17 Slack post, 20
target not found, 21 target ambiguous, 22 terminal gone, 23 waiting on a prompt, 24 terminal name
taken, 25 not a pan session, 26 busy, 27 service, 28 no exact match (propose instead), 29 unsaved
work, 30 git cleanup failed, 31 unsafe worktree, 32 private message failed, 33 `--discard` not typed
by the person, 34 open question not answered by the requester, 35 a thread from X may only start new
sessions, 36 pan has no brief for the request's source yet (nothing was started), 40 pan cannot
read the project map (herdrmap is unavailable; see [Project map](#project-map-herdrmap)), 44
Telegram send, edit or read failed, 45 `pan interrupt` not asked for by the person who started the
session. Codes 37 to 39 are no longer used (they were `pan handoff`'s), nor are 41 to 43 (they were
`pan share`'s).

## What to say in Slack

Mention `@pan` and say what you want in your own words. The orchestrator Claude session reads each
message for its meaning and picks the action; the `pan` commands it runs do the work and keep the
safety rules, whatever it decides. When it is unsure, it asks you in the thread.

| Say, for example | What pan does |
| --- | --- |
| `<task>` | In a new or untied thread, start a new session in a new worktree. In a tied thread, send it to the tied session. |
| `start a new session: <task>` | Start a new session even in a tied thread; the tie moves to it, the old session keeps running. |
| `to <name>: <task>` | Send the task to a live session, pan's own or one of your desk sessions, and tie the thread to it. It is sent at once only when `<name>` exactly matches a session's address, terminal name, or Herdr label or space, and you typed it. Otherwise pan sends nothing: it proposes the session you most likely meant ("Send this to stream-pan (work / 1, folder pan)? Reply yes.") or up to three ("Which session? Reply 1, 2 or 3:"), and sends only when you, the person who asked, answer in the thread within 30 minutes with `yes` or the number; anyone else's reply never sends. With no likely session it says how to start new work. A busy session gets "<name> is busy; try again, or @pan check" and nothing is typed. Not available to messages from X. |
| `<project>: <task>`, `for the <project> project: <task>` | Send the task to the project's orchestrator (a project is an orchestrator session and the streams it started). The desk asks first ("Send this to the atlas project? Reply yes."); on yes pan types the task once into that orchestrator, with a short header saying it came from Slack and that nothing goes back, and posts "Sent to <orchestrator>; it will answer in its own thread." The orchestrator answers in its own Inbox thread, not here, and this thread is not tied to it: your next message starts fresh. A name that is exactly one session's address or name is a send to that session instead. A new task that names no project or session but is plainly about a project with a live orchestrator, or about work a running session is already doing, is proposed the same way before the desk starts a new session: yes sends it to that project or session; no ("Not sent.") or no likely match starts a new session as usual. Not available to messages from X. |
| `check`, `any news?` | Post the tied session's latest answer here. |
| `what's running`, `sessions ocr` | Show you alone up to 5 sessions, each with its state and a link to its thread: the ones you most likely mean, or all of them, waiting on you and working first. |
| `forget` | Untie the thread; the session keeps running. |
| `interrupt`, or Slack's Stop button | Stop the tied session's current step; the session stays open. Only the person who started it. |
| `done` / `done --discard` | Close the thread's session and remove its worktree and branch; see [Closing a session](#closing-a-session). Unsaved work is thrown away only when your whole message is `done --discard`. |
| `reply in slack`, `post it here` | Also post the session's answers here at every turn end. |
| `--stream <name>` | Name a new session's terminal. |
| `relay <name> <message>` | Send a one-off message into any live session; ties nothing. |
| `read <name> [--full]` | Summarize what a live session is doing, or post its whole transcript; ties nothing. |
| `help [command]` | The CLI help, answered at once by the gateway. |

### Closing a session

`@pan done` in a thread closes the session tied to it, once its work is saved:

- In a thread with no tied session, pan replies "This thread has no session." and does nothing.
- A session pan did not start (one of your desk sessions) is only untied: "Untied this thread from
  desk-x; pan never closes sessions it didn't start."
- A session pan started that is still working, or waiting on a prompt, is refused: "pan login stream is
  still working; send `@pan done` when it finishes, or `@pan done --discard` to stop it now."
- pan then looks at the session's worktree and branch (read-only). Work counts as unsaved when the
  worktree has uncommitted or untracked files (ignored files, and the untracked
  `.claude/settings.json` pan writes there at spawn, do not count; a tracked settings file the
  session changed does), or the branch has commits its upstream lacks. An upstream deleted after a
  merge (shown as gone after `git fetch --prune`) counts as holding them; with no upstream, commits
  merged into neither the repo's default branch (`origin/HEAD`) nor the branch the main checkout is
  on (the one pan created the worktree from) count. With unsaved work pan keeps everything: "pan login
  stream has 2 uncommitted files and 1 unpushed commit; kept it. Push or commit them, or send `@pan done
  --discard`."
- Otherwise pan removes the session's terminal (if it is still there), removes the worktree
  (forced only with `--discard` or when pan's settings file is all that is left) and deletes the
  branch (`git branch -D` with `--discard`, when it has no commits outside the base branches, or
  when its upstream is gone; else `-d`), then marks the thread's record done and unties it:
  "Closed pan login stream and removed its worktree and branch."
- If the worktree folder is already gone, pan prunes the repository's record of it and deletes the
  branch under the same rules, judging the branch's commits. It finds the repository from the
  record (pan stores it at spawn); for records from before that, it uses the orchestrator's folder
  only if that repository has the branch. The reply says only what it removed.
- If a git command fails (exit 30), the thread stays tied with its status unchanged, so `@pan done`
  again finishes the cleanup. pan removes a worktree only inside its repo's `<repo>-worktrees`
  folder, or (for sessions started before that) inside the legacy `orchestrator.worktree_base`;
  any other folder, or a main checkout, is never removed (exit 31).

`done --discard` skips the busy and unsaved-work checks. `pan stop` is still the kill switch: it
marks the thread failed and leaves the worktree alone.

### Your own sessions

A named session can be any live session, including desk sessions pan did not start. pan types the task
only when the session is idle (busy, or a state pan cannot read, is refused; waiting on a prompt is
refused too), with one line on top saying it came from Slack via pan and naming the Plannotator Inbox
thread to use. When pan knows the session's thread (pan found it earlier) the line names it;
otherwise it says to keep using the session's existing thread for this work, or to start one named
`<name>: <short task>`.

The orchestrator only proposes a session it is not sure of: `pan propose` keeps only live terminal
addresses, the question is stored per thread in `~/.pan/confirmations.json` (next to the thread
map), `pan inbox drain` marks it answered when you reply in the thread, and `pan confirm` sends only
after that mark and checks the session is still the same live terminal before typing.

Follow-ups in the thread go to the same session with the same checks. pan never stops, removes or reopens a desk session: `pan stop`
only unties it, and when it has ended pan says so and suggests starting new work or naming another session. Desk sessions
have no pan hooks, so `check` looks their Inbox thread up by name (`plannotator inbox call
read_thread`, read only); when it is not found, only the name is shown.

## First task

From Slack (or your phone), in a channel where the app is present:

```
@pan create /tmp/pan-hello.txt containing today's date, then tell me the contents
```

You should see the `:eyes:` ack within about a second, then a status message saying *Working*, and
a message only you can see naming the session's Plannotator Inbox thread. The worker runs in its own git worktree and hc terminal and reports in
that Inbox thread; add "reply in slack" to the message to also get its answer in the Slack thread. A
follow-up reply in the same thread goes to the same worker, with or without `@pan`, because pan is
already working in that thread; `@pan check` posts its latest answer. A reply without `@pan` in any
thread not currently tied to a session or just started with `@pan` is ignored: a thread pan never
worked in, or one pan untied, by `@pan done`, `forget`, moving its session to another thread, or a
failed start.
When you start a session with a reply inside an existing thread, its brief tells it to read that
whole thread first with its own Slack read-thread tool, so it sees the earlier messages; pan does
not copy the thread anywhere.
