"""Typed structures crossing the MCP and catalog boundaries."""

from datetime import date, datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def checked_at(value: str) -> str:
    if datetime.fromisoformat(value).utcoffset() is None:
        raise ValueError("Expected time zone")
    return value


def departure_date(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("Expected ISO calendar date")
    return value


CheckedAt = Annotated[str, AfterValidator(checked_at)]
DepartureDate = Annotated[str, AfterValidator(departure_date)]
ReadTimeout = Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]


class MCPModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StructuredResult[T: MCPModel](MCPModel):
    structured_content: T


Clock = Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]


class TripFacts(MCPModel):
    duration_minutes: int | None = Field(default=None, gt=0)
    duration_days: int | None = Field(default=None, gt=0)
    departure_city: str | None = None
    end_city: str | None = None
    end_time: Clock | None = None


class Departure(TripFacts):
    program_id: str | None = None
    key: str
    title: str
    url: str
    start_time: str
    date: DepartureDate
    seats: str
    price: str
    price_basis: str
    route: str
    photo: str


class ScheduleResult(MCPModel):
    source: str
    checked_at: CheckedAt
    complete: bool
    rows: Annotated[list[Departure], Field(min_length=1)]


class Program(TripFacts):
    start_time: Clock | None = None
    title: str
    included: list[str]
    description: list[str]


class ProgramResult(MCPModel):
    source: str
    checked_at: CheckedAt
    data: Program
