# Factories

A factory is a named group of automations. An organization creates one with a
name (addressed by its id; names need not be unique), renames it, lists and reads it with a count of its live
automations, and deletes it once no live automation belongs to it. An
automation joins a factory when it is created (`factory_id` on `POST /v1`,
`/v1/plugin-spec`, `/v1/preset/prompt` and `/v1/preset/plugin`), and changes or
leaves one through `PATCH /v1/{id}` with `factory_id`. `GET /v1/capabilities`
lists `factories` in `features`. `GET /v1?factory_id=` lists a factory's automations, and `GET /v1?in_factory=true|false` lists only the automations that are in a factory or in none, with `total` matching the rows. A fresh
install has no factory. The local user holds `manage_automations`, so the
permission refusals are not reachable here.

Source: `openhands/automation/factory_router.py`, `openhands/automation/router.py`, `openhands/automation/schemas.py`, `openhands/automation/models.py`

Routes: `POST /api/automation/v1/factories`, `GET /api/automation/v1/factories`,
`GET /api/automation/v1/factories/{factory_id}`,
`PATCH /api/automation/v1/factories/{factory_id}`,
`DELETE /api/automation/v1/factories/{factory_id}`,
`GET /api/automation/v1/factories/{factory_id}/outcome-keys`,
`PUT /api/automation/v1/factories/{factory_id}/outcome-keys/{key}`,
`DELETE /api/automation/v1/factories/{factory_id}/outcome-keys/{key}`,
`GET /api/automation/v1/factories/{factory_id}/pages/default`,
`PUT /api/automation/v1/factories/{factory_id}/pages/default`,
`GET /api/automation/v1/factories/{factory_id}/pages/default/card-options`,
`PATCH /api/automation/v1/factories/{factory_id}/pages/default/card-options/{placement_id}`,
`DELETE /api/automation/v1/factories/{factory_id}/pages/default/card-options/{placement_id}`,
`GET /api/automation/v1/service/factories`

## Sub-features

