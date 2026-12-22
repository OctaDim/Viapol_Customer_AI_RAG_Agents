"""OpenAI-compatible calls with a single deadline across the whole response."""
import asyncio
import json
import os
from contextlib import aclosing
from functools import lru_cache
from time import monotonic

from httpx import AsyncClient, NetworkError, TimeoutException
from langsmith import tracing_context
from pydantic import TypeAdapter, ValidationError

from . import turn_limits
from .admin_settings import Generation

TEXT = TypeAdapter(str)


def connection_for(role):
    connection = "primary" if role == "controller" else role
    return connection, f"VIAPOL_LLM_{connection.upper()}_KEY"


def configured(settings, role):
    connection, key = connection_for(role)
    return bool(settings["models"][role]["name"] and settings["models"][connection]["url"] and os.environ.get(key))


def deadline(settings, role, started):
    limits = settings["timeouts"]
    name = "privacy_controller" if role == "controller" else role
    key = f"llm_{name}_seconds"
    end = started + min(turn_limits.CEILINGS[key], limits[key])
    budget = turn_limits.active.get()
    if budget:
        # The start time fixes the phase even if setup crosses its boundary.
        boundary = budget.finish_at if started < budget.finish_at or turn_limits.optional.get() else budget.save_at
        if role == "primary" and budget.remaining_models and configured(settings, "fallback"):
            boundary -= min(limits["llm_fallback_seconds"], max(0.0, boundary - started) / 2)
        end = min(end, boundary)
    return end


def generation_options(settings, task, role):
    options = Generation.model_validate(settings["generation"])
    limit = getattr(options, f"{task}_max_tokens")
    connection, _ = connection_for(role)
    override = task == "semantic" and options.semantic_effort != "model"
    if settings["models"][connection]["url"].rstrip("/") == "https://api.openai.com/v1":
        effort = options.semantic_effort if override else getattr(options, f"openai_{role}_effort")
        return {"max_completion_tokens": limit, "reasoning_effort": effort}
    body = {"max_tokens": limit}
    if task in {"intent", "controller"}:
        body["reasoning"] = {"effort": "none"}
    elif override:
        body["reasoning"] = {"effort": options.semantic_effort}
    return body


@lru_cache(maxsize=16)
def output_schema(instruction):
    from . import (
        assessment,
        catalog_workflow,
        clarifications,
        knowledge,
        telegram_intent,
        wish_review,
    )

    return {
        telegram_intent.INSTRUCTION: telegram_intent.Interpretation,
        clarifications.INSTRUCTION: clarifications.Proposal,
        wish_review.REVIEW: wish_review.Review,
        assessment.MATCH: assessment.Assessment,
        assessment.EXPLAIN: assessment.Answers,
        assessment.CHECK_QUESTION: assessment.Verdict,
        assessment.VERIFY: assessment.Verdict,
        catalog_workflow.TICKET_INSTRUCTION: catalog_workflow.TicketAssessment,
        knowledge.REVIEW: knowledge.Supplement,
    }.get(instruction)


def output_format(instruction):
    schema = output_schema(instruction)
    if not schema:
        return {}
    return {"response_format": {"type": "json_schema", "json_schema": {
        "name": schema.__name__, "schema": schema.model_json_schema(mode="validation"),
    }}}


async def generate(factory, settings, role, task, instruction, content, end, report=None):
    connection, key = connection_for(role)
    messages = [("system", TEXT.validate_python(instruction, strict=True)),
                ("user", TEXT.validate_python(content, strict=True))]
    duration = end - monotonic()
    if duration <= 0:
        raise TimeoutError
    with tracing_context(enabled=False):
        async with asyncio.timeout(duration), AsyncClient(timeout=duration) as http:
            client = factory(
                model=settings["models"][role]["name"], base_url=settings["models"][connection]["url"],
                api_key=os.environ[key], http_async_client=http,
                timeout=duration, max_retries=0, extra_body=generation_options(settings, task, role) | output_format(instruction),
            )
            if monotonic() >= end:
                raise TimeoutError
            if report is None:
                result = await client.ainvoke(messages)
                return TEXT.validate_python(result.content, strict=True).strip()
            text = ""
            async with aclosing(client.astream(messages)) as chunks:
                async for chunk in chunks:
                    part = TEXT.validate_python(chunk.content, strict=True)
                    text = (text + part).lstrip()
                    if monotonic() >= end:
                        raise TimeoutError
                    if not content.startswith(text):
                        return ""
                    if part and text and not report(text):
                        return ""
            return text


def failure(error):
    # Only return fixed labels. Provider errors can embed both request and reply.
    # LangChain wraps the SDK error, which in turn wraps the HTTP timeout.
    while error is not None:
        if isinstance(error, TimeoutError | TimeoutException):
            return "timeout"
        if isinstance(error, NetworkError | ConnectionError):
            return "network_error"
        status = getattr(error, "status_code", None)
        if status == 429:
            return "rate_limit"
        if status == 408:
            return "timeout"
        if isinstance(status, int):
            return "provider_unavailable" if 500 <= status < 600 else "provider_rejected"
        if isinstance(error, json.JSONDecodeError):
            return "invalid_json"
        if isinstance(error, ValidationError):
            return "schema_rejected"
        error = error.__cause__
    return "invalid_output"
