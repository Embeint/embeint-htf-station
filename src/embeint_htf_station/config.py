from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import (
    AliasChoices, BaseModel, Field, SerializerFunctionWrapHandler, ValidationError,
    field_validator, model_serializer, model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


class UicrWriteSettings(BaseModel):
    name: str
    address: str | int | None = None
    value: str | int | None = None
    source: str = "auto"
    width_bits: int = 32
    byte_order: str = "little"


class ProtectedRegionSettings(BaseModel):
    """Address range a programming stage must neither write nor erase."""

    model_config = {"extra": "forbid"}
    name: str = ""
    address: int
    size: int = Field(gt=0)

    @field_validator("address", "size", mode="before")
    @classmethod
    def parse_number(cls, value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("must be an integer")
        if isinstance(value, str):
            return int(value.strip(), 0)
        return value

    @field_validator("address")
    @classmethod
    def validate_address(cls, value: int) -> int:
        if value < 0:
            raise ValueError("address must not be negative")
        return value


class StageDependencySettings(BaseModel):
    lane: str
    stage: str
    outcome: str = "passed"


class HttpRequestSettings(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    url: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    headers: dict[str, str] = Field(default_factory=dict)
    json_body: dict[str, Any] | list[Any] | None = Field(default=None, alias="json")
    timeout_seconds: float = Field(default=30, gt=0, le=120)
    expected_statuses: tuple[int, ...] = (200, 201, 204)
    outputs: dict[str, str] = Field(default_factory=dict)


class StageSettings(BaseModel):
    model_config = {"hide_input_in_errors": True}
    http: HttpRequestSettings | None = None
    name: str
    kind: str = "print"
    message: str = "testing"
    interpolate: bool = False
    required_secrets: tuple[str, ...] = Field(default=(), repr=False)
    wait_seconds: float = 5.0
    programmer: str | None = None
    firmware_id: str | None = None
    firmware_version: str = "latest"
    path: str | None = None
    chip_erase_mode: Literal[
        "ERASE_ALL", "ERASE_CTRL_AP", "ERASE_NONE", "ERASE_RANGES_TOUCHED_BY_FIRMWARE",
    ] = "ERASE_NONE"
    # Generic programming settings. erase_mode None defers to chip_erase_mode
    # for compatibility; both default to no erase.
    erase_mode: Literal["none", "touched_ranges", "all"] | None = None
    verify: bool = True
    reset_after: bool = False
    load_address: int | None = None
    protected_regions: tuple[ProtectedRegionSettings, ...] = ()
    #: Explicit consent for irreversible eFuse burning (infuse_efuse_provisioning).
    efuse_burn: bool = Field(default=False, strict=True)
    number_of_tests: int | None = None
    test_timeout_seconds: float = 60.0
    tests: tuple[str, ...] = ()
    rtt_command: tuple[str, ...] = ()
    rtt_channel: int = 0
    rtt_telnet_port: int = 19021
    reset_before_capture: bool = True
    board_pool: str | None = None
    constants: tuple[str, ...] = ()
    variables: tuple[str, ...] = ()
    record_version: str | None = None
    provisioning_source: Literal["infuse_api", "id_pool"] = "infuse_api"
    uicr: tuple[UicrWriteSettings, ...] = ()
    hardware_id_address: str | int | None = None
    hardware_id_words: int | None = None
    locks: tuple[str, ...] = ()
    after: tuple[StageDependencySettings, ...] = ()
    capture: dict[str, str] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def serialize_stage(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Runtime interpolation and serialized plans must not manufacture an
        # explicit ERASE_NONE that conflicts with a generic erase request.
        data = handler(self)
        if "chip_erase_mode" not in self.model_fields_set:
            data.pop("chip_erase_mode", None)
        return data

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value = value.strip()
        # Match the server's string length check, including non-BMP characters.
        if not value or len(value.encode("utf-16-le")) > 256:
            raise ValueError("stage name must contain 1 to 128 characters")
        return value

    @field_validator("load_address", mode="before")
    @classmethod
    def parse_load_address(cls, value: Any) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise ValueError("load_address must be an integer")
        parsed = int(value.strip(), 0) if isinstance(value, str) else value
        if parsed < 0:
            raise ValueError("load_address must not be negative")
        return parsed

    @field_validator("capture", mode="before")
    @classmethod
    def validate_capture(cls, value: Any) -> dict[str, str]:
        from embeint_htf_station.stages.base import CAPTURE_KEY

        if value is None:
            return {}
        if not isinstance(value, dict) or len(value) > 64:
            raise ValueError("capture must be a mapping with at most 64 fields")
        for key, source in value.items():
            if not isinstance(key, str) or len(key) > 128 or CAPTURE_KEY.fullmatch(key) is None:
                raise ValueError("capture field must be a lowercase dotted name, at most 128 characters")
            if not isinstance(source, str) or not source.strip() or len(source) > 128:
                raise ValueError(f"capture field {key!r} requires a non-empty output name, at most 128 characters")
        return {key: source.strip() for key, source in value.items()}


class ProgrammerSettings(BaseModel):
    name: str
    #: Probe or link type, e.g. jlink, stlink, serial, usb, simulated.
    kind: str
    serial_number: str | int | None = None
    target_device: str | None = None
    board: str | None = None
    rtt_channel: int = 0
    rtt_telnet_port: int = 19021
    #: Programming backend, e.g. nrfutil, stm32cubeprogrammer, esptool, blhost.
    #: Omitted for kind=jlink means nrfutil for compatibility.
    backend: str | None = None
    transport: str | None = None
    port: str | None = None
    baud_rate: int | None = Field(default=None, gt=0)
    usb_id: str | None = None
    speed_khz: int | None = Field(default=None, gt=0)
    connect_under_reset: bool = False
    executable: str | None = None
    timeout_seconds: float = Field(default=600.0, gt=0, le=3600)
    flash_sector_size: int | None = Field(default=None, gt=0)
    #: OpenOCD target configuration script, e.g. target/stm32f4x.cfg.
    target_config: str | None = None


class LaneSettings(BaseModel):
    name: str
    programmer: str
    dut_id_source: str = "manual"


class LanePlanSettings(BaseModel):
    lane: str
    stages: tuple[StageSettings, ...] = Field(max_length=256)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HTF_", env_file=".env", extra="ignore", populate_by_name=True, hide_input_in_errors=True,
    )

    broker_host: str = Field("localhost", validation_alias=AliasChoices("HTF_MQTT_HOST", "HTF_BROKER_HOST"))
    broker_port: int = Field(8883, ge=1, le=65535,
                             validation_alias=AliasChoices("HTF_MQTT_PORT", "HTF_BROKER_PORT"))
    broker_username: str | None = Field(None,
        validation_alias=AliasChoices("HTF_MQTT_USERNAME", "HTF_BROKER_USERNAME"))
    broker_password: str | None = Field(None, repr=False,
        validation_alias=AliasChoices("HTF_MQTT_PASSWORD", "HTF_BROKER_PASSWORD"))
    mqtt_transport: Literal["tls", "mtls", "plaintext"] = "tls"
    mqtt_ca_cert: Path | None = None
    mqtt_client_cert: Path | None = None
    mqtt_client_key: Path | None = Field(None, repr=False)
    mqtt_auto_renew: bool = True

    @model_validator(mode="after")
    def validate_mqtt_transport(self) -> Self:
        if bool(self.mqtt_client_cert) != bool(self.mqtt_client_key):
            raise ValueError("MQTT client_cert and client_key must be configured together")
        if self.mqtt_transport == "mtls" and not self.mqtt_client_cert:
            raise ValueError("MQTT mtls requires client_cert and client_key")
        if self.mqtt_transport == "plaintext" and any((
            self.mqtt_ca_cert, self.mqtt_client_cert, self.mqtt_client_key,
        )):
            raise ValueError("MQTT plaintext cannot be used with TLS certificate paths")
        return self

    api_base_url: str = "http://localhost:5080"
    station_key: str | None = Field(None, repr=False, validation_alias=AliasChoices("HTF_API_KEY", "HTF_STATION_KEY"))
    station_secrets: dict[str, str] = Field(default_factory=dict, repr=False, exclude=True)
    firmware_cache_dir: str = ".htf-cache/firmware"

    org_id: str = Field(..., description="UUID of the org this station belongs to")
    station_id: str = Field(..., description="UUID assigned to this station by the server")
    plugins: tuple[str, ...] = ()
    programmers: tuple[ProgrammerSettings, ...] = ()
    stages: tuple[StageSettings, ...] = Field(max_length=256, default_factory=lambda: (
        StageSettings(name="print testing"),
    ))
    lanes: tuple[LaneSettings, ...] = ()
    plans: tuple[LanePlanSettings, ...] = ()

    @property
    def topic_prefix(self) -> str:
        return f"htf/v1/{self.org_id}/{self.station_id}"


class ConfigError(ValueError):
    """Raised when a station YAML config cannot be loaded."""


_ENV_PATTERN = re.compile(r"\$\{(?P<name>[A-Z0-9_]+)(?::-?(?P<default>[^}]*))?\}")


def load_settings_from_yaml(path: Path) -> Settings:
    """Load station settings from a small YAML file with ${ENV_VAR} expansion.

    Environment variables are expanded before parsing so YAML files can use
    `${NAME}` and `${NAME:-default}` placeholders.
    """

    _load_env_file(path.with_name(".env"))
    data = _parse_simple_yaml(path)
    mqtt = _optional_mapping(data.get("mqtt"), "mqtt")
    station = _mapping(data.get("station"), "station")
    server = _optional_mapping(data.get("server"), "server")

    programmers = parse_programmer_settings(data)
    stages = parse_stage_settings(data)
    lanes = parse_lane_settings(data, programmers)
    plans = parse_lane_plan_settings(data, lanes, stages)

    transport = _env_or_config("HTF_MQTT_TRANSPORT", mqtt, "transport", "tls")
    return Settings(
        mqtt_transport=transport,
        mqtt_ca_cert=_mqtt_path(path, mqtt, "ca_cert"),
        mqtt_client_cert=_mqtt_path(path, mqtt, "client_cert"),
        mqtt_client_key=_mqtt_path(path, mqtt, "client_key"),
        broker_host=_env_or_config("HTF_MQTT_HOST", mqtt, "host", "localhost"),
        broker_port=int(_env_or_config("HTF_MQTT_PORT", mqtt, "port", 1883 if transport == "plaintext" else 8883)),
        broker_username=_optional_str(_env_or_config("HTF_MQTT_USERNAME", mqtt, "username")),
        broker_password=_optional_str(_env_or_config("HTF_MQTT_PASSWORD", mqtt, "password")),
        api_base_url=_env_or_config("HTF_API_BASE_URL", server, "api_base_url", "http://localhost:5080"),
        station_key=_optional_str(_env_or_config("HTF_API_KEY", server, "station_key")),
        firmware_cache_dir=_env_or_config(
            "HTF_FIRMWARE_CACHE_DIR",
            server,
            "firmware_cache_dir",
            ".htf-cache/firmware",
        ),
        org_id=str(_required(station, "org_id")),
        station_id=str(_required(station, "station_id")),
        plugins=_str_tuple(data.get("plugins")),
        programmers=programmers,
        stages=stages,
        lanes=lanes,
        plans=plans,
    )


def _mqtt_path(config_path: Path, mqtt: dict[str, Any], name: str) -> Path | None:
    value = _optional_str(_env_or_config(f"HTF_MQTT_{name.upper()}", mqtt, name))
    if value is None:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else (config_path.parent / path).resolve()


def _parse_simple_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"Config file does not exist: {path}")

    return _parse_yaml_text(path.read_text(encoding="utf-8"), path)


def parse_stage_settings_from_yaml_text(text: str) -> tuple[StageSettings, ...]:
    return parse_stage_settings(_parse_yaml_text(text, Path("<runtime-yaml>")))


def parse_runtime_plans_from_yaml_text(
    text: str,
    programmers: tuple[ProgrammerSettings, ...],
) -> tuple[tuple[LaneSettings, ...], tuple[LanePlanSettings, ...]]:
    """Parse server-owned plans while checking their programmer names locally.

    Runtime YAML deliberately contains no programmer hardware details; those remain
    in the station's local config.  A legacy flat ``stages`` document is one
    ``default`` lane.
    """
    data = _parse_yaml_text(text, Path("<runtime-yaml>"))
    lanes = parse_lane_settings(data, programmers)
    return lanes, parse_lane_plan_settings(data, lanes, parse_stage_settings(data))


def parse_stage_settings(data: dict[str, Any]) -> tuple[StageSettings, ...]:
    raw_stages = data.get("stages")
    if raw_stages is None:
        return (StageSettings(name="print testing"),)
    if not isinstance(raw_stages, list):
        raise ConfigError("Config section 'stages' must be a list")
    if len(raw_stages) > 256:
        raise ConfigError("Config section 'stages' supports at most 256 stages")

    stages: list[StageSettings] = []
    stage_names: set[str] = set()
    for index, raw_stage in enumerate(raw_stages, start=1):
        if not isinstance(raw_stage, dict):
            raise ConfigError(f"Config stage {index} must be a mapping")
        name = raw_stage.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"Config stage {index} requires a non-empty name")

        stage = _parse_stage_settings_item(raw_stage, f"Config stage {index}", default_programmer=None)
        if stage.name in stage_names:
            raise ConfigError(f"Config stage {index} duplicates stage name: {stage.name}")
        stage_names.add(stage.name)
        stages.append(stage)

    if not stages:
        raise ConfigError("Config section 'stages' must contain at least one stage")

    return tuple(stages)


def parse_lane_settings(
    data: dict[str, Any],
    programmers: tuple[ProgrammerSettings, ...] | None = None,
) -> tuple[LaneSettings, ...]:
    raw_lanes = data.get("lanes")
    if raw_lanes is None:
        return ()
    if not isinstance(raw_lanes, list):
        raise ConfigError("Config section 'lanes' must be a list")

    programmer_names = {programmer.name for programmer in programmers or ()}
    lanes: list[LaneSettings] = []
    lane_names: set[str] = set()
    assigned_programmers: set[str] = set()
    for index, raw_lane in enumerate(raw_lanes, start=1):
        if not isinstance(raw_lane, dict):
            raise ConfigError(f"Config lane {index} must be a mapping")
        name = raw_lane.get("name")
        programmer = raw_lane.get("programmer")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"Config lane {index} requires a non-empty name")
        if not isinstance(programmer, str) or not programmer.strip():
            raise ConfigError(f"Config lane {index} requires a non-empty programmer")

        lane_name = name.strip()
        programmer_name = programmer.strip()
        if lane_name in lane_names:
            raise ConfigError(f"Config lane {index} duplicates lane name: {lane_name}")
        if programmer_names and programmer_name not in programmer_names:
            raise ConfigError(f"Config lane {index} references unknown programmer: {programmer_name}")
        if programmer_name in assigned_programmers:
            raise ConfigError(f"Config lane {index} duplicates programmer assignment: {programmer_name}")

        lane_names.add(lane_name)
        assigned_programmers.add(programmer_name)
        lanes.append(LaneSettings(
            name=lane_name,
            programmer=programmer_name,
            dut_id_source=str(raw_lane.get("dut_id_source", raw_lane.get("dutIdSource", "manual"))),
        ))

    return tuple(lanes)


