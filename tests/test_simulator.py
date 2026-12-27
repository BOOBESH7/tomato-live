import pytest

from simulator.simulate import validate_isolated_target


def test_simulator_requires_explicit_isolation_confirmation():
    with pytest.raises(ValueError, match="Pass --isolated"):
        validate_isolated_target("http://127.0.0.1:8000", False)


@pytest.mark.parametrize(
    "url",
    ["https://example.com", "http://192.168.1.10:8000"],
)
def test_simulator_rejects_non_loopback_targets(url):
    with pytest.raises(ValueError, match="non-local API"):
        validate_isolated_target(url, True)


@pytest.mark.parametrize(
    "url",
    ["http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000"],
)
def test_simulator_accepts_loopback_targets(url):
    validate_isolated_target(url, True)
