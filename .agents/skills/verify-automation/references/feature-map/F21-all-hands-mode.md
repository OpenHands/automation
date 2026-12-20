# All Hands Mode

An automation that runs as a service account can let every member of its
organization send follow-up messages to the conversations its runs start
(`all_hands_mode`, off by default). The OpenHands server owns those
conversations and enforces the mode. This service stores the setting, keeps
the sandbox of each run while it is on, and answers the server's lookup: is
the mode on for the automation a run belongs to, which service account does it
run as, and is the run still going. `GET /v1/capabilities` lists
`allHandsMode` in `features`. Local mode has no service accounts, so here the
mode can only be refused and the lookup only answers that it is off.

Source: `openhands/automation/service_router.py`, `openhands/automation/schemas.py`, `openhands/automation/router.py`, `openhands/automation/models.py`

Routes: `GET /api/automation/v1/service/all-hands`

## Sub-features

- `F21.default`: an automation created without `all_hands_mode` stores `false`, its response carries the field, and `GET /v1/capabilities` lists `allHandsMode` in `features`.
- `F21.needs-service-account`: `all_hands_mode: true` on a create endpoint without `run_as_user_id` answers 422 on the `all_hands_mode` field and creates nothing, and `PATCH /v1/{id}` with `{"all_hands_mode": true}` on an automation that runs as a person answers 422 `Only an automation that runs as a service account can turn on All Hands Mode`; the automation keeps `all_hands_mode: false`.
- `F21.lookup`: `GET /v1/service/all-hands?org_id=&automation_id=&run_id=` with the service key answers 200 `{"enabled": false, "run_as_user_id": null, "run_active": false}` for a run of an automation that does not have the mode on; a missing or wrong `X-Service-API-Key` answers 401, a missing query parameter 422, and no configured service key 503.
- `F21.lookup-enabled`: blocked: for a run of an automation that runs as a service account with the mode on, the lookup answers `enabled: true` with the service account's id in `run_as_user_id`, and `run_active: true` while the run is `PENDING` or `RUNNING`.

## How to get to it (agent POV)

- REST: `all_hands_mode` on `POST /v1`, `/v1/plugin-spec`, `/v1/preset/prompt`,
  `/v1/preset/plugin` and `PATCH /v1/{id}`, behind the local API key
  (`X-Session-API-Key` or `Authorization: Bearer`); a draft body carries it
  too. Changing it needs `manage_automations`, as for every other field of an
  automation that runs as a service account.
- Turning the mode on forces `keep_alive` to true, and `keep_alive: false` in
  the same request is refused (422 on create, 400 on `PATCH`). Turning it off
  leaves `keep_alive` as it is. `POST /v1/{id}/run-as` to a person turns the
  mode off.
- The OpenHands server reads `GET /v1/service/all-hands` with
  `X-Service-API-Key: <AUTOMATION_SERVICE_KEY>` (its `AUTOMATIONS_SERVICE_KEY`)
  before it lets a member follow up on a conversation. It takes the automation
  and run ids from the conversation's tags (F16), compares `run_as_user_id`
  with the conversation's owner, and waits while `run_active` is true.
- Agent Canvas offers the setting in the automation form when `features` lists
  `allHandsMode`.
- Git sync neither writes nor reads `all_hands_mode`.

## Driving it with control-automation

Preconditions:

- A live run (`launch --new`) and a clean `doctor`. No LLM, no network.
- Local mode has no service accounts, so no automation here can have the mode
  on. The refusals and the lookup's "off" answer are driven; the "on" answer
  is blocked here and covered by the unit tests
  (`tests/test_service_all_hands.py`, `TestAllHandsMode` in
  `tests/test_router.py`).
- Bullets run in order: the later ones read the automation the first one
  creates, and the lookup bullet restores the baseline at its end.

- **Off by default (`F21.default`).** A new automation has the mode off, and the service advertises the feature.
  ```sh
  HA=$(control-automation fixture automation --kind callback --name qa-all-hands --field id)
  control-automation api GET "/v1/$HA" --expect 200 --check all_hands_mode eq false --check run_as_kind eq user --save F21.default/automation
  control-automation api GET /v1/capabilities --expect 200 --quiet --check features contains allHandsMode --save F21.default/capabilities
  ```