def parse_lane_plan_settings(
    data: dict[str, Any],
    lanes: tuple[LaneSettings, ...] = (),
    fallback_stages: tuple[StageSettings, ...] | None = None,
) -> tuple[LanePlanSettings, ...]:
    raw_plans = data.get("plans")
    if raw_plans is None:
        if lanes:
            raise ConfigError("Config section 'plans' is required when 'lanes' is configured")
        stages = fallback_stages if fallback_stages is not None else parse_stage_settings(data)
        return (LanePlanSettings(lane="default", stages=stages),)
    if not isinstance(raw_plans, list):
        raise ConfigError("Config section 'plans' must be a list")
    if not raw_plans:
        raise ConfigError("Config section 'plans' must contain at least one plan")

    lanes_by_name = {lane.name: lane for lane in lanes}
    if not lanes_by_name:
        raise ConfigError("Config section 'lanes' is required when 'plans' is configured")

    plans: list[LanePlanSettings] = []
    planned_lanes: set[str] = set()
    stage_names_by_lane: dict[str, set[str]] = {}
    for index, raw_plan in enumerate(raw_plans, start=1):
        if not isinstance(raw_plan, dict):
            raise ConfigError(f"Config plan {index} must be a mapping")
        lane = raw_plan.get("lane")
        if not isinstance(lane, str) or not lane.strip():
            raise ConfigError(f"Config plan {index} requires a non-empty lane")

        lane_name = lane.strip()
        lane_settings = lanes_by_name.get(lane_name)
        if lane_settings is None:
            raise ConfigError(f"Config plan {index} references unknown lane: {lane_name}")
        if lane_name in planned_lanes:
            raise ConfigError(f"Config plan {index} duplicates lane plan: {lane_name}")

        raw_stages = raw_plan.get("stages")
        if not isinstance(raw_stages, list):
            raise ConfigError(f"Config plan {index} section 'stages' must be a list")
        if not raw_stages:
            raise ConfigError(f"Config plan {index} section 'stages' must contain at least one stage")
        if len(raw_stages) > 256:
            raise ConfigError(f"Config plan {index} section 'stages' supports at most 256 stages")

        stages: list[StageSettings] = []
        stage_names: set[str] = set()
        for stage_index, raw_stage in enumerate(raw_stages, start=1):
            if not isinstance(raw_stage, dict):
                raise ConfigError(f"Config plan {index} stage {stage_index} must be a mapping")
            stage = _parse_stage_settings_item(
                raw_stage,
                f"Config plan {index} stage {stage_index}",
                default_programmer=lane_settings.programmer,
            )
            if stage.name in stage_names:
                raise ConfigError(f"Config plan {index} stage {stage_index} duplicates stage name: {stage.name}")
            stage_names.add(stage.name)
            stages.append(stage)

        planned_lanes.add(lane_name)
        stage_names_by_lane[lane_name] = stage_names
        plans.append(LanePlanSettings(lane=lane_name, stages=tuple(stages)))

    _validate_stage_dependencies(plans, stage_names_by_lane)
    if planned_lanes != set(lanes_by_name):
        missing = ", ".join(sorted(set(lanes_by_name) - planned_lanes))
        raise ConfigError(f"Config section 'plans' is missing lane plans: {missing}")
    return tuple(plans)


