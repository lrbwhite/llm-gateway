import time
from enum import Enum

class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

class CircuitBreaker:
    def __init__(self, failure_threshold:int=5, recovery_timeout:float=30.0, clock=time.monotonic):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.clock = clock
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self._open_at = 0.0
        self.is_half_open = False

    def allow_request(self):
        if self.state == CircuitState.CLOSED:
            return True
        if self.state == CircuitState.OPEN:
            if self.clock() - self._open_at >= self.recovery_timeout:
                self.state = CircuitState.HALF_OPEN
                self.is_half_open = True
                return True
            else:
                return False
        if self.state == CircuitState.HALF_OPEN:
            return False

    def record_success(self):
        self.failure_count = 0
        self.state = CircuitState.CLOSED
        self.is_half_open = False

    def record_failure(self):
        if self.state == CircuitState.HALF_OPEN:
            self.state = CircuitState.OPEN
            self._open_at = self.clock()
            self.is_half_open = False

        elif self.state == CircuitState.CLOSED:
            self.failure_count += 1
            if self.failure_count >= self.failure_threshold:
                self.state = CircuitState.OPEN
                self._open_at = self.clock()
                self.is_half_open = False


    
    