- `F19.create`: `POST /v1/factories` with only a `name` answers 201 with `id`, `name`, `automation_count: 0`, `created_at` and `updated_at`; a GET by id returns the same record, and a fresh install lists none.
- `F19.create-in`: `factory_id` on each create endpoint assigns the new automation; an unknown factory answers 404 `Factory not found`. A blank name, an unknown field (including `slug`) answer 422, and two factories may share a name.
- `F19.rename`: `PATCH /v1/factories/{factory_id}` changes `name` and bumps `updated_at`; the id stays, and a body that carries `slug` answers 422.
- `F19.outcome-keys`: `GET /v1/factories/{factory_id}/outcome-keys` reads the key registry, `PUT /v1/factories/{factory_id}/outcome-keys/{key}` creates or retypes a key, and `DELETE /v1/factories/{factory_id}/outcome-keys/{key}` removes an unused key; malformed keys or types answer 422 and in-use keys answer 409.
- `F19.pages`: `GET /v1/factories/{factory_id}/pages/default` returns the saved layout of the factory's page, with `cards: null` and `version: 0` until someone saves one; `PUT` replaces the whole layout and answers 409 `Someone else changed this page. Load it again.` when `version` is not the stored one. `cards: []` is an emptied page and `cards: null` goes back to the default; a card id is a declared id or `platform:<id>` and is not checked against the factory's declarations; a placement may carry an optional `placement_id` (the shape of a card id, at most 73 characters) so one card can be placed more than once; a placement without one is known by its `card_id`; an unknown size or setting, a repeated `placement_id or card_id`, a malformed `placement_id` or more than 100 cards answer 422. A declared card's metric-read fields with a field its outcome key cannot take (a `rate_of` the key does not allow, a `rate` headline on a level, a `group_by` finer than the key's period grain) answer 422 `view_not_supported`; undeclared and platform cards are not checked. A placement's `view` may also carry a `title` (whitespace trimmed, 1 to 80 characters) that replaces the card's declared title, and a `footer` (`count`, `total`, `as_of` or `none`); services that accept them list `factoryPageCardDisplay` in `GET /v1/capabilities`. A view's `chart` is `none`, `sparkline` or `bars` and its `headline` is `window_total`, `rate`, `last` or `last_full_bucket`; a `chart` or a `last_full_bucket` headline needs the card's `group_by` (declared, or in the same view) and answers 422 `view_not_supported` without it. A declared card's `sizes` list limits the `size` a placement may take. A card declaration (`factory.metrics.cards`) may carry `link {url}` (an `https://` URL or a path starting `/`) and `sizes` on a metric card, and `display.footnote` and `display.count_unit` on a metric card; the preflight refuses them elsewhere. The layout stores only `size`; every other `view` field is deprecated on the layout and is a card option (`F19.card-options`). A `PUT` that sends one saves it as the placement's option (a value sets it, `null` clears it, a field left out keeps the saved option), except for a card the factory does not declare (not a `platform:` card), whose options are not saved, and a `GET` returns each placement's saved options merged into its `view`. A page nobody arranged reads `cards: null` until one of its placements has options; then `GET` lists the default layout Canvas draws (the declared cards it can draw, else the `platform:` cards) with those options, still at `version: 0`, and stores nothing.
- `F19.card-options`: `GET /v1/factories/{factory_id}/pages/default/card-options` lists the saved options of the page's placements, each `{placement_id, card_id, options}`; a placement nobody changed is not listed. `PATCH .../card-options/{placement_id}` with `{"options": {...}}` sets the fields it names (a placement view's fields except `size`, so `title` and `footer` too, with the same rules as on the layout) and clears a field sent as `null`, so a card falls back to its declaration, and a placement left with no option has no row; `DELETE` resets one placement (204 whether or not it had options). A placement is its `placement_id`, or its `card_id` when the layout gave it none, and the default layout's placements are card ids. `size` is a layout field and answers 422, as does an option the card's outcome key cannot take (`view_not_supported`). A placement that is not on the saved layout, or a card the factory does not declare, answers 404. Writes of different placements never conflict, and a layout save does not conflict with an options write. Reads (`POST .../reads` and the stream) take, per placement, the declaration's `default_view`, then the layout's `view`, then the saved options, then the request's `view`; a saved field the key cannot take is skipped. A layout save deletes the options of placements it removed, and a spec update deletes those of cards it removed. Reading needs `view_automations`, writing `manage_automations`.
- `F19.assign`: `PATCH /v1/{id}` with `factory_id` assigns the automation, a second factory moves it, `null` removes it, and omitting the field leaves it; every automation response carries `factory_id`, and an unknown factory id answers 404 `Factory not found`.
- `F19.list-filter`: `GET /v1?factory_id=<id>` returns only that factory's live automations, and the factory's `automation_count` counts the same ones; `in_factory=true` keeps only automations in a factory, `in_factory=false` only those in none, `total` follows the filter, and `in_factory=false` with a `factory_id` is an empty list.
- `F19.delete`: `DELETE /v1/factories/{factory_id}` answers 409 `Factory has N live automations; remove them from it first` while any live automation belongs to it, and 204 once none does; the factory is then 404 and a new factory with the same name gets a new id.
- `F19.lookup`: `GET /v1/service/factories?org_id=<org>&id=<id>...` with the service key answers 200 `{"factories": [{"id", "org_id"}]}` holding only the requested ids that exist in that org; a missing or wrong `X-Service-API-Key` answers 401, no configured service key 503, and more than 100 ids 422.
- `F19.audit`: each `factory_id` change appears in `GET /v1/{id}/changes` with `factory_id` in `changed_fields`.

## How to get to it (agent POV)

- REST: the five factory routes above plus `factory_id` on the create endpoints, `PATCH /v1/{id}` and
  as a `GET /v1` filter, all behind the local API key (`X-Session-API-Key` or
  `Authorization: Bearer`). Create, rename, delete and a `factory_id` change
  need `manage_automations` (the local user has it); reads need
  `view_automations`.
