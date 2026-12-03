# 0005: Telegram as a second message source

Status: accepted

## Context

pan was reachable only from Slack. The person wants to send pan work from Telegram too, in a
private chat with a bot of their own, with the same safety rules. Decisions 0001 (layers) and 0002
(typed events) prepared for a second source: the backend reports typed events through a
`Reporter`, and every record is keyed by a `Conversation` (source, id, place). This record covers
what Telegram adds and where it goes.

## Decision

- **Source and identity.** `ThreadSource.TELEGRAM`. A Telegram conversation is a request: its id is
  the message id of the request's first message, its place `tg:<chat id>`. The orchestrator passes
  the place as `--channel tg:<chat id>` to the same commands it uses for Slack; the `tg:` prefix is
  how the CLI tells a chat from a Slack channel (`Conversation.for_place`), so no `--source` flag
  is needed. The drained-log gates compare whole conversations, so an item from one chat never
  passes a gate named with another chat or a Slack channel.
- **Requests instead of threads.** A private chat has no threads (unless Threaded Mode is on, below). `data/reply_index.py` (`ReplyIndex`
  seam, `FileReplyIndex` over `reply_index.jsonl` next to the thread map, 30 days, at most 5000
  entries) maps each message pan saw or sent to its request's root, and keeps each chat's latest
  request in `reply_index_latest.json`, under the same lock. Only the person's message moves it,
  when the gateway records the first message of a request; pan's own sends never do, so pan
  posting in an old request whose entries have expired does not make it the latest. `pan done`
  clears it when it names the request done, so the next plain message starts a new request. The
  pointer is written before the index, so a crash between the two leaves a pointer to a root the
  index lacks, which `latest_root` reads as none (the next message starts a request), never an
  index entry that a stale pointer hides. A plain message continues the chat's latest request (as a thread reply, so it answers
  pan's question and reaches the tied session); `new:` (Slack's `@pan new:`) or an empty chat
  starts one rooted at the message. A swipe-reply joins its parent's request, never the latest; a
  reply to an unknown parent makes that parent the root. Every message pan sends is recorded
  `sent_by_pan`, which is also the echo guard. Continuing by default was the person's choice: on a
  phone, swipe-replying to every follow-up is the friction the Slack thread does not have.
- **Command menu.** At start the gateway sets the bot's commands (`/new`, `/check`, `/done`,
  `/sessions`, `/help`) for the owner's chat only and its menu button to that list. A command is
  rewritten to the words it stands for (`/new <text>` to `new: <text>`, `/check` to `check`)
  before the item is appended, so the orchestrator and the gates read the same text as when it
  is typed; this is spelling, not deciding what a message means. `done --discard` has no menu
  entry on purpose: it stays typed (or `/done --discard`).
- **Tap-to-answer.** pan's question is sent with inline buttons (`Yes`/`No` for one candidate,
  `1`..`n` and `None` for several; callback data `pan:<choice>`), built from a pan-owned
  `TelegramKeyboard` that only the adapter turns into the Bot API's markup. The gateway polls
  `callback_query` updates too and turns a tap into the inbox item typing the same word would make
  (`yes`, `no`, `none` or the number, in the tapped question's request, id
  `telegram-cb-<update id>`), so the gateway still decides nothing and `pan confirm`'s gates see a
  tap as a typed reply. It takes a tap only from the owner in their private chat, with data from a
  pan button, on a message the reply index records as pan's, while that request's question is
  still open (`PendingConfirmations`, not expired), and not on a question already tapped: the
  gateway keeps the last 500 tapped questions in memory, so a second tap sent before the buttons
  were removed is refused. After a restart the in-memory set is empty, but the accepted tap's
  buttons were already removed, and a question pan has since confirmed or cancelled is closed by
  the open-question check. A refused tap gets the toast "This question has closed."; every tap is
  answered so the client's spinner stops. A tap records nothing in the reply index and does not
  move the latest request, as a typed reply in an existing request does not.
