"""Local stand-ins for the enrichment, LLM, CRM and Slack APIs used by the n8n workflows."""

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

DB_PATH = os.getenv("STATE_DB_PATH", "state.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    company TEXT NOT NULL,
    message TEXT NOT NULL,
    domain TEXT,
    employees INTEGER,
    industry TEXT,
    funding_stage TEXT,
    score INTEGER NOT NULL,
    tier TEXT NOT NULL,
    reason TEXT,
    scoring_status TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slack_messages (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL,
    payload TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS enrich_attempts (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL,
    attempted_at TEXT NOT NULL
);
"""

COMPANY_PROFILES = {
    "northwind.example": {"employees": 420, "industry": "Logistics", "funding_stage": "Series C"},
    "acme.io": {"employees": 85, "industry": "Developer Tools", "funding_stage": "Series A"},
}
DEFAULT_PROFILE = {"employees": 8, "industry": "Unknown", "funding_stage": "Bootstrapped"}

HOT_EMPLOYEE_THRESHOLD = 50
HOT_KEYWORDS = ("budget", "urgent", "enterprise")

Channel = Literal["hot-leads", "ops-alerts"]


class EnrichRequest(BaseModel):
    email: str
    company: str


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    model: str
    messages: list[ChatMessage]


class LeadUpsert(BaseModel):
    email: str
    name: str
    company: str
    message: str
    domain: str | None = None
    employees: int | None = None
    industry: str | None = None
    funding_stage: str | None = None
    score: int
    tier: Literal["hot", "warm", "cold"]
    reason: str | None = None
    scoring_status: Literal["ok", "fallback"] = "ok"


@contextmanager
def database() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def serialize_lead(row: sqlite3.Row) -> dict[str, Any]:
    lead = dict(row)
    return {"crm_id": f"CRM-{lead.pop('id'):05d}", **lead}


@asynccontextmanager
async def lifespan(_: FastAPI):
    with database() as db:
        db.executescript(SCHEMA)
    yield


app = FastAPI(title="Lead Enricher Mock Services", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/reset")
def reset() -> dict[str, str]:
    with database() as db:
        for table in ("leads", "slack_messages", "enrich_attempts"):
            db.execute(f"DELETE FROM {table}")
    return {"status": "reset"}


@app.post("/enrich")
def enrich(
    request: EnrichRequest,
    x_simulate_failure: str | None = Header(default=None),
) -> dict[str, Any]:
    with database() as db:
        db.execute(
            "INSERT INTO enrich_attempts (email, attempted_at) VALUES (?, ?)",
            (request.email, utc_now()),
        )

    if request.email.startswith("fail@") or (x_simulate_failure or "").lower() == "true":
        raise HTTPException(status_code=500, detail="Simulated enrichment provider outage")

    domain = request.email.rpartition("@")[2]
    return {"domain": domain, **COMPANY_PROFILES.get(domain, DEFAULT_PROFILE)}


@app.get("/metrics/enrich-attempts")
def enrich_attempts() -> dict[str, int]:
    with database() as db:
        (attempts,) = db.execute("SELECT COUNT(*) FROM enrich_attempts").fetchone()
    return {"attempts": attempts}


def score_lead(lead: dict[str, Any]) -> dict[str, Any]:
    company = lead.get("company") or "Unknown company"
    employees = lead.get("employees") or 0
    message = (lead.get("message") or "").lower()
    keywords = [keyword for keyword in HOT_KEYWORDS if keyword in message]

    if employees >= HOT_EMPLOYEE_THRESHOLD or keywords:
        signals = [f"{employees} employees"]
        if keywords:
            signals.append(f"message mentions {', '.join(keywords)}")
        return {
            "score": 9,
            "tier": "hot",
            "reason": f"Strong buying signals: {'; '.join(signals)}.",
            "slack_summary": (
                f"{company} ({employees} employees) shows strong buying intent. "
                "Reach out within the hour."
            ),
        }

    return {
        "score": 5,
        "tier": "warm",
        "reason": f"Small team ({employees} employees) with no stated budget or timeline.",
        "slack_summary": f"{company} made a general enquiry. Add to the nurture sequence.",
    }


@app.post("/v1/chat/completions")
def chat_completions(request: ChatCompletionRequest) -> dict[str, Any]:
    prompt = next((m.content for m in reversed(request.messages) if m.role == "user"), None)
    try:
        lead = json.loads(prompt or "")
    except json.JSONDecodeError:
        lead = None
    if not isinstance(lead, dict):
        raise HTTPException(status_code=400, detail="Last user message must be a JSON object")

    return {
        "id": f"chatcmpl-{uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": request.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(score_lead(lead))},
                "finish_reason": "stop",
            }
        ],
    }


@app.post("/crm/upsert")
def crm_upsert(lead: LeadUpsert) -> dict[str, Any]:
    # The email is stored exactly as received: normalization belongs to the workflow,
    # and doing it here as well would hide a regression there.
    now = utc_now()
    values = {**lead.model_dump(), "created_at": now, "updated_at": now}
    columns = ", ".join(values)
    placeholders = ", ".join(f":{column}" for column in values)
    updates = ", ".join(
        f"{column} = excluded.{column}"
        for column in values
        if column not in ("email", "created_at")
    )

    with database() as db:
        row = db.execute(
            f"INSERT INTO leads ({columns}) VALUES ({placeholders}) "
            f"ON CONFLICT(email) DO UPDATE SET {updates}, revision = revision + 1 "
            "RETURNING *",
            values,
        ).fetchone()

    stored = serialize_lead(row)
    return {
        "crm_id": stored["crm_id"],
        "action": "created" if stored["revision"] == 1 else "updated",
        "lead": stored,
    }


@app.get("/crm/leads")
def crm_leads() -> list[dict[str, Any]]:
    with database() as db:
        rows = db.execute("SELECT * FROM leads ORDER BY id").fetchall()
    return [serialize_lead(row) for row in rows]


@app.post("/slack/{channel}", response_class=PlainTextResponse)
def post_slack_message(channel: Channel, payload: dict[str, Any] = Body()) -> str:
    with database() as db:
        db.execute(
            "INSERT INTO slack_messages (channel, payload, received_at) VALUES (?, ?, ?)",
            (channel, json.dumps(payload), utc_now()),
        )
    # Slack incoming webhooks answer with a plain-text "ok".
    return "ok"


@app.get("/slack/messages")
def slack_messages(channel: Channel | None = None) -> list[dict[str, Any]]:
    with database() as db:
        rows = db.execute(
            "SELECT * FROM slack_messages WHERE :channel IS NULL OR channel = :channel ORDER BY id",
            {"channel": channel},
        ).fetchall()
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]