def parse_programmer_settings(data: dict[str, Any]) -> tuple[ProgrammerSettings, ...]:
    raw_programmers = data.get("programmers")
    if raw_programmers is None:
        return ()
    if not isinstance(raw_programmers, list):
        raise ConfigError("Config section 'programmers' must be a list")

    programmers: list[ProgrammerSettings] = []
    names: set[str] = set()
    for index, raw_programmer in enumerate(raw_programmers, start=1):
        if not isinstance(raw_programmer, dict):
            raise ConfigError(f"Config programmer {index} must be a mapping")
        name = raw_programmer.get("name")
        kind = raw_programmer.get("kind")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"Config programmer {index} requires a non-empty name")
        if not isinstance(kind, str) or not kind.strip():
            raise ConfigError(f"Config programmer {index} requires a non-empty kind")
        if name.strip() in names:
            raise ConfigError(f"Config programmer {index} duplicates programmer name: {name.strip()}")
        names.add(name.strip())
        programmers.append(ProgrammerSettings(
            name=name.strip(),
            kind=kind.strip(),
            serial_number=raw_programmer.get("serial_number", raw_programmer.get("serialNumber")),
            target_device=_optional_str(raw_programmer.get("target_device", raw_programmer.get("targetDevice"))),
            board=_optional_str(raw_programmer.get("board")),
            rtt_channel=int(raw_programmer.get("rtt_channel", raw_programmer.get("rttChannel", 0))),
            rtt_telnet_port=int(raw_programmer.get("rtt_telnet_port", raw_programmer.get("rttTelnetPort", 19021))),
            **_programming_fields(raw_programmer, f"Config programmer {index}"),
        ))

    return tuple(programmers)


