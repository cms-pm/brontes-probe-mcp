# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json as _json
import subprocess
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import MagicMock

import pytest

import brontes_probe_mcp.core.session as session_module
from brontes_probe_mcp.core.broker import BrokerCore, SessionRequiredError
from brontes_probe_mcp.core.config import BrokerConfig
from brontes_probe_mcp.core.models import (
    BlackboxExportResult,
    ItmStreamHandle,
    ItmStreamSummary,
    LaneStatus,
    MemReadResult,
    ProbeDiscoverResult,
    ProbeState,
    ProgramResult,
    SessionStatus,
    TargetSuggestResult,
)

_LOADED = (
    "Start address 0x08000000, load size 128\n"
    "Successfully resumed device\n"
    "Successfully halted device\n"
    "pc = 0x08000218\n"
)


def _completed(
    stdout: str = _LOADED, returncode: int = 0, stderr: str = ""
) -> CompletedProcess[str]:
    return CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


@pytest.fixture()
def mock_run() -> MagicMock:
    return MagicMock(return_value=_completed())


@pytest.fixture()
def mock_popen() -> MagicMock:
    proc = MagicMock(spec=subprocess.Popen)
    proc.pid = 12345
    return MagicMock(return_value=proc)


@pytest.fixture()
def broker(mock_run: MagicMock, mock_popen: MagicMock, tmp_path: Path) -> BrokerCore:
    config = BrokerConfig(log_dir=str(tmp_path / "logs"))
    return BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )


@pytest.fixture()
def broker_with_session(broker: BrokerCore) -> BrokerCore:
    broker._session_state = "healthy"
    return broker


# ── GDB-backed operations ─────────────────────────────────────────────────────


def test_halt_returns_probe_state(broker_with_session: BrokerCore) -> None:
    broker = broker_with_session
    result = broker.halt()
    assert isinstance(result, ProbeState)
    assert result.halted is True


