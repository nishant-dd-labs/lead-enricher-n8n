"""Writes workflows/lead_enricher_live.json from workflows/lead_enricher.json.

Only the two steps that talk to a stand-in's own format change: the company lookup (People Data Labs)
and the CRM (HubSpot). Everything else stays the workflow that the tests cover.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "workflows"
FREE_MAIL = "example|gmail|googlemail|outlook|hotmail|live|yahoo|icloud|proton|protonmail|zoho|rediffmail"

ENRICH = r"""// People Data Labs answers 404 for a company it does not know. That lead is kept, with empty company facts.
const answer = $input.first().json;

if (answer.error) {
  const status = answer.error.statusCode ?? answer.error.httpCode ?? answer.error.status;
  if (Number(status) !== 404) {
    throw new Error(`Company lookup failed: ${answer.error.message ?? 'no message'}`);
  }
}
const found = answer.error ? {} : answer;

return [
  {
    json: {
      domain: found.website ?? null,
      employees: found.employee_count ?? null,
      industry: found.industry ?? null,
      funding_stage: found.latest_funding_stage ?? null,
    },
  },
];"""

CONTACT = r"""// HubSpot finds the contact by email and updates it, or creates it.
const { lead } = $input.first().json;
const [firstname, ...rest] = lead.name.split(/\s+/);

const properties = {
  email: lead.email,
  firstname,
  lastname: rest.join(' '),
  company: lead.company,
  message: lead.message,
  ai_lead_score: lead.score,
  ai_lead_tier: lead.tier,
  ai_score_reason: lead.reason,
  ai_scoring_status: lead.scoring_status,
  lead_employees: lead.employees ?? '',
  lead_industry: lead.industry ?? '',
  lead_funding_stage: lead.funding_stage ?? '',
};

return [{ json: { inputs: [{ id: lead.email, idProperty: 'email', properties }] } }];"""

SAVED = r"""// HubSpot can answer 207 with an error inside. No contact ID means that nothing was saved.
const answer = $input.first().json;
const contact = answer.results?.[0];
if (!contact?.id) {
  throw new Error(`HubSpot saved no contact: ${answer.errors?.[0]?.message ?? 'no reason given'}`);
}
return [{ json: { crm_id: contact.id, created: contact.new ?? null } }];"""


def code(name, text, position):
    return {"parameters": {"mode": "runOnceForAllItems", "jsCode": text}, "id": name.lower().replace(" ", "-"),
            "name": name, "type": "n8n-nodes-base.code", "typeVersion": 2, "position": position}


def main():
    flow = json.loads((ROOT / "lead_enricher.json").read_text())
    nodes = {node["name"]: node for node in flow["nodes"]}
    flow["name"], flow["id"] = "Lead Enricher Live", "LeadEnricherLive"
    flow.pop("versionId", None)
    hook = nodes["Inbound Lead Webhook"]
    hook["parameters"]["path"] = "inbound-lead-live"
    if "webhookId" in hook:
        hook["webhookId"] = "inbound-lead-live"

    lookup = nodes["Enrich Company"]
    x, y = lookup["position"]
    lookup["name"], lookup["onError"] = "Look Up Company", "continueErrorOutput"
    lookup["parameters"] = {
        "method": "GET",
        "url": "={{ $env.ENRICH_API_URL }}",
        "sendQuery": True,
        "specifyQuery": "json",
        "jsonQuery": "={{ JSON.stringify(/@(" + FREE_MAIL + ")\\./.test($json.lead.email) "
                     "? { name: $json.lead.company } : { website: $json.lead.email.split('@')[1] }) }}",
        "sendHeaders": True,
        "headerParameters": {"parameters": [{"name": "X-Api-Key", "value": "={{ $env.ENRICH_API_KEY }}"}]},
        "options": {"timeout": 10000},
    }
    save = nodes["Upsert CRM Record"]
    sx, sy = save["position"]
    save["name"] = "Save Contact"
    save["parameters"]["jsonBody"] = "={{ JSON.stringify($json) }}"

    flow["nodes"] += [code("Enrich Company", ENRICH, [x + 110, y + 180]),
                      code("Build Contact", CONTACT, [sx - 110, sy + 180]),
                      code("Upsert CRM Record", SAVED, [sx + 110, sy + 180])]

    def to(name):
        return [{"node": name, "type": "main", "index": 0}]

    links = flow["connections"]
    after_lookup = links.pop("Enrich Company")
    after_save = links.pop("Upsert CRM Record")
    links["Payload Valid?"]["main"][0] = to("Look Up Company")
    links["Look Up Company"] = {"main": [to("Enrich Company"), to("Enrich Company")]}
    links["Enrich Company"] = after_lookup
    links["Parse Score"]["main"][0] = to("Build Contact")
    links["Build Contact"] = {"main": [to("Save Contact")]}
    links["Save Contact"] = {"main": [to("Upsert CRM Record")]}
    links["Upsert CRM Record"] = after_save

    names = [node["name"] for node in flow["nodes"]]
    assert len(names) == len(set(names))
    for source, outputs in links.items():
        assert source in names, source
        for output in outputs["main"]:
            assert all(link["node"] in names for link in output)
    (ROOT / "lead_enricher_live.json").write_text(json.dumps(flow, indent=2, ensure_ascii=False) + "\n")
    print(f"Wrote lead_enricher_live.json with {len(names)} nodes")


if __name__ == "__main__":
    main()
