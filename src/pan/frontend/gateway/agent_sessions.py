from __future__ import annotations

from pydantic import ValidationError

from pan.core.errors import SlackPostError
from pan.core.models import AgentSessionStatus, StatusState, ThreadSource, WorkerStatus
from pan.core.seams import SlackAdapter, ThreadMap
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# Slack's agent session status for each state of pan's status message. A stopped session stays
# ACTIVE, not CLOSED: the thread stays tied, and a follow-up or reopen still works there.
AGENT_SESSION_STATUS_FOR_STATE: dict[StatusState, AgentSessionStatus] = {
    StatusState.WORKING: AgentSessionStatus.PROCESSING,
    StatusState.WAITING: AgentSessionStatus.SUSPENDED,
    StatusState.FINISHED: AgentSessionStatus.ACTIVE,
    StatusState.STOPPED: AgentSessionStatus.ACTIVE,
    StatusState.CLOSED: AgentSessionStatus.CLOSED,
}
# The recorded worker statuses whose Slack session is PROCESSING.
_WORKING_STATUSES = frozenset({WorkerStatus.SPAWNING, WorkerStatus.RUNNING})


def refresh_processing_sessions(slack: SlackAdapter, thread_map: ThreadMap) -> int:
    """Send PROCESSING again for each tied Slack thread whose session pan recorded as working,
    so Slack does not drop it to ACTIVE after its one-hour timeout. Reads the thread map only
    and decides nothing else. Best effort: a thread Slack refuses, or an unreadable thread map,
    is logged. Returns how many threads were refreshed."""
    try:
        records = thread_map.records()
    except (OSError, ValueError, ValidationError) as e:
        logger.warning(f"agent session refresh could not read the thread map: {type(e).__name__}")
        return 0
    refreshed = 0
    for record in records:
        conversation = record.conversation
        if (
            not record.tied
            or record.status not in _WORKING_STATUSES
            or conversation.source is not ThreadSource.SLACK
            or not conversation.place
        ):
            continue
        try:
            slack.set_session_status(
                conversation.place, conversation.id, AgentSessionStatus.PROCESSING
            )
        except SlackPostError as e:
            logger.warning(
                f"agent session refresh failed conversation={conversation.key}: {type(e).__name__}"
            )
            continue
        refreshed += 1
    logger.info(f"agent session refresh sent processing to {refreshed} thread(s)")
    return refreshed
