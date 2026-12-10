# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import base64
import json
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from brontes_probe_mcp.core.config import BrokerConfig
from brontes_probe_mcp.core.errors import PackIndexCorruptError, PackParseError
from brontes_probe_mcp.core.itm import decode_software_packets
from brontes_probe_mcp.core.lanes import LaneSupervisor
from brontes_probe_mcp.core.models import (
    BlackboxExportResult,
    ItmStreamExport,
    ItmStreamHandle,
    ItmStreamSummary,
    LaneStatus,
    LogLine,
    MemReadResult,
    PackCacheResetResult,
    PackInstallResult,
    PackSearchResult,
    PackUpdateResult,
    ProbeDiscoverResult,
    ProbeInfo,
    ProbeState,
    ProgramResult,
    SessionStatus,
    TargetInfo,
    TargetSuggestResult,
)
from brontes_probe_mcp.core.session import SessionManager

# Reset-kind catalog: maps each kind to the pyOCD reset type passed to
# `monitor reset`. pyOCD rejects names outside its RESET_TYPE_MAP, so `soft`
# and `hard` are translated rather than passed through.
_RESET_KIND_TO_ARG: dict[str, str] = {
    "soft": "vectreset",
    "hard": "hw",
    "sw": "sw",
    "system": "system",
    "core": "core",
    "sysresetreq": "sysresetreq",
    "vectreset": "vectreset",
    "backend_default": "",
}

ResetKind = Literal[
    "soft",
    "hard",
    "sw",
    "system",
    "core",
    "sysresetreq",
    "vectreset",
    "backend_default",
]

# GDB exits 0 when a monitor command fails, so failures are found in its
# output. These prefixes are the ones pyOCD's remote-command handler writes.
_MONITOR_FAILURE_PREFIXES: tuple[str, ...] = (
    "Error:",
    "Unexpected error:",
    "Transfer failed:",
    "Failed to halt",
)
_RESET_HALTED_MARKER = "Successfully halted device on reset"
_HALTED_MARKER = "Successfully halted device"
# pyOCD reports these when the core is executing after `continue`.
_RESUMED_MARKERS: tuple[str, ...] = (
    "Successfully resumed device",
    "Device entered sleep",
)
_MONITOR_PC_RE = re.compile(r"^pc\s*=\s*(0x[0-9a-fA-F]+)", re.MULTILINE)

# Substrings in subprocess stderr that signal a corrupt pack index.
_PACK_CORRUPT_SIGNATURES: tuple[str, ...] = (
    "JSONDecodeError",
    "Extra data:",
    "Expecting value:",
)

# GDB --batch preamble lines to skip when extracting a reset cause hint.
_GDB_PREAMBLE_PREFIXES: tuple[str, ...] = (
    "Reading symbols",
    "Remote debugging using",
    "warning:",
    "GNU gdb",
    "Copyright",
    "License GPLv3",
    "This GDB was configured",
    'Type "apropos',
    "For bug reporting",
    "(No debugging symbols",
)


def _reset_command(kind: str, halt: bool) -> str:
    """Build the single `monitor reset` command for a reset kind."""
    arg = _RESET_KIND_TO_ARG.get(kind)
    if arg is None:
        known = sorted(_RESET_KIND_TO_ARG)
        raise ValueError(f"unknown reset kind {kind!r}; known: {known}")
    parts = ["monitor reset"]
    if halt:
        parts.append("halt")
    if arg:
        parts.append(arg)
    return " ".join(parts)


def _monitor_failure(output: str) -> str | None:
    """Return the first line reporting a failed monitor command, if any."""
    for line in output.splitlines():
        if line.strip().startswith(_MONITOR_FAILURE_PREFIXES):
            return line.strip()
    return None


def _extract_reset_cause(stdout: str, stderr: str) -> str | None:
    """Pick the most informative non-preamble line from GDB output.

    Prefers stderr (where pyOCD's reset diagnostics typically land),
    falling back to stdout. Skips GDB's --batch boilerplate.
    """
    for source in (stderr, stdout):
        for line in source.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith(_GDB_PREAMBLE_PREFIXES):
                continue
            if " in ?? ()" in s:
                continue
            return s[:200]
    return None


class SessionRequiredError(RuntimeError):
    """Raised when a probe operation is attempted without a healthy session."""


def _parse_gdb_hex_dump(output: str) -> list[str]:
    """Extract hex word strings from GDB x/wx output lines."""
    words: list[str] = []
    for line in output.splitlines():
        if ":" not in line:
            continue
        _, _, rest = line.partition(":")
        for tok in rest.split():
            if tok.startswith(("0x", "0X")):
                words.append(tok)
    return words


