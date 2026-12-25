"""Shared outcome and worklog instructions and secret injection for conversation presets."""

from collections.abc import Mapping


def outcome_secret_env(environ: Mapping[str, str]) -> dict[str, str]:
    if not environ.get("AUTOMATION_OUTCOME_URL") or not environ.get(
        "AUTOMATION_OUTCOME_TOKEN"
    ):
        return {}
    return {
        key: environ[key]
        for key in (
            "AUTOMATION_OUTCOME_URL",
            "AUTOMATION_OUTCOME_TOKEN",
            "AUTOMATION_OUTCOME_SCHEMA",
        )
        if environ.get(key)
    }


def outcome_context_section(environ: Mapping[str, str]) -> str | None:
    if not outcome_secret_env(environ):
        return None
    section = """## Outcome Reporting API

This automation belongs to a factory. Report structured outcome values as they
become available, not only at the end of the run. POST a JSON body like
`{"values":[{"key":"score","type":"number","value":4.5}]}` to
`$AUTOMATION_OUTCOME_URL` with `Authorization: Bearer $AUTOMATION_OUTCOME_TOKEN`.
Use only keys and value types registered by your factory. Each successful POST
stores a separate set of values tagged to this run; there is no requirement to
wait for the final result. For example:

```bash
curl --fail-with-body -X POST "$AUTOMATION_OUTCOME_URL" \\
  -H "Authorization: Bearer $AUTOMATION_OUTCOME_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{"values":[{"key":"score","type":"number","value":4.5}]}'
```"""
    if schema := environ.get("AUTOMATION_OUTCOME_SCHEMA"):
        section += f"""

For a final nested result, you may instead POST `{{"payload": <your result>}}`.
The configured parser extracts registered typed values from the nested payload.
All configured expressions must return a value; an invalid or missing result
rejects that entire POST. The submission schema is:

```json
{schema}
```"""
    else:
        section += """

For a final result without a configured parser, you may instead POST a strict
flat JSON object such as `{"payload":{"score":4.5}}`. Nested objects are not
accepted in this mode; use `values[]` for incremental reporting."""
    return section


WORKLOG_API_PATH = "/api/service/worklog"


def worklog_secret_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The factory run token and the worklog URL, or nothing when the run has no
    token (local mode, no factory, no service key) or no server URL to send it to."""
    token = environ.get("AUTOMATION_FACTORY_TOKEN")
    api_url = environ.get("OPENHANDS_CLOUD_API_URL", "").rstrip("/")
    if not token or not api_url:
        return {}
    return {
        "AUTOMATION_FACTORY_TOKEN": token,
        "AUTOMATION_WORKLOG_URL": f"{api_url}{WORKLOG_API_PATH}",
    }


def worklog_context_section(environ: Mapping[str, str]) -> str | None:
    if not worklog_secret_env(environ):
        return None
    return """## Worklog API

This automation belongs to a factory. The factory keeps worklogs: named,
append-only logs that people read on the factory's Worklogs page. Append an entry
to record what you did or decided. Authenticate with
`Authorization: Bearer $AUTOMATION_FACTORY_TOKEN`. This is not the outcome token,
and no other token works here. The body is the raw request body, not a JSON
envelope. Entries are plaintext, so never put a secret in one.

```bash
# Append to the default worklog
curl --fail-with-body -X POST "$AUTOMATION_WORKLOG_URL/entries" \\
  -H "Authorization: Bearer $AUTOMATION_FACTORY_TOKEN" \\
  -H "Content-Type: text/markdown" \\
  -H "X-Worklog-Title: Short heading" \\
  --data-binary "What happened and why."

# Append to a worklog by slug (an unknown slug returns 404)
curl --fail-with-body -X POST "$AUTOMATION_WORKLOG_URL/<slug>/entries" \\
  -H "Authorization: Bearer $AUTOMATION_FACTORY_TOKEN" \\
  -H "Content-Type: application/json" \\
  --data-binary '{"key":"value"}'

# List worklogs, or read the default worklog's entries
curl "$AUTOMATION_WORKLOG_URL" -H "Authorization: Bearer $AUTOMATION_FACTORY_TOKEN"
curl "$AUTOMATION_WORKLOG_URL/entries" -H "Authorization: Bearer $AUTOMATION_FACTORY_TOKEN"
```

`Content-Type` is `text/markdown` or `application/json`. `X-Worklog-Title` is
optional; a Markdown entry otherwise takes its title from its first line."""
