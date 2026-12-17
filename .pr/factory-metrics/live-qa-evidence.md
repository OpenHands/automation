# Live QA evidence: merged PR metric card backend

Environment:

- Automation service: local `uvicorn openhands.automation.app:app` on `127.0.0.1:12100`
- Database: real local PostgreSQL 17 database `automation_metrics_qa`
- Branch/head: `feat/merged-prs-metric-card` at `abca69977e4f8e5a2518e945f01b2b4a526ab087`
- Auth path: local authenticated API key for factory reads/install; valid run-scoped outcome token for `POST /v1/outcomes`

Verified:

- Clean `POST /api/automation/v1/factory-spec` install persisted declarations.
- `GET /api/automation/v1/factories/{factory_id}` returned ordered `metric_cards` for `merged-prs` and an arbitrary second card `reviewed-prs` / `Reviewed PRs`.
- First valid outcome write returned scalar value/count `1`.
- Replaying the same dedupe key kept value/count at `1`.
- SSE stream on `POST /api/automation/v1/factories/{factory_id}/pages/default/reads` emitted an initial card and then a changed replacement after a second real outcome write.
- Final JSON read returned value/count `2`.

![Live QA terminal evidence](./live-qa-evidence.png)

Sanitized log summary:

```text
install_status 201
factory_id d5313ea4-5a07-44f6-9f2a-655192dc710a
automation_id af431e0b-ab3d-479b-8bca-f1604378d258
metric_cards [{"default_view": {"headline": "window_total"}, "display": {"format": "number", "unit": "PRs"}, "id": "merged-prs", "title": "Merged PRs", "type": "metric"}, {"default_view": {"headline": "window_total"}, "display": {"format": "number", "unit": "reviews"}, "id": "reviewed-prs", "title": "Reviewed PRs", "type": "metric"}]
initial {"as_of": "2026-12-17T18:48:48.706547Z", "card_id": "merged-prs", "error": null, "result": {"count": 1, "type": "scalar", "value": 1.0, "window": {"label": "7d", "since": "2026-12-10T18:48:48.706529Z", "until": "2026-12-17T18:48:48.706529Z"}}}
replay {"as_of": "2026-12-17T18:48:48.728180Z", "card_id": "merged-prs", "error": null, "result": {"count": 1, "type": "scalar", "value": 1.0, "window": {"label": "7d", "since": "2026-12-10T18:48:48.728164Z", "until": "2026-12-17T18:48:48.728164Z"}}}
sse_events [{"as_of": "2026-12-17T18:48:48.734031Z", "card_id": "merged-prs", "result": {"count": 1, "type": "scalar", "value": 1.0, "window": {"label": "7d", "since": "2026-12-10T18:48:48.734013Z", "until": "2026-12-17T18:48:48.734013Z"}}}, {"as_of": "2026-12-17T18:48:49.739086Z", "card_id": "merged-prs", "result": {"count": 2, "type": "scalar", "value": 2.0, "window": {"label": "7d", "since": "2026-12-10T18:48:49.739067Z", "until": "2026-12-17T18:48:49.739067Z"}}}]
final {"as_of": "2026-12-17T18:48:49.744346Z", "card_id": "merged-prs", "error": null, "result": {"count": 2, "type": "scalar", "value": 2.0, "window": {"label": "7d", "since": "2026-12-10T18:48:49.744336Z", "until": "2026-12-17T18:48:49.744336Z"}}}
QA_PASS
```
