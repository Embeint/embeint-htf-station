"""Strict, plain-text operator configuration. Never interpolate these fields."""
from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, Field, StrictBool, StrictInt, field_validator, model_validator


class OperatorChoice(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)
    label: str = Field(min_length=1, max_length=128)
    outcome: Literal["passed", "failed", "aborted"]


class OperatorPromptSettings(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=128)
    title: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=4096)
    retry_message: str | None = Field(default=None, min_length=1, max_length=1024)
    choices: tuple[OperatorChoice, ...] = Field(min_length=2, max_length=4)
    cancel_outcome: Literal["aborted"] = "aborted"
    response_timeout_seconds: StrictInt | None = Field(default=None, ge=1, le=86400)

    @model_validator(mode="after")
    def validate_prompt(self) -> Self:
        if len({c.id for c in self.choices}) != len(self.choices):
            raise ValueError("choice IDs must be unique")
        if "${" in self.model_dump_json():
            raise ValueError("operator fields cannot contain interpolation")
        return self


class OperatorSettings(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    transport: Literal["web", "desktop"]
    response_timeout_seconds: StrictInt | None = Field(default=None, ge=1, le=86400)


class ValidationPolicy(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    completion_count: Literal["exact"]
    manual_pass_substitution: tuple[Literal["LED"], ...] = ()
    corrupted_output_fallback: Literal["reject", "exact_summary"] = "reject"
    required_modem_identifiers: StrictBool = False

    @field_validator("manual_pass_substitution")
    @classmethod
    def unique_manual(cls, value: tuple[Literal["LED"], ...]) -> tuple[Literal["LED"], ...]:
        if len(value) > 1:
            raise ValueError("only one LED substitution is permitted")
        return value


class CompletionField(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    label: str = Field(min_length=1, max_length=128)
    source: Literal["run.dut_id", "confirmed.infuse_id"]


class CompletionSettings(BaseModel):
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    title: str = Field(min_length=1, max_length=128)
    fields: tuple[CompletionField, ...] = Field(min_length=1, max_length=8)


class OperatorRuntimeSettings(BaseModel):
    """Only these new top-level keys are read here; legacy runtime keys stay separate."""
    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    runtime_schema: Literal[1, 2] = 1
    required_capabilities: tuple[str, ...] = Field(default=(), max_length=32)
    operator: OperatorSettings | None = None
    failure_policy: Literal["stop", "continue"] = "continue"
    completion: CompletionSettings | None = None

    @model_validator(mode="after")
    def required_web_fields(self) -> Self:
        if self.completion and (self.operator is None or self.operator.transport != "web"):
            raise ValueError("completion requires explicit web transport")
        if len(set(self.required_capabilities)) != len(self.required_capabilities):
            raise ValueError("duplicate required capabilities")
        if self.operator and self.operator.transport == "web" and (
            self.runtime_schema != 2 or "operator-prompts-v1" not in self.required_capabilities or self.failure_policy != "stop"
        ):
            raise ValueError("web prompts require schema 2, operator-prompts-v1 and stop policy")
        return self


def parse_operator_runtime(data: dict) -> OperatorRuntimeSettings:
    return OperatorRuntimeSettings.model_validate({k: data[k] for k in OperatorRuntimeSettings.model_fields if k in data})
