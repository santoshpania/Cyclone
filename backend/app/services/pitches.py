"""Short visit pitches per lead, per language — only for leads in a plan (lazy), grounded only in
stored evidence: the seller's profile and the signals that matched for this lead."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import text

from app.adapters.llm import get_llm_client
from app.adapters.llm.base import LLMClient, LLMError, estimate_tokens
from app.db.session import tenant_session
from app.services.usage_meter import BudgetExceeded, UsageMeter

PROMPT_NAME = "visit_pitch_v1"
MAX_PITCH_ACCOUNTS = 150
CONCURRENCY = 5


class PitchText(BaseModel):
    language: str
    body: str = Field(max_length=900)


class PitchBundle(BaseModel):
    pitches: list[PitchText]


def build_prompt(
    company: dict[str, Any], guidance: str, account: dict[str, Any], evidence: list[str], languages: list[str]
) -> str:
    return (
        "Write a short opening pitch (3-4 sentences) a field sales rep can say when visiting this business.\n"
        "Use ONLY the facts given below. Do not invent numbers, names, awards or claims. If evidence is thin, "
        "keep it general and ask a question instead.\n"
        f"Write one pitch per language in {languages} (Arabic in Modern Standard Arabic).\n"
        f"Seller: {json.dumps(company, ensure_ascii=False)}\n"
        f"Seller guidance: {guidance or '(none)'}\n"
        f"Business: {json.dumps(account, ensure_ascii=False)}\n"
        f"Why it was prioritised: {evidence or ['matches the target customer profile']}\n"
    )


async def _one(
    client: LLMClient,
    workspace_id: UUID,
    plan_profile: UUID,
    company: dict[str, Any],
    guidance: str,
    languages: list[str],
    acc: Any,
) -> int:
    signals = (acc.score_breakdown or {}).get("signals", {})
    matched = [k for k, v in signals.items() if v.get("result") is True]
    evidence = [signals[k]["label"] for k in matched]
    account = {"name": acc.display_name, "area": acc.address, "website": acc.website_domain}
    prompt = build_prompt(company, guidance, account, evidence, languages)
    async with tenant_session(workspace_id) as s:
        meter = UsageMeter(s, workspace_id)
        await meter.reserve("gemini", "flash_input_token", estimate_tokens(prompt))
        await meter.reserve("gemini", "flash_output_token", 800)
    result = await client.generate(PROMPT_NAME, prompt, PitchBundle, max_output_tokens=800)
    n = 0
    async with tenant_session(workspace_id) as s:
        for p in result.value.pitches:
            if p.language not in languages or not p.body.strip():
                continue
            await s.execute(
                text("""
                INSERT INTO account_pitches (workspace_id, account_id, profile_id, language, channel, body,
                                             cited_signal_ids, model)
                VALUES (:w, :a, :p, :lang, 'visit', :b, :cited, :m)
                ON CONFLICT (account_id, profile_id, language, channel) DO UPDATE SET body = EXCLUDED.body,
                  cited_signal_ids = EXCLUDED.cited_signal_ids, model = EXCLUDED.model, created_at = now()
            """),
                {
                    "w": workspace_id,
                    "a": acc.id,
                    "p": plan_profile,
                    "lang": p.language,
                    "b": p.body.strip(),
                    "cited": matched,
                    "m": result.model,
                },
            )
            n += 1
    return n


async def generate_for_plan(workspace_id: UUID, plan_id: UUID) -> dict[str, Any]:
    client = get_llm_client()
    if client is None:
        return {"skipped": "no LLM configured"}
    async with tenant_session(workspace_id) as s:
        plan = (
            await s.execute(
                text("""
            SELECT c.profile_id, w.company_profile, w.languages, p.compiled
            FROM coverage_plans c JOIN workspaces w ON w.id = c.workspace_id
            JOIN discovery_profiles p ON p.id = c.profile_id WHERE c.id = :id
        """),
                {"id": plan_id},
            )
        ).one()
        accounts = (
            await s.execute(
                text("""
            SELECT DISTINCT a.id, a.display_name, a.address, a.website_domain::text AS website_domain,
                   a.score_breakdown
            FROM route_stops rs JOIN route_days d ON d.id = rs.route_day_id JOIN accounts a ON a.id = rs.account_id
            WHERE d.plan_id = :id AND NOT EXISTS (
              SELECT 1 FROM account_pitches ap WHERE ap.account_id = a.id AND ap.profile_id = :pid)
            LIMIT :lim
        """),
                {"id": plan_id, "pid": plan.profile_id, "lim": MAX_PITCH_ACCOUNTS},
            )
        ).all()
    pitch_cfg = (plan.compiled or {}).get("pitch", {})
    languages = [
        lang for lang in (pitch_cfg.get("languages") or plan.languages) if lang in plan.languages
    ] or ["en"]
    sem = asyncio.Semaphore(CONCURRENCY)
    stats = {"accounts": len(accounts), "written": 0, "failed": 0, "stopped_by_budget": False}

    async def guarded(acc: Any) -> None:
        async with sem:
            try:
                stats["written"] += await _one(
                    client,
                    workspace_id,
                    plan.profile_id,
                    plan.company_profile,
                    str(pitch_cfg.get("guidance", "")),
                    languages,
                    acc,
                )
            except BudgetExceeded:
                stats["stopped_by_budget"] = True
            except LLMError:
                stats["failed"] += 1

    await asyncio.gather(*(guarded(a) for a in accounts))
    return stats
