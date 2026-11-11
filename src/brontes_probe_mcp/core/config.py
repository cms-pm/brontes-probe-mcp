# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

_CSV_FIELDS: frozenset[str] = frozenset({"transports", "lanes"})


class _CsvEnvSource(EnvSettingsSource):
    """EnvSettingsSource that parses comma-separated strings for list[str] fields."""

    def prepare_field_value(
        self,
        field_name: str,
        field: FieldInfo,
        value: Any,
        value_is_complex: bool,
    ) -> Any:
        if field_name in _CSV_FIELDS and isinstance(value, str):
            return [t.strip() for t in value.split(",") if t.strip()]
        return super().prepare_field_value(field_name, field, value, value_is_complex)


class BrokerConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PROBE_BROKER_",
        extra="ignore",
        case_sensitive=False,
    )

    # Transport selection (PROBE_BROKER_TRANSPORTS)
    transports: list[str] = ["stdio", "socket"]

    # Unix-socket transport
    socket_path: str = Field(
        default_factory=lambda: str(Path.home() / ".brontes-probe-mcp" / "probe.sock")
    )

    # TCP transport
    tcp_host: str = "127.0.0.1"
    tcp_port: int = 7172
    tcp_allow_remote: bool = False
    token: str | None = None
    token_file: str | None = None

    # Lane configuration (PROBE_BROKER_LANES)
    lanes: list[str] = ["swd", "itm_swo"]

    # Toolchain
    pyocd_bin: str = "pyocd"
    gdb_bin: str = "arm-none-eabi-gdb"
    backend: str = "pyocd"
    gdb_host: str = "127.0.0.1"
    gdb_port: int = 3333
    log_dir: str = "/tmp/brontes-probe-mcp-logs/"
    # Seconds to wait for the backend's GDB port after spawning it
    # (PROBE_BROKER_SESSION_READY_TIMEOUT_S). pyOCD can take several seconds
    # to load a pack and attach, so a short wait reports a healthy start as
    # unhealthy.
    session_ready_timeout_s: float = Field(default=30.0, gt=0)
    default_pack: str | None = None
    # CMSIS pack-index dir (pyOCD writes its .pidx cache here). Override via
    # PROBE_BROKER_PYOCD_PACK_INDEX_DIR for tests or non-default $HOME setups.
    pyocd_pack_index_dir: str = Field(
        default_factory=lambda: str(Path.home() / ".pyocd" / "packs" / "index")
    )
    # Probe-agent state directory — where probe-agent CLI writes agent.json
    # and where session_start() looks for a running agent to auto-discover.
    # Dockerfile overrides to /run/brontes-probe-mcp (the volume mount root).
    agent_state_dir: str = Field(
        default_factory=lambda: str(Path.home() / ".brontes-probe-mcp")
    )

    # ITM/SWO
    enable_swv: bool = False
    # Bounded ring buffer for captured SWO bytes. When the live stream exceeds
    # this size, oldest bytes are dropped (the overflow_count surfaced in
    # ItmStreamSummary tracks SWO-FIFO overflows, not buffer truncation).
    itm_buffer_bytes: int = 1024 * 1024

    # Image identity verification
    digest_check: str = "enforce"
    image_digest: str | None = None
    image_tag: str | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            _CsvEnvSource(settings_cls),
            dotenv_settings,
            file_secret_settings,
        )
