"""Sensors: starter status, mode, goal, feeding recipe, feed and goal timing,
ambient temperature and Wi-Fi signal strength."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntity,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    UnitOfTemperature,
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from datetime import timedelta
from homeassistant.helpers.entity import EntityCategory
import logging

_LOGGER = logging.getLogger(__name__)

from .const import DOMAIN, MANUFACTURER, DEFAULT_NAME
from .sidekick import (
    STATE_TIME_KEY,
    estimate_next_feed,
    feed_finished,
    format_interval,
    learned_interval,
    mass_increased,
    record_feed,
    is_sidekick,
    parse_time,
    next_goal,
    timer_label,
    timer_running,
    timer_seconds_now,
    timer_target,
    timer_target_label,
)
from .sourdough import (
    ENTITY_FIELD_KEYS,
    FIELDS as SOURDOUGH_FIELDS,
    RETIRED_UID_SUFFIXES,
    SourdoughField,
    feeding_recipe,
    field_options,
    field_unit,
    field_value,
)
from .dispatcher import SIGNAL_DEVICE_UPDATED
from .service_registry import (
    TEMPERATURE_SERVICE,
    INTEGER_SERVICE,
    CYCLETIMER_SERVICE,
    SOURDOUGHSTARTER_SERVICE,
    CMD_TEMPERATURE_SET,
    CMD_INTEGER_SET,
    make_unique_id,
)


# Mode services exposed as selects; the old raw "Mode" sensor for them is retired.
_SELECT_MODE_DOMAINS = {"temperatureunits", "volume", "brightness"}


# -------------------------
# Helpers
# -------------------------

def _bucket(hass: HomeAssistant, entry: ConfigEntry) -> Dict[str, Any]:
    return hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}

def _store(hass: HomeAssistant, entry: ConfigEntry) -> Dict[str, Any]:
    return _bucket(hass, entry).get("store") or {}

def _dev_payload(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> Dict[str, Any]:
    return _store(hass, entry).get(device_id) or {}

def _snapshot_for(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> Dict[str, Any]:
    return _dev_payload(hass, entry, device_id).get("snapshot") or {}

def _device_info_for(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> Dict[str, Any]:
    info = _dev_payload(hass, entry, device_id).get("info") or {}
    name = info.get("nickname") or info.get("name") or DEFAULT_NAME
    model = info.get("model") or info.get("deviceType") or ""
    sw_version = info.get("firmwareRevision") or ""
    return {
        "identifiers": {(DOMAIN, device_id)},
        "manufacturer": MANUFACTURER,
        "name": name,
        "model": model,
        "sw_version": sw_version,
    }

def _device_temp_is_f(hass: HomeAssistant, entry: ConfigEntry, device_id: str) -> bool:
    """Return True if the device's temperatureunits service is set to Fahrenheit.

    Priority order:
    1. hass.data temp-unit cache (set immediately when user changes Temperatureunits select)
    2. WS snapshot (store) — real-time, populated after first WS update
    3. coordinator.data — initial REST load
    4. HA system unit fallback
    """
    # 1. Immediate cache (updated by SmartHQModeSelect when temperatureunits changes)
    domain_data = hass.data.get(DOMAIN) or {}
    entry_data = domain_data.get(entry.entry_id) or {}
    temp_unit_cache: dict = entry_data.get("temp_unit_cache") or {}
    if device_id in temp_unit_cache:
        return temp_unit_cache[device_id]

    # 2. WS snapshot (store) — real-time
    snap = _snapshot_for(hass, entry, device_id)
    for st in (snap.get("services") or {}).values():
        if isinstance(st, dict):
            dom = str(st.get("domainType") or "")
            if "temperatureunits" in dom.lower():
                mode = str(st.get("mode") or "")
                return "fahrenheit" in mode.lower()

    # 3. coordinator.data — initial REST load
    bucket = _bucket(hass, entry)
    coordinator = bucket.get("coordinator")
    if coordinator and coordinator.data:
        dev_data = coordinator.data.get(device_id) or {}
        services_list = (dev_data.get("item") or {}).get("services") or []
        for svc in services_list:
            if isinstance(svc, dict):
                dom = str(svc.get("domainType") or "")
                if "temperatureunits" in dom.lower():
                    mode = str((svc.get("state") or {}).get("mode") or "")
                    return "fahrenheit" in mode.lower()

    # 4. Fallback: HA system unit
    return hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT


def _camel_to_words(key: str) -> str:
    """Convert camelCase or snake_case key to Title Case words.

    Examples:
      runStatus           → "Run Status"
      secondsRemaining    → "Seconds Remaining"
      laundryDrynessLevel → "Laundry Dryness Level"
      versionCurrent      → "Version Current"
    """
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", key)
    s = re.sub(r"([a-z\d])([A-Z])", r"\1 \2", s)
    return s.replace("_", " ").strip().title()


def _make_translation_key(label: str) -> Optional[str]:
    """Create a stable translation-key slug from an entity label."""
    if not label:
        return None
    key = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
    return key or None


def _build_sensor_description(
    label: str,
    *,
    translation_key: Optional[str] = None,
    device_class: Optional[SensorDeviceClass] = None,
    native_unit_of_measurement: Optional[str] = None,
    icon: Optional[str] = None,
    entity_category: Optional[EntityCategory] = None,
) -> SensorEntityDescription:
    """Build a metadata-driven entity description for Home Assistant sensors."""
    key = translation_key or _make_translation_key(label)
    return SensorEntityDescription(
        key=key or "sensor",
        translation_key=key,
        name=label,
        device_class=device_class,
        native_unit_of_measurement=native_unit_of_measurement,
        icon=icon,
        entity_category=entity_category,
    )


def _temperature_label(dom: str) -> str:
    """Ambient temperature on the Sidekick; other temperature domains by their name."""
    tail = dom.split(".")[-1].replace("_", " ").title() if dom else ""
    return f"{tail or 'Ambient'} Temperature"


# ---------------------------------------------------------------------------
# Helpers: map SmartHQ units → HA units / device class
# ---------------------------------------------------------------------------

def _integer_units_to_ha(int_units: str) -> tuple:
    """Map INTEGER_UNITS string to (ha_unit, SensorDeviceClass | None).

    The API sends full URIs (e.g. "cloud.smarthq.type.integerunits.percentage");
    extract the tail token before lookup.
    """
    # Extract tail token from full URI (e.g. "cloud.smarthq.type.integerunits.kwh" → "kwh")
    key = int_units.split(".")[-1] if int_units else ""
    _map = {
        "percentage":           (PERCENTAGE, SensorDeviceClass.BATTERY),
        "kwh":                  (UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY),
        "watts":                (UnitOfPower.WATT, SensorDeviceClass.POWER),
        "dbm":                  ("dBm", SensorDeviceClass.SIGNAL_STRENGTH),
        "fahrenheit":           (UnitOfTemperature.FAHRENHEIT, SensorDeviceClass.TEMPERATURE),
        "rpm":                  ("rpm", None),
        "cfm":                  ("ft³/min", None),
        "minutes":              ("min", None),
        "seconds":              ("s", None),
        "hours":                ("h", None),
        "days":                 ("d", None),
        "count":                (None, None),
        "level":                (None, None),
        "unitless":             (None, None),
    }
    return _map.get(key, (None, None))


# ---------------------------------------------------------------------------
# Sensor classes (coordinator / service-based)
# ---------------------------------------------------------------------------

class SmartHQServiceSensor(SensorEntity):
    """Generic sensor that reads a single state key from the WS snapshot.

    Created from coordinator.data service definitions; state values come from
    the live WebSocket snapshot store (same as SmartHQSnapshotSensor).
    """

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device_id: str,
        service_id: str,
        dev_name: str,
        label: str,
        state_key: str,
        device_class,
        unit,
        unique_id: str,
        entity_category=None,
        enabled_default: bool = True,
        translation_key: Optional[str] = None,
        state_class=None,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._device_id = device_id
        self._service_id = service_id
        self._state_key = state_key
        self.entity_description = _build_sensor_description(
            label,
            translation_key=translation_key,
            device_class=device_class,
            native_unit_of_measurement=unit,
            entity_category=entity_category,
        )
        # Only set _attr_ when a value is given; None would shadow subclass properties.
        if device_class is not None:
            self._attr_device_class = device_class
        if unit is not None:
            self._attr_native_unit_of_measurement = unit
        if state_class is not None:
            self._attr_state_class = state_class
        self._attr_unique_id = unique_id
        if entity_category is not None:
            self._attr_entity_category = entity_category
        self._attr_entity_registry_enabled_default = enabled_default

    def _get_state(self) -> dict:
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        services = snap.get("services") or {}
        return services.get(self._service_id) or {}

    @property
    def native_value(self):
        st = self._get_state()
        return st.get(self._state_key)

    @property
    def available(self) -> bool:
        st = self._get_state()
        if not st:
            return False
        if st.get("disabled"):
            return False
        return self._state_key in st

    @property
    def device_info(self):
        return _device_info_for(self.hass, self._entry, self._device_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id),
                self._signal_update,
            )
        )
        self._signal_update()

    @callback
    def _signal_update(self) -> None:
        self.async_write_ha_state()


class SmartHQTempSensor(SmartHQServiceSensor):
    """Temperature sensor whose unit follows the device's temperatureunits setting.

    A single entity is created per temperature service (replacing the old
    separate °C / °F pair).  The sensor always reads the Fahrenheit snapshot
    key and converts the value on-the-fly when the device is in Celsius mode.

    For devices that don't send WS updates (e.g. Refrigerator), falls back to
    the initial state from coordinator.data.
    """

    def __init__(
        self,
        hass, entry, device_id, service_id, dev_name,
        label: str, unique_id: str,
        translation_key: Optional[str] = None,
    ) -> None:
        # Pass unit=None so SmartHQServiceSensor.__init__ does NOT set
        # _attr_native_unit_of_measurement — our property must take priority.
        super().__init__(
            hass, entry, device_id, service_id, dev_name,
            label, "fahrenheit",
            None, None,  # device_class and unit: do NOT fix via _attr_
            unique_id,
            translation_key=translation_key,
        )

    # The native unit tracks the device's own °F/°C setting and the value is
    # converted to match, so the temperature device class is accurate and lets
    # HA graph it and convert to the user's display unit.
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def _get_state(self) -> dict:
        """Return service state: WS snapshot first, then coordinator.data fallback."""
        # 1. WS snapshot (real-time)
        snap = _snapshot_for(self.hass, self._entry, self._device_id)
        ws_st = (snap.get("services") or {}).get(self._service_id) or {}
        if ws_st and "fahrenheit" in ws_st:
            return ws_st
        # 2. coordinator.data fallback (for devices with no WS updates, e.g. Refrigerator)
        bucket = _bucket(self.hass, self._entry)
        coordinator = bucket.get("coordinator")
        if coordinator and coordinator.data:
            dev_data = coordinator.data.get(self._device_id) or {}
            services_list = (dev_data.get("item") or {}).get("services") or []
            for svc in services_list:
                if isinstance(svc, dict):
                    sid = svc.get("id") or svc.get("serviceId") or ""
                    if sid == self._service_id:
                        return svc.get("state") or {}
        return ws_st

    @property
    def native_unit_of_measurement(self) -> str:
        return (
            UnitOfTemperature.FAHRENHEIT
            if _device_temp_is_f(self.hass, self._entry, self._device_id)
            else UnitOfTemperature.CELSIUS
        )

    @property
    def native_value(self):
        st = self._get_state()
        raw = st.get("fahrenheit")
        if raw is None:
            return None
        try:
            f_val = float(raw)
        except (TypeError, ValueError):
            return raw
        if _device_temp_is_f(self.hass, self._entry, self._device_id):
            return round(f_val, 1)
        return round((f_val - 32) * 5 / 9, 1)

    @property
    def available(self) -> bool:
        st = self._get_state()
        return bool(st) and not st.get("disabled") and "fahrenheit" in st



class SmartHQSourdoughSensor(SmartHQServiceSensor):
    """A typed Sidekick reading backed by the existing live snapshot store."""

    def __init__(self, hass, entry, device_id, service_id, dev_name, field, config, unique_id):
        self._field: SourdoughField = field
        unit = field_unit(field, config)
        if field.kind == "enum":
            device_class = SensorDeviceClass.ENUM
        elif unit is not None:
            device_class = SensorDeviceClass.WEIGHT
        else:
            device_class = None
        super().__init__(
            hass, entry, device_id, service_id, dev_name, field.label, field.key,
            device_class, unit, unique_id,
        )
        self._attr_name = field.label
        self._attr_icon = "mdi:bread-slice"
        if field.translation_key:
            # Name stays the explicit label; the key provides readable state names.
            self._attr_translation_key = field.translation_key

    @property
    def options(self):
        return field_options(self._field, self.native_value)

    @property
    def extra_state_attributes(self):
        attrs = {"sidekick_device_id": self._device_id, "sidekick_role": self._field.key}
        if self._field.kind == "enum":
            raw = self._get_state().get(self._field.key)
            if isinstance(raw, str):
                attrs["raw_value"] = raw.removeprefix(self._field.enum_prefix)
        return attrs

    @property
    def native_value(self):
        return field_value(self._field, self._get_state())

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None


class _TickingSensor(SmartHQServiceSensor):
    """Re-evaluates once a minute so countdowns move between cloud pushes."""

    _tick_interval = timedelta(minutes=1)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_tick, self._tick_interval)
        )

    @callback
    def _async_tick(self, _now) -> None:
        self.async_write_ha_state()


class SmartHQFeedingRecipeSensor(SmartHQServiceSensor):
    """One readable summary of the active recipe; the numbers are attributes."""

    def __init__(self, *args, config=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._config = config or {}

    @property
    def native_value(self):
        return feeding_recipe(self._get_state(), self._config)[0]

    @property
    def available(self):
        st = self._get_state()
        return bool(st) and not st.get("disabled", False)

    @property
    def extra_state_attributes(self):
        attrs = feeding_recipe(self._get_state(), self._config)[1]
        return {"sidekick_device_id": self._device_id, "sidekick_role": "feeding_recipe", **attrs}


class SmartHQNextGoalSensor(_TickingSensor):
    """Next date/time the Sidekick aims to have starter ready (weekly goal)."""

    @property
    def native_value(self):
        return next_goal(self._get_state(), dt_util.now())

    @property
    def available(self):
        return not self._get_state().get("disabled", False) and self.native_value is not None

    @property
    def extra_state_attributes(self):
        return {"sidekick_device_id": self._device_id, "sidekick_role": "next_goal"}


class SmartHQSidekickTimerSensor(_TickingSensor):
    """Live duration for a Sidekick cycle timer; unknown while the timer is idle."""

    _sidekick_role = ""
    _domain = ""

    @property
    def native_value(self):
        return timer_seconds_now(self._domain, self._get_state(), dt_util.utcnow())

    @property
    def extra_state_attributes(self):
        st = self._get_state()
        return {
            "sidekick_device_id": self._device_id,
            "sidekick_role": self._sidekick_role,
            "active": timer_running(st),
        }


class SmartHQSidekickTimestampSensor(SmartHQServiceSensor):
    """Absolute time a Sidekick cycle timer points at (next feed, crock full, goal reached)."""

    _sidekick_role = ""
    _domain = ""

    @property
    def native_value(self):
        return timer_target(self._domain, self._get_state(), dt_util.utcnow())

    @property
    def extra_state_attributes(self):
        return {"sidekick_device_id": self._device_id, "sidekick_role": self._sidekick_role}


# Device-store keys for the last two observed feedings (ISO-8601 UTC).
LAST_FEED_KEY = "last_feed"
PREVIOUS_FEED_KEY = "previous_feed"
_STATUS_FIELD = next(f for f in SOURDOUGH_FIELDS if f.key == "state")
_MODE_FIELD = next(f for f in SOURDOUGH_FIELDS if f.key == "mode")


def _sidekick_main_state(hass, entry, device_id) -> dict:
    services = (_snapshot_for(hass, entry, device_id).get("services") or {}).values()
    return next((st for st in services if st.get("serviceType") == SOURDOUGHSTARTER_SERVICE), {})


class SmartHQLastFeedSensor(SmartHQServiceSensor, RestoreSensor):
    """When the Sidekick last fed.

    Auto mode does not report its schedule, so feeds are observed two ways:
    the status leaving "feeding", and the starter amount going up (the
    status push is sometimes missed; the amount survives in the 10-minute
    refresh, timed by the cloud's lastStateTime). Restored across restarts.
    """

    _prev_status = None
    _prev_mass = None

    def _dev(self) -> dict:
        return _store(self.hass, self._entry).setdefault(self._device_id, {})

    async def async_added_to_hass(self) -> None:
        last = await self.async_get_last_sensor_data()
        last_state = await self.async_get_last_state()
        restored = parse_time(last.native_value) if last else None
        restored_prev = parse_time((last_state.attributes if last_state else {}).get("previous_feed"))
        dev = self._dev()
        if restored is not None and not dev.get(LAST_FEED_KEY):
            dev[LAST_FEED_KEY] = restored.isoformat()
            if restored_prev is not None and not dev.get(PREVIOUS_FEED_KEY):
                dev[PREVIOUS_FEED_KEY] = restored_prev.isoformat()
        st = self._get_state()
        self._prev_status = field_value(_STATUS_FIELD, st)
        self._prev_mass = st.get("starterMass")
        await super().async_added_to_hass()
        if restored is not None:
            # Let Next Feed pick up the restored value.
            async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id))

    @callback
    def _signal_update(self) -> None:
        st = self._get_state()
        status = field_value(_STATUS_FIELD, st)
        mass = st.get("starterMass")
        detected = []
        if feed_finished(self._prev_status, status):
            detected.append(dt_util.utcnow())
        if mass_increased(self._prev_mass, mass):
            detected.append(parse_time(st.get(STATE_TIME_KEY)) or dt_util.utcnow())
        if status is not None:
            self._prev_status = status
        if isinstance(mass, (int, float)) and not isinstance(mass, bool):
            self._prev_mass = mass

        dev = self._dev()
        before = (dev.get(LAST_FEED_KEY), dev.get(PREVIOUS_FEED_KEY))
        last, previous = before
        for at in detected:
            last, previous = record_feed(last, previous, at)
        if (last, previous) != before:
            dev[LAST_FEED_KEY], dev[PREVIOUS_FEED_KEY] = last, previous
            _LOGGER.debug("Sidekick %s fed at %s (previous %s)", self._device_id[:8], last, previous)
            self.async_write_ha_state()
            async_dispatcher_send(self.hass, SIGNAL_DEVICE_UPDATED.format(device_id=self._device_id))
            return
        self.async_write_ha_state()

    @property
    def native_value(self):
        return parse_time(self._dev().get(LAST_FEED_KEY))

    @property
    def available(self) -> bool:
        st = self._get_state()
        return bool(st) and not st.get("disabled", False)

    @property
    def extra_state_attributes(self):
        dev = self._dev()
        interval = learned_interval(dev.get(LAST_FEED_KEY), dev.get(PREVIOUS_FEED_KEY))
        return {
            "sidekick_device_id": self._device_id,
            "sidekick_role": "last_feed",
            "previous_feed": dev.get(PREVIOUS_FEED_KEY),
            "feed_interval_minutes": int(interval.total_seconds() // 60) if interval else None,
        }


class SmartHQNextFeedSensor(SmartHQSidekickTimestampSensor):
    """Next feed: the cloud's feed timer when it runs, else an Auto-mode estimate."""

    def _feeds(self):
        dev = _store(self.hass, self._entry).get(self._device_id) or {}
        return dev.get(LAST_FEED_KEY), dev.get(PREVIOUS_FEED_KEY)

    def _estimate(self):
        main = _sidekick_main_state(self.hass, self._entry, self._device_id)
        last, previous = self._feeds()
        return estimate_next_feed(field_value(_MODE_FIELD, main), field_value(_STATUS_FIELD, main), last, previous)

    @property
    def native_value(self):
        actual = timer_target(self._domain, self._get_state(), dt_util.utcnow())
        return actual if actual is not None else self._estimate()

    @property
    def extra_state_attributes(self):
        actual = timer_target(self._domain, self._get_state(), dt_util.utcnow())
        estimated = actual is None and self._estimate() is not None
        if actual is not None:
            source = "feed timer"
        elif estimated:
            interval = learned_interval(*self._feeds())
            source = f"last feed + {format_interval(interval)} (learned)" if interval else "last feed + 24 h"
        else:
            source = None
        return {
            "sidekick_device_id": self._device_id,
            "sidekick_role": self._sidekick_role,
            "estimated": estimated,
            "source": source,
        }


def _build_standard_sensors(
    hass: HomeAssistant,
    entry: ConfigEntry,
    device_id: str,
    service_id: str,
    dev_name: str,
    stype: str,
    existing_uids: set[str],
    used_pairs: Optional[set] = None,
    service_config: Optional[dict] = None,
    service_domain: str = "",
    service_device_type: str = "",
) -> list[SensorEntity]:
    """Create the starter-service sensors, or the sensors for one Sidekick cycle timer."""
    result: list[SensorEntity] = []
    if stype == SOURDOUGHSTARTER_SERVICE:
        for field in SOURDOUGH_FIELDS:
            if field.key not in ENTITY_FIELD_KEYS:
                continue  # folded into Next Goal / Feeding Recipe below
            uid = make_unique_id(device_id, service_id, field.uid)
            if uid in existing_uids:
                continue
            result.append(SmartHQSourdoughSensor(
                hass, entry, device_id, service_id, dev_name, field,
                service_config or {}, uid,
            ))
            existing_uids.add(uid)
            if used_pairs is not None:
                used_pairs.add((service_id, field.key))
        uid = make_unique_id(device_id, service_id, "sourdough_feeding_recipe")
        if uid not in existing_uids:
            entity = SmartHQFeedingRecipeSensor(
                hass, entry, device_id, service_id, dev_name, "Feeding Recipe",
                "mode", None, None, uid, config=service_config or {},
            )
            entity._attr_name = "Feeding Recipe"
            entity._attr_icon = "mdi:scale-balance"
            result.append(entity)
            existing_uids.add(uid)
        uid = make_unique_id(device_id, service_id, "sourdough_last_feed")
        if uid not in existing_uids:
            entity = SmartHQLastFeedSensor(
                hass, entry, device_id, service_id, dev_name, "Last Feed",
                "state", SensorDeviceClass.TIMESTAMP, None, uid,
            )
            entity._attr_name = "Last Feed"
            entity._attr_icon = "mdi:bread-slice-outline"
            result.append(entity)
            existing_uids.add(uid)
        uid = make_unique_id(device_id, service_id, "sourdough_next_goal")
        if uid not in existing_uids:
            entity = SmartHQNextGoalSensor(
                hass, entry, device_id, service_id, dev_name, "Next Goal",
                "goalDay", SensorDeviceClass.TIMESTAMP, None, uid,
            )
            entity._attr_name = "Next Goal"
            entity._attr_icon = "mdi:calendar-clock"
            result.append(entity)
            existing_uids.add(uid)
        return result
    if stype == CYCLETIMER_SERVICE and service_device_type == "cloud.smarthq.device.sourdoughstarter":
        # Only use documented secondsRemaining. Completion domain represents
        # time since completion even though the common schema uses this key.
        # The cloud does not push every tick, so values are anchored to the
        # service's lastStateTime and recomputed locally.
        key = "secondsRemaining"
        tail = service_domain.split(".")[-1]
        uid = make_unique_id(device_id, service_id, "timer_remaining")
        if uid not in existing_uids:
            # Countdown that changes every minute; the timestamp sensor below
            # is the primary entity, so this one ships disabled.
            entity = SmartHQSidekickTimerSensor(
                hass, entry, device_id, service_id, dev_name,
                timer_label(service_domain, key), key, SensorDeviceClass.DURATION, "s", uid,
                enabled_default=False,
            )
            entity._attr_name = timer_label(service_domain, key)
            entity._sidekick_role = "timer_" + tail
            entity._domain = service_domain
            result.append(entity)
            existing_uids.add(uid)
            if used_pairs is not None:
                used_pairs.add((service_id, key))
        target_label = timer_target_label(service_domain)
        uid = make_unique_id(device_id, service_id, "timer_target")
        if target_label and uid not in existing_uids:
            cls = SmartHQNextFeedSensor if tail == "feed" else SmartHQSidekickTimestampSensor
            entity = cls(
                hass, entry, device_id, service_id, dev_name,
                target_label, key, SensorDeviceClass.TIMESTAMP, None, uid,
            )
            entity._attr_name = target_label
            entity._attr_icon = "mdi:clock-outline"
            entity._sidekick_role = "at_" + tail
            entity._domain = service_domain
            result.append(entity)
            existing_uids.add(uid)
        return result
    return result


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    """Set up the Sidekick's sensors: starter status/mode/goal/recipe, feed and
    goal timing, ambient temperature and Wi-Fi signal strength."""
    entities: List[SensorEntity] = []
    bucket = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    coordinator = bucket.get("coordinator")
    existing_uids: set[str] = set()

    for device_id, device_item in ((coordinator.data or {}) if coordinator else {}).items():
        item = device_item.get("item") or {}
        if not is_sidekick(item):
            continue
        info = device_item.get("info") or {}
        dev_name = (info.get("nickname") or info.get("name")
                    or item.get("nickname") or item.get("name") or DEFAULT_NAME)

        for svc in item.get("services") or []:
            if not isinstance(svc, dict):
                continue
            stype = svc.get("serviceType") or ""
            dom = svc.get("domainType") or ""
            service_id = svc.get("id") or svc.get("serviceId") or ""
            cmds: list = svc.get("supportedCommands") or []
            cfg = svc.get("config") or {}

            # Ambient temperature (read-only). The unit follows the device's
            # own setting at runtime; the uid keeps its historical suffix.
            if stype == TEMPERATURE_SERVICE and CMD_TEMPERATURE_SET not in cmds:
                uid = make_unique_id(device_id, service_id, "fahrenheit")
                if uid not in existing_uids:
                    label = _temperature_label(dom)
                    entities.append(SmartHQTempSensor(hass, entry, device_id, service_id, dev_name, label, uid))
                    existing_uids.add(uid)

            # Wi-Fi signal strength: diagnostic, disabled by default.
            elif stype == INTEGER_SERVICE and CMD_INTEGER_SET not in cmds and dom.rsplit(".", 1)[-1] == "rssi":
                ha_unit, dev_class = _integer_units_to_ha(cfg.get("integerUnits") or "")
                uid = make_unique_id(device_id, service_id, "integer")
                if uid not in existing_uids:
                    entities.append(SmartHQServiceSensor(
                        hass, entry, device_id, service_id, dev_name,
                        "Signal Strength", "value", dev_class, ha_unit, uid,
                        translation_key=_make_translation_key("Signal Strength"),
                        state_class=SensorStateClass.MEASUREMENT,
                        entity_category=EntityCategory.DIAGNOSTIC,
                        enabled_default=False,
                    ))
                    existing_uids.add(uid)

            # Starter service and the feed/full/complete cycle timers.
            elif stype in (SOURDOUGHSTARTER_SERVICE, CYCLETIMER_SERVICE):
                entities.extend(_build_standard_sensors(
                    hass, entry, device_id, service_id, dev_name, stype, existing_uids,
                    service_config=cfg, service_domain=dom,
                    service_device_type=svc.get("serviceDeviceType") or "",
                ))

    _remove_retired_sidekick_entities(hass, entry, coordinator)

    if entities:
        _LOGGER.debug("[SENSOR_SETUP] Registering %d entities", len(entities))
        async_add_entities(entities, update_before_add=False)


def _remove_retired_sidekick_entities(hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
    """Drop registry entries for Sidekick sensors that were replaced.

    Goal day/hour/minute/schedule became Next Goal; ratio/amount/frequency
    became Feeding Recipe; the raw "Mode" sensor duplicated the temperature
    unit select. Without this they would linger as unavailable entities.
    """
    from homeassistant.helpers import entity_registry as er

    if not coordinator or not coordinator.data:
        return
    registry = er.async_get(hass)
    retired: set[str] = set()
    for device_id, device_item in coordinator.data.items():
        item = device_item.get("item") or {}
        if not is_sidekick(item):
            continue
        for svc in item.get("services") or []:
            if not isinstance(svc, dict):
                continue
            sid = svc.get("serviceId") or svc.get("id") or ""
            stype = svc.get("serviceType") or ""
            dom = svc.get("domainType") or ""
            if stype == SOURDOUGHSTARTER_SERVICE:
                retired.update(make_unique_id(device_id, sid, sfx) for sfx in RETIRED_UID_SUFFIXES)
            elif stype == "cloud.smarthq.service.mode" and dom.rsplit(".", 1)[-1] in _SELECT_MODE_DOMAINS:
                retired.add(f"{DOMAIN}:{device_id}:sensor:{sid}:mode")
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg_entry.domain == "sensor" and reg_entry.unique_id in retired:
            _LOGGER.info("Removing replaced Sidekick entity %s", reg_entry.entity_id)
            registry.async_remove(reg_entry.entity_id)
