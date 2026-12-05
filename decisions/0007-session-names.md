# 0007: Name sessions by the person's session naming convention

Status: accepted (2026-12-05).

## Context

pan named each session it started `pan-<stream>`, or `pan-<id>` (`pan-1d317db2`) when the desk
passed no stream. The same string was the hc terminal name and the git branch, every worktree
went into one configured folder (`orchestrator.worktree_base`), and the status message, the
private details and the Inbox thread showed it. A random id says nothing about the work, and the
person's other agent sessions already follow a naming convention that pan's did not.

## Decision

- pan follows the session naming convention used by the person's other agent sessions. A
  session is `<project> <topic> stream`: `<project>` is the repo folder's name and `<topic>` a
  short kebab slug from `pan spawn --stream`, normalized to the hc name rules (a short id when
  nothing usable is left). Claude starts with `claude -n "<that name>"`, the label the Plannotator
  Inbox shows; the status message, the private details and the Inbox thread name show it too.
- The hc name is the same words joined with dashes, `<project>-<topic>-stream`, within hc's 32
  characters: the topic is cut first, never `-stream`; a project name that would leave fewer than
  8 topic characters is cut in the hc name only.
- The git branch is `<topic>`, and the worktree is `<repo.name>-worktrees/<topic>` beside the
  repo, one folder per repo instead of one shared folder.
- A topic already taken (a live terminal with that hc name, a branch or a worktree folder) gets
  `-2`, `-3`, ...: the first number free in all three places, used for all of them. This replaces
  the "stream name in use" failure for a new session; the host's own name check still guards a
  race. `pan reopen` keeps the record's names and folder; `claude --continue` keeps the label.
- The desk always passes `--stream`: the name the person gave, or 2-3 words from the request.
- A session can be targeted by its session name or its topic alone, besides its hc name and
  address. A topic several sessions share is refused like a shared Herdr label.
- `pan done` removes a worktree only when it is inside its record's repo's `-worktrees` folder,
  or inside `orchestrator.worktree_base` when one is configured (the legacy location, now
  optional), and never a main checkout.

## Why no prefix

pan never needed the `pan-` prefix to tell its sessions apart: whether pan started a session is
decided by the thread map, and its terminals carry the `pan.role=worker` label. The prefix only
made the names unlike the person's own.

## Consequences

- `ThreadRecord` gains `session_name` and `branch`. Records stored before them have neither and
  keep working: their terminal name is both the name shown and the branch, and their worktrees
  stay removable while `orchestrator.worktree_base` still names their folder.
- A new session's worktree is no longer under `worktree_base`; a config without it loads.
