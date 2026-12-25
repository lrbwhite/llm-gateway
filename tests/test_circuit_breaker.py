"""熔断器三态单测（TDD 脚手架：由使用者实现 app/circuit_breaker.py 让这些用例变绿）。

契约约定：
- class CircuitState(str, Enum)：CLOSED="closed"、OPEN="open"、HALF_OPEN="half_open"
- class CircuitBreaker：
    __init__(self, failure_threshold: int = 5, recovery_timeout: float = 30.0, clock=time.monotonic)
    .state -> CircuitState（属性）
    .allow_request() -> bool：closed 放行；open 冷却未满拒绝；冷却满转 half_open 并放行最多 1 个探测
    .record_success()：closed 清零连续失败计数；half_open 探测成功转回 closed 并清零
    .record_failure()：closed 连续失败达阈值转 open；half_open 探测失败重新转回 open 并重置冷却计时
"""
import pytest

cb_module = pytest.importorskip("app.circuit_breaker", reason="等待使用者实现 app/circuit_breaker.py")
CircuitBreaker = cb_module.CircuitBreaker
CircuitState = cb_module.CircuitState


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_closed_consecutive_failures_and_success_reset():
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=3, recovery_timeout=30.0, clock=clock)

    assert breaker.state == CircuitState.CLOSED
    assert breaker.allow_request() is True

    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == CircuitState.CLOSED

    # 连续失败被一次成功打断，计数必须清零，否则就不是「连续失败」语义
    breaker.record_success()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == CircuitState.CLOSED
    assert breaker.allow_request() is True

    breaker.record_failure()
    assert breaker.state == CircuitState.OPEN
    assert breaker.allow_request() is False


def test_open_cooldown_to_half_open_probe_limit():
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=clock)
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == CircuitState.OPEN
    assert breaker.allow_request() is False

    # 冷却未满 1 秒也不行
    clock.advance(9.9)
    assert breaker.allow_request() is False

    # 冷却期满：放行一个探测并进入半开
    clock.advance(0.2)
    assert breaker.allow_request() is True
    assert breaker.state == CircuitState.HALF_OPEN

    # 探测请求在途期间，不允许再放行其他请求（防半开状态瞬间被打满）
    assert breaker.allow_request() is False


def test_half_open_success_closes_and_resets_counter():
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=clock)
    breaker.record_failure()
    breaker.record_failure()
    clock.advance(10.0)
    assert breaker.allow_request() is True
    assert breaker.state == CircuitState.HALF_OPEN

    breaker.record_success()
    assert breaker.state == CircuitState.CLOSED
    assert breaker.allow_request() is True

    # 恢复后失败计数已清零：需要重新累计满阈值才再次熔断
    breaker.record_failure()
    assert breaker.state == CircuitState.CLOSED
    breaker.record_failure()
    assert breaker.state == CircuitState.OPEN


def test_half_open_failure_reopens_and_resets_cooldown():
    clock = FakeClock()
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=clock)
    breaker.record_failure()
    breaker.record_failure()
    clock.advance(10.0)
    assert breaker.allow_request() is True
    assert breaker.state == CircuitState.HALF_OPEN

    breaker.record_failure()
    assert breaker.state == CircuitState.OPEN
    assert breaker.allow_request() is False

    # 重新打开后冷却时间必须重新计算，不能沿用上次打开的时间戳
    clock.advance(9.0)
    assert breaker.allow_request() is False
    clock.advance(1.1)
    assert breaker.allow_request() is True
    assert breaker.state == CircuitState.HALF_OPEN
