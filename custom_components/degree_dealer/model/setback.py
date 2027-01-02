"""The economics of a night setback: the return tariff, the heat-up after the night and the simulated saving of each depth."""
from __future__ import annotations

from dataclasses import dataclass
import math

SIMULATION_STEP = 0.1  # h
# the predicted room temperature of a setback is kept every half hour (simulate_setback's curve)
CURVE_STEP_HOURS = 0.5
CURVE_STEP = round(CURVE_STEP_HOURS / SIMULATION_STEP)  # steps
# heating starts as early as a room that cooled the whole setback needs, plus this margin (the
# heating's dead time and some slack, while the dead time is not learnt)
RECOVERY_MARGIN_HOURS = 0.5
# with a learnt dead time: the dead time plus this slack (it is measured from when heating really
# started; the owner's automation may run every 10 minutes, and the nights vary): 20 minutes, the
# start a judged night may be late by (nights.JUDGE_SLACK)
RECOVERY_SLACK_HOURS = 1 / 3
# heating that starts when the night ends (without preheat): the rooms are below the day temperature this long after
# the night at most, so a deeper setback is no option
HEAT_AFTER_MAX_HOURS = 8.0


@dataclass(frozen=True, slots=True)
class ReturnTariff:
    """A motivation tariff settled on the year's return temperature."""

    annual_return: float  # °C, the year's return so far (weighted as the utility does)
    penalty_temperature: float  # °C, charged per K above it
    penalty_rate: float  # money per K per kWh of the year's heat
    bonus_temperature: float | None = None  # °C, a bonus per K below it (None: no bonus)
    bonus_rate: float = 0.0  # money per K per kWh
    # °C, the year's supply: with it the lift is weighted by volume, as most utilities do
    forward_temperature: float | None = None


@dataclass(frozen=True, slots=True)
class SetbackInputs:
    comfort: float
    outdoor: float
    hours: float
    ua: float
    time_constant: float
    heat_up_rate: float
    heat_price: float
    return_penalty: float  # money per K return temperature per MWh (used without a tariff)
    recovery_return_rise: float  # K the return rises while recovering
    min_room_temperature: float
    # the utility's tariff and the heat used so far in its year; without both the whole rise is
    # charged at the highest of return_penalty and the tariff's rates, as if the year's return
    # were above the limit
    tariff: ReturnTariff | None = None
    year_kwh: float | None = None
    # h from the start of heating until the house starts to rise (None: not learnt, the margin
    # covers it and heat_up_rate is the whole recovery's)
    dead_time: float | None = None
    # the two stages of cooling (fit_cooling_curve: K tonight and h, then h); with all three the
    # house cools in two stages instead of with time_constant alone
    fast_drop: float | None = None
    fast_time_constant: float | None = None
    slow_time_constant: float | None = None
    # the share of the heat put back that is lost to hotter water (a heat pump, a condensing boiler)
    recovery_loss: float = 0.0
    # heating starts when the night ends (hours), not in time to be warm then: the morning's heat-up is in the setback,
    # at most heat_after_until hours after the night (the weekly plan's next change; None: no limit), and its lower
    # heat loss is a saving only for saving_after hours after it (until the sun is up; None: all of it)
    heat_after: bool = False
    heat_after_until: float | None = None
    saving_after: float | None = None

    @property
    def two_stage(self) -> bool:
        return (
            self.fast_drop is not None
            and self.fast_drop >= 0
            and self.fast_time_constant is not None
            and self.fast_time_constant > 0
            and self.slow_time_constant is not None
            and self.slow_time_constant > 0
        )


@dataclass(frozen=True, slots=True)
class SetbackOption:
    depth: float
    lowest_temperature: float
    saving_kwh: float
    saving_cost: float
    penalty_cost: float
    recovery_hours: float
    # K*h the room temperature is below comfort (what the model check measures); the saving can
    # rest on less of it (with two stages only the slow stage's)
    kelvin_hours: float = 0.0

    @property
    def net(self) -> float:
        return self.saving_cost - self.penalty_cost


def _overlap(low: float, high: float, start: float, end: float) -> float:
    return max(0.0, min(high, end) - max(low, start))