_PROGRAMMER_FIELDS = {
    "backend": ("backend",),
    "transport": ("transport",),
    "port": ("port",),
    "baud_rate": ("baud_rate", "baudRate"),
    "usb_id": ("usb_id", "usbId"),
    "speed_khz": ("speed_khz", "speedKhz"),
    "connect_under_reset": ("connect_under_reset", "connectUnderReset"),
    "executable": ("executable",),
    "timeout_seconds": ("timeout_seconds", "timeoutSeconds"),
    "flash_sector_size": ("flash_sector_size", "flashSectorSize"),
    "target_config": ("target_config", "targetConfig"),
}


def _programming_fields(raw: dict[str, Any], label: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for field_name, keys in _PROGRAMMER_FIELDS.items():
        present = [key for key in keys if key in raw and raw[key] is not None and raw[key] != ""]
        if len(present) > 1 and raw[present[0]] != raw[present[1]]:
            raise ConfigError(f"{label} sets both {present[0]} and {present[1]}")
        if present:
            key = present[0]
            value = raw[key]
            if field_name == "flash_sector_size" and isinstance(value, str):
                try:
                    value = int(value, 0)
                except ValueError:
                    raise ConfigError(f"{label}: {key} must be an integer or 0x-prefixed hex value") from None
            if field_name in {"backend", "transport"}:
                if not isinstance(value, str):
                    raise ConfigError(f"{label}: {key} must be a string")
                value = value.strip().lower()
            values[field_name] = value
    try:
        ProgrammerSettings(name="check", kind="check", **values)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
                            for error in exc.errors(include_input=False, include_url=False))
        raise ConfigError(f"{label}: {details}") from None
    return values


