"""Plain-language ICP → DiscoveryProfileSpec via Gemini structured output (CLAUDE.md rule 2:
the LLM composes, code validates and executes)."""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from app.adapters.llm.base import LLMClient, LLMError, estimate_tokens
from app.profile.spec import DiscoveryProfileSpec, Extractor, Feature
from app.services.usage_meter import UsageMeter

PROMPT_NAME = "icp_planner_v1"


class PlannerError(RuntimeError):
    pass


def build_prompt(
    company_profile: dict[str, Any],
    icp_text: str,
    signals_text: str,
    languages: list[str],
    region: str,
    customer_hint: str | None = None,
) -> str:
    return (
        "You turn a B2B seller's plain-language description of their ideal customers into search rules "
        "for Google Places (New) Text Search and a transparent scoring rubric.\n"
        "Rules:\n"
        "- segments: 1-6 kinds of businesses to look for. Each has 1-3 short text_query strings exactly as a "
        f"person would type into Google Maps in region {region} (English; no locations, the area is added "
        "separately). included_type is optional: set it only if you are sure it is a valid Google Places "
        "(New) Table A type, otherwise null.\n"
        f"- signals: 2-8 scoring signals. extractor must be one of {[e.value for e in Extractor]}; feature one of "
        f"{[f.value for f in Feature]}. numeric_threshold → rating/review_count with gte or lte. "
        "field_equals/field_in → values (for types/primary_type use Google Places type names). keyword_present → "
        "keywords matched against name/types. field_present → website/phone. weight 1-100 by importance.\n"
        "- disqualifiers: always include business_status in [CLOSED_PERMANENTLY, CLOSED_TEMPORARILY]; add others "
        "only if the seller excludes something explicitly.\n"
        f"- pitch.languages: {languages}. pitch.guidance: one or two sentences on angle and tone for reps.\n"
        "- Ids are short snake_case. Do not invent facts about the seller.\n\n"
        f"Seller profile: {json.dumps(company_profile, ensure_ascii=False)}\n"
        f"Ideal customers (seller's words): {icp_text}\n"
        f"What makes a lead high priority (seller's words): {signals_text or '(not given)'}\n"
        + (f"Evidence from the seller's existing customers: {customer_hint}\n" if customer_hint else "")
    )


async def compile_icp(
    client: LLMClient,
    meter: UsageMeter,
    *,
    company_profile: dict[str, Any],
    icp_text: str,
    signals_text: str,
    languages: list[str],
    region: str,
) -> tuple[DiscoveryProfileSpec, dict[str, Any]]:
    prompt = build_prompt(company_profile, icp_text, signals_text, languages, region)
    await meter.reserve("gemini", "flash_input_token", estimate_tokens(prompt))
    await meter.reserve("gemini", "flash_output_token", 3000)
    try:
        result = await client.generate(PROMPT_NAME, prompt, DiscoveryProfileSpec, max_output_tokens=3000)
    except LLMError as exc:
        raise PlannerError(str(exc)) from exc
    except ValidationError as exc:  # schema-valid JSON that fails our own validators
        raise PlannerError(f"the generated rules failed validation: {exc.errors()[:3]}") from exc
    meta = {
        "model": result.model,
        "prompt": PROMPT_NAME,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
    }
    return result.value, meta
