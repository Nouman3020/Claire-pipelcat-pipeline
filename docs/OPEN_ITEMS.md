# Open items (confirm before production)

| # | Item | Owner | Blocks | Default until answered |
| --- | --- | --- | --- | --- |
| 1 | Exact URL of the vendor's "call-events" request (Postman) vs. today's `/api/ai-agent/save-call-event` | TPV360 team | Phase 2 live calls | `TPV360_CALL_EVENTS_PATH=/api/ai-agent/save-call-event` |
| 2 | A real validate-lead response (test Client ID, Agent ID, Lead Reference on newdev) to confirm the shapes of `question_conditions`, `editable_field_details`, `dispositions`, `question_type` values | You + TPV360 team | Phase 2 | synthetic fixture |
| 3 | Approved disposition mapping for decline and customer hang-up | TPV360 / ops | Declines and hang-ups being finalised | only verified can be finalised; others flagged |
| 4 | Which answer literal to save after a successful correction (we save `positive_ans`) | TPV360 team | none | `positive_ans` |
| 5 | `metaKey` for edit-tag when meta_key is "value" (we send the label slug, e.g. "email", as the current backend does) | TPV360 team | edit-tag on fields other than email | label slug |
| 6 | Unclear answers after 3 tries: negative (current), or end without writing? | Compliance | none | negative + flag |
| 7 | Caller says they refuse to continue: decline disposition, or incomplete? | Compliance | none | incomplete + flag |
| 8 | Lead Reference format (letters, digits, dashes, case) for normalisation | TPV360 team | none | uppercase letters, digits, dashes |
| 9 | Where callers are (country), to choose the AWS region | You | Production | `us-east-1` |
| 10 | `COMMIT_MODE=progressive` (save answers during the call, faster finish) acceptable? | TPV360 team | none | `finalize` |
| 11 | Rotate the Twilio auth token and Deepgram / Ultravox keys that were in the handover PDF | You | Production | rotate before go-live |