def test_halt_reports_the_pc_not_the_word_at_the_pc(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(
        stdout="0x8000218:\t0x4b024a01\n",
        stderr="Successfully halted device\npc = 0x08000218\n",
    )
    assert broker_with_session.halt().pc == 0x08000218
    cmds = " ".join(str(a) for a in mock_run.call_args[0][0])
    assert "monitor reg pc" in cmds and "x/1wx" not in cmds


def test_halt_unconfirmed_raises(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(stdout="pc = 0x08000218\n")
    with pytest.raises(RuntimeError, match="halt was not confirmed"):
        broker_with_session.halt()


def test_halt_without_pc_raises(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(stdout="Successfully halted device\n")
    with pytest.raises(RuntimeError, match="PC was not reported"):
        broker_with_session.halt()


def test_halt_calls_subprocess(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    broker_with_session.halt()
    mock_run.assert_called_once()
    args = mock_run.call_args[0][0]
    assert any("halt" in str(a) for a in args)


def test_resume_returns_probe_state(broker_with_session: BrokerCore) -> None:
    result = broker_with_session.resume()
    assert isinstance(result, ProbeState)
    assert result.resumed is True
    assert result.halted is False


def test_reset_soft_returns_probe_state(broker_with_session: BrokerCore) -> None:
    result = broker_with_session.reset(kind="soft")
    assert isinstance(result, ProbeState)
    assert result.reset is True


def test_reset_hard_returns_probe_state(broker_with_session: BrokerCore) -> None:
    result = broker_with_session.reset(kind="hard")
    assert isinstance(result, ProbeState)
    assert result.reset is True


def test_reset_halt_after(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = CompletedProcess(
        args=[],
        returncode=0,
        stdout="Successfully halted device on reset\npc = 0x08000218\n",
        stderr="",
    )
    result = broker_with_session.reset(halt_after=True)
    assert result.halted_after is True
    assert result.pc == 0x08000218
    args = mock_run.call_args[0][0]
    assert any("halt" in str(a) for a in args)


def test_mem_read_returns_result(broker_with_session: BrokerCore) -> None:
    result = broker_with_session.mem_read(addr=0x20000000, length=4)
    assert isinstance(result, MemReadResult)
    assert result.addr == 0x20000000
    assert result.length == 4


def test_mem_read_passes_address_to_gdb(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    broker_with_session.mem_read(addr=0x20000000, length=4)
    args = mock_run.call_args[0][0]
    assert any("20000000" in str(a) for a in args)


def test_program_returns_result(
    broker_with_session: BrokerCore, tmp_path: Path
) -> None:
    artifact = tmp_path / "firmware.elf"
    artifact.write_bytes(b"\x00" * 128)
    result = broker_with_session.program(artifact=artifact)
    assert isinstance(result, ProgramResult)
    assert result.format == "elf"
    assert result.programmed_bytes == 128


def test_flash_error_status_lookup() -> None:
    from brontes_probe_mcp.core.broker import _flash_error_status

    assert _flash_error_status("stm32g474ceux") == (0x40022010, 0xC3FA)
    assert _flash_error_status("STM32L432KC") == (0x40022010, 0xC3FA)
    assert _flash_error_status("nrf52840") is None
    assert _flash_error_status(None) is None
    assert _flash_error_status("") is None


def test_parse_register_read() -> None:
    from brontes_probe_mcp.core.broker import _parse_register_read

    out = "Start address 0x08000000, load size 128\n0x40022010:\t0x000000a0\n"
    assert _parse_register_read(out, 0x40022010) == 0xA0
    assert _parse_register_read(out, 0x40022014) is None  # addr not in output
    assert _parse_register_read("", 0x40022010) is None


def test_program_clears_and_checks_flash_status_on_known_family(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    broker = broker_with_session
    broker._session_target = "stm32g474ceux"
    artifact = tmp_path / "firmware.elf"
    artifact.write_bytes(b"\x00" * 128)
    # Single GDB batch: load summary + a clean FLASH_SR read-back.
    mock_run.return_value = _completed(
        "Start address 0x08000000, load size 128\n0x40022010:\t0x00000000\n"
    )
    result = broker.program(artifact=artifact)
    assert result.programmed_bytes == 128
    assert result.flash_status == 0
    # One invocation, carrying the pre-load clear and the post-load read.
    assert mock_run.call_count == 1
    batch = " ".join(str(a) for a in mock_run.call_args[0][0])
    assert "0x0000c3fa" in batch.lower()  # FLASH_SR cleared before load
    assert "x/1wx 0x40022010" in batch  # FLASH_SR read back after load


def test_program_raises_on_flash_error(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    broker = broker_with_session
    broker._session_target = "stm32g474ceux"
    artifact = tmp_path / "firmware.elf"
    artifact.write_bytes(b"\x00" * 128)
    # load reports a size, but FLASH_SR has PGSERR+PGAERR set.
    mock_run.return_value = _completed("load size 128\n0x40022010:\t0x000000a0\n")
    with pytest.raises(RuntimeError, match="FLASH_SR=0x000000a0"):
        broker.program(artifact=artifact)


def test_program_raises_when_flash_status_unreadable(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    broker = broker_with_session
    broker._session_target = "stm32g474ceux"
    artifact = tmp_path / "firmware.elf"
    artifact.write_bytes(b"\x00" * 128)
    # Known family, but no FLASH_SR word in the output -> cannot confirm; must not
    # report a phantom success.
    mock_run.return_value = _completed("load size 128\n")
    with pytest.raises(RuntimeError, match="could not read FLASH_SR"):
        broker.program(artifact=artifact)


def test_program_skips_flash_status_on_unknown_target(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    broker = broker_with_session
    broker._session_target = "nrf52840"  # no flash error-status entry
    artifact = tmp_path / "firmware.elf"
    artifact.write_bytes(b"\x00" * 128)
    mock_run.return_value = _completed("load size 128\n")
    result = broker.program(artifact=artifact)
    assert result.flash_status is None
    assert result.programmed_bytes == 128
    calls = [" ".join(str(a) for a in c.args[0]) for c in mock_run.call_args_list]
    assert not any("40022010" in c for c in calls)


def test_blackbox_export_returns_result(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    out = tmp_path / "export.bin"
    # New implementation: GDB x/Nwx dumps hex words; Python writes the binary file.
    mock_run.return_value = _completed(
        stdout="0x08000000:\t0xdeadbeef\t0xdeadbeef\t0xdeadbeef\t0xdeadbeef\n"
    )
    result = broker_with_session.blackbox_export(
        out=out, start_addr=0x08000000, end_addr=0x08000010
    )
    assert isinstance(result, BlackboxExportResult)
    assert result.bytes_written == 16


def test_blackbox_export_requires_session(broker: BrokerCore, tmp_path: Path) -> None:
    out = tmp_path / "export.bin"
    with pytest.raises(SessionRequiredError):
        broker.blackbox_export(out=out, addr=0x20000000, length=16)


def test_blackbox_export_no_range_raises(
    broker_with_session: BrokerCore, tmp_path: Path
) -> None:
    out = tmp_path / "nonexistent.bin"
    with pytest.raises(ValueError, match="start_addr"):
        broker_with_session.blackbox_export(out=out)


# ── FND-001: GDB error propagation ───────────────────────────────────────────


def test_gdb_failure_raises(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(
        returncode=1, stderr="error: no debug probe detected"
    )
    with pytest.raises(RuntimeError, match="GDB exited 1"):
        broker_with_session.halt()


def test_gdb_failure_stderr_in_message(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(returncode=1, stderr="Connection refused")
    with pytest.raises(RuntimeError, match="Connection refused"):
        broker_with_session.mem_read(addr=0x20000000, length=4)


# ── FND-002: session guard ────────────────────────────────────────────────────


def test_probe_op_without_session_raises(broker: BrokerCore) -> None:
    with pytest.raises(SessionRequiredError):
        broker.halt()


def test_all_probe_ops_require_session(broker: BrokerCore, tmp_path: Path) -> None:
    artifact = tmp_path / "fw.elf"
    artifact.write_bytes(b"\x00" * 16)
    probe_ops = [
        lambda: broker.halt(),
        lambda: broker.resume(),
        lambda: broker.reset(),
        lambda: broker.mem_read(addr=0x20000000, length=4),
        lambda: broker.program(artifact=artifact),
    ]
    for op in probe_ops:
        with pytest.raises(SessionRequiredError):
            op()


def test_session_state_tracks_start_stop(
    broker: BrokerCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(broker._sessions, "_tcp_ready", lambda *a, **kw: True)

    assert broker._session_state == "stopped"
    broker.session_start(target="stm32g474")
    assert broker._session_state == "healthy"

    monkeypatch.setattr(session_module.os, "kill", lambda pid, sig: None)
    broker.session_stop()
    assert broker._session_state == "stopped"


# ── Lane / ITM operations ─────────────────────────────────────────────────────


def test_itm_stream_start_returns_handle(broker: BrokerCore) -> None:
    result = broker.itm_stream_start(ports=[0, 1])
    assert isinstance(result, ItmStreamHandle)
    assert result.ports == [0, 1]


def test_itm_stream_stop_returns_summary(broker: BrokerCore) -> None:
    broker.itm_stream_start(ports=[0])
    result = broker.itm_stream_stop()
    assert isinstance(result, ItmStreamSummary)
    assert result.stopped is True


def test_lane_status_returns_dict(broker: BrokerCore) -> None:
    result = broker.lane_status()
    assert isinstance(result, dict)
    assert "swd" in result
    assert "itm_swo" in result


def test_lane_release_returns_lane_status(broker: BrokerCore) -> None:
    result = broker.lane_release(lane="swd")
    assert isinstance(result, LaneStatus)
    assert result.lane == "swd"
    assert result.released is True


def test_lane_resume_returns_lane_status(broker: BrokerCore) -> None:
    result = broker.lane_resume(lane="swd")
    assert isinstance(result, LaneStatus)
    assert result.lane == "swd"
    assert result.resumed is True


# ── Session delegation ────────────────────────────────────────────────────────


def test_session_status_stopped_initially(broker: BrokerCore) -> None:
    result = broker.session_status()
    assert isinstance(result, SessionStatus)
    assert result.state == "stopped"


def test_session_start_returns_status(
    broker: BrokerCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(broker._sessions, "_tcp_ready", lambda *a, **kw: True)
    result = broker.session_start(target="stm32g474", probe_uid="abc")
    assert isinstance(result, SessionStatus)
    assert result.state == "healthy"


def test_session_stop_returns_stopped(
    broker: BrokerCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(broker._sessions, "_tcp_ready", lambda *a, **kw: True)
    broker.session_start(target="stm32g474")

    monkeypatch.setattr(session_module.os, "kill", lambda pid, sig: None)
    result = broker.session_stop()
    assert isinstance(result, SessionStatus)
    assert result.state == "stopped"


# ── External agent mode ───────────────────────────────────────────────────────


def test_external_agent_skips_pyocd_spawn(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        gdb_host="host.docker.internal",
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)
    result = b.session_start(target="stm32g474")
    assert result.state == "healthy"
    mock_popen.assert_not_called()


def test_external_agent_unhealthy_when_unreachable(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        gdb_host="host.docker.internal",
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: False)
    result = b.session_start(target="stm32g474")
    assert result.state == "unhealthy"
    mock_popen.assert_not_called()


def test_external_agent_stop_does_not_kill_agent(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        gdb_host="host.docker.internal",
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)
    b.session_start(target="stm32g474")
    kill_calls: list[object] = []
    monkeypatch.setattr(session_module.os, "kill", lambda *a: kill_calls.append(a))
    b.session_stop()
    assert kill_calls == [], "session_stop must not kill the external probe agent"


def test_local_spawn_still_calls_popen(
    broker: BrokerCore,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(broker._sessions, "_tcp_ready", lambda *a, **kw: True)
    broker.session_start(target="stm32g474")
    mock_popen.assert_called_once()


def test_auto_discovery_uses_agent_when_state_file_healthy(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "agent_state"
    state_dir.mkdir()
    (state_dir / "agent.json").write_text(
        _json.dumps({"gdb_host": "127.0.0.1", "gdb_port": 3333})
    )
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        agent_state_dir=str(state_dir),
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(b._sessions, "_probe_tcp", lambda *a, **kw: True)
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)

    result = b.session_start(target="stm32g474")
    assert result.state == "healthy"
    mock_popen.assert_not_called()


def test_auto_discovery_falls_through_when_agent_unreachable(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "agent_state"
    state_dir.mkdir()
    (state_dir / "agent.json").write_text(
        _json.dumps({"gdb_host": "127.0.0.1", "gdb_port": 3333})
    )
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        agent_state_dir=str(state_dir),
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(b._sessions, "_probe_tcp", lambda *a, **kw: False)
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)

    b.session_start(target="stm32g474")
    mock_popen.assert_called_once()


def test_auto_discovery_skips_malformed_state_file(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "agent_state"
    state_dir.mkdir()
    (state_dir / "agent.json").write_text("not valid json{{")
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        agent_state_dir=str(state_dir),
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)

    b.session_start(target="stm32g474")
    mock_popen.assert_called_once()


def test_auto_discovery_skips_when_no_state_file(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        agent_state_dir=str(tmp_path / "no_such_dir"),
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)

    b.session_start(target="stm32g474")
    mock_popen.assert_called_once()


def test_external_agent_status_probes_tcp_not_pid(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """session_status() for an external agent must use TCP probe, not os.kill."""
    config = BrokerConfig(
        log_dir=str(tmp_path / "logs"),
        gdb_host="host.docker.internal",
    )
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)
    b.session_start(target="stm32g474")

    kill_calls: list[object] = []
    monkeypatch.setattr(session_module.os, "kill", lambda *a: kill_calls.append(a))
    monkeypatch.setattr(b._sessions, "_probe_tcp", lambda *a, **kw: True)

    status = b.session_status()
    assert status.state == "healthy"
    assert kill_calls == [], "_derive_state must not call os.kill for external agent"


# ── Audit log ─────────────────────────────────────────────────────────────────


def test_recent_lines_after_halt(broker_with_session: BrokerCore) -> None:
    broker_with_session.halt()
    lines = broker_with_session.recent_lines()
    assert len(lines) > 0
    assert any(line.method == "halt" for line in lines)


def test_recent_lines_after_multiple_ops(broker_with_session: BrokerCore) -> None:
    broker_with_session.halt()
    broker_with_session.resume()
    broker_with_session.reset()
    lines = broker_with_session.recent_lines()
    methods = [line.method for line in lines]
    assert "halt" in methods
    assert "resume" in methods
    assert "reset" in methods


def test_recent_lines_since_seq(broker_with_session: BrokerCore) -> None:
    broker_with_session.halt()
    broker_with_session.resume()
    all_lines = broker_with_session.recent_lines()
    assert len(all_lines) >= 2
    first_seq = all_lines[0].seq
    lines_after = broker_with_session.recent_lines(since_seq=first_seq + 1)
    assert all(entry.seq >= first_seq + 1 for entry in lines_after)


def test_recent_lines_limit(broker_with_session: BrokerCore) -> None:
    for _ in range(10):
        broker_with_session.halt()
    lines = broker_with_session.recent_lines(limit=3)
    assert len(lines) <= 3


def test_recent_lines_seq_monotonic(broker_with_session: BrokerCore) -> None:
    broker_with_session.halt()
    broker_with_session.resume()
    broker_with_session.reset()
    lines = broker_with_session.recent_lines()
    seqs = [entry.seq for entry in lines]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))


def test_audit_lane_field_set(broker: BrokerCore) -> None:
    broker.itm_stream_start(ports=[0])
    lines = broker.recent_lines()
    itm_lines = [entry for entry in lines if entry.method == "itm_stream_start"]
    assert len(itm_lines) == 1
    assert itm_lines[0].lane == "itm_swo"


# ── COM-003: mem_read output parsing ─────────────────────────────────────────

def test_mem_read_allows_addresses_outside_the_memory_map(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    broker_with_session.mem_read(addr=0x40022020, length=4)
    args = [str(a) for a in mock_run.call_args[0][0]]
    assert args.index("set mem inaccessible-by-default off") < args.index(
        "x/1wx 0x40022020"
    )


def test_blackbox_export_allows_addresses_outside_the_memory_map(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    broker_with_session.blackbox_export(
        out=tmp_path / "bb.bin", addr=0x40022020, length=4
    )
    args = [str(a) for a in mock_run.call_args[0][0]]
    assert "set mem inaccessible-by-default off" in args


@pytest.mark.parametrize(
    "output", ["Error: not connected\n", "Transfer failed: fault\n"]
)
def test_failed_monitor_command_raises_for_every_operation(
    broker_with_session: BrokerCore, mock_run: MagicMock, output: str
) -> None:
    mock_run.return_value = CompletedProcess(
        args=[], returncode=0, stdout=output, stderr=""
    )
    with pytest.raises(RuntimeError, match="monitor command failed"):
        broker_with_session.halt()
    with pytest.raises(RuntimeError, match="monitor command failed"):
        broker_with_session.resume()


def test_resume_uses_pyocd_continue(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    broker_with_session.resume()
    args = [str(a) for a in mock_run.call_args[0][0]]
    assert "monitor continue" in args and "monitor resume" not in args


@pytest.mark.parametrize(
    "output",
    [
        "Device is halted; a debug event may have occurred\n",
        "Device entered lockup\n",
        "",
    ],
)
def test_resume_raises_when_core_is_not_running(
    broker_with_session: BrokerCore, mock_run: MagicMock, output: str
) -> None:
    mock_run.return_value = CompletedProcess(
        args=[], returncode=0, stdout=output, stderr=""
    )
    with pytest.raises(RuntimeError, match="resume was not confirmed"):
        broker_with_session.resume()


def test_resume_accepts_confirmation_on_stderr(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = CompletedProcess(
        args=[], returncode=0, stdout="", stderr="Successfully resumed device\n"
    )
    assert broker_with_session.resume().resumed is True


def test_program_raises_when_load_is_not_confirmed(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    elf = tmp_path / "fw.elf"
    elf.write_bytes(b"x" * 64)
    mock_run.return_value = CompletedProcess(
        args=[], returncode=0, stdout="", stderr="fw.elf: No such file\n"
    )
    with pytest.raises(RuntimeError, match="not confirmed"):
        broker_with_session.program(artifact=elf)


def test_mem_read_format_hex(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(stdout="0x20000000:\t0xDEADBEEF\t0x00000001\n")
    result = broker_with_session.mem_read(addr=0x20000000, length=8, format="hex")
    assert result.format == "hex"
    assert isinstance(result.value, list)
    assert result.value == ["0xDEADBEEF", "0x00000001"]


def test_mem_read_format_bytes_default(
    broker_with_session: BrokerCore, mock_run: MagicMock
) -> None:
    import base64

    mock_run.return_value = _completed(stdout="0x20000000:\t0xDEADBEEF\n")
    result = broker_with_session.mem_read(addr=0x20000000, length=4)
    assert result.format == "bytes"
    assert isinstance(result.value, str)
    # 0xDEADBEEF little-endian = EF BE AD DE
    expected = base64.b64encode(bytes([0xEF, 0xBE, 0xAD, 0xDE])).decode()
    assert result.value == expected


def test_program_bytes_from_gdb_load_output(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    mock_run.return_value = _completed(
        stdout=(
            "Loading section .text, size 0x1234 lma 0x08000000\n"
            "Start address 0x08000000, load size 4660\n"
            "Transfer rate: 37 KB/sec, 1553 bytes/write.\n"
        )
    )
    elf = tmp_path / "fw.elf"
    elf.write_bytes(b"\x00" * 64)
    result = broker_with_session.program(artifact=elf)
    assert result.programmed_bytes == 4660


# ── COM-007: blackbox_export uses GDB x/Nwx (not dump binary memory) ─────────


def test_blackbox_export_calls_gdb_dump(
    broker_with_session: BrokerCore, mock_run: MagicMock, tmp_path: Path
) -> None:
    out = tmp_path / "snap.bin"
    # Implementation uses x/Nwx; provide minimal fake hex output so bytes_written > 0.
    mock_run.return_value = _completed(
        stdout="0x08000000:\t0x00000000\t0x00000000\t0x00000000\t0x00000000\n"
    )
    result = broker_with_session.blackbox_export(
        out=out, start_addr=0x08000000, end_addr=0x08000010
    )
    assert result.bytes_written > 0
    call_args = mock_run.call_args
    cmd = call_args[0][0]
    # GDB x/Nwx command — confirms address is included, no "dump binary memory"
    assert any("08000000" in str(a) for a in cmd)
    assert not any("dump binary memory" in str(a) for a in cmd)


# ── COM-004: lane thread-safety ───────────────────────────────────────────────


def test_lane_supervisor_concurrent_mutations(broker: BrokerCore) -> None:
    import threading as _threading

    errors: list[Exception] = []

    def _toggle(lane: str, n: int) -> None:
        for i in range(n):
            try:
                if i % 2 == 0:
                    broker.lane_release(lane=lane)
                else:
                    broker.lane_resume(lane=lane)
            except Exception as exc:
                errors.append(exc)

    threads = [
        _threading.Thread(target=_toggle, args=("swd", 50)),
        _threading.Thread(target=_toggle, args=("swd", 50)),
        _threading.Thread(target=_toggle, args=("itm_swo", 50)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [], f"Thread errors: {errors}"


# ── probe_discover ────────────────────────────────────────────────────────────

_PROBES_JSON = (
    '{"boards": [{"unique_id": "abc123", "info": "ST-Link",'
    ' "vendor_name": "STMicroelectronics", "product_name": "STLINK-V3",'
    ' "board_name": null, "board_vendor": null}]}'
)


def test_probe_discover_returns_result(broker: BrokerCore, mock_run: MagicMock) -> None:
    mock_run.return_value = _completed(stdout=_PROBES_JSON)
    result = broker.probe_discover()
    assert isinstance(result, ProbeDiscoverResult)
    assert len(result.probes) == 1
    assert result.probes[0].uid == "abc123"


def test_probe_discover_empty_boards(broker: BrokerCore, mock_run: MagicMock) -> None:
    mock_run.return_value = _completed(stdout='{"boards": []}')
    result = broker.probe_discover()
    assert result.probes == []


def test_probe_discover_pyocd_failure_raises(
    broker: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(returncode=1, stderr="no probes")
    with pytest.raises(RuntimeError, match="pyocd json --probes failed"):
        broker.probe_discover()


# ── target_suggest ────────────────────────────────────────────────────────────

_TARGETS_JSON = (
    '{"targets": ['
    '{"name": "stm32g474ceux", "vendor": "STMicroelectronics", '
    '"part_number": "STM32G474CEUx", "part_families": ["STM32G4"], "source": "pack"},'
    '{"name": "nrf52840", "vendor": "Nordic", "part_number": "nRF52840", '
    '"part_families": ["nRF52"], "source": "builtin"}'
    "]}"
)


def test_target_suggest_returns_result(broker: BrokerCore, mock_run: MagicMock) -> None:
    mock_run.return_value = _completed(stdout=_TARGETS_JSON)
    result = broker.target_suggest("stm32g4")
    assert isinstance(result, TargetSuggestResult)
    assert result.query == "stm32g4"
    assert len(result.targets) == 1
    assert result.targets[0].name == "stm32g474ceux"


def test_target_suggest_no_match(broker: BrokerCore, mock_run: MagicMock) -> None:
    mock_run.return_value = _completed(stdout=_TARGETS_JSON)
    result = broker.target_suggest("zzz_no_such_mcu")
    assert result.targets == []


def test_target_suggest_pyocd_failure_raises(
    broker: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(returncode=1, stderr="pack not found")
    with pytest.raises(RuntimeError, match="pyocd json --targets failed"):
        broker.target_suggest("stm32")


def test_target_suggest_explicit_pack_passed(
    broker: BrokerCore, mock_run: MagicMock
) -> None:
    mock_run.return_value = _completed(stdout=_TARGETS_JSON)
    broker.target_suggest("stm32g4", pack="/packs/stm32g4")
    cmd = mock_run.call_args[0][0]
    assert "--pack" in cmd
    assert "/packs/stm32g4" in cmd


# ── default_pack fallback ─────────────────────────────────────────────────────


def test_target_suggest_uses_default_pack(
    mock_run: MagicMock, mock_popen: MagicMock, tmp_path: Path
) -> None:
    config = BrokerConfig(log_dir=str(tmp_path / "logs"), default_pack="/default/pack")
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    mock_run.return_value = _completed(stdout=_TARGETS_JSON)
    b.target_suggest("stm32g4")
    cmd = mock_run.call_args[0][0]
    assert "--pack" in cmd
    assert "/default/pack" in cmd


def test_target_suggest_explicit_pack_overrides_default(
    mock_run: MagicMock, mock_popen: MagicMock, tmp_path: Path
) -> None:
    config = BrokerConfig(log_dir=str(tmp_path / "logs"), default_pack="/default/pack")
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    mock_run.return_value = _completed(stdout=_TARGETS_JSON)
    b.target_suggest("stm32g4", pack="/explicit/pack")
    cmd = mock_run.call_args[0][0]
    assert "/explicit/pack" in cmd
    assert "/default/pack" not in cmd


def test_session_start_uses_default_pack(
    mock_run: MagicMock,
    mock_popen: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = BrokerConfig(log_dir=str(tmp_path / "logs"), default_pack="/default/pack")
    b = BrokerCore(
        config=config, _subprocess_run=mock_run, _subprocess_popen=mock_popen
    )
    monkeypatch.setattr(session_module.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(b._sessions, "_tcp_ready", lambda *a, **kw: True)
    b.session_start(target="stm32g474")
    popen_args = mock_popen.call_args[0][0]
    assert "--pack" in popen_args
    assert "/default/pack" in popen_args
