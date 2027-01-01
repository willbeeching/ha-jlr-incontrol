# Working on this repository

An unofficial Home Assistant custom integration for Jaguar Land Rover
InControl. Read-only: it reads the car, it never commands it. One domain,
`jlr_incontrol`, living in `custom_components/jlr_incontrol/`.

## Non-negotiables

**Never commit secrets.** No credentials, tokens, VINs, PINs, the codes JLR
emails during sign-in, encrypted vehicle ids, or coordinates — not in code,
tests, fixtures, commit messages, issue replies or docs. All of it lives only
in the Home Assistant config entry at runtime. `redact.py` exists for
diagnostics; extend it rather than working around it.

**Be a polite client.** JLR's backend is not ours and the users are signed in
with their own accounts. Every poll interval, retry and reconnect in here was
chosen to stay quiet, and a change that talks to JLR more often needs a reason
better than "it would feel more responsive". Floors like `RESUBSCRIBE_FLOOR`
on the refresh button are there to stop a button press becoming a hammer.

**Stay read-only.** Remote control (lock, climate, charging, honk) was removed
in v1.4.0 and is not coming back by accident.

**Releases happen only when the maintainer asks.** Merging is not releasing.

## Local development

Four virtualenvs, one per CI lane. They are gitignored and may not exist in a
fresh container — rebuild them with `uv` if they are missing.

| venv | Python | What it is for |
| --- | --- | --- |
| `.venv-ha` | 3.14 | Tests against the latest core |
| `.venv-ha-min` | 3.13 | Tests against the oldest supported core (2025.8.0) |
| `.venv-lint` | 3.14 | black, isort, ruff, flake8 |
| `.venv-types` | 3.14 | mypy plus an unpinned core |

**Upgrade `uv` before building them.** The container ships an old `uv` whose
bundled Python list ends at a 3.14 release candidate, so it silently builds
`.venv-ha` on an RC and resolves a core months out of date — the exact trap the
`MAX_CORE_AGE_MONTHS` check in CI exists to catch. Run
`pip install --user --upgrade uv` first and use `~/.local/bin/uv`.

```sh
UV=~/.local/bin/uv
$UV venv --python 3.14 .venv-ha
$UV venv --python 3.13 .venv-ha-min
$UV venv --python 3.14 .venv-lint
$UV venv --python 3.14 .venv-types

$UV pip install --python .venv-ha/bin/python     -r requirements-test.txt
$UV pip install --python .venv-ha-min/bin/python -r requirements-test-min.txt
$UV pip install --python .venv-lint/bin/python   -r requirements-lint.txt
$UV pip install --python .venv-types/bin/python  -r requirements-types.txt homeassistant
```

## The checks

CI has eight named checks and all eight gate a merge. Run the first four
locally before pushing; the last four need the runner.

```sh
.venv-lint/bin/black --check custom_components/ tests/
.venv-lint/bin/isort --check-only custom_components/ tests/
.venv-lint/bin/ruff check custom_components/ tests/
.venv-lint/bin/flake8 custom_components/ tests/

.venv-ha/bin/python -m pytest -q \
  --cov=custom_components/jlr_incontrol \
  --cov-report=term-missing --cov-report=json --cov-fail-under=95
.venv-ha/bin/python scripts/coverage_gate.py
.venv-ha-min/bin/python -m pytest -q

.venv-types/bin/mypy custom_components/jlr_incontrol/
```

Both test lanes matter. The minimum lane runs the behaviour against core
2025.8.0, and it is the one that catches a helper this integration is not
entitled to use yet — `OptionsFlowWithReload` shipped here once while the
manifest claimed a core a year older than the release that introduced it.

`scripts/coverage_gate.py` enforces **95% per module**, not 95% overall.
`--cov-fail-under` is the number that hides one module rotting to nothing, so
both run.

mypy is Home Assistant's Platinum setting, spelled out in `pyproject.toml`
rather than inherited from `strict` so that relaxing one is visible. Its
`python_version = "3.14"` is core's floor, not this integration's — it does not
licence 3.14-only syntax here, and the imports lane enforces the real 3.13
floor.

