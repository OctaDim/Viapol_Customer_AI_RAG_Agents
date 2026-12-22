"""Only fixed stage names and outcomes may cross the diagnostics boundary."""
import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import Literal

from pydantic import ConfigDict, Field

from .models import MCPModel

_log = logging.getLogger("viapol.timing")
_log.setLevel(logging.INFO)
if not _log.hasHandlers():
    _log.addHandler(logging.StreamHandler())
    _log.propagate = False

Stage = Literal[
    "privacy_startup", "context_startup", "dialogue_turn", "local_privacy", "privacy_batch",
    "list_tools", "read_case_context", "update_case_context", "read_catalog", "read_program",
    "read_comparison", "read_facts", "search_knowledge", "refresh_programs", "probe_knowledge",
    "recheck_departure", "handoff_case", "schedule_download", "schedule_parse", "schedule_validation",
    "schedule_mcp", "catalog_reads", "catalog_snapshot", "program_download", "program_parse",
]


class Timing(MCPModel):
    model_config = ConfigDict(validate_assignment=True)

    time: datetime
    stage: Stage
    model: Literal[""] = ""
    duration_seconds: float = Field(ge=0, allow_inf_nan=False)
    result: Literal["success", "failed", "refused", "partial", "unavailable"] = "success"


@contextmanager
def measure(stage: str):
    started = monotonic()
    event = Timing.model_validate({"time": datetime.now(UTC), "stage": stage, "duration_seconds": 0.0})
    try:
        yield event
    except BaseException:
        event.result = "failed"
        raise
    finally:
        event.time = datetime.now(UTC)
        event.duration_seconds = monotonic() - started
        _log.info(event.model_dump_json())
