# 0004: Hand project tasks to the project's orchestrator, and read the project map through a seam

Status: accepted (updated 2026-11-29: pan reads herdrmap and the built-in map is removed; see the update below). The project routing part (the handoff) is superseded by 0006 (2026-12-05); the project map seam stands.

## Context

pan's project map (`backend/project_map.py`) groups live agent sessions into projects: an
orchestrator session and the streams it started (hc parent links), plus standalone sessions.
Until now pan only used it to describe sessions (`pan sessions`, the private Slack list). People
now aim Slack tasks at a project ("acme-shop: add the export") rather than at one session, and
the project's own orchestrator, not pan, knows which stream should take the work.

At the same time herdrmap (a separate CLI, `herdrmap map --json`) is being built to own that map
for every tool, pan included. It is not finished, so pan must not call it yet, but pan should be
able to switch to it without touching routing or rendering.

## Decision

### Project routing ("option A")

Superseded by [0006](0006-plain-project-send.md): pan now sends a confirmed project request
plainly to the orchestrator and ties nothing. `pan handoff`, the awaiting-handoff tie, the
watcher's "No stream picked yet" sweep and exit codes 37 to 39 are gone. Kept below as written.

- `pan send --project <selector>` hands a task to the orchestrator of the one project the
  selector names exactly (its label in any letter case, or its orchestrator's exact address or
  name), and only when the person's message names it (the `--item` gate, exit 28 otherwise).
  What pan types is the task, the thread's link and a filled-in command:
  `pan handoff --thread <ts> --channel <id> --to <stream>`.
- Until the orchestrator runs it, the thread is tied to the project in an awaiting-handoff state
  (`ThreadRecord.handoff`, `ProjectHandoff`), not to the orchestrator's session: several threads
  may wait on one orchestrator, and a session tie elsewhere leaves them waiting. Nothing the
  orchestrator says reaches the thread: its status message says "Handed to <project>", `check`
  only refreshes it, and the orchestrator runs no pan hooks for the thread (the record is not
  `started_by_pan`). A follow-up goes to the orchestrator again with the same command.
- The hand text tells the orchestrator its job is to pick the stream, not to do the task (unless
  it hands the task to itself). A live test showed an orchestrator told only to "pick or start
  the stream" doing the work itself and leaving the stream idle.
- `pan handoff --to <stream> [--note <text>]` (`backend/handoff.py`) passes the work on: it types
  the person's task (`ProjectHandoff.task`, stored by `pan send --project`, with any follow-ups
  sent while the thread waited), the orchestrator's note and the thread's link into the stream
  through `send_to_session`, so the stream gets exactly what a `to <name>` send would give it,
  with the same busy and prompt refusals (the thread keeps waiting), and the thread is tied to it.
  Handed to the orchestrator itself, nothing is typed: it already has the task. It lives in its
  own module because it builds on `session_control`, which imports `project_routing`. It matches
  only an exact
  address or terminal name, accepts the orchestrator itself (found by address, so it works after
  its last stream ended), and with `--item` counts only the requester's message. It refuses a
  thread that is not waiting (37), a name that is no live agent session (38) and a session
  outside the project (39).
- An ended orchestrator ends the wait: the next follow-up, `check` or watcher check unties the
  thread, marks its status message Stopped and posts once that the orchestrator has ended.
  Untying a waiting thread any other way (`forget`, `pan send --to`) also ends the wait. pan's
  own hooks skip a waiting thread, so an orchestrator that is pan's worker posts nothing there.
- The thread map's writers take an advisory `flock` on `threads.json.lock`, since the watcher's
  sweep now writes to it while `pan` commands run.
- Safety net: the watcher checks waiting threads every `HANDOFF_SWEEP_SECONDS`. When the
  orchestrator's turn ended (hc's turn count rose and it is idle, or it is gone) without a
  handoff, pan posts once: "No stream picked yet. Name one with `@pan to <stream>`." The thread
  is marked before the post, so a failed post is never repeated.