## Versions and releases

- `custom_components/jlr_incontrol/manifest.json` carries the version; HACS
  reads it, not the tag, and the release workflow fails on a mismatch. Bump it
  in the same commit as the change.
- `hacs.json` carries the minimum core, asserted against the minimum import
  lane, so it cannot drift from `MIN_HA_VERSION` in `ci.yaml`.
- Release by `workflow_dispatch` on `release.yaml` with `version` (`v1.7.4`)
  and optional `notes`. Anything containing `beta` or `alpha` is marked a
  prerelease automatically.
- A commit body line starting `BREAKING:` is lifted whole into a warning
  section at the top of the release notes.
- Two archives ship, and they are not interchangeable: `jlr_incontrol.zip`
  wraps the directory for manual installs, `jlr_incontrol-hacs.zip` has the
  files at its root because HACS extracts straight into the integration
  directory. Shipping one file for both broke every HACS install in 1.6.1.

## Model choice: Opus orchestrates, cheaper models do the work

Subagent tokens are most of what an agent session costs. Opus (the main session) owns
the task; Sonnet and Haiku do the hands-on work it hands out. Pass `model` explicitly on
every subagent spawn: an omitted model inherits the parent's, which is Opus.

| Model | Owns |
|-------|------|
| **Opus** (the main session) | Planning and splitting the work, all design (below), writing briefs, reviewing every subagent's diff before it is pushed, root-causing hard bugs, and anything said to a person or posted on a PR or issue |
| **Sonnet** | Implementation once the design is settled, bug fixes with a known cause, writing tests, fixing CI or review findings once Opus has said what to change, and focused reviews of a bounded diff |
| **Haiku** | Read-only recon (where is X, who calls Y), reading CI logs to pull out the failure, mechanical edits (renames, regenerating files, applying lint fixes), and summarising long files or transcripts |

- **Design is always Opus.** That covers architecture, how the integration talks to the
  device or cloud API (polling or push, the coordinator, auth and token refresh), the
  entity and data model, and everything a person sees: config and options flows, entity
  names, translations and error messages. Sonnet can build what Opus has specified, but
  doesn't decide what it looks like or how it behaves.
- **Start at the cheapest model that can do the job.** Haiku for finding and reading,
  Sonnet for writing code. Move up a tier only when the cheaper one has failed or the
  brief can't be written down. Hand a hard problem back to Opus; don't hand it to Sonnet
  and hope.
- **Don't spawn for small work.** A lookup whose target you already know, or a fix of a
  few tool calls, is cheaper done inline than briefed.
- **Brief like a peer.** A subagent knows only its prompt. Give it the goal, the files,
  what has been ruled out, the rules in this file it must follow, the checks to run and
  what to report. A vague brief costs a second run.
- **One owner per file.** Don't edit or push while a subagent is working on the same
  files. Send follow-ups to the running agent rather than spawning a second one.
- **Run independent work in parallel**, in one message, and keep scopes from overlapping.
- **Opus verifies; it doesn't trust.** A subagent's report is a claim. Read the diff,
  check the commands it says it ran and their exit codes, then push or report.

## What is already settled about JLR's data

Re-deriving these has cost days. They are documented at length in
`docs/ENTITIES.md` and `docs/DATA_MODEL.md`.

- **Order status by the car's own report time.** The Data Hub sends one
  (`LAST_UPDATED_TIME` after mapping), and `_handle_status` keeps the newest;
  the stream and the REST reads overlap and either can arrive late. The
  InControl socket sent none — its envelope's `t` was delivery time, measured
  against a payload three hours old — which is why ordering used to be by
  odometer.
- **`ENGINE_COOLANT_TEMP` is latched at shutdown**, not live. It is not a
  usable "engine is running" signal and was wrongly used as one; coolant now
  decays on age instead.
- **No car has been observed reporting a running value in
  `VEHICLE_STATE_TYPE`.** Do not infer a running engine from it.
