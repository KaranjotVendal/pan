# 0006: Send a confirmed project request to its orchestrator plainly

Status: accepted (2026-12-05). Supersedes the project routing part of
[0004](0004-project-routing.md) (the handoff); 0004's project map seam stands.

## Context

Under 0004, pan typed a project request into the project's orchestrator together with pan's own
instructions: the thread's id and link and a filled-in `pan handoff` command. The Slack or
Telegram thread was then tied to the project in an awaiting-handoff state until the orchestrator
ran `pan handoff`, and the watcher posted "No stream picked yet" when its turn ended without one.

That put pan's rules inside a session pan does not own: a project orchestrator had to learn and
run a pan command, and pan had to track its turns, its end and the waiting threads. The person
decided on 2026-12-05 that a project orchestrator should get the request as plain text and answer
it in its own thread.

## Decision

- When the person confirms a project ("Send this to the <project> project?" from `pan propose
  --project-candidate`, answered through `pan confirm`), or names one exactly with `pan send
  --project`, pan types the request once into that project's orchestrator
  (`backend/project_routing.send_to_project`): a short neutral header and the person's task,
  "From Slack, for the <project> project (a request the person confirmed; reply in your own
  thread, nothing goes back to Slack):" ("From Telegram" for a Telegram chat). No pan command
  names, thread ids or links that carry ids.
- pan then posts in the conversation: "Sent to <orchestrator name>; it will answer in its own
  thread." (`SessionNoticeReason.SENT_TO_PROJECT`).
- Nothing is tied and nothing waits: the thread map is not touched, so the conversation's next
  message starts fresh (or keeps whatever tie it already had). There is no follow-up path to the
  orchestrator and no nudge.
- The send keeps the usual safety: the confirm gate and the `--item` gate are unchanged; a busy
  orchestrator is refused (exit 26) and one waiting on a prompt too (exit 23), with pan's usual
  reply and nothing typed; a confirmed question then stays open for a new answer. An orchestrator
  pan did not start can be sent to, as with any send.
- Removed: `pan handoff` (`backend/handoff.py`), `ProjectHandoff` and `ThreadRecord.handoff`, the
  awaiting-handoff branches in follow-ups, `check`, hooks, sessions and the status message, the
  watcher's sweep (`HANDOFF_SWEEP_SECONDS`), the thread map's `mark_handoff_nudged` and
  `end_handoff_wait`, the "No stream picked yet" and "orchestrator has ended" notices, the
  "Handed to ..." status line, the drain tie's `project` and `awaiting_handoff`, and exit codes
  37 to 39 (retired, not reused).
- Old thread-map records still load: a record with a `handoff` still awaiting (or with no
  `awaiting` key) loads untied, one already handed on to a stream keeps its tie, and the
  `handoff` key is dropped on the next write (`ThreadRecord` validation).

## Consequences

- A project orchestrator's answers stay in its own Inbox thread; nothing comes back to Slack or
  Telegram. Answering back is a later decision.
- pan's rules never enter a project orchestrator: it needs no pan commands and pan does not
  watch its turns.
- The thread map's file lock stays: hooks, the gateways and `pan` commands still write the map
  from separate processes.
