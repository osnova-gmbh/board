"""Typed deferred conditions with wire-compatible dictionaries at the storage boundary."""
from __future__ import annotations

import datetime as dt
import json
import re
import shlex
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationInfo, field_validator, model_validator


class WireModel(BaseModel):
    # Old clients may send annotations (and persisted conditions have scheduler metadata).
    model_config = ConfigDict(strict=True, populate_by_name=True, extra="ignore")


class OutcomeResult(WireModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: str | None = None
    label: str | None = None
    pr: str | None = None
    verdict: str | None = None
    artifacts: list[str] = Field(default_factory=list)
    data: dict[str, Any] = Field(default_factory=dict)


class ThreadOutcome(OutcomeResult):
    """The structured result of a thread's latest report."""


class OutcomeSpec(WireModel):
    kind: str | None = None
    label: str | None = None
    pr: str | None = None
    verdict: str | None = None
    artifacts: list[str] | None = None
    data: dict[str, Any] | None = None
    all_of: list[OutcomeSpec] | None = None
    any_of: list[OutcomeSpec] | None = None
    not_: OutcomeSpec | None = Field(default=None, alias="not")

    model_config = ConfigDict(strict=True, extra="forbid", populate_by_name=True)

    @model_validator(mode="after")
    def nonempty(self) -> OutcomeSpec:
        if not self.model_fields_set or any(getattr(self, k) == [] for k in ("all_of", "any_of") if k in self.model_fields_set):
            raise ValueError("an outcome predicate must contain a field or a non-empty composition")
        if any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError("outcome predicates cannot match null")
        return self

    def matches(self, result: OutcomeResult) -> bool:
        for name in ("kind", "label", "pr", "verdict", "artifacts", "data"):
            want = getattr(self, name)
            actual = getattr(result, name)
            if want is not None:
                if name == "data":
                    if any(k not in actual or actual[k] != v for k, v in want.items()):
                        return False
                elif actual != want:
                    return False
        return (self.all_of is None or all(x.matches(result) for x in self.all_of)) and \
            (self.any_of is None or any(x.matches(result) for x in self.any_of)) and \
            (self.not_ is None or not self.not_.matches(result))


def parse_outcome(report: str) -> ThreadOutcome | None:
    """Last OUTCOME line wins; malformed output never becomes a successful branch."""
    lines = re.findall(r"(?im)^\s*OUTCOME:\s*([^\n]*)", report)
    if not lines:
        return None
    raw = lines[-1].strip()
    try:
        if raw.startswith("{"):
            value = json.loads(raw)
        else:
            value = {}
            for token in shlex.split(raw):
                key, sep, val = token.partition("=")
                if not sep:
                    if len(shlex.split(raw)) == 1:
                        value["label"] = key
                        break
                    return None
                value[key] = json.loads(val) if val.startswith(("[", "{")) else val
        result = ThreadOutcome.model_validate(value)
        return result if result.model_fields_set else None
    except (ValueError, TypeError):
        return None


def timezone_info(tz: str) -> dt.tzinfo:
    if tz == "Z":
        return dt.UTC
    if re.fullmatch(r"[+-](?:[01]\d|2[0-3]):[0-5]\d", tz):
        sign = -1 if tz[0] == "-" else 1
        return dt.timezone(sign * dt.timedelta(hours=int(tz[1:3]), minutes=int(tz[4:])))
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown IANA timezone: {tz}") from exc


def utc_at(value: str, tz: str | None = None) -> str:
    zone = timezone_info(tz) if tz else None
    date = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if date.tzinfo is None:
        if zone:
            date = date.replace(tzinfo=zone)
            # Reject nonexistent spring-forward wall times; fall-back uses fold=0.
            if date.astimezone(dt.UTC).astimezone(zone).replace(tzinfo=None) != date.replace(tzinfo=None):
                raise ValueError("time does not exist in this timezone (DST transition)")
        else:
            date = date.astimezone()
    return date.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ThreadCondition(WireModel):
    condition_type: Literal["thread"] = Field(default="thread", exclude=True)
    thread: str = Field(pattern=r"^T\d+$")
    is_: Literal["done", "goal_reached", "answered"] = Field(default="done", alias="is")
    outcome: OutcomeSpec | None = None

    @field_validator("thread", mode="before")
    @classmethod
    def ref(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("is_", mode="before")
    @classmethod
    def state(cls, value: Any) -> Any:
        # Legacy JSON clients use false-like values to request the default state.
        value = value or "done"
        return value.strip().lower().replace(" ", "_") if isinstance(value, str) else value

    @field_validator("outcome", mode="before")
    @classmethod
    def label(cls, value: Any) -> Any:
        return {"label": value} if isinstance(value, str) else value


class PrCondition(WireModel):
    condition_type: Literal["pr"] = Field(default="pr", exclude=True)
    pr: str = Field(pattern=r"^[\w.-]+/[\w.-]+#\d+$")
    is_: Literal["merged", "green", "closed", "failed"] = Field(default="merged", alias="is")

    @field_validator("pr", "is_", mode="before")
    @classmethod
    def clean(cls, value: Any, info: ValidationInfo) -> Any:
        if info.field_name == "is_":
            value = value or "merged"
            return value.strip().lower() if isinstance(value, str) else value
        return value.strip() if isinstance(value, str) else value


class RunCondition(WireModel):
    condition_type: Literal["run"] = Field(default="run", exclude=True)
    run: str

    @field_validator("run")
    @classmethod
    def canonical(cls, value: str) -> str:
        match = re.fullmatch(r"(?:https://github\.com/)?([\w.-]+/[\w.-]+)/(?:actions/runs/)?(\d+)(?:/.*)?", value.strip())
        if not match:
            raise ValueError("a run condition is owner/repo/<run id> or its GitHub URL")
        return f"{match[1]}/{match[2]}"


class TimeCondition(WireModel):
    condition_type: Literal["at"] = Field(default="at", exclude=True)
    at: str
    tz: str | None = None

    @field_validator("at", mode="before")
    @classmethod
    def legacy_numeric(cls, value: Any) -> Any:
        # The previous parser stringified JSON numbers before parsing ISO dates (not epoch timestamps).
        return str(value) if isinstance(value, (int, float)) else value

    @model_validator(mode="after")
    def canonical(self, info: ValidationInfo) -> TimeCondition:
        original = dt.datetime.fromisoformat(self.at.strip().replace("Z", "+00:00"))
        offset = original.strftime("%z")
        display = "Z" if self.at.strip().endswith("Z") else (offset[:3] + ":" + offset[3:]) if offset else None
        zone = self.tz or display or (info.context or {}).get("timezone")
        self.at = utc_at(self.at, zone)
        self.tz = zone
        return self


class UserMessageCondition(WireModel):
    condition_type: Literal["user_message"] = Field(default="user_message", exclude=True)
    user_message: str = Field(pattern=r"^(T\d+|ORCH)$")
    contains: str = ""

    @field_validator("user_message", mode="before")
    @classmethod
    def ref(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("contains", mode="before")
    @classmethod
    def words(cls, value: Any) -> str:
        return " ".join(str(value or "").split())[:200]


def tag_condition(value: Any) -> Any:
    """Infer an internal discriminator without adding it to the public/stored JSON."""
    if isinstance(value, BaseModel):
        return value
    if not isinstance(value, dict):
        raise ValueError("each condition is an object")
    keys = [k for k in ("thread", "pr", "run", "at", "user_message") if value.get(k) not in (None, "")]
    if len(keys) != 1:
        raise ValueError('each condition names exactly one of "thread", "pr", "run", "at", "user_message"')
    return {**value, "condition_type": keys[0]}


Condition = Annotated[
    ThreadCondition | PrCondition | RunCondition | TimeCondition | UserMessageCondition,
    Field(discriminator="condition_type")]
CONDITION: TypeAdapter[Condition] = TypeAdapter(Condition)


def parse_condition(value: Any, *, timezone: str | None = None) -> Condition:
    # Normalize before invoking the tagged adapter: Pydantic 2.0/2.1 otherwise applies
    # the discriminator before a union-level BeforeValidator and rejects the legacy wire shape.
    return CONDITION.validate_python(tag_condition(value), context={"timezone": timezone})


def condition_dict(condition: Any) -> dict[str, Any]:
    out: dict[str, Any] = condition.model_dump(by_alias=True, exclude_none=True)
    if isinstance(condition, PrCondition) and condition.is_ == "merged":
        out.pop("is", None)
    if isinstance(condition, UserMessageCondition) and not condition.contains:
        out.pop("contains", None)
    return out


class PrInfo(WireModel):
    state: Literal["MERGED", "CLOSED", "OPEN"]
    checks: Literal["green", "failed", "pending"]
    nochecks: bool = False            # gh reported no check at all on the pull request (not even a pending one)


class RunInfo(WireModel):
    status: str
    conclusion: str = ""