- CLI: `control-automation api POST /v1/factories --json '{"name":"..."}'`.
- A factory made through this API has no description (`null`) or other
  attribute, and no built-in default. Only a factory spec install sets
  `description`, from the plugin's `FACTORY.md`. The name matches in any case
  (`factory.md`, `Factory.md`); with several spellings the first in ASCII order
  wins and preflight warns about the rest.
- Git sync neither writes nor reads `factory_id`.
- Enterprise reads factories through `GET /v1/service/factories`, with
  `X-Service-API-Key: <AUTOMATION_SERVICE_KEY>` (its `AUTOMATIONS_SERVICE_KEY`),
  to confirm a factory exists. After a delete this service tells Enterprise
  with `POST .../factories/{id}/deleted`; local mode has no Enterprise server,
  so nothing is sent and a recipe cannot observe it (the unit tests do).
- A run of an automation that belongs to a factory gets
  `AUTOMATION_FACTORY_TOKEN` in cloud mode when the service key is set; local
  mode never does.

## Driving it with control-automation

Preconditions:

- A live run (`launch --new`) and a clean `doctor`. No LLM, no network.
- Factory names are prefixed `qa-`. The automations use an external
  `tarball_path` that is never fetched, so no upload is needed.

- **Create and read (`F19.create`).** One name is enough.
  ```sh
  control-automation api GET /v1/factories --expect 200 --check total eq 0 --check factories len-eq 0
  F1=$(control-automation api POST /v1/factories --json '{"name":"QA Factory One"}' --expect 201 --check name eq 'QA Factory One' --check automation_count eq 0 --check slug missing --save F19.create/create --field id)
  control-automation api GET "/v1/factories/$F1" --expect 200 --check automation_count eq 0 --check description missing --save F19.create/get
  control-automation api GET /v1/factories --expect 200 --check total eq 1 --check factories.0.id eq "$F1"
  ```
  The first list is empty only on a fresh run; a run that already holds
  factories reports their count there instead.
- **Input rules and duplicate names (`F19.create-in`).** Bad input is refused; a repeated name is allowed.
  ```sh
  control-automation api POST /v1/factories --json '{"name":"qa","slug":"x"}' --expect 422 --check detail.0.type eq extra_forbidden
  control-automation api POST /v1/factories --json '{"name":"   "}' --expect 422
  control-automation api POST /v1/factories --json '{"name":"qa","description":"x"}' --expect 422 --check detail.0.type eq extra_forbidden
  F2=$(control-automation api POST /v1/factories --json '{"name":"QA Two"}' --expect 201 --field id)
  F2B=$(control-automation api POST /v1/factories --json '{"name":"QA Two"}' --expect 201 --check id ne "$F2" --field id)
  control-automation api DELETE "/v1/factories/$F2B" --expect 204
  CID=$(control-automation api POST /v1 --json "{\"name\":\"qa-factory-created\",\"factory_id\":\"$F2\",\"trigger\":{\"type\":\"cron\",\"schedule\":\"0 0 1 1 *\"},\"tarball_path\":\"https://qa.invalid/x.tgz\",\"entrypoint\":\"bash run.sh\"}" --expect 201 --check factory_id eq "$F2" --field id)
  control-automation api POST /v1 --json '{"name":"qa-factory-unknown","factory_id":"00000000-0000-4000-8000-000000000000","trigger":{"type":"cron","schedule":"0 0 1 1 *"},"tarball_path":"https://qa.invalid/x.tgz","entrypoint":"bash run.sh"}' --expect 404 --check detail eq 'Factory not found'
  control-automation api DELETE "/v1/$CID" --expect 204
  ```
- **Rename (`F19.rename`).** The name changes and the id does not.
  Requires: `F19.create`, `F19.create-in`
  ```sh
  control-automation api PATCH "/v1/factories/$F2" --json '{"name":"QA Two Renamed"}' --expect 200 --check name eq 'QA Two Renamed' --check id eq "$F2" --save F19.rename/rename
  control-automation api PATCH "/v1/factories/$F2" --json '{"name":"x","slug":"other"}' --expect 422 --check detail.0.type eq extra_forbidden
  control-automation api GET "/v1/factories/$F2" --expect 200 --check name eq 'QA Two Renamed'
  control-automation api GET /v1/factories/other --expect 422
  ```