def _volume_factor(tariff: ReturnTariff | None, rise: float) -> float:
    """How much more a recovery weighs in a volume weighted return than in an energy weighted one.

    While recovering the water cools less (supply - return - rise instead of supply - return),
    so each kWh takes more water.
    """
    if tariff is None or tariff.forward_temperature is None:
        return 1.0
    cooling = tariff.forward_temperature - tariff.annual_return
    if cooling <= 0:
        return 1.0
    return max(cooling / max(cooling - rise, 1.0), 1.0)


def return_tariff_cost(inputs: SetbackInputs, recovery_kwh: float) -> float:
    """What the recovery costs beside its heat: the return tariff, or the efficiency a heat pump or a condensing boiler loses
    while it makes hotter water."""
    lost = inputs.recovery_loss * inputs.heat_price * max(recovery_kwh, 0.0)
    return _tariff_cost(inputs, recovery_kwh) + lost


def _tariff_cost(inputs: SetbackInputs, recovery_kwh: float) -> float:
    """Extra return tariff caused by the recovery (marginal: only what it adds to the year's bill).

    The recovery raises the return by recovery_return_rise while it delivers recovery_kwh. The
    tariff is settled on the year's return: the recovery lifts it by rise * recovery / year
    (more when the utility weights by volume) and the tariff is charged per K above the penalty
    temperature (or a bonus is lost per K below the bonus temperature) on the year's heat. The
    heat used so far is a smaller year than the whole year, so the lift above the penalty
    temperature is overestimated rather than underestimated. Below the bonus temperature a bigger
    year leaves more of the lift there, so while the year's return is below it the whole lift
    loses bonus. Without the tariff or the year's heat the whole rise is charged at the highest
    rate known (the configured one, or the tariff's).
    """
    if recovery_kwh <= 0:
        return 0.0
    tariff = inputs.tariff
    kelvin_kwh = inputs.recovery_return_rise * recovery_kwh * _volume_factor(tariff, inputs.recovery_return_rise)
    if tariff is None or inputs.year_kwh is None or inputs.year_kwh <= 0:
        rate = max(inputs.return_penalty / 1000, 0.0)
        if tariff is not None:
            rate = max(rate, tariff.penalty_rate, tariff.bonus_rate)
        return rate * kelvin_kwh
    year_kwh = max(inputs.year_kwh, recovery_kwh)
    low = tariff.annual_return
    high = low + kelvin_kwh / year_kwh
    cost = tariff.penalty_rate * _overlap(low, high, tariff.penalty_temperature, math.inf) * year_kwh
    if tariff.bonus_temperature is not None and low < tariff.bonus_temperature:
        cost += tariff.bonus_rate * kelvin_kwh
    # the two parts are taken on different years and can count the same K*kWh twice: no more than
    # the whole rise at the higher rate, which is also what a stale tariff is charged
    return min(cost, max(tariff.penalty_rate, tariff.bonus_rate) * kelvin_kwh)


def tariff_charge(tariff: ReturnTariff, year_kwh: float) -> float:
    """The return tariff's charge for a year's heat at the tariff's annual return: the penalty per K
    above the penalty temperature times the year's kWh, minus the bonus per K below the bonus
    temperature times the year's kWh. Negative is a bonus.

    The annual return is already the utility's weighted return, so no volume factor is applied
    (return_tariff_cost applies _volume_factor to the marginal rise only).
    """
    charge = tariff.penalty_rate * max(tariff.annual_return - tariff.penalty_temperature, 0.0) * year_kwh
    if tariff.bonus_temperature is not None:
        charge -= tariff.bonus_rate * max(tariff.bonus_temperature - tariff.annual_return, 0.0) * year_kwh
    return charge


def recovery_lead(dead_time: float | None) -> float:
    """Hours heating starts earlier than depth / heat-up rate: the learnt dead time plus some
    slack, or the fixed margin while the dead time is not learnt."""
    return RECOVERY_MARGIN_HOURS if dead_time is None else dead_time + RECOVERY_SLACK_HOURS


def recovery_offset(hours: float, depth: float, heat_up_rate: float, dead_time: float | None = None) -> float | None:
    """Hours after the night start to go back to the day setpoint (None: no setback).

    Early enough for a room that cooled the whole depth, whatever the cooling time constant: it
    is the time Degree Dealer publishes, so the economics are worked out with it too. 0 means
    the setback cannot be recovered within the night. dead_time: the heating's learnt dead time
    (heat_up_rate is then the rate after it).
    """
    if depth <= 0 or heat_up_rate <= 0:
        return None
    return max(hours - depth / heat_up_rate - recovery_lead(dead_time), 0.0)