def _parse_stage_settings_item(raw_stage: dict[str, Any], label: str, default_programmer: str | None) -> StageSettings:
    try:
        return _parse_stage_settings_item_unchecked(raw_stage, label, default_programmer)
    except ValidationError as exc:
        # Do not log supplied values: HTTP headers may contain credentials.
        details = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors(include_input=False, include_url=False))
        raise ConfigError(f"{label}: {details}") from None
    except (ValueError, TypeError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError(f"{label}: invalid stage field type or value") from None


def _parse_stage_settings_item_unchecked(
    raw_stage: dict[str, Any],
    label: str,
    default_programmer: str | None,
) -> StageSettings:
    name = raw_stage.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"{label} requires a non-empty name")

    # Never let spelling precedence override explicit safety settings.
    for snake, camel in (
        ("erase_mode", "eraseMode"), ("chip_erase_mode", "chipEraseMode"),
        ("protected_regions", "protectedRegions"), ("efuse_burn", "efuseBurn"),
        ("load_address", "loadAddress"), ("reset_after", "resetAfter"),
    ):
        if snake in raw_stage and camel in raw_stage:
            raise ConfigError(f"{label} sets both {snake} and {camel}; use only one spelling")
    # Preserve omission so an explicit ERASE_NONE cannot be mistaken for the default.
    erase_fields: dict[str, Any] = {}
    for key in ("chip_erase_mode", "chipEraseMode"):
        if key in raw_stage:
            erase_fields["chip_erase_mode"] = raw_stage[key]
    for key in ("erase_mode", "eraseMode"):
        if key in raw_stage:
            erase_fields["erase_mode"] = _optional_str(raw_stage[key])

    return StageSettings(
        name=name.strip(),
        kind=str(raw_stage.get("kind", "print")),
        message=str(raw_stage.get("message", "testing")),
        interpolate=raw_stage.get("interpolate", False),
        required_secrets=_str_tuple(raw_stage.get("required_secrets", raw_stage.get("requiredSecrets"))),
        wait_seconds=float(raw_stage.get("wait_seconds", raw_stage.get("waitSeconds", 5))),
        programmer=_optional_str(raw_stage.get("programmer")) or default_programmer,
        firmware_id=_optional_str(raw_stage.get("firmware_id", raw_stage.get("firmwareId"))),
        firmware_version=str(raw_stage.get("firmware_version", raw_stage.get("firmwareVersion", "latest"))),
        path=_optional_str(raw_stage.get("path")),
        **erase_fields,
        verify=_bool(raw_stage.get("verify", True), "verify"),
        reset_after=_bool(raw_stage.get("reset_after", raw_stage.get("resetAfter", False)), "reset_after"),
        load_address=raw_stage.get("load_address", raw_stage.get("loadAddress")),
        protected_regions=_protected_regions(raw_stage.get("protected_regions", raw_stage.get("protectedRegions"))),
        efuse_burn=_bool(raw_stage.get("efuse_burn", raw_stage.get("efuseBurn", False)), "efuse_burn"),
        number_of_tests=_optional_int(raw_stage.get("number_of_tests", raw_stage.get("numberOfTests"))),
        test_timeout_seconds=float(
            raw_stage.get("test_timeout_seconds", raw_stage.get("testTimeoutSeconds", 60)),
        ),
        tests=_str_tuple(raw_stage.get("tests")),
        rtt_command=_str_tuple(raw_stage.get("rtt_command", raw_stage.get("rttCommand"))),
        rtt_channel=int(raw_stage.get("rtt_channel", raw_stage.get("rttChannel", 0))),
        rtt_telnet_port=int(raw_stage.get("rtt_telnet_port", raw_stage.get("rttTelnetPort", 19021))),
        reset_before_capture=bool(
            raw_stage.get("reset_before_capture", raw_stage.get("resetBeforeCapture", True)),
        ),
        board_pool=_optional_str(raw_stage.get("board_pool", raw_stage.get("boardPool"))),
        http=raw_stage.get("http"),
        constants=_str_tuple(raw_stage.get("constants")),
        variables=_str_tuple(raw_stage.get("variables")),
        record_version=_optional_str(raw_stage.get("record_version", raw_stage.get("recordVersion"))),
        provisioning_source=raw_stage.get("provisioning_source", raw_stage.get("provisioningSource", "infuse_api")),
        uicr=_uicr_tuple(raw_stage.get("uicr", raw_stage.get("uicr_writes", raw_stage.get("uicrWrites")))),
        hardware_id_address=raw_stage.get("hardware_id_address", raw_stage.get("hardwareIdAddress")),
        hardware_id_words=_optional_int(raw_stage.get("hardware_id_words", raw_stage.get("hardwareIdWords"))),
        locks=_lock_tuple(raw_stage.get("locks")),
        after=_dependency_tuple(raw_stage.get("after")),
        capture=raw_stage.get("capture", {}),
    )


