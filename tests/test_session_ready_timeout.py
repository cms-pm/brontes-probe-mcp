# SPDX-License-Identifier: Apache-2.0
"""The wait for the backend's GDB port is configurable and defaults to 30 s."""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

import brontes_probe_mcp.core.session as session_module
from brontes_probe_mcp.core.config import BrokerConfig
from brontes_probe_mcp.core.session import SessionManager


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _never_connects(*_args: object, **_kwargs: object) -> None:
    raise OSError("refused")


def _waited(
    monkeypatch: pytest.MonkeyPatch, config: BrokerConfig, **kwargs: float
) -> float:
    clock = _Clock()
    monkeypatch.setattr(session_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(session_module.time, "sleep", clock.sleep)
    monkeypatch.setattr(session_module.socket, "create_connection", _never_connects)
    assert SessionManager(config)._tcp_ready("127.0.0.1", 3333, **kwargs) is False
    return clock.now


def test_default_is_thirty_seconds() -> None:
    assert BrokerConfig().session_ready_timeout_s == 30.0


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROBE_BROKER_SESSION_READY_TIMEOUT_S", "45")
    assert BrokerConfig().session_ready_timeout_s == 45.0


@pytest.mark.parametrize("bad", ["0", "-1"])
def test_rejects_non_positive(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("PROBE_BROKER_SESSION_READY_TIMEOUT_S", bad)
    with pytest.raises(ValidationError):
        BrokerConfig()


def test_ready_wait_uses_configured_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = BrokerConfig(log_dir=str(tmp_path), session_ready_timeout_s=12.0)
    waited = _waited(monkeypatch, config)
    assert 12.0 <= waited < 12.2


def test_explicit_timeout_still_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = BrokerConfig(log_dir=str(tmp_path), session_ready_timeout_s=30.0)
    waited = _waited(monkeypatch, config, timeout_s=2.0)
    assert 2.0 <= waited < 2.2