def heat_up_hours(depth: float, heat_up_rate: float, dead_time: float | None = None) -> float | None:
    """Hours a room that cooled the whole depth needs to be warm again, with the same lead as the recovery start
    (recovery_offset). None without a setback or a rate."""
    if depth <= 0 or heat_up_rate <= 0:
        return None
    return depth / heat_up_rate + recovery_lead(dead_time)


def heat_after_ok(depth: float, heat_up_rate: float, dead_time: float | None = None) -> bool:
    """A setback that heats up after the night is warm again within HEAT_AFTER_MAX_HOURS."""
    hours = heat_up_hours(depth, heat_up_rate, dead_time)
    return hours is not None and hours <= HEAT_AFTER_MAX_HOURS + 1e-9


def setback_hours(inputs: SetbackInputs, depth: float) -> tuple[float, float]:
    """(hours from the night start when heating starts, hours the setback lasts until warm again): the recovery start
    and the night's end, or with heat_after the night's end and the heat-up after it."""
    if inputs.heat_after:
        after = heat_up_hours(depth, inputs.heat_up_rate, inputs.dead_time) or 0.0
        if inputs.heat_after_until is not None:
            after = min(after, max(inputs.heat_after_until, 0.0))  # the plan gives something else then
        return inputs.hours, inputs.hours + after
    return recovery_offset(inputs.hours, depth, inputs.heat_up_rate, inputs.dead_time) or 0.0, inputs.hours