- **Outcome-key registry (`F19.outcome-keys`).** Keys are managed through the factory subresource, not through factory rename.
  Requires: `F19.create`
  ```sh
  control-automation api GET "/v1/factories/$F1/outcome-keys" --expect 200 --check score missing --save F19.outcome-keys/list-empty
  control-automation api PUT "/v1/factories/$F1/outcome-keys/score" --json '{"type":"number"}' --expect 200 --check outcome_keys.score.type eq number --save F19.outcome-keys/put
  control-automation api GET "/v1/factories/$F1/outcome-keys" --expect 200 --check score.type eq number
  control-automation api DELETE "/v1/factories/$F1/outcome-keys/score" --expect 204 --save F19.outcome-keys/delete
  control-automation api PUT "/v1/factories/$F1/outcome-keys/bad key" --json '{"type":"number"}' --expect 422
  control-automation api PUT "/v1/factories/$F1/outcome-keys/score" --json '{"type":"invalid"}' --expect 422
  ```
- **Page layout (`F19.pages`).** The layout is saved whole, and a save names the version it started from.
  Requires: `F19.create`
  ```sh
  control-automation api GET "/v1/factories/$F1/pages/default" --expect 200 --check cards eq null --check version eq 0 --save F19.pages/never-saved
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":[{"card_id":"merged-prs","view":{"size":"large"}},{"card_id":"platform:runs"}],"version":0}' --expect 200 --check version eq 1 --check cards.0.card_id eq merged-prs --check cards.0.view.size eq large --check cards.1.card_id eq platform:runs --save F19.pages/put
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":[],"version":0}' --expect 409 --check detail eq 'Someone else changed this page. Load it again.' --save F19.pages/conflict
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":[],"version":1}' --expect 200 --check version eq 2 --check cards len-eq 0
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":null,"version":2}' --expect 200 --check version eq 3 --check cards eq null
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":[{"card_id":"merged-prs","view":{"size":"medium"}}],"version":3}' --expect 422
  ```
  The layout goes away with the factory. A read-only member's 403 on `PUT`
  is covered by the unit tests.
- **Card options (`F19.card-options`).** One placement's saved options change on their own, without the layout's version.
  Requires: `F19.create`
  ```sh
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":[{"card_id":"platform:runs","placement_id":"platform:runs-a"},{"card_id":"platform:runs","placement_id":"platform:runs-b"}],"version":0}' --expect 200
  control-automation api GET "/v1/factories/$F1/pages/default/card-options" --expect 200 --check options len-eq 0 --save F19.card-options/none
  control-automation api PATCH "/v1/factories/$F1/pages/default/card-options/platform:runs-a" --json '{"options":{"window":"7d"}}' --expect 200 --check options.window eq 7d --check card_id eq platform:runs --save F19.card-options/patch
  control-automation api PATCH "/v1/factories/$F1/pages/default/card-options/platform:runs-b" --json '{"options":{"window":"30d"}}' --expect 200 --check options.window eq 30d
  control-automation api PATCH "/v1/factories/$F1/pages/default/card-options/platform:runs-b" --json '{"options":{"title":"  Runs this month ","footer":"as_of"}}' --expect 200 --check options.title eq 'Runs this month' --check options.footer eq as_of --check options.window eq 30d
  control-automation api PATCH "/v1/factories/$F1/pages/default/card-options/platform:runs-b" --json '{"options":{"footer":"sum"}}' --expect 422
  control-automation api PATCH "/v1/factories/$F1/pages/default/card-options/platform:runs-a" --json '{"options":{"size":"large"}}' --expect 422
  control-automation api PATCH "/v1/factories/$F1/pages/default/card-options/missing" --json '{"options":{"window":"7d"}}' --expect 404
  control-automation api PATCH "/v1/factories/$F1/pages/default/card-options/platform:runs-a" --json '{"options":{"window":null}}' --expect 200 --check options eq '{}'
  control-automation api GET "/v1/factories/$F1/pages/default/card-options" --expect 200 --check options len-eq 1 --check options.0.placement_id eq platform:runs-b
  control-automation api DELETE "/v1/factories/$F1/pages/default/card-options/platform:runs-b" --expect 204
  # An older client saves options through the layout and reads them back from it.
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":[{"card_id":"platform:runs","placement_id":"platform:runs-a","view":{"size":"large","title":"Runs"}}],"version":1}' --expect 200 --check cards.0.view.title eq Runs --save F19.card-options/legacy-put
  control-automation api GET "/v1/factories/$F1/pages/default/card-options" --expect 200 --check options.0.options.title eq Runs
  control-automation api PUT "/v1/factories/$F1/pages/default" --json '{"cards":[{"card_id":"platform:runs","placement_id":"platform:runs-a","view":{"size":"small"}}],"version":2}' --expect 200 --check cards.0.view.title eq Runs --check cards.0.view.size eq small --save F19.card-options/legacy-keeps
  ```
