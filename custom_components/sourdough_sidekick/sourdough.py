"""Sidekick field metadata and value conversion, independent of Home Assistant."""
from dataclasses import dataclass
from math import isfinite
from typing import Any


@dataclass(frozen=True)
class SourdoughField:
    key: str
    uid: str
    label: str
    kind: str = "number"
    enum_prefix: str = ""
    options: tuple[str, ...] = ()
    translation_key: str | None = None


RUN_STATUS_OPTIONS = (
    "off", "idle", "standby", "stopped", "feeding", "in_progress",
    "paused", "delayed", "complete", "ready", "error",
)
STARTER_MODE_OPTIONS = ("auto", "ratio", "custom", "off")
WEEKDAY_OPTIONS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def enum_key(value: str) -> str:
    """SmartHQ enum tail -> translation-safe state key (in.progress -> in_progress)."""
    return "".join(ch if ch.isalnum() else "_" for ch in value.strip().lower()).strip("_")


# Retain the upstream unique-ID suffixes for the original seven fields.
FIELDS = (
    SourdoughField("state", "sourdough_state", "Starter Status", "enum", "cloud.smarthq.type.runstatus.",
                   RUN_STATUS_OPTIONS, "starter_status"),
    SourdoughField("mode", "sourdough_mode", "Starter Mode", "enum", "cloud.smarthq.type.mode.",
                   STARTER_MODE_OPTIONS, "starter_mode"),
    SourdoughField("goalTimeHours", "sourdough_goal_h", "Goal Hour"),
    SourdoughField("goalTimeMinutes", "sourdough_goal_m", "Goal Minute"),
    SourdoughField("flourRatio", "sourdough_flour", "Flour Ratio"),
    SourdoughField("waterRatio", "sourdough_water", "Water Ratio"),
    SourdoughField("starterRatio", "sourdough_starter", "Starter Ratio"),
    SourdoughField("goalDay", "sourdough_goal_day", "Goal Day", "enum", "cloud.smarthq.type.weekday.",
                   WEEKDAY_OPTIONS, "goal_day"),
    SourdoughField("goalAmount", "sourdough_goal_amount", "Goal Amount", "mass"),
    SourdoughField("flourMass", "sourdough_flour_mass", "Flour Amount", "mass"),
    SourdoughField("waterMass", "sourdough_water_mass", "Water Amount", "mass"),
    SourdoughField("starterMass", "sourdough_starter_mass", "Starter Amount", "mass"),
    SourdoughField("feedingFrequency", "sourdough_feeding_frequency", "Feeding Frequency"),
)


def field_unit(field: SourdoughField, config: dict[str, Any]) -> str | None:
    """Use declared mass units; leave unknown units and ratios unlabelled."""
    if field.kind != "mass":
        return None
    return {
        "cloud.smarthq.type.weightunits.grams": "g",
        "cloud.smarthq.type.weightunits.ounces": "oz",
        "cloud.smarthq.type.weightunits.pounds": "lb",
    }.get(config.get("weightUnits"))


def field_options(field: SourdoughField, current: Any = None) -> list[str] | None:
    """Known enum states plus any unrecognised current value (HA rejects values outside options)."""
    if field.kind != "enum":
        return None
    options = list(field.options)
    if isinstance(current, str) and current and current not in options:
        options.append(current)
    return options


def field_value(field: SourdoughField, state: dict[str, Any]) -> str | int | float | None:
    """Preserve numeric readings and readable enums without inventing defaults."""
    value = state.get(field.key)
    if field.kind == "enum":
        if not isinstance(value, str) or not value:
            return None
        return enum_key(value.removeprefix(field.enum_prefix)) or None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if isfinite(value) else None


def is_crock_presence(service: dict[str, Any]) -> bool:
    """Match the documented crock service tuple without affecting other toggles."""
    return (
        service.get("serviceType") == "cloud.smarthq.service.toggle"
        and service.get("domainType") == "cloud.smarthq.domain.presence"
        and service.get("serviceDeviceType") == "cloud.smarthq.device.crock"
    )