def _parse_gdb_load_size(output: str) -> int:
    """Parse flash bytes written from GDB load command output."""
    m = re.search(r"load size\s+(\d+)", output)
    if m:
        return int(m.group(1))
    return 0


# STM32 flash error-status registers, for program-time health checks (issue #21).
#
# A sticky flash error (e.g. PGSERR/PGAERR) silently blocks all further
# programming while GDB `load` still reports a load size, so `program` can
# report success with nothing written. We clear these rc_w1 error flags *before*
# a load (recovering from a prior sticky error) and read FLASH_SR back *after*
# (failing loud if the controller flagged an error). Keyed by target-name
# prefix; extend per validated family. Value is (FLASH_SR address, error mask).
#
# STM32G4/L4 share FLASH_SR @ 0x40022010. Error bits: OPERR(1), PROGERR(3),
# WRPERR(4), PGAERR(5), SIZERR(6), PGSERR(7), MISERR(8), FASTERR(9), RDERR(14),
# OPTVERR(15) -> 0xC3FA. EOP (bit 0) is a normal completion flag, not an error.
_FLASH_ERROR_STATUS: dict[str, tuple[int, int]] = {
    "stm32g4": (0x40022010, 0xC3FA),
    "stm32l4": (0x40022010, 0xC3FA),
}


def _parse_register_read(output: str, addr: int) -> int | None:
    """Return the first word GDB printed for `x` at `addr`, or None if absent.

    GDB renders a memory examine as ``0x40022010:\\t0x000000a0`` (optionally with a
    ``<symbol>`` between address and colon). We match the line by address so the read is
    not confused with the `load` summary lines in the same batch output.
    """
    prefix = f"0x{addr:08x}"
    for line in output.splitlines():
        head, sep, rest = line.partition(":")
        if sep and head.strip().lower().startswith(prefix):
            for token in rest.split():
                if token.lower().startswith("0x"):
                    return int(token, 16)
    return None


def _flash_error_status(target: str | None) -> tuple[int, int] | None:
    """Return (FLASH_SR address, error-bit mask) for a target, or None if unknown."""
    if not target:
        return None
    lowered = target.lower()
    for prefix, spec in _FLASH_ERROR_STATUS.items():
        if lowered.startswith(prefix):
            return spec
    return None


