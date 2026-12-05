from __future__ import annotations

from pan.backend.delivery import deliver_when_ready, session_name
from pan.backend.spawn import source_name
from pan.core.errors import NoExactMatchError
from pan.core.events import SessionNotice, SessionNoticeReason
from pan.core.models import Conversation, MappedProject, ProjectMap, Terminal
from pan.core.seams import ProjectMapSource, Reporter, TerminalHost
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# What pan types into a project's orchestrator above the person's task: where it came from and
# that no answer goes back. No pan commands, thread ids or links: pan's rules never enter a
# project orchestrator (decision 0006).
PROJECT_SEND_HEADER = (
    "From {source}, for the {project} project (a request the person confirmed; reply in your "
    "own thread, nothing goes back to {source}):\n\n"
)


def project_send_text(conversation: Conversation, project: str, task: str) -> str:
    header = PROJECT_SEND_HEADER.format(source=source_name(conversation.source), project=project)
    return f"{header}{task}"


def find_project_orchestrator(
    selector: str, terminals: list[Terminal], project_map: ProjectMap
) -> tuple[Terminal, MappedProject]:
    # The live orchestrator of the one project the selector names exactly: the project's label
    # (any letter case, as names_selector checks it) or its orchestrator's address or name.
    # None, or several projects sharing the label, is NoExactMatchError: pan proposes instead.
    by_address = {terminal.address: terminal for terminal in terminals}
    wanted = selector.strip()
    matches = [
        (by_address[project.root], project)
        for project in project_map.projects
        if project.root in by_address
        and (
            project.label.casefold() == wanted.casefold()
            or wanted in (project.root, by_address[project.root].name)
        )
    ]
    if len(matches) != 1:
        logger.info(f"no exact project match selector={selector} matches={len(matches)}")
        raise NoExactMatchError(f"no project matches '{selector}' exactly")
    return matches[0]


def send_to_project(
    *,
    conversation: Conversation,
    selector: str,
    text: str,
    terminal_host: TerminalHost,
    reporter: Reporter,
    project_map_source: ProjectMapSource,
    retry_choice: str | None = None,
) -> Terminal:
    # `pan send --project <selector>`, or a confirmed "Send this to the <project> project?":
    # type the person's task once, under a neutral header, into the orchestrator of the
    # project the selector names exactly, then say in the conversation where it went. The
    # orchestrator answers in its own Inbox thread and nothing comes back; the thread map is
    # not touched, so the conversation's next message starts fresh (or keeps any tie it had).
    # Busy and prompt refusals are as for any send, with nothing typed or said beyond them.
    terminals = terminal_host.list_terminals()
    orchestrator, project = find_project_orchestrator(
        selector, terminals, project_map_source.project_map(terminals)
    )
    deliver_when_ready(
        terminal_host,
        orchestrator,
        project_send_text(conversation, project.label, text),
        reporter=reporter,
        conversation=conversation,
        retry_choice=retry_choice,
    )
    reporter.report(
        conversation,
        SessionNotice(
            reason=SessionNoticeReason.SENT_TO_PROJECT, session_name=session_name(orchestrator)
        ),
    )
    logger.info(
        f"sent to project root={project.root} conversation={conversation.key} len={len(text)}"
    )
    return orchestrator
