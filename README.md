# Lead Enricher for n8n

An n8n workflow that takes an inbound lead from a web form, looks up the company, scores the lead with an LLM, saves it to the CRM, and alerts sales on Slack when it is worth a fast reply. Everything runs locally in Docker against mock APIs, so you can try the full flow without any accounts or keys. A second workflow file connects it to People Data Labs and HubSpot.

## Problem Solved

Form submissions often sit in an inbox until someone has time to research the company, decide whether the lead matters, copy it into the CRM and tell the right person. Good leads go cold in the meantime, repeat submissions create duplicate records, and a broken integration can lose leads without anyone noticing.

This workflow does that work in seconds:

- **Hot leads** (score 8 or higher) are saved to the CRM and posted to `#hot-leads` with the score, company and CRM ID.
- **Other leads** are saved to the CRM for nurturing, with no Slack message.
- **Invalid submissions** get a 400 response that lists the fields to fix.
- **Failures** are posted to `#ops-alerts` with a link to the failed execution.

## Architecture Diagram

![Lead flow from webhook through validation, enrichment, scoring and CRM to Slack, with a separate error workflow](docs/architecture.png)

The Mermaid source is in [docs/architecture.mmd](docs/architecture.mmd).

| Path | Contents |
| --- | --- |
| `workflows/lead_enricher.json` | Main workflow |
| `workflows/lead_enricher_live.json` | The same workflow for People Data Labs and HubSpot |
| `workflows/error_handler.json` | Error workflow that posts to `#ops-alerts` |
| `mock_services/` | FastAPI app standing in for the enrichment, LLM, CRM and Slack APIs |
| `scripts/bootstrap.sh` | Starts the stack, then imports, links and publishes both workflows |
| `scripts/make_live_workflow.py` | Writes the live workflow from the main one |
| `tests/test_e2e.py` | End-to-end tests against the running stack |

## Production Safeguards

**Retries.** Every outbound API call is tried up to 3 times, 1 second apart, with a timeout on each attempt.

**Idempotency.** Emails are trimmed and lowercased, then used as the CRM upsert key. `CEO@Acme.IO` and `ceo@acme.io` update the same record, so a caller can safely resend a lead. Resending a hot lead does post to Slack again.

**Error alerting.** When a call still fails after its retries, the webhook returns a 500 and the error workflow posts the failed node, execution ID and message to Slack.

**Unreliable LLM output.** Scores are clamped to 1-10, and the tier is always derived from the score. If the reply cannot be parsed, the lead is kept with a score of 5 and `scoring_status` set to `fallback`, so it can be reviewed by hand.

**Untrusted input.** The prompt tells the model to treat lead fields as data. Text sent to Slack is escaped, so a form submission cannot inject links or channel mentions.

## Quickstart

You need Docker with Compose v2, `curl`, and free ports 5678 and 8000.

```bash
git clone https://github.com/nishant-dd-labs/lead-enricher-n8n.git
cd lead-enricher-n8n
./scripts/bootstrap.sh
```

Send a lead:

```bash
curl -s http://localhost:5678/webhook/inbound-lead -H 'Content-Type: application/json' \
  -d '{"name":"Dana Whitfield","email":"dana@northwind.example","company":"Northwind Logistics","message":"Urgent rollout, budget approved."}'
```

```json
{"status":"routed_hot","crm_id":"CRM-00001","score":9}
```

See what reached the mock CRM and Slack at <http://localhost:8000/crm/leads> and <http://localhost:8000/slack/messages>. The workflow editor is at <http://localhost:5678>, where n8n asks you to create a local owner account on first visit.

Run the tests (they clear the mock CRM and Slack data):

```bash
python3 -m venv .venv
.venv/bin/pip install -r tests/requirements.txt
.venv/bin/pytest -v tests/test_e2e.py
```

Run `./scripts/bootstrap.sh` again after editing a workflow file. It updates the existing workflows and overwrites any changes made to them in the editor. `docker compose down -v` removes the stack and its data.

## Swapping to Live APIs

Copy `.env.example` to `.env`, set the values below, and run `docker compose up -d`.

| Service | Variables | Workflow changes |
| --- | --- | --- |
| LLM (OpenAI, Groq or another compatible API) | `LLM_API_URL`, `LLM_API_KEY`, `LLM_MODEL` | None, if the model supports JSON mode |
| Slack | `SLACK_HOT_LEADS_URL`, `SLACK_OPS_ALERTS_URL` | None. Use one incoming webhook per channel |
| Enrichment | `ENRICH_API_URL`, `ENRICH_API_KEY` | None with `lead_enricher_live.json` (People Data Labs). For another provider, map its request and response to the fields below |
| CRM (HubSpot, Airtable) | `CRM_API_URL`, `CRM_API_KEY` | None with `lead_enricher_live.json` (HubSpot). For another CRM, map the request to its format, and read its record ID from the response |

`lead_enricher.json` expects these shapes:

- **Enrichment** receives `email` and `company`, and returns `domain`, `employees`, `industry` and `funding_stage`. Missing fields are stored as null.
- **CRM** receives the lead as flat JSON, must upsert on `email`, and returns `crm_id`.

### People Data Labs and HubSpot

1. In HubSpot, add these contact properties: `ai_lead_score` and `lead_employees` as numbers, and `ai_lead_tier`, `ai_score_reason`, `ai_scoring_status`, `lead_industry` and `lead_funding_stage` as text.
2. In `.env`, set the two keys and these addresses:

   ```bash
   ENRICH_API_URL=https://api.peopledatalabs.com/v5/company/enrich
   CRM_API_URL=https://api.hubapi.com/crm/objects/2026-09/contacts/batch/upsert
   ```

3. Run `./scripts/bootstrap.sh`, then import and publish the live workflow:

   ```bash
   docker compose exec -T n8n n8n import:workflow --input=/workflows/lead_enricher_live.json
   docker compose exec -T n8n n8n publish:workflow --id=LeadEnricherLive
   docker compose restart n8n
   ```

Send leads to `/webhook/inbound-lead-live`. After a change to `lead_enricher.json`, run `python3 scripts/make_live_workflow.py` to write the live version again.

### Run on real services

Run on 26 December 2026 with n8n 3.7.5, HubSpot, People Data Labs, Slack and `openai/gpt-oss-20b` on Groq, using made-up people. A hot lead reached Slack and HubSpot in about 4 seconds. The same email in capitals stayed one contact. With a wrong lookup key, the alert named the failed step and the run could be retried. Scores come from a language model and can differ by a point or two between runs.

### Before going live

1. **Protect the webhook.** It has no authentication. Turn on header authentication in the Webhook node, or put it behind a gateway that checks requests.
2. **Move API keys into n8n credentials.** Environment variables keep the demo simple, but any workflow on this instance can read them.
3. **Pin the n8n version.** This was tested with n8n 3.7.5. Set `N8N_VERSION=3.7.5` in `.env` so an upgrade only happens when you choose it.
4. **Serve n8n over HTTPS.** Set `N8N_BASE_URL` to the public address and remove `N8N_SECURE_COOKIE: "false"` from `docker-compose.yml`.