- Unchanged: an exact session selector (`to t48`, a terminal name) and any session in no project
  are routed directly; an inexact project name is proposed and confirmed through the existing
  `pan propose` / `pan confirm` flow (`--project-candidate`).

### The project map seam

- `core.seams.ProjectMapSource` has one method, `project_map(terminals) -> ProjectMap`. The
  caller passes the listing it works from, because it still needs that listing for turns,
  statuses and delivery; a source that reads the host itself may ignore it.
- `core.models.ProjectMap`, `MappedProject` and `MappedSession` follow herdrmap's JSON
  (`herdrmap map --json`, versions 1 to 4): `projects` (`label`, `root`, `sessions` with the
  orchestrator first and each stream right after its parent), `standalone` and `other`.
- Routing (`backend/project_routing.py`, `backend/confirmations.py`), `collect_sessions` (and
  through it the Slack sessions list, which renders `SessionSummary`) get the map only through
  the seam. `frontend/wiring.py` builds the source once (`Wiring.project_map_source`) and the CLI
  injects it, as it does the terminal host and the git reader.
- The source is herdrmap (`data/adapters/herdrmap.py`, see the update below). Until then it was
  pan's own built-in map (`backend/project_map.py`), picked through a config key
  (`project_map`) and a registry (`backend/project_map_sources.py`); all three are gone.

### Field mapping to herdrmap's JSON

The map models use herdrmap's names. Where pan's own types keep a different name, this is the
mapping:

| herdrmap | pan |
| --- | --- |
| session `status` | `Terminal.agent_status`, `SessionSummary.agent_status` (kept: used across pan) |
| session `goal` | `SessionSummary.goal` (renamed from `workset_goal`) |
| project `label` | `SessionSummary.project`, `ProjectHandoff.project` |
| project `root` | `SessionSummary.project_root`, `ProjectHandoff.project_root` |
| session `place` (`space`, `tab`) | `Terminal.where` ("space / tab"); not on `MappedSession` |
| session `machine` | the address prefix (`machine/t7`); not on `MappedSession` |
| `inbox_thread`, `inbox_folder`, `attention`, `needs_you`, `view_of`, `folder_problem`, `extras` | not carried |
| session `role` `view` (a view tab, version 3) | not read: view tabs are only in `other`, which herdrmap fills only with `--all`, and pan does not pass it, so a view tab is not in pan's map (in no project) |
| any other `role` pan has no member for | read from the session's place (see the update below) |
| an unknown `status` | `AgentStatus.UNKNOWN` |
| `cwd` (a string) | `MappedSession.cwd` (a `Path`) |

`SessionSummary.project` and `.project_root` now mean what herdrmap's `show --json` means by a
session's `project`: null for a session in no project (before this, a standalone session was its
own one-session project).

## Update 2026-11-29: pan reads herdrmap, and the built-in map is removed

herdrmap is finished enough to own the map, and the person chose to switch fully rather than
keep both sources side by side. The steps this record planned ran as follows:

1. `src/pan/data/adapters/herdrmap.py` (`HerdrmapProjectMapSource`) runs `herdrmap map --json
   --attention none --no-extras` (read-only; `--attention none` skips herdrmap's Inbox reads and
   `--no-extras` its plugin extras, neither of which pan reads), with a 20 second timeout
   (`HERDRMAP_MAP_TIMEOUT_SECONDS`). Before herdrmap had `--no-extras`, a run over many
   terminals measured 6 to 10 seconds; with it, a run measured under 1 second. A herdrmap too
   old to know `--no-extras` fails as a usage error, so the map is unavailable until herdrmap is
   updated. It knows `version` 1 to 4, since the keys pan reads mean the same in
   all of them (version 4 only changed badges inside `extras`), and reads them silently. A newer
   int is read anyway with one WARNING ("newer than pan knows (4); reading it anyway"):
   herdrmap is alpha and bumps the version for changes pan does not read, and a live test went
   to "no projects" when it moved to 4. The map's validation still refuses one whose keys pan
   needs are missing or invalid. A version below 1, a bool or a non-int is refused. It validates the output into `ProjectMap` through private
   models, so no herdrmap type leaves the adapter. `--all` is not passed: `other` is then empty,
   and a terminal the map does not list already counts as in no project. pan trusts herdrmap's
   roles and sessions: herdrmap names the agent from the program running in each terminal's
   foreground, which is more accurate than hc's agent field.
