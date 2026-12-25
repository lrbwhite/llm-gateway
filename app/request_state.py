from enum import Enum

class RequestState(str, Enum):
    CREATED = "created"
    QUOTA_RESERVED = "quota_reserved"
    UPSTREAM_CALLING = "upstream_calling"
    STREAMING = "streaming"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"

ALLOWED_TRANSITIONS: dict[RequestState, set[RequestState]] = {
    RequestState.CREATED: {
        RequestState.UPSTREAM_CALLING,
        RequestState.FAILED,
    },
    RequestState.UPSTREAM_CALLING: {
        RequestState.COMPLETED,
        RequestState.FAILED,
        RequestState.STREAMING,
        RequestState.TIMEOUT
    },

    RequestState.STREAMING: {
        RequestState.COMPLETED,
        RequestState.FAILED,
        RequestState.CANCELLED,
    },
}


class InvalidTransitionError(Exception):
    pass

def transition(current: RequestState, target: RequestState) -> RequestState:
    if target in ALLOWED_TRANSITIONS.get(current, set()):
        return target
    raise InvalidTransitionError(f"Invalid transition from {current.value} to {target.value}")