- **Only a service account's automation can turn it on (`F21.needs-service-account`).** The local user creates automations that run as itself, so both create endpoints and the PATCH refuse the mode, and nothing is stored.
  Requires: `F21.default`
  ```sh
  control-automation api POST /v1 --json '{"name":"qa-all-hands-on","trigger":{"type":"cron","schedule":"0 0 1 1 *"},"tarball_path":"https://qa.invalid/x.tgz","entrypoint":"bash run.sh","all_hands_mode":true}' --expect 422 --check detail.0.loc.1 eq all_hands_mode --check detail.0.msg contains 'Only an automation that runs as a service account can turn on All Hands Mode' --save F21.needs-service-account/create
  control-automation api POST /v1/preset/prompt --json '{"name":"qa-all-hands-on","prompt":"Create hello.txt","trigger":{"type":"cron","schedule":"0 0 1 1 *"},"all_hands_mode":true}' --expect 422 --check detail.0.loc.1 eq all_hands_mode
  control-automation state sql "SELECT count(*) AS n FROM automations WHERE name = 'qa-all-hands-on'" --check rows.0.n eq 0
  control-automation api PATCH "/v1/$HA" --json '{"all_hands_mode":true}' --expect 422 --check detail eq 'Only an automation that runs as a service account can turn on All Hands Mode' --save F21.needs-service-account/patch
  control-automation api GET "/v1/$HA" --expect 200 --check all_hands_mode eq false
  control-automation api PATCH "/v1/$HA" --json '{"all_hands_mode":false}' --expect 200 --check all_hands_mode eq false
  ```
  Sending `false` is accepted: it is the stored value.
- **Service lookup (`F21.lookup`).** Only the service key opens it, and a run of an automation without the mode is not enabled. Restores the baseline.
  Requires: `F21.default`
  ```sh
  HR=$(control-automation api POST "/v1/$HA/dispatch" --expect 201 --field id)
  control-automation run wait "$HA" --run-id "$HR" --status COMPLETED --timeout 120
  control-automation restart --service automation --env AUTOMATION_SERVICE_KEY=qa-service-key
  HORG=46d09c5c-7d7d-585f-8c37-a6b45a3de738
  control-automation api GET /v1/service/all-hands --auth none --header 'X-Service-API-Key: qa-service-key' --query org_id="$HORG" --query automation_id="$HA" --query run_id="$HR" --expect 200 --check enabled eq false --check run_as_user_id eq null --check run_active eq false --save F21.lookup/off
  control-automation api GET /v1/service/all-hands --auth none --query org_id="$HORG" --query automation_id="$HA" --query run_id="$HR" --expect 401 --check detail eq 'Invalid service API key' --save F21.lookup/missing-key
  control-automation api GET /v1/service/all-hands --auth none --header 'X-Service-API-Key: not-the-key' --query org_id="$HORG" --query automation_id="$HA" --query run_id="$HR" --expect 401
  control-automation api GET /v1/service/all-hands --auth key --query org_id="$HORG" --query automation_id="$HA" --query run_id="$HR" --expect 401 --check detail eq 'Invalid service API key'
  control-automation api GET /v1/service/all-hands --auth none --header 'X-Service-API-Key: qa-service-key' --query org_id="$HORG" --query automation_id="$HA" --expect 422 --check detail.0.loc.1 eq run_id
  control-automation api DELETE "/v1/$HA" --expect 204
  control-automation restart --service automation --reset-env
  control-automation api GET /v1/service/all-hands --auth none --header 'X-Service-API-Key: qa-service-key' --query org_id="$HORG" --query automation_id="$HA" --query run_id="$HR" --expect 503 --check detail eq 'Service authentication not configured' --save F21.lookup/unconfigured
  ```
- **Lookup for a service account's automation (`F21.lookup-enabled`), blocked.** Needs a deployment with the OpenHands server, which is where service accounts live: an automation of `$QA_ORG_ID` that runs as `$QA_SERVICE_ACCOUNT_ID` with the mode on, and a finished run of it.
  ```sh
  control-automation api GET /v1/service/all-hands --auth none --header "X-Service-API-Key: $QA_SERVICE_KEY" --query org_id="$QA_ORG_ID" --query automation_id="$QA_ALL_HANDS_AUTOMATION_ID" --query run_id="$QA_ALL_HANDS_RUN_ID" --expect 200 --check enabled eq true --check run_as_user_id eq "$QA_SERVICE_ACCOUNT_ID" --check run_active eq false
  ```
  While that run is `PENDING` or `RUNNING` the same call answers
  `run_active: true`.

## Gotchas

- Local mode has no service accounts: `run_as_user_id` is checked against the
  OpenHands server, which a local run does not have. So the mode cannot be
  turned on here, and a recipe that needs it on is blocked, not failing.
- The lookup never answers 404. An unknown automation or run, a run of another
  automation, an automation in another organization, a deleted one, one that
  runs as a person and one with the mode off all answer `enabled: false`.
- `enabled: true` is not the whole answer for the caller. The OpenHands server
  also requires `run_as_user_id` to be the conversation's owner, and refuses
  follow-ups while `run_active` is true.
- Local mode never configures `AUTOMATION_SERVICE_KEY`, so a fresh run answers
  503 until a bullet sets it with `restart --env` (as in F18 and F19).
- An OpenHands server paired with an older image of this service gets 404 from
  the route and treats the mode as off.