def _dependency_tuple(value: Any) -> tuple[StageDependencySettings, ...]:
    if value is None or value == "":
        return ()
    if not isinstance(value, list):
        raise ConfigError("Config stage field 'after' must be a list")

    dependencies: list[StageDependencySettings] = []
    for index, raw_dependency in enumerate(value, start=1):
        if not isinstance(raw_dependency, dict):
            raise ConfigError(f"Config stage dependency {index} must be a mapping")
        lane = raw_dependency.get("lane")
        stage = raw_dependency.get("stage")
        if not isinstance(lane, str) or not lane.strip():
            raise ConfigError(f"Config stage dependency {index} requires a non-empty lane")
        if not isinstance(stage, str) or not stage.strip():
            raise ConfigError(f"Config stage dependency {index} requires a non-empty stage")
        dependencies.append(StageDependencySettings(
            lane=lane.strip(),
            stage=stage.strip(),
            outcome=str(raw_dependency.get("outcome", "passed")),
        ))
        if dependencies[-1].outcome not in {"passed", "failed", "aborted", "error"}:
            raise ConfigError(f"Config stage dependency {index} has an invalid outcome")
    return tuple(dependencies)


def _bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(f"Config stage field '{name}' must be true or false")


def _protected_regions(value: Any) -> tuple[ProtectedRegionSettings, ...]:
    if value is None or value == "":
        return ()
    if not isinstance(value, list):
        raise ConfigError("Config stage field 'protected_regions' must be a list")
    regions: list[ProtectedRegionSettings] = []
    for index, raw in enumerate(value, start=1):
        if not isinstance(raw, dict):
            raise ConfigError(f"Config protected region {index} must be a mapping")
        try:
            regions.append(ProtectedRegionSettings.model_validate(raw))
        except ValidationError as exc:
            details = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
                                for error in exc.errors(include_input=False, include_url=False))
            raise ConfigError(f"protected_regions[{index}]: {details}") from None
    return tuple(regions)


