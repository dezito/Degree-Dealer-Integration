# Degree Dealer AI tools

Degree Dealer can answer questions for an AI conversation agent in Assist, for example "why is the bedroom cold?" or
"when does the night setback end?". The agent looks the answer up in what Degree Dealer has already worked out. The
read-only tools only read: they cannot change a setting, call a service or start a calculation. A second, separately
ticked API can make a few changes to the house mode and to one room's boost; it is described in its own section below.

## Setup

1. Choose the conversation agent in **Settings → Voice assistants** and open its settings.
2. Under **Control Home Assistant** (the APIs the agent may use), tick **Degree Dealer**.
3. Only if the assistant may change the house, also tick **Degree Dealer (may make changes)**. It is off by default.

Nothing is sent by the integration itself, and nothing happens unless you tick it. The API is registered as soon as a
Degree Dealer entry starts setting up, once for the whole Home Assistant, whatever the number of houses. It stays
registered while the entry is unloaded, reloaded or fails to set up. It is removed only when the last Degree Dealer
entry is removed; a disabled entry still counts, as it may be enabled again.

## Limits

- Untick **Degree Dealer** and **Degree Dealer (may make changes)** under the agent's APIs before you remove the
  integration or disable its entry. Home Assistant fails the agent while a ticked API is missing.

## Example questions

- "Why is the bedroom cold?" (`degree_dealer_status`)
- "Is the heating on in the living room, and what is its target?" (`degree_dealer_status`)
- "Are any windows open, or is there a problem with the heating?" (`degree_dealer_status`)
- "When does the night setback start, and when is the house warm again?" (`degree_dealer_plan`)
- "When does the holiday end?" (`degree_dealer_plan`)
- "How much did the lower temperatures save this year?" (`degree_dealer_savings`)

