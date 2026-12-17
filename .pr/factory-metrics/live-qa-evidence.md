# Live QA evidence: merged PR metric card backend

Environment:

- Automation service: local `uvicorn openhands.automation.app:app` on `127.0.0.1:12100`
- Database: real local PostgreSQL 17 database `automation_metrics_qa`
- Branch/head: `feat/merged-prs-metric-card-reads` at `f399f17528bb` when the live selected-card read/SSE QA ran
- Auth path: local authenticated API key for factory reads/install; valid run-scoped outcome token for `POST /v1/outcomes`

Verified:

- Clean `POST /api/automation/v1/factory-spec` install persisted declarations.
- `GET /api/automation/v1/factories/{factory_id}` returned ordered `metric_cards` for `merged-prs` and an arbitrary second card `reviewed-prs` / `Reviewed PRs`.
- First valid outcome write returned scalar value/count `1` for selected card `merged-prs`.
- Replaying the same dedupe key kept selected-card value/count at `1`.
- SSE stream on `POST /api/automation/v1/factories/{factory_id}/pages/default/reads` emitted an initial selected-card entry and then a changed replacement after a second real outcome write.
- Final JSON read returned selected-card value/count `2`.

![Live QA terminal evidence](./live-qa-evidence.png)

Sanitized log summary:

```text
install_status 201
factory_id c09a55be-2118-4cf1-814f-b8b51109bc3c
automation_id 98bbafd0-703a-4916-91ed-f234435d6535
metric_cards [{"default_view": {"headline": "window_total"}, "display": {"format": "number", "unit": "PRs"}, "id": "merged-prs", "title": "Merged PRs", "type": "metric"}, {"default_view": {"headline": "window_total"}, "display": {"format": "number", "unit": "reviews"}, "id": "reviewed-prs", "title": "Reviewed PRs", "type": "metric"}]
initial {"as_of": "2026-12-17T19:12:01.823585Z", "card_id": "merged-prs", "error": null, "result": {"count": 1, "type": "scalar", "value": 1.0, "window": {"label": "7d", "since": "2026-12-10T19:12:01.823569Z", "until": "2026-12-17T19:12:01.823569Z"}}}
replay {"as_of": "2026-12-17T19:12:01.841154Z", "card_id": "merged-prs", "error": null, "result": {"count": 1, "type": "scalar", "value": 1.0, "window": {"label": "7d", "since": "2026-12-10T19:12:01.841139Z", "until": "2026-12-17T19:12:01.841139Z"}}}
sse_events [{"as_of": "2026-12-17T19:12:01.846892Z", "card_id": "merged-prs", "result": {"count": 1, "type": "scalar", "value": 1.0, "window": {"label": "7d", "since": "2026-12-10T19:12:01.846882Z", "until": "2026-12-17T19:12:01.846882Z"}}}, {"as_of": "2026-12-17T19:12:02.851769Z", "card_id": "merged-prs", "result": {"count": 2, "type": "scalar", "value": 2.0, "window": {"label": "7d", "since": "2026-12-10T19:12:02.851752Z", "until": "2026-12-17T19:12:02.851752Z"}}}]
final {"as_of": "2026-12-17T19:12:02.857416Z", "card_id": "merged-prs", "error": null, "result": {"count": 2, "type": "scalar", "value": 2.0, "window": {"label": "7d", "since": "2026-12-10T19:12:02.857406Z", "until": "2026-12-17T19:12:02.857406Z"}}}
QA_PASS
```