class BrokerCore:
    def __init__(
        self,
        config: BrokerConfig | None = None,
        _subprocess_run: Callable[..., Any] | None = None,
        _subprocess_popen: Callable[..., subprocess.Popen[bytes]] | None = None,
    ) -> None:
        self._config: BrokerConfig = config if config is not None else BrokerConfig()
        self._subprocess_run: Callable[..., Any] = _subprocess_run or subprocess.run
        self._subprocess_popen: Callable[..., subprocess.Popen[bytes]] = (
            _subprocess_popen or subprocess.Popen
        )
        self._sessions = SessionManager(
            config=self._config, _popen=self._subprocess_popen
        )
        self._lanes = LaneSupervisor(config=self._config)
        self._audit: deque[LogLine] = deque(maxlen=256)
        self._audit_lock = threading.Lock()
        self._seq = 0
        self._session_state: str = "stopped"
        self._session_id: str | None = None
        # Target of the active session (e.g. "stm32g474ceux"), used to pick the
        # flash error-status register for program-time health checks (issue #21).
        self._session_target: str | None = None

    def _log_op(
        self,
        method: str,
        lane: str | None = None,
        ok: bool = True,
        payload: dict[str, Any] | None = None,
    ) -> None:
        with self._audit_lock:
            self._seq += 1
            entry = LogLine(
                seq=self._seq,
                at=datetime.now(tz=UTC),
                method=method,
                lane=lane,
                ok=ok,
                payload=payload or {},
                session_id=self._session_id,
            )
            self._audit.append(entry)

    def _require_session(self) -> None:
        if self._session_state != "healthy":
            raise SessionRequiredError(
                f"no healthy session active (state={self._session_state!r}); "
                "call session_start first"
            )

    def _exec_gdb(
        self, commands: list[str], symbol_file: Path | None = None
    ) -> tuple[str, str]:
        """Run GDB --batch; return (stdout, stderr). Raises on nonzero exit."""
        args: list[str] = [
            self._config.gdb_bin,
            "--batch",
            "--nx",
            "-ex",
            f"target remote {self._config.gdb_host}:{self._config.gdb_port}",
        ]
        if symbol_file is not None:
            args.extend(["-ex", f"file {symbol_file}"])
        for cmd in commands:
            args.extend(["-ex", cmd])
        result: Any = self._subprocess_run(
            args, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(
                f"GDB exited {result.returncode}: {detail or '(no output)'}"
            )
        stdout, stderr = str(result.stdout), str(result.stderr or "")
        failure = _monitor_failure(f"{stdout}\n{stderr}")
        if failure is not None:
            raise RuntimeError(f"GDB monitor command failed: {failure}")
        return stdout, stderr

    def _run_gdb(self, commands: list[str], symbol_file: Path | None = None) -> str:
        stdout, _ = self._exec_gdb(commands, symbol_file=symbol_file)
        return stdout

    def _read_words(self, addr: int, words: int) -> str:
        # GDB refuses addresses outside the backend's memory map, and that
        # map omits peripheral registers.
        return self._run_gdb(
            ["set mem inaccessible-by-default off", f"x/{words}wx 0x{addr:08x}"]
        )

    def program(
        self,
        artifact: Path,
        format: Literal["elf", "bin", "hex"] = "elf",
        address: int | None = None,
        halt_after: bool = True,
        reset_after: bool = False,
    ) -> ProgramResult:
        self._require_session()
        t0 = time.monotonic()
        sym = artifact if format == "elf" else None

        # On families with a known flash error-status register, clear any sticky error
        # (rc_w1) before the load and read FLASH_SR back after it, all in one GDB batch:
        # no extra target reconnects, and the read happens before any reset (a system
        # reset clears FLASH_SR). GDB `load` reports a size even when a sticky error
        # silently blocked the write, so without this `program` can report a phantom
        # success (issue #21). On the affected G474 the error bits persist (and are
        # readable) after a failed load, so the post-load read catches it.
        status = _flash_error_status(self._session_target)
        cmds: list[str] = []
        if status is not None:
            cmds += [
                "set mem inaccessible-by-default off",
                "monitor halt",
                f"set {{unsigned int}}0x{status[0]:08x} = 0x{status[1]:08x}",
            ]
        else:
            cmds.append("monitor halt")
        cmds.append(f"load {artifact}")
        if status is not None:
            cmds.append(f"x/1wx 0x{status[0]:08x}")
        if reset_after:
            cmds.append("monitor reset")
        if halt_after:
            cmds.append("monitor halt")
        stdout, stderr = self._exec_gdb(cmds, symbol_file=sym)
        output = f"{stdout}\n{stderr}"
        elapsed = time.monotonic() - t0
        # A failed `load` followed by a successful command still exits 0.
        programmed_bytes = _parse_gdb_load_size(f"{stdout}\n{stderr}")
        if programmed_bytes == 0:
            detail = (stderr or stdout).strip()[:200]
            raise RuntimeError(f"load of {artifact} was not confirmed: {detail}")

        flash_status: int | None = None
        if status is not None:
            flash_status = _parse_register_read(output, status[0])
            if flash_status is None:
                # Could not read FLASH_SR back: we cannot confirm the write took, so do
                # not report a phantom success.
                self._log_op("program", ok=False, payload={"artifact": str(artifact)})
                raise RuntimeError(
                    f"could not read FLASH_SR (0x{status[0]:08x}) to confirm the "
                    f"program of {artifact}"
                )
            if flash_status & status[1]:
                self._log_op(
                    "program",
                    ok=False,
                    payload={"artifact": str(artifact), "flash_status": flash_status},
                )
                raise RuntimeError(
                    f"flash programming error: FLASH_SR=0x{flash_status:08x} "
                    f"(error bits 0x{flash_status & status[1]:04x}) after load of "
                    f"{artifact}; the write did not take"
                )

        self._log_op(
            "program",
            payload={
                "artifact": str(artifact),
                "format": format,
                "flash_status": flash_status,
            },
        )
        return ProgramResult(
            programmed_bytes=programmed_bytes,
            duration_s=elapsed,
            halted=halt_after,
            format=format,
            flash_status=flash_status,
        )

    def halt(self) -> ProbeState:
        self._require_session()
        # The PC is read through pyOCD: GDB's `x/1wx $pc` returns the word
        # stored at the PC, not the PC, and its cached $pc can be stale.
        stdout, stderr = self._exec_gdb(["monitor halt", "monitor reg pc"])
        combined = f"{stdout}\n{stderr}"
        match = _MONITOR_PC_RE.search(combined)
        failure: str | None = None
        if _HALTED_MARKER not in combined:
            failure = "halt was not confirmed by the backend"
        elif match is None:
            failure = "halted PC was not reported by the backend"
        pc = int(match.group(1), 16) if failure is None and match else None
        self._log_op(
            "halt",
            ok=failure is None,
            payload={"halted": failure is None, "pc": pc, "failure": failure},
        )
        if failure is not None:
            raise RuntimeError(f"monitor halt: {failure}")
        return ProbeState(halted=True, pc=pc)

    def resume(self, disconnect_gdb: bool = True) -> ProbeState:
        # disconnect_gdb is accepted for API compatibility; batch GDB always
        # disconnects after the command sequence completes, so the parameter
        # has no additional effect in the current implementation.
        self._require_session()
        # pyOCD's `continue` monitor command resumes the target and returns
        # immediately, avoiding the blocking vCont;c that GDB's own
        # "continue" issues in --batch mode. pyOCD has no `resume` command.
        stdout, stderr = self._exec_gdb(["monitor continue"])
        output = f"{stdout}\n{stderr}"
        if not any(m in output for m in _RESUMED_MARKERS):
            detail = output.strip()[-200:] or "(no output)"
            raise RuntimeError(f"resume was not confirmed by the backend: {detail}")
        self._log_op("resume", payload={"resumed": True})
        return ProbeState(resumed=True, halted=False)

    def reset(
        self,
        kind: ResetKind = "soft",
        halt_after: bool = False,
    ) -> ProbeState:
        """Reset the target via GDB monitor command.

        Kind catalog (pyOCD-gdbserver backend):
          - ``soft``: VECTRESET, the same reset as ``vectreset``; debug
            domain preserved.
          - ``hard``: reset line driven by the probe. Has no effect unless
            the probe's reset pin is connected to the target and working.
          - ``sw``: debugger-issued SYSRESETREQ (AIRCR); on STM32G4 this
            registers as an SRON-style boot_outcome in firmware blackboxes.
          - ``system``: NVIC system reset; preserves debug. Similar to
            ``soft`` on most Cortex-M targets.
          - ``core``: core-only reset; peripherals retain state.
          - ``sysresetreq``: SYSRESETREQ through AIRCR, named explicitly.
          - ``vectreset``: VECTRESET through AIRCR, named explicitly.
          - ``backend_default``: whatever the backend defaults to;
            parity with pre-2.1.2 callers that issued ``monitor reset``.
          - ``sysresetreq``: back-compat alias for pre-0.4 clients; pyOCD's
            explicit ``SYSRESETREQ`` reset (``monitor reset sysresetreq``),
            distinct from ``system``.

        Watchdog-masking caveat: any reset kind that resets the debug
        domain (notably ``hard`` and ``sw``) can convert IWDG-induced
        resets into debugger-induced ones, silently passing watchdog
        tests that should fail. For watchdog reconciliation, prefer
        ``soft`` or read the post-reset cause register directly.

        With ``halt_after`` the reset and halt are one operation: the core
        stops on its first instruction and the returned ``pc`` is read from
        the halted core. A reset that cannot be confirmed raises
        ``RuntimeError``.
        """
        self._require_session()
        cmd = _reset_command(kind, halt_after)
        # GDB's cached $pc can predate a monitor reset, so the PC is read
        # through pyOCD rather than through GDB.
        cmds = [cmd, "monitor reg pc"] if halt_after else [cmd]
        stdout, stderr = self._exec_gdb(cmds)
        combined = f"{stdout}\n{stderr}"
        failure: str | None = None
        pc: int | None = None
        if halt_after:
            match = _MONITOR_PC_RE.search(combined)
            if _RESET_HALTED_MARKER not in combined:
                failure = "reset-and-halt was not confirmed by the backend"
            elif match is None:
                failure = "halted PC was not reported by the backend"
            else:
                pc = int(match.group(1), 16)
        self._log_op(
            "reset",
            ok=failure is None,
            payload={
                "kind": kind,
                "halt_after": halt_after,
                "command": cmd,
                "pc": pc,
                "failure": failure,
            },
        )
        if failure is not None:
            raise RuntimeError(f"{cmd}: {failure}")
        return ProbeState(
            reset=True,
            halted=True if halt_after else None,
            pc=pc,
            halted_after=halt_after,
            reset_command_echo=cmd,
            reset_cause_hint=_extract_reset_cause(stdout, stderr),
        )

    def mem_read(
        self,
        addr: int,
        length: int,
        format: Literal["hex", "bytes"] = "bytes",
    ) -> MemReadResult:
        """Read target memory or peripheral registers.

        Addresses are not restricted, so reading a register with read side
        effects, such as a UART data register, triggers those effects.
        """
        self._require_session()
        words = max(1, (length + 3) // 4)
        output = self._read_words(addr, words)
        hex_words = _parse_gdb_hex_dump(output)
        byte_count = min(length, len(hex_words) * 4)

        value: str | list[str]
        if format == "hex":
            value = hex_words
        else:
            raw = b""
            for w in hex_words:
                raw += int(w, 16).to_bytes(4, byteorder="little")
            value = base64.b64encode(raw[:byte_count]).decode()

        self._log_op("mem_read", payload={"addr": addr, "length": length})
        return MemReadResult(addr=addr, length=length, format=format, value=value)

    # Advisory named-region registry. Targets vary, so these are documented
    # as starting points — callers should override per target when needed.
    _BLACKBOX_REGIONS: dict[str, tuple[int, int]] = {
        "sram_blackbox": (0x20000000, 64),
    }

    def blackbox_export(
        self,
        out: Path,
        start_addr: int | None = None,
        end_addr: int | None = None,
        addr: int | None = None,
        length: int | None = None,
        region: str | None = None,
    ) -> BlackboxExportResult:
        """Export a binary memory snapshot via GDB.

        Exactly one range form must be supplied:
          - (start_addr, end_addr): half-open range, end_addr exclusive
          - (addr, length):         length bytes starting at addr
          - region:                 named entry from the advisory registry

        No defaults — passing none of the three raises ValueError.
        """
        resolved_from_region: str | None = None
        if region is not None:
            if region not in self._BLACKBOX_REGIONS:
                known = sorted(self._BLACKBOX_REGIONS)
                raise ValueError(f"unknown region {region!r}; known regions: {known}")
            resolved_addr, resolved_length = self._BLACKBOX_REGIONS[region]
            resolved_from_region = region
        elif addr is not None and length is not None:
            resolved_addr, resolved_length = addr, length
        elif start_addr is not None and end_addr is not None:
            resolved_addr = start_addr
            resolved_length = end_addr - start_addr
        else:
            raise ValueError(
                "blackbox_export requires one of: (start_addr, end_addr), "
                "(addr, length), or region"
            )

        if resolved_length <= 0:
            raise ValueError(
                f"blackbox_export length must be positive (got {resolved_length})"
            )

        self._require_session()
        snapshot_at = datetime.now(tz=UTC)
        words = max(1, (resolved_length + 3) // 4)
        # x/Nwx instead of "dump binary memory": GDB 8.3 (PlatformIO toolchain)
        # crashes with SIGSEGV running dump binary memory without an ELF loaded.
        output = self._read_words(resolved_addr, words)
        hex_words = _parse_gdb_hex_dump(output)
        raw = b""
        for w in hex_words:
            raw += int(w, 16).to_bytes(4, byteorder="little")
        raw = raw[:resolved_length]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        bytes_written = out.stat().st_size if out.exists() else 0
        self._log_op(
            "blackbox_export",
            payload={
                "out": str(out),
                "bytes_written": bytes_written,
                "addr": resolved_addr,
                "length": resolved_length,
                "region": resolved_from_region,
            },
        )
        return BlackboxExportResult(
            out=out,
            bytes_written=bytes_written,
            snapshot_at=snapshot_at,
            resolved_addr=resolved_addr,
            resolved_length=resolved_length,
            resolved_from_region=resolved_from_region,
        )

    def itm_stream_start(
        self,
        ports: list[int],
        cpu_clock_hz: int | None = None,
        trace_clock_hz: int | None = None,
    ) -> ItmStreamHandle:
        handle = self._lanes.itm_swo.start(
            ports=ports,
            cpu_clock_hz=cpu_clock_hz,
            trace_clock_hz=trace_clock_hz,
        )
        self._log_op("itm_stream_start", lane="itm_swo", payload={"ports": ports})
        return handle

    def itm_stream_stop(self) -> ItmStreamSummary:
        summary = self._lanes.itm_swo.stop()
        self._log_op("itm_stream_stop", lane="itm_swo")
        return summary

    def itm_stream_export(
        self,
        out: Path,
        decode: bool = True,
    ) -> ItmStreamExport:
        """Snapshot the captured SWO ring buffer to disk.

        Writes raw bytes to ``<out>.raw.bin``. When decode is True, also
        writes a JSON Lines file at ``<out>.decoded.jsonl`` with one
        record per decoded ITM software (SWIT) packet. Safe to call
        while capture is active; safe to call multiple times.
        """
        raw_path = Path(f"{out}.raw.bin")
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw = self._lanes.itm_swo.snapshot_bytes()
        raw_path.write_bytes(raw)
        bytes_written = raw_path.stat().st_size if raw_path.exists() else 0

        ports, cpu_clock_hz, trace_clock_hz = self._lanes.itm_swo.context()
        port_filter: set[int] | None = set(ports) if ports else None

        decoded_path: Path | None = None
        packet_count = 0
        if decode:
            decoded_path = Path(f"{out}.decoded.jsonl")
            records, packet_count = decode_software_packets(
                raw, port_filter=port_filter
            )
            decoded_path.write_text("".join(json.dumps(r) + "\n" for r in records))

        self._lanes.itm_swo.set_export_artifact(raw_path)
        self._log_op(
            "itm_stream_export",
            lane="itm_swo",
            payload={
                "out": str(out),
                "bytes_written": bytes_written,
                "packet_count": packet_count,
                "decode": decode,
            },
        )
        return ItmStreamExport(
            raw_artifact_path=raw_path,
            decoded_artifact_path=decoded_path,
            bytes_written=bytes_written,
            packet_count=packet_count,
            cpu_clock_hz=cpu_clock_hz,
            trace_clock_hz=trace_clock_hz,
        )

    def lane_status(self) -> dict[str, LaneStatus]:
        return self._lanes.lane_status()

    def lane_release(self, lane: str) -> LaneStatus:
        result = self._lanes.lane_release(lane)
        self._log_op("lane_release", lane=lane, payload={"released": True})
        return result

    def lane_resume(self, lane: str) -> LaneStatus:
        result = self._lanes.lane_resume(lane)
        self._log_op("lane_resume", lane=lane, payload={"resumed": True})
        return result

    def recent_lines(
        self,
        since_seq: int = 0,
        limit: int = 100,
        session_id: str | None = None,
        method: str | None = None,
        lane: str | None = None,
    ) -> list[LogLine]:
        """Return audit-log entries with optional AND-combined filters.

        Default behaviour (no filters) returns the entire buffer from
        ``since_seq`` onward, preserving back-compat. ``session_id``,
        ``method``, and ``lane`` are exact-match filters; ``None``
        skips the filter rather than matching entries whose own field
        is None.
        """
        # Snapshot under the lock, then filter without it: LogLine is
        # treated as immutable after _log_op appends it, so reading
        # entry fields outside the lock is safe. Don't mutate LogLine
        # entries in place anywhere; that invariant lives here.
        with self._audit_lock:
            lines = [e for e in self._audit if e.seq >= since_seq]
        if session_id is not None:
            lines = [e for e in lines if e.session_id == session_id]
        if method is not None:
            lines = [e for e in lines if e.method == method]
        if lane is not None:
            lines = [e for e in lines if e.lane == lane]
        return lines[:limit]

    def probe_discover(self) -> ProbeDiscoverResult:
        """List all connected debug probes via pyocd json --probes.

        Does not require an active session. The returned uid values can be
        passed directly to session_start(probe_uid=...).
        """
        result: Any = self._subprocess_run(
            [self._config.pyocd_bin, "json", "--probes"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"pyocd json --probes failed: {detail}")
        data: Any = json.loads(result.stdout)
        probes = [
            ProbeInfo(
                uid=str(b.get("unique_id", "")),
                description=str(b.get("info", "")),
                vendor_name=str(b.get("vendor_name", "")),
                product_name=str(b.get("product_name", "")),
                board_name=(
                    str(b["board_name"])
                    if b.get("board_name") and b["board_name"] != "Generic"
                    else None
                ),
                board_vendor=(
                    str(b["board_vendor"]) if b.get("board_vendor") else None
                ),
            )
            for b in data.get("boards", [])
        ]
        self._log_op("probe_discover", payload={"count": len(probes)})
        return ProbeDiscoverResult(probes=probes)

    def _raise_if_pack_corrupt(self, stderr: str, stdout: str = "") -> None:
        """Inspect subprocess output for corrupt-pack-index signatures.

        Raises PackIndexCorruptError when JSONDecodeError patterns appear
        in stderr (or stdout — pyOCD streams the traceback to either).
        """
        combined = f"{stderr}\n{stdout}"
        matched = next(
            (sig for sig in _PACK_CORRUPT_SIGNATURES if sig in combined), None
        )
        if matched is None:
            return
        # Derive a best-effort cause_class from whichever signature fired;
        # all three are subclasses/messages of json.JSONDecodeError in practice.
        cause_class = (
            "json.JSONDecodeError"
            if matched == "JSONDecodeError"
            else f"json.JSONDecodeError ({matched.rstrip(':')})"
        )
        cause_message = stderr.strip() or stdout.strip()
        raise PackIndexCorruptError(
            "pyOCD pack index appears corrupt; run pack_cache_reset",
            cause_class=cause_class,
            cause_message=cause_message[:1000],
            index_path_hint=self._config.pyocd_pack_index_dir,
        )

    def _parse_local_pdsc_targets(self, pdsc_dir: Path, query: str) -> list[TargetInfo]:
        """Parse every .pdsc file in pdsc_dir; return matching devices.

        Raises PackParseError on the first malformed PDSC encountered;
        returns an empty list when the directory has no .pdsc files.
        Iterates sorted file order for deterministic results across runs.
        """
        import xml.etree.ElementTree as ET

        pdsc_files = sorted(pdsc_dir.glob("*.pdsc"))
        if not pdsc_files:
            return []
        q = query.lower()
        matches: list[TargetInfo] = []
        for pdsc_path in pdsc_files:
            try:
                tree = ET.parse(pdsc_path)
            except ET.ParseError as exc:
                raise PackParseError(
                    f"failed to parse PDSC at {pdsc_path}: {exc}",
                    pdsc_path=str(pdsc_path),
                ) from exc
            root = tree.getroot()
            vendor_root = root.findtext("vendor") or ""
            devices = root.find("devices")
            if devices is None:
                continue
            for family in devices.findall("family"):
                family_name = family.attrib.get("Dfamily", "")
                family_vendor = family.attrib.get("Dvendor", vendor_root)
                # Dvendor often has form "STMicroelectronics:13" — strip the suffix.
                family_vendor_clean = family_vendor.split(":", 1)[0]
                for device in family.iter("device"):
                    orig_name = device.attrib.get("Dname", "")
                    if not orig_name:
                        continue
                    name_lower = orig_name.lower()
                    if (
                        q in name_lower
                        or q in family_name.lower()
                        or q in family_vendor_clean.lower()
                    ):
                        matches.append(
                            TargetInfo(
                                name=orig_name,
                                vendor=family_vendor_clean,
                                part_number=orig_name,
                                part_families=[family_name] if family_name else [],
                                source="local_pdsc",
                                pdsc_path=pdsc_path,
                            )
                        )
        return matches

    def target_suggest(
        self,
        query: str,
        pack: str | None = None,
    ) -> TargetSuggestResult:
        """Search known pyocd targets matching query (case-insensitive substring).

        Matches against target name, part number, part families, and vendor.
        Pass pack= (same path as session_start) to include targets from a
        locally-mounted CMSIS pack that may not be in the global pack cache.
        Does not require an active session.

        Local-PDSC bypass: when ``pack`` points at a directory containing a
        ``.pdsc`` file, the global pyOCD pack cache is skipped entirely and
        the PDSC ``<devices>`` block is parsed directly. This survives a
        poisoned global pack-index cache (PackIndexCorruptError mode).
        """
        if pack is None:
            pack = self._config.default_pack

        if pack is not None:
            pack_path = Path(pack)
            if pack_path.is_dir():
                matches = self._parse_local_pdsc_targets(pack_path, query)
                if matches:
                    self._log_op(
                        "target_suggest",
                        payload={
                            "query": query,
                            "count": len(matches),
                            "source": "local_pdsc",
                        },
                    )
                    return TargetSuggestResult(targets=matches, query=query, pack=pack)

        args = [self._config.pyocd_bin, "json", "--targets"]
        if pack is not None:
            args.extend(["--pack", pack])
        result: Any = self._subprocess_run(
            args, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            self._raise_if_pack_corrupt(result.stderr or "", result.stdout or "")
            raise RuntimeError(f"pyocd json --targets failed: {detail}")
        self._raise_if_pack_corrupt(result.stderr or "", result.stdout or "")
        data: Any = json.loads(result.stdout)
        q = query.lower()
        matches = []
        for t in data.get("targets", []):
            name = str(t.get("name", ""))
            part_number = str(t.get("part_number", ""))
            families: list[str] = [str(f) for f in t.get("part_families", [])]
            vendor = str(t.get("vendor", ""))
            if (
                q in name.lower()
                or q in part_number.lower()
                or any(q in f.lower() for f in families)
                or q in vendor.lower()
            ):
                matches.append(
                    TargetInfo(
                        name=name,
                        vendor=vendor,
                        part_number=part_number,
                        part_families=families,
                        source=str(t.get("source", "")),
                    )
                )
        self._log_op("target_suggest", payload={"query": query, "count": len(matches)})
        return TargetSuggestResult(targets=matches, query=query, pack=pack)

    def pack_search(self, query: str) -> PackSearchResult:
        """Search the CMSIS pack index for packs matching query.

        Returns the raw pyocd pack find output so the caller can read pack
        names and versions. Call pack_update first if the index is stale.
        Does not require an active session. Raises PackIndexCorruptError
        when the pack index is unreadable.
        """
        result: Any = self._subprocess_run(
            [self._config.pyocd_bin, "pack", "find", query],
            capture_output=True,
            text=True,
            check=False,
        )
        self._raise_if_pack_corrupt(result.stderr or "", result.stdout or "")
        output = (result.stdout or result.stderr or "").strip()
        self._log_op("pack_search", payload={"query": query})
        return PackSearchResult(query=query, output=output)

    def pack_install(self, pack: str) -> PackInstallResult:
        """Install a CMSIS pack by name into the pack cache.

        ``pack`` is the identifier as understood by pyOCD's pack manager.
        Both ``Vendor.PackName`` (e.g. ``Keil.STM32G4xx_DFP``) and
        part-number patterns (e.g. ``stm32g4``, which installs every pack
        whose devices match) are accepted. When in doubt, call
        ``pack_search`` first — the rows it emits are authoritative
        identifiers that ``pack_install`` will accept verbatim.

        Installation writes to CMSIS_PACK_ROOT (mounted persistent volume
        in container). Does not require an active session. May take
        30–120 s on first install. No subprocess timeout is set
        intentionally — pack downloads vary widely in size and network
        conditions. Raises PackIndexCorruptError when the pack index is
        unreadable.
        """
        result: Any = self._subprocess_run(
            [self._config.pyocd_bin, "pack", "install", pack],
            capture_output=True,
            text=True,
            check=False,
        )
        self._raise_if_pack_corrupt(result.stderr or "", result.stdout or "")
        ok = result.returncode == 0
        output = (result.stdout or result.stderr or "").strip()
        self._log_op("pack_install", payload={"pack": pack, "ok": ok})
        return PackInstallResult(pack=pack, installed=ok, output=output)

    def pack_update(self) -> PackUpdateResult:
        """Refresh the CMSIS pack index from the online registry.

        Call this once after container setup, or when pack_search returns no
        results for a known MCU family. Does not require an active session.
        Raises PackIndexCorruptError when the index is unreadable mid-update.
        """
        result: Any = self._subprocess_run(
            [self._config.pyocd_bin, "pack", "update"],
            capture_output=True,
            text=True,
            check=False,
        )
        self._raise_if_pack_corrupt(result.stderr or "", result.stdout or "")
        ok = result.returncode == 0
        output = (result.stdout or result.stderr or "").strip()
        self._log_op("pack_update", payload={"ok": ok})
        return PackUpdateResult(ok=ok, output=output)

    def pack_cache_reset(self) -> PackCacheResetResult:
        """Remove the pyOCD pack-index cache and rebuild it.

        Opt-in recovery for PackIndexCorruptError. Deletes every file under
        ``BrokerConfig.pyocd_pack_index_dir`` and then re-runs
        ``pyocd pack update``. Never called from any happy path. Does not
        require an active session.

        Caveat: pyOCD's pack cache is process-global (per ``$HOME``); this
        method touches global state shared with any other tooling using the
        same ``~/.pyocd``.
        """
        t0 = time.monotonic()
        index_dir = Path(self._config.pyocd_pack_index_dir)
        removed: list[Path] = []
        if index_dir.is_dir():
            for entry in sorted(index_dir.iterdir()):
                if entry.is_file():
                    entry.unlink()
                    removed.append(entry)
        # Call pyOCD directly instead of self.pack_update(): the corruption
        # detector would re-raise on the very output we are trying to fix.
        result: Any = self._subprocess_run(
            [self._config.pyocd_bin, "pack", "update"],
            capture_output=True,
            text=True,
            check=False,
        )
        rebuilt = result.returncode == 0
        output = (result.stdout or result.stderr or "").strip()
        duration_ms = int((time.monotonic() - t0) * 1000)
        self._log_op(
            "pack_cache_reset",
            payload={
                "removed_count": len(removed),
                "rebuilt": rebuilt,
                "duration_ms": duration_ms,
            },
        )
        return PackCacheResetResult(
            removed=removed,
            rebuilt=rebuilt,
            duration_ms=duration_ms,
            output=output,
        )

    def session_start(self, **profile_kwargs: object) -> SessionStatus:
        result = self._sessions.start(**profile_kwargs)
        self._session_state = result.state
        # session_id only stamps audit entries while a session is active.
        # A failed start (state != "healthy") still gets a fresh id from
        # SessionManager; we only adopt it when the session is usable.
        self._session_id = result.session_id if result.state == "healthy" else None
        self._session_target = result.target if result.state == "healthy" else None
        return result

    def session_stop(self, force: bool = False) -> SessionStatus:
        result = self._sessions.stop(force=force)
        self._session_state = "stopped"
        # In-flight ops racing with stop may still stamp with the prior id
        # (read of self._session_id in _log_op is atomic under the GIL but
        # uncoordinated with this write). Acceptable for an audit log;
        # noted here so future refactors don't assume strict ordering.
        self._session_id = None
        self._session_target = None
        return result

    def session_status(self) -> SessionStatus:
        return self._sessions.status()