- **`KEY_ON_ENGINE_OFF` is not transient.** One car sat in it for fifteen
  hours. Anything that withholds readings while unsettled has to be
  asymmetric — withhold the reading that claims the car is open or unlocked,
  show the reassuring one — or it hides a dozen correct sensors.

## The JLR Data Hub

JLR's documented owner API (developer.jlr.com; the API reference is at
https://developer.jlr.com/api), and since 3.0.0 the only source. The
reverse-engineered InControl connection (`api.py`, `auth.py`, `portal.py`,
`telemetry.py`) was removed in 3.0.0, as announced in the 2.1.2 release notes
for 1 December 2026; 2.1.x is the last line with it, and it is in git history
from there. It is not coming back: its vehicle endpoints sit
behind JLR's app attestation, and the Data Hub is the owner API JLR document.

Canada was the first owner outside the UK and EU on the Data Hub: a Defender
there works, location included. Australia followed: a Defender works, possibly
declared with a UK or EU region (both November 2026). `docs/DATA_HUB.md` has
the user-facing detail; what matters when changing the code:

- `datahub.py` is the client (private_key_jwt sign-in, DPoP on REST),
  `stream.py` a minimal MQTT client, `datahub_link.py` the running link,
  `ranges.py` the unit of streamed ranges, and
  `vss.py` maps Data Hub signal names onto the status keys the InControl
  socket used, so entities upgraded from 2.x keep their ids and history.
  Laid side by side on real cars every value matched; keep it a renaming.
- Upgrading from 2.x is a config entry migration to minor version 2, which
  strips every InControl credential (`INCONTROL_KEYS`, the password among
  them). An entry that had no Data Hub link loads dormant: it reads nothing,
  raises the `incontrol_retired` repair, keeps its devices and entities, and
  refuses to let a device be deleted, because listing no cars is not
  evidence a car has gone. Linking from the options brings them back. Never
  start storing InControl credentials in an entry again.
- A link JLR refuse (`DataHubAuthError`) goes through `_signed_out`, which
  starts a reauth; at startup the coordinator raises `ConfigEntryAuthFailed`
  so setup stops retrying a refused token. Failures are logged once down and
  once back (`_went_down`, `_came_back`); do not add a warning per retry.
  A 429 is reported by the client itself (`on_rate_limited`, the link's
  `_slow_down`) before anything can catch it, and `_async_access_token`
  holds every REST read until the Retry-After has passed: do not leave a
  rate limit for each caller to pass on, as five handlers in turn lost it.
