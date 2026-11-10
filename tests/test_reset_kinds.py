# SPDX-License-Identifier: Apache-2.0
"""Phase 2 chunk 2.1.2 H3 — reset-kind catalog and command echo.

Acceptance: SCN-2.1.2-RESET-CATALOG, SCN-2.1.2-RESET-ECHO,
SCN-2.1.2-RESET-DOC-WATCHDOG.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import MagicMock

import pytest

from brontes_probe_mcp.core.broker import BrokerCore
from brontes_probe_mcp.core.config import BrokerConfig
from brontes_probe_mcp.core.models import ProbeState

_KINDS_TO_COMMAND: dict[str, str] = {
    "soft": "monitor reset vectreset",
    "hard": "monitor reset hw",
    "sw": "monitor reset sw",
    "system": "monitor reset system",
    "core": "monitor reset core",
    "sysresetreq": "monitor reset sysresetreq",
    "vectreset": "monitor reset vectreset",
    "backend_default": "monitor reset",
    "sysresetreq": "monitor reset sysresetreq",  # back-compat alias (pre-0.4 clients)
}


def _completed(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> CompletedProcess[str]:
    return CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


@pytest.fixture()
def broker_with_session(tmp_path: Path) -> tuple[BrokerCore, MagicMock]:
    config = BrokerConfig(log_dir=str(tmp_path / "logs"))
    mock_run = MagicMock(return_value=_completed(stdout="reset done\n"))
    broker = BrokerCore(
        config=config,
        _subprocess_run=mock_run,
        _subprocess_popen=MagicMock(spec=subprocess.Popen),
    )
    broker._session_state = "healthy"
    return broker, mock_run


@pytest.mark.parametrize("kind,expected_cmd", list(_KINDS_TO_COMMAND.items()))
def test_each_reset_kind_maps_to_expected_command(
    broker_with_session: tuple[BrokerCore, MagicMock],
    kind: str,
    expected_cmd: str,
) -> None:
    broker, mock_run = broker_with_session
    # Type ignore: parametrized strings include non-Literal values from the
    # catalog; runtime validation lives in BrokerCore.reset.
    state: ProbeState = broker.reset(kind=kind)  # type: ignore[arg-type]
    assert state.reset is True
    assert state.reset_command_echo == expected_cmd

    cmd_args: list[Any] = mock_run.call_args[0][0]
    assert any(expected_cmd == str(a) for a in cmd_args), (
        f"Expected {expected_cmd!r} in GDB args, got {cmd_args}"
    )


def test_reset_unknown_kind_raises_value_error(
    broker_with_session: tuple[BrokerCore, MagicMock],
) -> None:
    broker, _ = broker_with_session
    with pytest.raises(ValueError, match="unknown reset kind"):
        broker.reset(kind="bogus")  # type: ignore[arg-type]


def test_reset_cause_hint_populated_from_gdb_output(
    broker_with_session: tuple[BrokerCore, MagicMock],
) -> None:
    broker, mock_run = broker_with_session
    mock_run.return_value = _completed(
        stdout="SYSRESETREQ asserted\nremote target reset complete\n"
    )
    state = broker.reset(kind="sw")
    assert state.reset_cause_hint == "SYSRESETREQ asserted"


_HALTED_OUTPUT = (
    "Resetting target with halt\n"
    "Successfully halted device on reset\n"
    "pc = 0x08000218\n"
)


def test_reset_halt_after_is_atomic_and_returns_pc(
    broker_with_session: tuple[BrokerCore, MagicMock],
) -> None:
    broker, mock_run = broker_with_session
    mock_run.return_value = _completed(stdout=_HALTED_OUTPUT)
    state = broker.reset(kind="sysresetreq", halt_after=True)
    assert state.halted is True
    assert state.halted_after is True
    assert state.pc == 0x08000218
    assert state.reset_command_echo == "monitor reset halt sysresetreq"
    cmd_args = [str(a) for a in mock_run.call_args[0][0]]
    assert "monitor reset halt sysresetreq" in cmd_args
    assert "monitor halt" not in cmd_args


def test_every_catalog_argument_is_a_valid_pyocd_reset_type() -> None:
    from brontes_probe_mcp.core.broker import _RESET_KIND_TO_ARG

    pyocd_cmdline = pytest.importorskip("pyocd.utility.cmdline")
    for arg in filter(None, _RESET_KIND_TO_ARG.values()):
        pyocd_cmdline.convert_reset_type(arg)


@pytest.mark.parametrize(
    "output",
    [
        "Unexpected error: unexpected value for reset_type option ('x')\n",
        "Error: not connected\n",
        "Transfer failed: fault\n",
    ],
)
def test_reset_raises_when_monitor_command_fails(
    broker_with_session: tuple[BrokerCore, MagicMock],
    output: str,
) -> None:
    broker, mock_run = broker_with_session
    mock_run.return_value = _completed(stdout=output)
    with pytest.raises(RuntimeError):
        broker.reset(kind="sysresetreq")


@pytest.mark.parametrize(
    "output",
    [
        "Failed to halt device on reset (state is RUNNING)\n",
        "Resetting target with halt\npc = 0x08000218\n",
        "Successfully halted device on reset\nCore is not halted; cannot read\n",
        "",
    ],
)
def test_reset_halt_after_raises_when_unconfirmed(
    broker_with_session: tuple[BrokerCore, MagicMock],
    output: str,
) -> None:
    broker, mock_run = broker_with_session
    mock_run.return_value = _completed(stdout=output)
    with pytest.raises(RuntimeError):
        broker.reset(kind="sysresetreq", halt_after=True)


def test_reset_docstring_mentions_watchdog_masking() -> None:
    """SCN-2.1.2-RESET-DOC-WATCHDOG — IWDG masking warning is in the docstring."""
    doc = BrokerCore.reset.__doc__ or ""
    assert "watchdog" in doc.lower() or "iwdg" in doc.lower()
    assert "mask" in doc.lower()


def test_reset_catalog_documented_in_docstring() -> None:
    """Each reset kind appears in the docstring."""
    doc = BrokerCore.reset.__doc__ or ""
    for kind in _KINDS_TO_COMMAND:
        assert kind in doc, f"Reset kind {kind!r} not mentioned in docstring"
