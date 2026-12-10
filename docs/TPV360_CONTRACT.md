# TPV360 contract (from the CP360 handover, 10 Dec 2026)

No secrets in this file. Keys live only in `.env` (local) and the server's secret store.

## Transport

- `POST {TPV360_BASE_URL}/api/ai-agent/{endpoint}` for all 7 operations. No GETs.
- Headers: `api-key: <TPV360_API_KEY>`, `secret: <TPV360_SECRET>`, `Content-Type: application/json`. Not `Authorization: Bearer`.
- Body: JSON with the exact camelCase names below; omit null fields.
- One shared `httpx.AsyncClient`, `follow_redirects=False`, timeout `TPV360_TIMEOUT_SECONDS` (10).
- **No automatic resend.** Timeout, redirect, non-2xx, malformed JSON or an unclear ack -> `TPVUncertain`; the call fails closed (handover 3.2). Acknowledgement rules are implemented and tested in `claire/tpv/ack.py`.
- Idempotency: every operation has a receipt key (below). Same key + same body returns the stored result without a request; same key + different body is a conflict error.

## The 7 operations

| # | Operation | Path | When | Body | Success | Receipt key |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | call-events (created) | `TPV360_CALL_EVENTS_PATH` (**confirm in Postman**; today's code uses `/api/ai-agent/save-call-event`) | Media stream starts, before Claire speaks | `{eventType:"created", callType:"agent-ai-inbound", callId:<CallSid>, timestamp:<unix s>}` | 2xx + `success: true` | `event:created` |
| 2 | validate-client | `/validate-client` | Rep confirmed Client ID | `{clientId:<int>, language:"en"}` | `{status:"success", isValid:bool}`; 404 + isValid false is a clean "not found" | `validate:client:<value>` |
| 3 | validate-agent | `/validate-agent` | Rep confirmed Agent ID | `{clientId:<int>, agentId:"<str>", language:"en"}` | same | `validate:agent:<value>` |
| 4 | validate-lead | `/validate-lead` | Rep confirmed Lead Reference | `{clientId, agentId, leadReferenceId:"<str>", callId:<CallSid>, language:"en"}` | same, plus the full script (section 4 of the handover) | `validate:lead:<value>` |
| 5 | edit-tag | `/edit-tag` | Customer authorised a correction | `{leadId, fieldId, metaKey, value}` | 2xx + `status:"success"` | `edit:<leadId>:<fieldId>:<metaKey>:<sha256(value)[:12]>` (one per meta; never PI in the key) |
| 6 | save-answers | `/save-answers` | Finalize, one per staged answer, in order | `{parentLeadId, leadId, questionId, question:<rendered>, answer:<positive_ans or negative_ans>}` | 200/201 + `status:"success"` or `success:true`, not contradictory | `answer:<leadId:questionId>` |
| 7 | verification | `/verification` | After every save is acknowledged | `{referenceId:<lead ref>, language:"en", callType:"agent-ai-inbound", callId:<CallSid>, dispositionId:<int>, callDropped:"no"|"yes"}` | 2xx + `status:"success"` | `final` |
| 1b | call-events (disconnected) | same as 1 | Call ends (once) | `{eventType:"disconnected", ..., dispositionId:<int, only if set>}` | 2xx + `success: true` | `event:disconnected` |

`callId` is always the original Twilio **CallSid**. `callDropped:"yes"` only for the customer hang-up category.

## validate-lead script (handover section 4)

Per question: `leadId`, `questionId` (key `leadId:questionId`), `question` (template with `[TAGS]`), `positive_ans` / `negative_ans` (literals to save), `is_editable`, `continue_on_negative_answer`, `question_type` (yes_no / open_ended / statement), `condition_operator` + `question_conditions` (eligibility on earlier answers), `editable_field_details` (`[{field_id, field_label, field_meta_details:[{meta_key, meta_value}]}]`; edit-tag sends one request per changed `meta_key`, with `"value"` mapped to the label slug, e.g. `email`, `account_number`). Open-ended questions end with an agent-only hint `([TAG])` naming the expected value: never spoken, never saved. `tags[leadId].enrollment_tags["[TAG]"]` = `{field_id, label, value, meta_key?, field_details?:[{meta_key, meta_value}]}`; composite tags (name, address) carry `field_details`. Tag values may be null (rendered as empty).

Root: `parentLeadId`, `dispositions` (`verified` / `decline` / `hangup` lists), `tags[leadId]` (plain tags + `enrollment_tags` with `field_id`, `label`, `meta_key`, `value`), `closingScripts.verificationMessage` / `declineMessage`.

`claire/script/loader.py` turns this into a `LeadScript` and refuses anything it does not fully understand (`ScriptPreflightError`). The raw shapes of conditions, editable field details and dispositions are **assumed** until a real response is captured (Phase 2).

## The four negative-answer cases (handover 6.3)

| is_editable | continue_on_negative | Claire does |
| --- | --- | --- |
| 0 | 1 | Saves the negative answer and continues |
| 1 | 1 | Offers a correction; if the caller declines, saves negative and continues |
| 1 | 0 | Strict correction: capture, read back, permission, edit-tag; refusal or failure declines |
| 0 | 0 | Saves the negative answer and declines |

## Dispositions (handover 6.5)

- Verified: the single id in the lead's `verified` list (or the approved policy).
- Decline and customer hang-up: only through an **approved** `TPV360_DISPOSITION_POLICY` that matches exactly one description. Never "Lead declined by Agent" for a customer decline.
- Unresolved: write nothing, flag the call for a human. Implemented in `select_disposition()` and `finalize()`.