- **One thread per request (Threaded Mode).** With the bot's Threaded Mode on (in @BotFather:
  the bot's settings, Threaded Mode, letting users create threads), Telegram opens a thread of
  the private chat for each new chat the person starts, and pan makes each thread one request:
  id `topic-<message_thread_id>`, place `tg:<chat id>` as before, so every command line stays the
  same and the reporter tells a thread from a root message by the id alone. The gateway reads the
  mode once at start (getMe's `has_topics_enabled`); off, unreadable, or a message without a
  thread id: everything works as without threads. In a thread every message continues the
  thread's request whatever it replies to; the chat's latest pointer is not used and `new:` is
  passed on as typed (a new request is a new thread, the natural Telegram way). Whether a message
  continues a request is the reply index's call: a topic request is open in its own slot of
  `reply_index_latest.json` from the person's message until `pan done` closes it (and while the
  index still holds a message of it), so the thread's next message after `done` starts a new
  request under the same id; the thread map (a new session ties a new record), the attachments
  (the folder is made again) and the open question (keyed by the conversation) need nothing new
  for a reused id. Telegram's "topic created" service message is not a request: the gateway keeps
  the thread's name in `reply_index_topics.json` (newest 1000). Everything pan sends for a topic
  request goes into its thread (`message_thread_id`, no reply-to), the gateway's own replies
  included. `pan done` reports the same events as before; on those that end a request (session
  closed, no session, desk session untied) the Telegram reporter renames the thread "Done: <its
  name>" (editForumTopic, cut to 128 characters), logging a failure only. pan creates no threads.
- **A separate process.** `pan telegram-gateway` (launchd agent `com.pan.telegram`) runs long
  polling next to the Slack gateway instead of inside it, so either restarts without the other
  and a Telegram-only setup needs no Slack tokens. `pan service install` installs it only when
  the config has `telegram`, and removes a leftover one when it does not. Pending updates are
  kept, so messages sent while the Mac slept arrive on wake.
- **One owner.** `telegram.owner_user_id` is the only sender accepted, and only in their private
  chat with the bot. Strangers, groups, bots and pan's own messages are dropped without a reply.
  `pan telegram whoami` reads the waiting messages once, without confirming them, to find the id.
- **Vendor confinement.** python-telegram-bot is imported only under `frontend/telegram/`
  (`adapter`, `gateway`, `reporter`, `render`) and `tests/unit/test_telegram_adapter.py`; ruff
  `TID251` bans `telegram` everywhere else, in the root config and each layer's `ruff.toml`. The
  adapter is the third place that reads a token's secret value. Bot API request URLs carry the
  token, so the `httpx` and `telegram` loggers are kept at WARNING, print only to stderr through
  a formatter that cuts out the token and anything shaped like one (tracebacks included), and
  errors carry only their type. Polling that cannot start or stops on an error (a rejected token)
  raises `TelegramPostError("polling failed: <type>")` from None (exit 44), and any failure of a
  download, Telegram's or not, becomes `TelegramPostError("download failed: <type>")`.
- **Routing the reports.** `frontend/wiring.py` has a `RoutingReporter` that hands each event to
  the Slack or Telegram reporter by the conversation's source, building each reporter only when
  first used; commands that know their conversation take its reporter directly
  (`Wiring.reporter_for`), so missing credentials fail before anything changes.
- **Plain text, answers formatted.** Telegram messages are sent with no parse mode, except a
  session's answer (below). The wording stays in
  `slack_render`, rendered through a `TextMarkup` per source: `SLACK_MARKUP` (mrkdwn, `@pan`
  before a command) and `PLAIN_MARKUP` (no markup, no mention, commands in double quotes), so
  text from a person or a session is shown as typed and never regex-stripped afterwards. The
  gateway drops a leading `@pan` or `@<bot username>`, so the gates read what the person meant.
  Messages are split by Telegram's own count (UTF-16 code units, 4096) with no fences added.
  Paths are cut as in Slack, except in the private details and sessions list, which already go
  only to the owner.