def simulate_setback(
    inputs: SetbackInputs, depth: float, curve: list[tuple[float, float]] | None = None
) -> SetbackOption:
    """Let the house cool towards comfort - depth and heat it back up at the published time.

    curve: when given, it is filled with the predicted room temperature (hours from the window
    start, °C) at the start, every CURVE_STEP_HOURS and at the setback's end; the results do not
    change with it.

    Heating starts at recovery_offset (as if the house cooled the whole depth), so a house that
    cools slowly is warm again early and saves less. With heat_after it starts when the night ends
    and the setback lasts until a room that cooled the whole depth is warm again (setback_hours), at
    most until the weekly plan gives something else: the cooler morning saves too, but only until the
    sun is up (saving_after: the sun and the day's own heat would lower the heating anyway, so in doubt
    it is not counted), and its heat-up is paid for. kelvin_hours are of the whole setback. With the two stages of cooling the house
    falls fast_drop within a few fast time constants and then cools with the slow time constant
    (the shape fit_cooling_curve measures from the valve closing); otherwise with time_constant.
    The fast stage is the air and the radiators at the thermostats, not the walls the heat leaves
    through: with two stages only the slow stage's degree hours are a saving (conservative; the
    ventilation's share of the fast stage is left out). With a learnt dead time the house holds its
    temperature for that long before it rises (the radiators warm up first). The saving is the lower heat loss while the
    house is cooler (UA * K-hours below comfort). The heat stored in the house is put back during
    recovery, which raises the return temperature. The tariff is settled on the year's return,
    so only the part of the rise that ends above the penalty temperature (or below a bonus
    temperature) costs money.
    """
    comfort = inputs.comfort
    floor = min(max(comfort - depth, inputs.min_room_temperature), comfort)
    decay = math.exp(-SIMULATION_STEP / inputs.time_constant)
    two_stage = inputs.two_stage
    # two stages: K above outdoor of the slow part (walls, furniture) and of the fast part (air,
    # radiator), which together make the room temperature
    fast0 = min(inputs.fast_drop or 0.0, max(comfort - inputs.outdoor, 0.0)) if two_stage else 0.0
    slow0 = max(comfort - inputs.outdoor, 0.0) - fast0
    slow_part, fast_part = slow0, fast0
    if two_stage:
        slow_decay = math.exp(-SIMULATION_STEP / inputs.slow_time_constant)  # type: ignore[operator]
        fast_decay = math.exp(-SIMULATION_STEP / inputs.fast_time_constant)  # type: ignore[operator]
    start, hours = setback_hours(inputs, depth)
    steps = max(round(hours / SIMULATION_STEP), 0)
    # heated up after the night: its lower heat loss is a saving only until the sun is up
    saves_until = inputs.hours + inputs.saving_after if inputs.heat_after and inputs.saving_after is not None else math.inf
    rising = start + (inputs.dead_time or 0.0)
    temp = lowest = comfort
    kelvin_hours = saving_hours = 0.0
    recovery_hours = 0.0
    if curve is not None:
        curve.append((0.0, comfort))
    for step in range(steps):
        if step * SIMULATION_STEP >= start - 1e-9:
            if temp < comfort:
                if step * SIMULATION_STEP >= rising - 1e-9:
                    temp = min(comfort, temp + inputs.heat_up_rate * SIMULATION_STEP)
                recovery_hours += SIMULATION_STEP
        elif two_stage:
            if temp > floor:
                slow_part *= slow_decay
                fast_part *= fast_decay
                temp = inputs.outdoor + slow_part + fast_part
                if temp < floor:
                    # the thermostats hold the night setpoint from here
                    fast_part = floor - inputs.outdoor - slow_part
                    temp = floor
        else:
            temp = max(floor, inputs.outdoor + (temp - inputs.outdoor) * decay) if temp > inputs.outdoor else temp
        lowest = min(lowest, temp)
        kelvin_hours += (comfort - temp) * SIMULATION_STEP
        if step * SIMULATION_STEP < saves_until - 1e-9:
            saving_hours += (min(comfort - temp, slow0 - slow_part) if two_stage else comfort - temp) * SIMULATION_STEP
        if curve is not None and (step + 1) % CURVE_STEP == 0 and (step + 1) * SIMULATION_STEP <= hours + 1e-9:
            curve.append((round((step + 1) * SIMULATION_STEP, 6), temp))
    if curve is not None and curve[-1][0] < hours - 1e-9:
        curve.append((hours, temp))
    saving_kwh = inputs.ua * saving_hours / 1000
    # stored heat (C = UA * tau) plus the normal heat loss while recovering
    stored = inputs.ua * inputs.time_constant * (comfort - lowest)
    if two_stage:
        # each stage's heat (UA * its time constant * how far it fell); the larger of the two models,
        # so the return tariff is not taken too low with a shape that is still being checked
        stored = max(
            stored,
            inputs.ua
            * (
                inputs.slow_time_constant * max(slow0 - slow_part, 0.0)  # type: ignore[operator]
                + inputs.fast_time_constant * max(fast0 - fast_part, 0.0)  # type: ignore[operator]
            ),
        )
    recovery_kwh = (stored + inputs.ua * max(comfort - inputs.outdoor, 0.0) * recovery_hours) / 1000
    penalty = return_tariff_cost(inputs, recovery_kwh)
    return SetbackOption(
        depth=depth,
        lowest_temperature=round(lowest, 2),
        saving_kwh=round(saving_kwh, 3),
        saving_cost=round(saving_kwh * inputs.heat_price, 2),
        penalty_cost=round(penalty, 2),
        recovery_hours=round(recovery_hours, 2),
        kelvin_hours=round(kelvin_hours, 2),
    )


def plan_setback(
    inputs: SetbackInputs, max_setback: float, min_saving: float, step: float = 0.5
) -> tuple[SetbackOption | None, list[SetbackOption]]:
    """The most profitable setback depth, or None when no depth saves at least min_saving."""
    if inputs.hours <= 0 or inputs.outdoor >= inputs.comfort - 0.5:
        return None, []
    options = []
    depth = step
    while depth <= max_setback + 1e-9:
        # a depth that cannot be recovered within the night (or, heated up after it, within HEAT_AFTER_MAX_HOURS) is no option
        if (
            heat_after_ok(depth, inputs.heat_up_rate, inputs.dead_time)
            if inputs.heat_after
            else recovery_offset(inputs.hours, depth, inputs.heat_up_rate, inputs.dead_time)
        ):
            options.append(simulate_setback(inputs, round(depth, 2)))
        depth += step
    worth_it = [option for option in options if option.net >= min_saving]
    best = max(worth_it, key=lambda option: option.net) if worth_it else None
    return best, options