If there are several houses, the agent can name one (the entry's title). Without a name it answers for all of them.

## The tools

| Tool | What it returns |
| --- | --- |
| `degree_dealer_status` | The house mode (auto, home, away or holiday) and whether the control is on; the outdoor and indoor temperature; the holiday's end; each room's temperature, setpoint, target, and where the target comes from (`target_source`: `plan`, `boost` or `manual`, with `target_until` for a boost or a change by hand). `manual_waiting` is true while a change by hand is kept but not in effect: it waits (the heating rests, the house is away), or a boost is ahead of it. Also: whether Degree Dealer controls the room, the plan's reason (`plan_reason`), whether the thermostat does not respond, the valve demand, the extra heat source (`heater`: whether it is configured, whether Degree Dealer switched it on as `run_by_degree_dealer`, and its `reason`), whether a stove or shower is heating the room (`other_heat_detected`), an open window; the problems with the heating. |
| `degree_dealer_plan` | Tonight's setback: whether it applies and why not (`applies`, `applies_reason`), who applies it (`applied_by`), its depth, whether it is fixed or only previewed, when it recovers and when the house is warm again, the heat-up rate and whether it is learnt; a heat-up after a night that has ended (`heating_up_now`); the planned temperatures for the next days as stretches with their times and reasons (at most 48, with `basis`); the holiday's end, and when the heat-up for it starts early (only the heat-up starts early: the end itself is unchanged). |
| `degree_dealer_savings` | The heat and its cost per year, in total and per month, and what the lower temperatures saved. The saving, the cost without the lowering and the percentage are **estimates** (listed in `estimated_fields`); the cost is the metered heat times today's heat price (`cost_basis`). |
| `degree_dealer_change` (second API, ticked separately) | Changes only: the house mode to holiday with an end, or back to auto; a boost for one room, and ending it. Always two calls: a preview with a code first, then the change. See the section below. |

Temperatures are in °C. Times are local and carry their offset.

## Answers when figures are missing

Each house has `available` and, when the figures are there, `calculated_at` (when they were worked out). When
`available` is false, the answer gives a `reason` and no figures. The reasons:

- `no_house`: no Degree Dealer entry is set up.
- `unknown_house`: the name matches no house; `valid_names` lists them.
- `not_loaded`: the entry exists but is not loaded (unloaded, reloading or failed to set up).
- `not_calculated_yet`: the first calculation has not finished.
- `unavailable`: the figures could not be published; the integration carries on without them.
- `update_failed`: the last update failed.
- `stale`: the last calculation is more than 15 minutes old.
- `not_measured_yet`: there is no metered history for the savings.
- `error`: the tool failed; nothing is said about why.

Within an available house, some fields can be null with a reason:

- `rooms_reason` and `outlook_reason` are `control_not_updated` when the thermostat control has not finished its last
  update. Rooms and the plan's stretches then are not given; the night and the savings still are.
- `outlook_reason` is `not_worked_out` when working out the plan's stretches failed; the stretches are then empty.
- `night.applies_reason` is `holiday`, `away_mode` or `summer_stop` when no setback happens. Then the night's depth,
  times and heat-up are null, and no heat-up after the night is given. The control being off is not such a reason:
  `night.applied_by` is `own_automation_if_any` then, and the figures are still given, as the user's own automation may
  apply them.
- A room's `target` is null unless Degree Dealer controls the room now. With the control off, `would_be_target` is what
  it would set.
- `heater.reason` is `not_allowed_now` only for the reason `nobody_home`, which is never given as such: it can show that
  nobody is home, and with the rooms at `day` an expected return.
- `heater.reason` `manual` means somebody else switched the extra heat source on: Degree Dealer leaves it alone until it
  is off.

A plan is not a measurement, and a saving is an estimate. The tools never invent a figure: a missing one is null or
comes with a reason.

## What is never shared with the tools

A room removed from the house is absent from the status tool. A room with only its thermostat control off is listed,
with `controlled: false`.

Who is at home, where they are, when they were last seen, and when they are learnt to be out are never given to the
tools. Entity ids are not given either. `lowered` is used only when presence lowers the room: if every room is
`lowered`, nobody is home; if one is, nobody is in it. Targets below the plan can show the same. The tools do not say
so and do not claim otherwise.

## Changes the assistant may make (separate tick)

The second API, **Degree Dealer (may make changes)**, is ticked on its own and is off by default. It can change only:

- the house mode to **holiday**, with an end you give (at most 60 days ahead, with its UTC offset), or back to **auto**;
- **boost** one named room by the raise and minutes set in the Degree Dealer settings, and **end** that boost.

Nothing else is reachable: not the other modes, the settings, the valves, the heat sources, the prices or the limits.

How a change is made, always in two calls:

1. The assistant asks without a confirmation. Nothing changes. It gets a **preview**: the values from and to, what else
   happens (every controlled room kept at the holiday temperature, the early heat-up before a holiday's end, a change by hand
   that may end), the way back with the old mode and end, and a **code** valid for 5 minutes.
2. The assistant reads the preview to you and waits for a clear yes in a new message. Then it calls again with the same
   values and the code. The change is made only if the house is still in the state the preview was made in. Otherwise
   nothing is written and a new preview is given.

Each code is single use. A code that is expired, used already, sent with other values, or sent for another house is
refused. A new preview makes an older code for the same action and room invalid; codes for other actions or rooms stay valid.

Who may change: the user who asks must be known and must have the dashboard's own control of the entities that change
(the house mode and the holiday's end, or the room's boost switch). A user that is not known to Home Assistant, or has no
such control, is refused. When the conversation has no user at all, this check cannot apply: ticking the API is then the
owner's decision.

Control off: a holiday and a change to auto are offered, with the effects named in the preview: Degree Dealer sends nothing
to the thermostats now, the calculated targets and the outlook change, and it takes effect when the control is switched on.
A plant control that is switched on separately follows these targets too. A boost is refused while the control is off, as
on the dashboard.

Refusals, each with a reason:

- `no_house`, `unknown_house`, `ambiguous_house` (several houses and no name, or two with the same name: never "all" and
  never the first), `not_loaded` (the house is not set up: nothing is written).
- `not_calculated_yet`, `error` (an unexpected fault: nothing is said about why).
- `unknown_action`, `end_required`, `naive_or_invalid_end` (no UTC offset, or an impossible date), `end_in_past`,
  `end_too_far` (more than 60 days), `room_required`, `unknown_room`, `ambiguous_room`.
- `control_off` (boost only), `room_off`, `boost_running` (with its end), `boost_ending` (the last boost has run out and is cleared at the next update: try again then), `no_boost`, `not_known_yet` (the room's
  temperature is not known yet), `already_auto`, `already_holiday` (this holiday is already set, with its `end`: nothing to change).
- `not_allowed` (no such user, or no control of the entities), `entity_missing` (an entity the change needs is not there).
- `rate_limited`: 10 applied changes an hour per house.
- `code_unknown` (wrong, used or replaced), `code_expired` (after 5 minutes, also checked again after a wait),
  `code_for_someone_else` (another conversation agent, platform or user), `values_differ` (the action, room or end differ from the preview; the code is used up),
  `state_changed` (the house changed since the preview: a new preview with a new code is given, nothing is written).
- `failed` (the write failed; `rolled_back` says whether what it had changed was put back; `changed` can be `true` with `failed` when the rollback did not succeed, and `reported_now` then shows the change that is still in place), `not_as_asked` (the house, read
  back, does not show the change; `reported_now` shows what is set), `house_reloaded` (the house was reloaded or unloaded
  while the change waited: nothing is written). A change that was already written when the house was reloaded is reported as
  `changed: true` with `reloaded: true`; look at the house on the dashboard.

A successful change returns `changed: true`, what was done, and `reported_now`: the state read back. It also says
`thermostats_confirmed: false`: Degree Dealer does not confirm that the thermostats or the plant have obeyed.

The way back is the old mode and end (or the old boost), named in the preview. **Auto** is not the way back of every mode:
a house that was **home** or **away** by hand, or an earlier holiday, is set back on the dashboard with the mode and end the
preview names. **Holiday** is undone by setting the old mode back. A **boost** ends with `end_boost`; a boost that was ended
early is started again with the settings' raise and minutes. A change by hand in a room may end when the mode changes; it does not come back by itself.

A holiday whose end is inside the heat-up time ends early at once: the house goes to auto and heats up for its end, and the
preview says so. The end is then kept as the house's arrival, not as a holiday.

Where the changes are kept: the codes, the rate limit and the change log live in memory, for each house. A reload or a
restart of Home Assistant drops them, so a code from before is then refused. Failed attempts and attempts that were not as asked are in the log too (with their `result`), and every attempt that reached
the write counts towards the limit. The change log is shown by the status
tool as `changes_made_by_assistant` (time, what, old and new value), only for changes the assistant made, not for those
you made on the dashboard.

What the assistant may say: it reads the preview, and after the change it reads back what is set. It does not claim
that a thermostat has obeyed.

**Honest note:** Home Assistant cannot prove that a person said yes. The code only guarantees that a preview was made
first and that the values did not change in between. Whoever can talk to the assistant can ask for a preview, so keep
the assistant to people you trust, and do not let it confirm a change on its own.

Examples:

- "Put the house on holiday until 10 January at 18:00." (the assistant previews; you answer yes; it applies)
- "Back to auto, please." (preview names the mode it replaces)
- "Boost the living room." and "End the boost in the living room."

## Privacy

What the tools can give to the AI:

- the house's title (the name of the entry, as you named it), and the room names, which can be people's names;
- the house mode and the holiday's end, the outdoor and indoor temperatures;
- each room's temperature, target, valve demand and whether a window is open;
- whether a stove or shower is heating a room (`other_heat_detected`, learnt, so it can show a shower or a lit stove);
- the extra heat source of a room: whether it is configured, whether Degree Dealer switched it on (`run_by_degree_dealer`), and its reason;
- the times and temperatures of the night setback and the planned stretches;
- the open windows and the problems with the heating;
- the house's heat use and cost, and the estimated savings.
- the change log of the changes the assistant made: the time, what changed, and the old and new values.

- With a **cloud** AI, the answers go to that provider.
- With a **local** AI, the answers stay in your home.
- Degree Dealer itself never sends them anywhere.
