from app.request_state import RequestState, transition, InvalidTransitionError
import pytest

def test_valid_transition():
    assert transition(RequestState.CREATED, RequestState.UPSTREAM_CALLING) == RequestState.UPSTREAM_CALLING
    assert transition(RequestState.UPSTREAM_CALLING, RequestState.COMPLETED) == RequestState.COMPLETED
    assert transition(RequestState.CREATED, RequestState.FAILED) == RequestState.FAILED
    assert transition(RequestState.UPSTREAM_CALLING, RequestState.FAILED) == RequestState.FAILED
    assert transition(RequestState.UPSTREAM_CALLING, RequestState.STREAMING) == RequestState.STREAMING
    assert transition(RequestState.STREAMING, RequestState.COMPLETED) == RequestState.COMPLETED
    assert transition(RequestState.STREAMING, RequestState.FAILED) == RequestState.FAILED
    assert transition(RequestState.STREAMING, RequestState.CANCELLED) == RequestState.CANCELLED
    assert transition(RequestState.UPSTREAM_CALLING, RequestState.TIMEOUT) == RequestState.TIMEOUT

def test_invalid_transition():
    with pytest.raises(InvalidTransitionError):
        transition(RequestState.FAILED, RequestState.COMPLETED)
    with pytest.raises(InvalidTransitionError):
        transition(RequestState.COMPLETED, RequestState.STREAMING)
    with pytest.raises(InvalidTransitionError):
        transition(RequestState.CREATED, RequestState.COMPLETED)
    with pytest.raises(InvalidTransitionError):
        transition(RequestState.UPSTREAM_CALLING, RequestState.CANCELLED)


    terminal_states = [RequestState.COMPLETED, RequestState.FAILED, RequestState.CANCELLED, RequestState.TIMEOUT]

    for state in terminal_states:
        for next_state in RequestState:
            with pytest.raises(InvalidTransitionError):
                transition(state, next_state)
