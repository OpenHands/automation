# Factory metric declarations live QA

Environment: local Automation service on `127.0.0.1:12100` backed by local PostgreSQL `automation_metrics_qa`.

Branch/head: `feat/merged-prs-metric-card` / `4c31fcc` at test start.

Validated:

- Factory spec install with `factory.metrics.cards` and member `automation.outcomes.keys` succeeds.
- Installed factory response returns the `merged-prs` metric card descriptor.
- Installed factory response registers the `merged_prs` outcome key.
- Authenticated `GET /v1/factories/{factory_id}` returns the same `metric_cards` and `outcome_keys`.

```text
install_status 201
factory_id 8cb0328c-faf1-4b55-b060-b62960c78858
metric_cards [{"default_view": {"headline": "window_total"}, "display": {"format": "number", "unit": "PRs"}, "id": "merged-prs", "title": "Merged PRs", "type": "metric"}]
outcome_keys {"merged_prs": {"columns": null, "contract": 0, "grain": null, "kind": "flow", "reporting": "events", "shape": null, "type": "number"}}
detail_status 200
QA_PASS
```