- **Assign, move and clear (`F19.assign`).** Membership is a PATCH of the automation; the response and a GET carry it.
  Requires: `F19.create`, `F19.create-in`
  ```sh
  AID=$(control-automation api POST /v1 --json '{"name":"qa-factory-member","trigger":{"type":"cron","schedule":"0 0 1 1 *"},"tarball_path":"https://qa.invalid/x.tgz","entrypoint":"bash run.sh"}' --expect 201 --check factory_id eq null --field id)
  control-automation api PATCH "/v1/$AID" --json "{\"factory_id\":\"$F1\"}" --expect 200 --check factory_id eq "$F1" --save F19.assign/assign
  control-automation api PATCH "/v1/$AID" --json "{\"factory_id\":\"$F2\"}" --expect 200 --check factory_id eq "$F2"
  control-automation api PATCH "/v1/$AID" --json '{"name":"qa-factory-member-2"}' --expect 200 --check factory_id eq "$F2"
  control-automation api GET "/v1/$AID" --expect 200 --check factory_id eq "$F2"
  control-automation api PATCH "/v1/$AID" --json '{"factory_id":"00000000-0000-4000-8000-000000000000"}' --expect 404 --check detail eq 'Factory not found' --save F19.assign/unknown
  control-automation api PATCH "/v1/$AID" --json "{\"factory_id\":\"$F1\"}" --expect 200 --check factory_id eq "$F1"
  ```
  Leaves the automation in `qa-factory-one`.
- **List filter and count (`F19.list-filter`).** The filters and the factory's count agree.
  Requires: `F19.assign`
  ```sh
  control-automation api GET /v1 --query factory_id="$F1" --expect 200 --check total eq 1 --check automations.0.id eq "$AID" --check automations.0.factory_id eq "$F1" --save F19.list-filter/filtered
  control-automation api GET /v1 --query factory_id="$F2" --expect 200 --check total eq 0 --check automations len-eq 0
  control-automation api GET "/v1/factories/$F1" --expect 200 --check automation_count eq 1
  control-automation api GET "/v1/factories/$F2" --expect 200 --check automation_count eq 0
  control-automation api GET /v1 --query in_factory=true --query factory_id="$F1" --expect 200 --check total eq 1 --check automations.0.id eq "$AID" --save F19.list-filter/in-factory
  control-automation api GET /v1 --query in_factory=true --query factory_id="$F2" --expect 200 --check total eq 0
  control-automation api GET /v1 --query in_factory=false --query factory_id="$F1" --expect 200 --check total eq 0 --check automations len-eq 0 --save F19.list-filter/contradiction
  control-automation api GET /v1 --query in_factory=true --expect 200 --check total ge 1
  control-automation api GET /v1 --query in_factory=maybe --expect 422
  ```
  `in_factory=true` counts every automation in any factory, so on a run that
  already holds other factories its total is higher than the one recipe
  automation; the checks above pin it with `factory_id` or `ge`.