- **Formatted answers.** A session's answer (`AnswerReady`, from `check` or reply-in-thread mode)
  is the one message sent with parse mode HTML: `frontend/telegram/format.py` turns the
  GitHub-flavoured Markdown sessions write into the tags Telegram supports (bold, italic,
  strikethrough, code, pre with a language class, links to http, https and mailto only, and
  blockquote, expandable past 12 lines); headings become a bold line, `-`/`*`/`+` items "• "
  lines, tables a pre block as typed, and everything else is escaped and shown as typed. Inline
  formatting never spans a line, so each line is balanced on its own and a part can end at any
  line; parts are cut by the visible text's UTF-16 count, preferring a blank line, and a code
  block or quote cut between parts is closed and opened again (same language) in the next part.
  Underscores inside a word or before a file extension (`snake_case`, `__init__.py`) are never
  emphasis, and Telegram's nesting rules are kept (no code inside bold or a link). Paths are cut
  from the Markdown before it is converted. Status messages, notices, questions with buttons, the
  private details and the sessions list stay plain: their wording is pan's, and plain cannot be
  refused. Telegram refusing a formatted part (a `BadRequest` about its markup, length or
  emptiness) raises `TelegramFormatError`, a `TelegramPostError` the reporter catches: it sends
  that part again as plain text (the part's own Markdown, as before this change), logs the
  refusal without the text, and goes on with the next part, so an answer is never lost. Only a
  failed plain send fails the report (exit 44, as before).
- **One bot while polling.** The gateway's handler runs in a worker thread; its sends, edits and
  reactions run on the polling loop with the application's initialized bot
  (`BotApiTelegramAdapter.share_bot`). One-off CLI calls open a bot for the call.
- **Agents only with their tokens.** `pan service install` leaves out the Slack gateway without
  the Slack tokens and the Telegram gateway without its config section or token, saying why, and
  removes a leftover one: under KeepAlive it would restart forever. Only presence is checked.
- **Errors.** `ReportError` is the base for a failed post; `SlackPostError` (17) and the new
  `TelegramPostError` (44) sit under it, and the backend catches `ReportError`. `pan slack-post`
  becomes `pan post` (routing by `--channel`), with `slack-post` kept as a hidden alias.
- **Credentials.** The bot token goes into `~/.pan/credentials.json` next to the Slack tokens
  (`pan config set-telegram-token`); each save merges into the file instead of replacing it.

## Options considered

- Run Telegram polling inside `pan gateway`. One process fewer, but a Telegram failure or restart
  would take Slack down with it, and Slack tokens would be needed for Telegram alone. Rejected.
- A `--source` flag on every command. Explicit, but every orchestrator command line would change
  and a wrong flag could pair a Slack channel with a Telegram source. The `tg:` place prefix keeps
  the command lines as they are. Chosen.
- Webhooks instead of long polling. They need a public URL, which a laptop behind NAT does not
  have. Rejected.
- Several Telegram users with an allowlist like Slack's. Not needed for one person, and a group
  chat would need mention handling. Left for later.

## Consequences

- Only one Telegram user can use pan. Adding more means a new record.
- Only one process may read a bot's messages: `pan telegram whoami` must run while the gateway is
  stopped, and the bot must be pan's alone.
- Photos and documents up to 20 MB (`TELEGRAM_ATTACHMENT_MAX_BYTES`, the Bot API's getFile
  limit) are downloaded by the adapter into a file the `AttachmentStore` seam
  (`data/attachments.py`, `~/.pan/attachments/<source>-<place>-<root>/`, folders 0700, files
  0600, safe names) reserves; the inbox item is the caption plus one `Attached file: <path>` line
  per file. `pan done` deletes the request's folder when it closes the session or the request has
  none; on a session pan did not start it only unties, and the folder is left to the prune, since
  that session may still read it. `stop` and `forget` keep it. The Telegram gateway prunes folders
  older than 30 days when it starts and every 6 hours while it runs, skipping those of requests
  still tied to a live session (read from the thread map). A file over 20 MB whose size Telegram
  did not declare is caught by getFile's "file is too big" (`TelegramFileTooBigError`) and gets
  the same reply as a declared one. A name cut to 100 characters keeps its extension. Nothing outside the base folder is
  deleted and no link is followed. Voice, audio, video and stickers get one reply and no item. An
  album is handled one message at a time.
- A reply to a message older than the index's 30 days starts a new request.
