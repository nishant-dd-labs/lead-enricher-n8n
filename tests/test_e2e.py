"""End-to-end checks against the running stack. Start it first with ./scripts/bootstrap.sh."""

import json
import os
import re
import time

import pytest
import requests

N8N_URL = os.getenv("N8N_URL", "http://localhost:5678")
MOCK_URL = os.getenv("MOCK_URL", "http://localhost:8000")
REQUEST_TIMEOUT = 30
ALERT_TIMEOUT = 5


@pytest.fixture(autouse=True)
def reset_mock_state():
    requests.post(f"{MOCK_URL}/reset", timeout=REQUEST_TIMEOUT).raise_for_status()


def submit_lead(**fields) -> requests.Response:
    return requests.post(
        f"{N8N_URL}/webhook/inbound-lead", json=fields, timeout=REQUEST_TIMEOUT
    )


def get_json(path: str, **params):
    response = requests.get(f"{MOCK_URL}{path}", params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json()


def crm_leads() -> list[dict]:
    return get_json("/crm/leads")


def slack_messages(channel: str) -> list[dict]:
    return get_json("/slack/messages", channel=channel)


def wait_for_slack_messages(channel: str, timeout: float) -> list[dict]:
    deadline = time.monotonic() + timeout
    while not (messages := slack_messages(channel)) and time.monotonic() < deadline:
        time.sleep(0.2)
    return messages


def test_hot_lead_routes_to_crm_and_slack():
    response = submit_lead(
        name="Dana Whitfield",
        email="dana.whitfield@northwind.example",
        company="Northwind Logistics",
        message="We have urgent budget approved for a rollout across 12 warehouses.",
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "routed_hot"
    assert body["score"] >= 8

    leads = crm_leads()
    assert len(leads) == 1
    assert leads[0]["crm_id"] == body["crm_id"]
    assert leads[0]["employees"] >= 50
    assert leads[0]["tier"] == "hot"

    messages = slack_messages("hot-leads")
    assert len(messages) == 1
    card = json.dumps(messages[0]["payload"])
    for expected in ("Dana Whitfield", "Northwind Logistics", body["crm_id"], f"{body['score']}/10"):
        assert expected in card


def test_warm_lead_skips_slack():
    response = submit_lead(
        name="Sam Okafor",
        email="sam@corner-bakery.example",
        company="Corner Bakery",
        message="Just looking around. What do you offer?",
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "nurtured"
    assert body["score"] < 8

    leads = crm_leads()
    assert len(leads) == 1
    assert leads[0]["crm_id"] == body["crm_id"]
    assert slack_messages("hot-leads") == []


def test_duplicate_email_idempotency():
    first = submit_lead(
        name="Priya Raman",
        email="  CEO@Acme.IO  ",
        company="Acme",
        message="Can you send me some information?",
    )
    second = submit_lead(
        name="Priya Raman",
        email="ceo@acme.io",
        company="Acme",
        message="Following up: we would like a demo next week.",
    )

    assert first.status_code == second.status_code == 200
    assert first.json()["crm_id"] == second.json()["crm_id"]

    leads = crm_leads()
    assert len(leads) == 1
    assert leads[0]["email"] == "ceo@acme.io"
    assert leads[0]["message"] == "Following up: we would like a demo next week."
    assert leads[0]["revision"] == 2


def test_invalid_payload_returns_400():
    lead = {"name": "Lee Tan", "company": "Harbor Supply", "message": "Please call me back."}

    missing = submit_lead(**lead)
    malformed = submit_lead(**lead, email="lee.tan-at-harbor.example")

    for response in (missing, malformed):
        assert response.status_code == 400
        assert response.json() == {"error": "validation_failed", "fields": ["email"]}
    assert crm_leads() == []
    assert slack_messages("hot-leads") == []
    assert slack_messages("ops-alerts") == []


def test_enrichment_failure_triggers_retries_and_error_workflow():
    response = submit_lead(
        name="Alex Moreau",
        email="fail@broken.io",
        company="Broken Systems",
        message="We need help with our integration.",
    )

    assert response.status_code == 500
    assert get_json("/metrics/enrich-attempts")["attempts"] == 3

    alerts = wait_for_slack_messages("ops-alerts", timeout=ALERT_TIMEOUT)
    assert len(alerts) == 1
    alert = alerts[0]["payload"]["text"]
    assert '"Enrich Company"' in alert
    assert re.search(r"\(execution \d+\)", alert)
    assert crm_leads() == []