2. `project_map(terminals)` keeps its signature and the adapter ignores `terminals`. Removing the
   argument would mean rewriting the test fake (which builds its map from the listing it is
   given) and every caller, for no gain; a future source may still want the listing.
3. Failure degrades, never crashes. Every failure (not installed, a timeout, a non-zero exit with
   herdrmap's own message, output that is not JSON, an unsupported version, a map missing the
   keys pan reads) raises `HerdrmapError`, a subclass of `core.errors.ProjectMapUnavailableError`,
   and is logged once at WARNING. Where pan can do without projects it does: `collect_sessions`
   treats the map as empty (`backend/sessions.project_map_or_empty`), so every session is
   standalone, and `propose_sessions` with sessions proposed next to projects drops the projects.
   Exact session sends and new sessions never read the map. Where the person asked for a project
   the error goes through and the CLI exits 40, with nothing sent, asked or tied:
   `hand_to_project`, `handoff_thread`, `propose_sessions` with only projects proposed, and
   `confirm_session` with a project chosen (its question and answer stay open, to confirm again
   once herdrmap works). A role pan has no member for is read from the session's place: in a
   project, a stream when it has a parent, the orchestrator when it is the project's root,
   otherwise standalone.
4. Deleted: `backend/project_map.py`, `backend/project_map_sources.py`, `ProjectMapKind`,
   `PanConfig.project_map`, `tests/unit/test_project_map.py`, and the helpers only the built-in
   map used (`data/workset.py`, `GitWorktreeAdapter.current_branch`,
   `delivery.is_live_agent_session`, the workset and branch-timeout constants).
   `delivery.is_agent_session` stays: the Slack sessions list uses it.
5. Config `project_map` is no longer read. A config that still has it loads (PanConfig ignores
   keys it does not know) with one warning naming the key, through
   `REMOVED_TOP_LEVEL_CONFIG_KEYS`, whatever its value.
6. `frontend/wiring.py` builds the adapter directly. ruff bans importing
   `pan.data.adapters.herdrmap` (`TID251`) everywhere but `frontend/wiring.py` and the adapter's
   tests, so the rest of pan still reads the map only through the seam.

pan now depends on herdrmap: it is a requirement in the README, installed with `uv tool install
git+https://github.com/KaranjotVendal/herdrmap`.

## Options considered

- Route a project task straight to a stream pan picks itself. pan would have to guess what the
  orchestrator knows (which stream owns the work); rejected.
- Hand to the orchestrator and tie the thread to it as a session. Its chatter would reach the
  thread, and a second thread for the same orchestrator would untie the first; rejected.
- Hand to the orchestrator with an awaiting-handoff tie and a one-time nudge (option A). Chosen.
- Call herdrmap now. It is unfinished; rejected until it is. Keep pan's map but behind a seam
  whose models already match herdrmap's JSON, so switching is one adapter and one config value.
  Chosen at the time; the update above made the switch and removed pan's map.

## Consequences

- `pan sessions --json`: `workset_goal` is now `goal`, and `project` / `project_root` are null for
  a session in no project.
- The routing entry points that resolve a project (`hand_to_project`, `handoff_thread`,
  `propose_sessions`, `confirm_session`) and `collect_sessions` take a `project_map_source`; a
  follow-up to a waiting thread finds its orchestrator by address or name and needs no map.
- The built-in map reads git branches whenever routing needs the map (one cheap read per
  distinct folder), not only for `pan sessions`. (Since the update above, herdrmap reads them.)
- Since the update above, a command that needs the map runs herdrmap once (up to 20 seconds), and
  `pan send --project` / `pan handoff` exit 40 while herdrmap is unavailable.