- Measured, not documented: access tokens last 5 minutes, the refresh token
  is offline with no expiry but rotates on every use (so renewal is behind
  `_token_lock`), the broker in the portal does not resolve, and
  the broker in the docs accepts only the client id as both MQTT username and
  client id, and only exact topics (no wildcards). Location is refused per
  car until the owner completes the car's declaration at data.jlr.com (sole
  or shared user, other drivers' consent) — confirmed on two cars, which went
  from refused to permitted straight after. Journeys were refused to owners
  until November 2026, then answered for two owners from 30 October 2026 on,
  oldest first, twenty to a page, each with start and end coordinates.
  `latest_journey` leaves them out of the last-journey sensors; the
  **Recent journeys** sensor keeps the last 20 with them, at owners' request
  (#63), its list kept out of the recorder with `_unrecorded_attributes` and
  rebuilt after a restart by the first journeys read, which fetches one more
  page only when the last is short of 20. A Range Rover's journey was listed at
  the first read, five minutes after the end-of-journey fix. From 16 December
  2026 JLR answered 404 to journeys for every car checked (#73), the endpoint
  unchanged in their docs; a car's registered journey sensors are built at
  startup anyway, the last-journey ones restoring their values and Recent
  journeys unknown, and a refusal is logged at info once down and once back.
  A restored last journey gives way only to one that ended at the same time or
  later (an older answer once replaced it), and an empty answer reads as a
  count of 0.
  The broker accepts the exact `/position` topic and delivers fixes on it,
  but only when a journey ends (about 34 seconds after), never during a drive,
  as JLR's own app hides position while driving. Status alone stays as the
  fallback layout for an account that refuses the topic.
  A session that ends on our own time limit is renewed at once, with the stream
  sensor left on; judge that on the reason as well as the length, which has
  connecting in it. One whose subscription is never confirmed is a failure.
  The stream delivers while a car is driven, about 16 seconds behind the car's
  own report time (measured on two cars, November 2026).
  The stream has one topic per data category, and JLR's catalog files every
  `TractionBattery` signal under `ev` (an owner read it from `/v1/categories`,
  #74). From 3.0.2 the link asks for `ev` too, for cars whose EV endpoint has
  answered; a Range Rover Sport PHEV's `TractionBattery.Range` was the first
  signal seen to arrive on it (22 December 2026). The layouts go
  status+position+ev, status+position, status+ev, status, then the wildcards:
  a refused filter drops the whole connection, and a refused `ev` must not cost
  position. The layout that works is kept by what it is without `ev`, so a car
  whose EV endpoint answers later gets it next session; a refused `ev` is left
  out for 24 hours (`_ev_topic_due`). A broker may instead refuse one filter in
  its SUBACK and stay connected (`on_refused`); that is only dropped from the
  topics diagnostics lists, with no retry. The stream waits for the first status
  and location reads, failed or not, to know which cars to ask for, unless the
  entry's `allowed` has an answer for every car from an earlier run, and none of
  them refused position (declaring a car and restarting would otherwise start on
  the old refusal). It is pruned with the vehicle list, and an answer
  that arrives for a car already gone is not kept. `allowed`
  only chooses topics: never load it into `self.ev`, which holds back a first
  status without battery data, and do not store the working layout with it, as
  one refusal would then outlive every restart. Position is left out per car
  JLR refuse it for, and the layout is chosen afresh whenever those cars change:
  one kept from when no car had position has nothing to fall back to. JLR's public catalog (`/v1/categories`, December 2026)
  marks only `status`, `ev` and `position` signals streamable; its `vin` filter
  answers by the `usership` it is sent, not by what the car is declared as. Messages on `ev` never
  count in `stats["fresh"]`, which is judged on a report time kept without them
  or the EV endpoint's reads (`_status_reports`): a report split across topics,
  `ev` first, or a car read while charging otherwise left its status "no newer". The stream token's `categories` claim is only
  reported in diagnostics (`stream_categories`). Do not gate on it: it listed all
  six categories, `ev` among them, for two cars JLR refuse `ev` for.
  REST and the stream name charging differently, so the newer reading wins
  across names (`vss.current_values`): a charging signal is outranked when a
  strictly newer one disagrees about plugged or charging (the plug flag and
  `IsCharging` then take the newer answer rather than vanishing, which left the
  entities unknown; the status and method are rebuilt from it), and the displayed
  charge gives way to the true one only when that is newer and more than 2
  points from the value that went with it (`beside`), which keeps the level
  from flapping between the two. `beside` is never a true charge from more than
  a minute after the displayed one, and without one the newer reading wins: a
  55 streamed two hours late was once shown over the 80 read since. An invalid
  charge gives way to a valid one at any age, and reads `UNKNOWN`, never
  missing, when there is none: a car with no charge key is set up without its
  battery entities.
  An I-Pace streams `Charging.Status` twice in every report, same millisecond
  (#92, 1 January 2027). Its owner saw NOTCONNECTED after each report and CHARGING
  after each read; the two values themselves were not captured, and are logged at
  debug from 3.0.6. Of two for one time the one that says more is kept
  (`status_weight`: a state, then unplugged, then nothing), and one that says less
  than what is on show waits `OTHER_STATUS_SECONDS` for another of its report,
  which may come in a message of its own. What is on show is the status as worked
  out, flags and all, and each report waits for its own (`_status_waits`): a newer
  one says nothing of whether the last is complete, as JLR deliver across each
  other. On every car: nothing in the first says
  that there is a second, and an unplugging shown for a moment sets off
  automations. `StateOfChargeRate` comes twice as well, on that car
  and a Range Rover Sport PHEV, and which of those to believe is not known.
  `_battery_streams` judges `current_values`, so it cannot differ from what is
  shown.
  What a car reports and what JLR say it is decide only which entities it is
  given, never which it loses. The entity registry is the record of what it was
  once seen to have, and `_prune` deletes only what nothing can fill any more
  (`vss.FILLABLE_KEYS`, each platform's `possible`). Judging a car again at each
  restart deleted sensors, with their names and settings, in five ways found in
  review of 3.0.2: a null charge, one left out, a status with only the VIN in it,
  a hybrid labelled petrol while its EV endpoint answered 404, and a diesel
  labelled petrol (JLR did call one that) while its AdBlue countdown read
  UNKNOWN. Do not add a condition that deletes.
  While any permitted car's shown charge and
  charging signals (`_BATTERY_PAIRS`) have not each arrived on the stream as a
  reading newer than the one held, the status loop stays at the 15-minute rate
  however fresh the stream looks (`_battery_awaits_stream`, #74); a streamed
  reading a newer REST one has outranked counts as not arrived. A REST read
  that brings a different, newer value takes that signal's credit back, and the
  interval is worked out after each read so that the same pass acts on it.
  Only a reading that says something counts (`vss.usable_battery`: a charge of
  0 to 100, a charging flag or status), for credit, for which signal of a pair
  is the one shown, and for outranking another: a null charge once put polling
  on the hourly rate. Any
  `TractionBattery` signal once counted, and a lone range or a rejected stale
  charge put polling on the hourly rate for good.
- The stream's messages are not the documented `{name, value, timestamp}`:
  the broker sends lists of `{dataType, description, signalName,
  signalTimestamp, signalValue, unit, vssIdentifier}`, numbers as text, and
  `signalTimestamp` as epoch milliseconds in text (`"1794167909000"`). Each of
  those went unread or untimed for a release; `_as_signal` and `_signal_time`
  are where they are read. Its `unit` is not REST's either, and for the
  odometer it is not even true: `TraveledDistance` is always labelled `km`,
  but has arrived in miles (a Defender's 19156, read as 11 miles in
  3.0.0-beta.2) and in metres (shown a thousand times too high by 2.1.4,
  #62), on one car both, a day apart. `_place_odometer` ignores the label.
  A reading within one of its units at or below the held odometer is that
  odometer rounded, and keeps it (with REST at 1,000.8 km, 1000 km is not
  1000 miles, 608 km ahead); otherwise it takes the scale (m, km, mi) that
  puts it least ahead, no further than the car could drive at 250 km/h
  since the last reading that fitted, plus one unit of the new reading and a
  slack for the held figure, never over 1,000 km; no time known counts as
  none passed. A whole km or mile that confirms the held figure restarts the
  clock and widens the slack to its unit, since the car may be up to that
  much past it; one to the metre, or one that moves the odometer, resets the
  slack to its own unit. Nothing held or nothing fitting waits for REST, and so
  does a reading that another scale puts nearer but behind: 1000 was 1,012 m
  behind 622 miles, too far to be the same, and passed as 1,000 miles.
  An odometer up to half a mile and a kilometre below the one on show, miles
  rounded up and kilometres cut off, is that one rounded down:
  what is shown stays, so the sensor never dips, but the lower figure is held
  beside it (`placed`) and the next is judged against that. Judged against the
  one shown, REST's own 1,000 km was too far below 622 miles, and became 1,000
  miles in review of #82.
  Non-finite numbers ("NaN", "1e400") are dropped before any
  arithmetic: they raised in rounding and closed the stream session. Ranges
  are not trustworthy either: a Range Rover Sport PHEV
  streamed `Vehicle.Powertrain.Range` as 374 labelled `km` beside a REST 600 km
  (374 miles is 602 km, #75), while other cars do send km. The unit is not worked
  out from the figure: nearest-wins, then the odometer, then a comparison with
  the next read were each wrong somewhere in eight rounds of review, because a
  range can honestly fall by 38%, a tank can be filled, and the stream and REST
  each arrive late. `ranges.py` learns it only from one report that both have,
  stamped in the same clock second. Over ten days of two cars a REST read after
  a streamed report never brought a newer time for it but once, by a second;
  that one is left for the next, because taking anything close as a match mixed
  up two reports. A known unit takes two reports running to change, and is not
  known in between. While it is not, REST's figure is shown. It is judged from the figures of the last three
  days by the car's own times, never from what came last or what was thought
  before, so no order of arrival changes it; keep it that way, and keep the
  tests that try every order. A figure that would be REST's own in the other
  unit is passed over until the next shared report, in case a car changes unit
  as the odometer has. Every range reading goes through that log and nowhere
  else, REST's nulls and other labels included, and for one time REST's comes
  first, then one labelled other than km, then the rest: a null held outside it
  let an older figure come back. A figure set aside has no part in anything, and
  with nothing left the sensor reads unknown. Service distances go through the same path.
  That Range Rover Sport PHEV sends each range twice in one report, say 500 and 311,
  both labelled km and stamped the same millisecond (23 December 2026): that is
  km and miles, and the km is shown with no REST needed (`_both_units`). Taken
  for two reports, they kept its unit unknown for good. Two figures for one time
  that are not one distance are still passed over. While any such pair is held
  (`in_both`), one alone waits for its other half or REST, except nought. Before
  one is, nothing says that a second is coming, so one alone is held off show for
  `OTHER_UNIT_SECONDS`: 400 km read 643.7 for as long as its 249 miles took. Its
  charging rate comes twice too, labelled `km/hr`, km first (#85), and goes through
  the same log with `rate=True`: km until REST shows otherwise, since no car has
  sent it in miles alone, and nought or less shown at once. A second rate for one
  time that is no match for the first is a correction and never waits, and a pair
  that matched is used up: the next message begins another rate, unless it is half
  of that pair sent twice, which begins nothing. That misreads a corrected pair
  that shares a figure with the one before (20 and 12, then 20 and 13, shows 13)
  until the next report. Nothing in the messages tells the two apart: leave it
  without a real car's messages to go by.
  Diagnostics list the unit found for each under `range_units`.
  Diagnostics list each signal's unit under `stats.units`.
- Every key, token, client id and account id stays in the config entry;
  `redact.py` covers them. Never put a real owner's readings in tests or
  comments — use made-up values of the same shape.

## Code conventions

- Comments explain **why**, usually by naming the thing that went wrong. If a
  guard looks redundant, the comment should say which incident it is for.
  Match that density; do not add comments that restate the line below.
- Line length 88, black and isort (black profile), ruff with `E F W I UP B SIM
  C4 RET PTH`.
- Flow schemas come from `probatio` on core 2026.10+ and `voluptuous` before
  it; `config_flow.py` imports whichever exists as `vol`. Don't add a bare
  `import voluptuous` — 2026.10 no longer depends on it directly, and its
  types reject voluptuous schemas. `tests/ha/test_forms_render.py` renders
  every form through the running core's own serialiser.
- Binary sensor polarity follows Home Assistant's device classes: for `LOCK`,
  on means unlocked; for `DOOR` and `WINDOW`, on means open. Note that the
  window helper tests `!= "CLOSED"`, not `== "OPEN"`.
- Behaviour that users can see belongs in `docs/` too — `ENTITIES.md` for what
  an entity does, `TROUBLESHOOTING.md` by symptom, `RECIPES.md` for automation
  examples. `quality_scale.yaml` claims should describe what the code actually
  does, not just say `done`.
- Tests live in `tests/` for the pure units and `tests/ha/` for anything
  needing a running Home Assistant. `tests/ha/doubles.py` holds the shared
  fakes; widen those rather than hand-rolling a payload per test. A test that
  re-implements the logic it is checking is not a test — drive it end to end.

## Dependencies

Dependabot watches GitHub Actions monthly and the pinned lint/test tooling
weekly. The pins are deliberate: a linter release should arrive as a pull
request that can be read and run, not fail an unrelated commit. Two pins are
explicitly held in `.github/dependabot.yml` with reasons —
`pytest-homeassistant-custom-component` in the minimum lane and `pycares` —
and bumping either breaks the lane on its own assertion.