def crock_present(state: dict[str, Any]) -> bool | None:
    """Unknown or disabled state must not be mistaken for an absent crock."""
    if state.get("disabled") or not isinstance(state.get("on"), bool):
        return None
    return state["on"]


# Fields kept as their own sensor entities. Goal day/hour/minute become the
# Next Goal timestamp; ratios, amounts and frequency become Feeding Recipe.
ENTITY_FIELD_KEYS = ("state", "mode", "goalAmount")
RETIRED_FIELD_KEYS = tuple(f.key for f in FIELDS if f.key not in ENTITY_FIELD_KEYS)
RETIRED_UID_SUFFIXES = tuple(f.uid for f in FIELDS if f.key not in ENTITY_FIELD_KEYS) + ("sourdough_goal_schedule",)

_RATIO_KEYS = ("starterRatio", "flourRatio", "waterRatio")
_MASS_KEYS = (("starterMass", "starter"), ("flourMass", "flour"), ("waterMass", "water"))


def _number(state: dict[str, Any], key: str) -> int | float | None:
    value = state.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        return None
    return int(value) if float(value).is_integer() else value


def frequency_minutes(state: dict[str, Any], config: dict[str, Any]) -> int | float | None:
    """Feeding interval in minutes; 0/absent means the mode has no fixed interval."""
    value = _number(state, "feedingFrequency")
    if not value or value < 0:
        return None
    unit = config.get("timeUnits", "cloud.smarthq.type.timeunits.minutes")
    if unit == "cloud.smarthq.type.timeunits.hours":
        return value * 60
    if unit == "cloud.smarthq.type.timeunits.seconds":
        return value / 60
    if unit != "cloud.smarthq.type.timeunits.minutes":
        return None
    return value


def _interval_text(minutes: int | float) -> str:
    if minutes % 60 == 0:
        return f"every {int(minutes // 60)} h"
    return f"every {minutes:g} min"


def feeding_recipe(state: dict[str, Any], config: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Summarise the active feeding recipe; numbers go in attributes.

    Auto goal mode feeds toward goalAmount by the goal time; By ratio uses the
    three ratios plus an interval; Custom feeding uses explicit amounts plus an
    interval. The cloud omits fields the current mode does not use.
    """
    mode = field_value(next(f for f in FIELDS if f.key == "mode"), state)
    unit = field_unit(next(f for f in FIELDS if f.key == "goalAmount"), config) or ""
    attrs: dict[str, Any] = {"recipe_mode": mode}
    for key in _RATIO_KEYS:
        if (v := _number(state, key)) is not None:
            attrs[key.removesuffix("Ratio") + "_ratio"] = v
    for key, name in _MASS_KEYS:
        if (v := _number(state, key)) is not None:
            attrs[f"{name}_amount"] = v
    if unit:
        attrs["weight_unit"] = unit
    minutes = frequency_minutes(state, config)
    if minutes is not None:
        attrs["feeding_interval_minutes"] = minutes
    suffix = f", {_interval_text(minutes)}" if minutes else ""
    sp = " " if unit else ""

    summary = None
    if mode == "auto":
        goal = _number(state, "goalAmount")
        summary = f"Auto goal, {goal}{sp}{unit}" if goal is not None else "Auto goal"
    elif mode == "ratio":
        ratios = [_number(state, k) for k in _RATIO_KEYS]
        if all(r is not None for r in ratios):
            summary = ":".join(f"{r:g}" for r in ratios) + " starter:flour:water" + suffix
    elif mode == "custom":
        masses = [(name, _number(state, key)) for key, name in _MASS_KEYS]
        if all(m is not None for _, m in masses):
            summary = ", ".join(f"{m:g}{sp}{unit} {name}" for name, m in masses) + suffix
    elif mode == "off":
        summary = "Off"
    return summary, attrs