- **Delete (`F19.delete`).** Refused while a live automation belongs to the factory, allowed after it is removed from it.
  Requires: `F19.list-filter`
  ```sh
  control-automation api DELETE "/v1/factories/$F1" --expect 409 --check detail eq 'Factory has 1 live automation; remove them from it first' --save F19.delete/refused
  control-automation api PATCH "/v1/$AID" --json '{"factory_id":null}' --expect 200 --check factory_id eq null
  control-automation api GET /v1 --query in_factory=true --query factory_id="$F1" --expect 200 --check total eq 0
  control-automation api DELETE "/v1/factories/$F1" --expect 204 --save F19.delete/deleted
  control-automation api GET "/v1/factories/$F1" --expect 404 --check detail eq 'Factory not found'
  F1B=$(control-automation api POST /v1/factories --json '{"name":"QA Factory One"}' --expect 201 --check id ne "$F1" --field id)
  control-automation api DELETE "/v1/factories/$F1B" --expect 204
  control-automation api DELETE "/v1/factories/$F2" --expect 204
  ```
  Leaves no factory behind. A soft-deleted automation does not block the
  delete; it is detached in the same transaction.
- **Service lookup (`F19.lookup`).** Only the service key opens it, and only ids that exist in the org come back. Restores the baseline.
  Requires: `F19.create`
  ```sh
  control-automation restart --service automation --env AUTOMATION_SERVICE_KEY=qa-service-key
  LORG=46d09c5c-7d7d-585f-8c37-a6b45a3de738
  LF=$(control-automation api POST /v1/factories --json '{"name":"QA Lookup"}' --expect 201 --field id)
  control-automation api GET /v1/service/factories --auth none --header 'X-Service-API-Key: qa-service-key' --query org_id="$LORG" --query id="$LF" --query id=00000000-0000-4000-8000-000000000000 --expect 200 --check factories len-eq 1 --check factories.0.id eq "$LF" --check factories.0.org_id eq "$LORG" --save F19.lookup/found
  control-automation api GET /v1/service/factories --auth none --header 'X-Service-API-Key: qa-service-key' --query org_id=00000000-0000-4000-8000-000000000000 --query id="$LF" --expect 200 --check factories len-eq 0
  control-automation api GET /v1/service/factories --auth none --query org_id="$LORG" --query id="$LF" --expect 401 --check detail eq 'Invalid service API key' --save F19.lookup/missing-key
  control-automation api GET /v1/service/factories --auth none --header 'X-Service-API-Key: not-the-key' --query org_id="$LORG" --query id="$LF" --expect 401
  control-automation api DELETE "/v1/factories/$LF" --expect 204
  control-automation restart --service automation --reset-env
  control-automation api GET /v1/service/factories --auth none --header 'X-Service-API-Key: qa-service-key' --query org_id="$LORG" --query id="$LF" --expect 503 --check detail eq 'Service authentication not configured' --save F19.lookup/unconfigured
  ```
  The over-100-ids refusal (422) needs 101 query parameters and is covered by
  the unit tests.
- **Change audit (`F19.audit`).** Each membership change is one change row listing `factory_id`.
  Requires: `F19.assign`
  ```sh
  control-automation api GET "/v1/$AID/changes" --expect 200 --check changes.0.changed_fields contains factory_id --save F19.audit/changes
  ```

## Gotchas

- The `id` is the only handle for a factory, in URLs and for other services.
  A deleted factory's id is never handed out again.
- Changing `factory_id` is a factory-level act: it needs `manage_automations`
  even for the automation's own creator, unlike the other fields of a PATCH,
  and on every create endpoint that accepts `factory_id`. Resending the stored
  value is not a change. Any PATCH of an automation that is in a factory needs
  the permission too. A draft stores the field but its hidden test-run
  automation never carries it, so a draft cannot block a factory delete; a draft
  naming an unusable factory validates as `factory_id_403`/`factory_id_404`.
  Re-enabling an installed template with a different `factory_id` is 409.
  The local key holds the permission, so those refusals need an org member
  and are covered by the unit tests, not here.
- `automation_count` and the delete check count live (not soft-deleted)
  automations only, in any state, including drafts.
- `GET /v1/factories` pages with `limit` (1 to 100) and `offset` like the
  webhook list, newest first.