def _lock_tuple(value: Any) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    raw_locks = value if isinstance(value, list) else [value]
    locks = tuple(str(lock).strip() for lock in raw_locks)
    if any(not lock for lock in locks):
        raise ConfigError("Config stage locks must be non-empty strings")
    if len(set(locks)) != len(locks):
        raise ConfigError("Config stage locks must be unique")
    return locks


def _validate_stage_dependencies(
    plans: tuple[LanePlanSettings, ...],
    stage_names_by_lane: dict[str, set[str]],
) -> None:
    lane_names = stage_names_by_lane.keys()
    graph: dict[tuple[str, str], set[tuple[str, str]]] = {
        (plan.lane, stage.name): set() for plan in plans for stage in plan.stages
    }
    for plan in plans:
        for stage in plan.stages:
            for dependency in stage.after:
                if dependency.lane not in lane_names:
                    raise ConfigError(
                        f"Config stage '{stage.name}' references unknown dependency lane: {dependency.lane}",
                    )
                if dependency.stage not in stage_names_by_lane[dependency.lane]:
                    raise ConfigError(
                        f"Config stage '{stage.name}' references unknown dependency stage: "
                        f"{dependency.lane}.{dependency.stage}",
                    )
                graph[(plan.lane, stage.name)].add((dependency.lane, dependency.stage))

    # A lane is serial.  A same-lane dependency must point to an earlier stage;
    # otherwise that stage waits for work queued behind it and cannot complete.
    for plan in plans:
        stage_indexes = {stage.name: index for index, stage in enumerate(plan.stages)}
        for index, stage in enumerate(plan.stages):
            for dependency in stage.after:
                if dependency.lane == plan.lane and stage_indexes[dependency.stage] >= index:
                    raise ConfigError(
                        f"Config stage '{stage.name}' cannot depend on its own or a later stage "
                        f"'{dependency.stage}' in lane '{plan.lane}'",
                    )

    # The scheduler runs each lane serially, so every stage also depends on
    # the preceding stage in its lane. Include those implicit edges before
    # cycle detection to reject cross-lane deadlocks that explicit `after`
    # edges alone do not reveal.
    for plan in plans:
        for index in range(1, len(plan.stages)):
            graph[(plan.lane, plan.stages[index].name)].add(
                (plan.lane, plan.stages[index - 1].name),
            )

    visiting: set[tuple[str, str]] = set()
    visited: set[tuple[str, str]] = set()
    def visit(node: tuple[str, str]) -> None:
        if node in visiting:
            raise ConfigError("Config stage dependencies must not contain a cycle")
        if node in visited:
            return
        visiting.add(node)
        for target in graph[node]:
            visit(target)
        visiting.remove(node)
        visited.add(node)
    for node in graph:
        visit(node)


def _parse_yaml_text(text: str, path: Path) -> dict[str, Any]:
    expanded_text = _expand_env(text, path)
    try:
        parsed = yaml.safe_load(expanded_text)
    except yaml.YAMLError as exc:
        # PyYAML's error text includes the source line. Environment expansion
        # may have inserted a credential there, so report only its location.
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ConfigError(f"{path}: could not parse YAML{location}") from None

    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ConfigError(f"{path}: top-level YAML must be a mapping")
    return parsed


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"{path}:{line_no}: expected KEY=value")

        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            raise ConfigError(f"{path}:{line_no}: empty environment variable name")

        os.environ.setdefault(key, _strip_quotes(value.strip()))


def _expand_env(value: str, path: Path) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group("name")
        default = match.group("default")
        env_value = os.getenv(name)
        if env_value is not None:
            return env_value
        if default is not None:
            return default
        raise ConfigError(f"{path}: missing required environment variable {name}")

    return _ENV_PATTERN.sub(replace, value)


def _strip_quotes(value: str) -> str:
    if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
        return value[1:-1]
    return value


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"Config section '{name}' must be a mapping")
    return value


def _optional_mapping(value: Any, name: str = "Optional config section") -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"Config section '{name}' must be a mapping")
    return value


def _env_or_config(env_name: str, values: dict[str, Any], key: str, default: Any = None) -> str:
    value = os.getenv(env_name)
    if value is not None:
        return value
    configured = values.get(key, default)
    return "" if configured is None else str(configured)


def _required(values: dict[str, Any], key: str) -> Any:
    value = values.get(key)
    if value is None or value == "":
        raise ConfigError(f"Config value 'station.{key}' is required")
    return value


def _optional_str(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _str_tuple(value: Any) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, list):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return (str(value).strip(),)


def _uicr_tuple(value: Any) -> tuple[UicrWriteSettings, ...]:
    if value is None or value == "":
        return ()
    if not isinstance(value, list):
        raise ConfigError("Config stage field 'uicr' must be a list")

    writes: list[UicrWriteSettings] = []
    for index, raw_write in enumerate(value, start=1):
        if not isinstance(raw_write, dict):
            raise ConfigError(f"Config UICR write {index} must be a mapping")
        writes.append(UicrWriteSettings(
            name=str(raw_write.get("name", "")).strip(),
            address=raw_write.get("address"),
            value=raw_write.get("value"),
            source=str(raw_write.get("source", "auto")),
            width_bits=_uicr_width_bits(raw_write),
            byte_order=_uicr_byte_order(raw_write),
        ))
    return tuple(writes)


def _uicr_width_bits(raw_write: dict[str, Any]) -> int:
    byte_count = raw_write.get("bytes")
    if byte_count is not None:
        return int(byte_count) * 8
    return int(raw_write.get("width_bits", raw_write.get("widthBits", 32)))


def _uicr_byte_order(raw_write: dict[str, Any]) -> str:
    value = raw_write.get(
        "byte_order",
        raw_write.get("byteOrder", raw_write.get("endian", raw_write.get("endin", "little"))),
    )
    normalized = str(value).strip().lower()
    aliases = {
        "lsb": "little",
        "least": "little",
        "little": "little",
        "little_endian": "little",
        "little-endian": "little",
        "msb": "big",
        "most": "big",
        "big": "big",
        "big_endian": "big",
        "big-endian": "big",
    }
    return aliases.get(normalized, normalized)
