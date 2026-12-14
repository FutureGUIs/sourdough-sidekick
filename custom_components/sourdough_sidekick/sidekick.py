"""Pure helpers for capability-driven Sidekick features."""
from datetime import datetime, time, timedelta, timezone
from math import isfinite

SOURDOUGH = 'cloud.smarthq.service.sourdoughstarter.v1'
FIRMWARE = 'cloud.smarthq.service.firmware.v1'
UPGRADE = 'cloud.smarthq.command.firmware.v1.upgrade'


SIDEKICK_DEVICE_TYPE = 'cloud.smarthq.device.sourdoughstarter'


def is_sidekick(item):
    return item.get('deviceType') == SIDEKICK_DEVICE_TYPE or any(
        s.get('serviceType') == SOURDOUGH for s in item.get('services', []) if isinstance(s, dict)
    )


def setting_label(domain, config=None):
    text = (domain + ' ' + str((config or {}).get('label', ''))).lower()
    if 'brightness' in text:
        return 'Display Brightness', 'display_brightness', 'mdi:brightness-6'
    if any(word in text for word in ('tone', 'sound', 'volume')):
        return 'Tone Volume', 'tone_volume', 'mdi:volume-high'
    if 'temperatureunits' in text:
        return 'Temperature Unit', 'temperature_unit', 'mdi:temperature-celsius'
    return None


def offset_to_display(delta_f, fahrenheit):
    """A temperature *offset* in whole display degrees. It is a difference,
    so Celsius is F x 5/9 with no 32-degree shift."""
    return round(delta_f) if fahrenheit else round(delta_f * 5 / 9)


def offset_to_fahrenheit(value, fahrenheit):
    """Whole Fahrenheit degrees to send for a displayed offset."""
    return round(value) if fahrenheit else round(value * 9 / 5)


def goal_schedule(state):
    """The API gives a weekday, not a calendar date: do not invent a date."""
    day = state.get('goalDay', '').removeprefix('cloud.smarthq.type.weekday.') if isinstance(state.get('goalDay'), str) else ''
    if day not in WEEKDAYS:
        return None
    hour, minute = state.get('goalTimeHours'), state.get('goalTimeMinutes')
    for value in (hour, minute):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, float) and not value.is_integer():
            return None
    try:
        clock = time(int(hour), int(minute))
    except ValueError:
        return None
    return f'{day.title()} {clock:%H:%M}'


WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')

# Store key holding when a service state was valid (SmartHQ lastStateTime,
# or the time a push arrived). Cycle timers report seconds relative to it.
STATE_TIME_KEY = '_state_time'


def _from_epoch(number):
    # SmartHQ uses milliseconds in some payloads; accept seconds too.
    if not isfinite(number) or number <= 0:
        return None
    seconds = number / 1000 if number > 1e11 else number
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse_time(value):
    """Parse an ISO-8601 timestamp or epoch (s/ms) into an aware UTC datetime, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _from_epoch(value)
    if isinstance(value, str) and value.strip().isdigit():
        return _from_epoch(int(value.strip()))
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _timer_seconds(state):
    value = state.get('secondsRemaining')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
        return None
    return value


def timer_running(state):
    """A timer counts only while active; a missing flag falls back to a positive value."""
    seconds = _timer_seconds(state)
    if seconds is None:
        return False
    active = state.get('active')
    if active is None:
        return seconds > 0
    return active is True


def timer_target(domain, state, now):
    """Absolute time the timer points at.

    feed/full count down to a future moment; complete counts up from the
    moment the goal was reached. The reading is anchored to the time the
    cloud says the state was valid, not to when Home Assistant read it.
    """
    if not timer_running(state):
        return None
    seconds = _timer_seconds(state)
    # Without a time the reading was valid at, seconds cannot be placed on a
    # clock. Falling back to "now" made targets slide forward on every
    # refresh (the complete timer is a static value with no lastStateTime).
    anchor = parse_time(state.get(STATE_TIME_KEY))
    if anchor is None:
        return None
    if domain.endswith('.complete'):
        return anchor - timedelta(seconds=seconds)
    if seconds <= 0:
        return None
    return anchor + timedelta(seconds=seconds)


def timer_seconds_now(domain, state, now):
    """Live seconds remaining (or elapsed, for complete) at `now`."""
    target = timer_target(domain, state, now)
    if target is None:
        return None
    now = parse_time(now)
    delta = (now - target) if domain.endswith('.complete') else (target - now)
    return max(0, int(delta.total_seconds()))


def next_goal(state, now):
    """Next occurrence of the goal weekday/time at or after `now` (in now's timezone)."""
    if goal_schedule(state) is None or not isinstance(now, datetime) or now.tzinfo is None:
        return None
    day = WEEKDAYS.index(state['goalDay'].removeprefix('cloud.smarthq.type.weekday.'))
    candidate = now.replace(hour=int(state['goalTimeHours']), minute=int(state['goalTimeMinutes']), second=0, microsecond=0)
    candidate += timedelta(days=(day - now.weekday()) % 7)
    if candidate <= now:
        candidate += timedelta(days=7)
    return candidate


def service_state_from_item(svc):
    """Flatten a REST/WS service item into the store's state dict.

    Keeps the metadata used to send commands and records lastStateTime so
    timer readings can be anchored to when they were valid.
    """
    state = svc.get('state')
    full = dict(state) if isinstance(state, dict) else {}
    full['serviceType'] = str(svc.get('serviceType') or '')
    full['domainType'] = str(svc.get('domainType') or '')
    for key in ('serviceDeviceType', 'label', 'name', 'config'):
        if key in svc:
            full[key] = svc[key]
    state_time = parse_time(svc.get('lastStateTime'))
    if state_time is not None:
        full[STATE_TIME_KEY] = state_time.isoformat()
    return full


def merge_service_states(services, service_id, fresh):
    """Merge a fresh REST reading into the store's state for one service.

    Keys the reading does not carry (metadata, values from earlier pushes)
    are kept, but a reading without its own lastStateTime never inherits the
    old one: pairing new timer seconds with an old time would misplace them.
    Returns True when the stored state changed.
    """
    current = services.get(service_id)
    merged = dict(current or {})
    merged.update(fresh)
    if STATE_TIME_KEY not in fresh:
        merged.pop(STATE_TIME_KEY, None)
    if merged == current:
        return False
    services[service_id] = merged
    return True


FEED_INTERVAL = timedelta(hours=24)
FEEDING = 'feeding'
# Statuses during which Auto mode keeps feeding toward the goal.
AUTO_FEEDING_STATUSES = ('in_progress', FEEDING)


def feed_finished(previous_status, status):
    """A feeding ended: the status left `feeding` (one feed can pulse several times)."""
    return previous_status == FEEDING and status not in (None, FEEDING)


# Two detections closer than this are one feed (a status change and the
# starter-amount change from the same feeding arrive at slightly different times).
FEED_MERGE_WINDOW = timedelta(hours=2)
# Observed intervals outside this range mean a feed was missed (or the run
# restarted), so they are not used for estimates.
MIN_FEED_INTERVAL = timedelta(hours=4)
MAX_FEED_INTERVAL = timedelta(hours=30)


def mass_increased(previous_mass, mass):
    """Starter in the crock went up: the Sidekick added flour and water."""
    numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (previous_mass, mass))
    return numbers and mass > previous_mass


def record_feed(last_feed, previous_feed, at):
    """Fold a detected feed into (last, previous), as ISO strings.

    A detection within FEED_MERGE_WINDOW of the last feed is the same feed
    (keep the later time); an older one is ignored.
    """
    at_dt, last_dt = parse_time(at), parse_time(last_feed)
    if at_dt is None:
        return last_feed, previous_feed
    if last_dt is not None:
        if abs(at_dt - last_dt) <= FEED_MERGE_WINDOW:
            return max(at_dt, last_dt).isoformat(), previous_feed
        if at_dt < last_dt:
            return last_feed, previous_feed
    return at_dt.isoformat(), (last_dt.isoformat() if last_dt else previous_feed)


def learned_interval(last_feed, previous_feed):
    """Interval between the last two feeds, if it looks like a real cycle."""
    last, previous = parse_time(last_feed), parse_time(previous_feed)
    if last is None or previous is None:
        return None
    interval = last - previous
    return interval if MIN_FEED_INTERVAL <= interval <= MAX_FEED_INTERVAL else None


def estimate_next_feed(mode, status, last_feed, previous_feed=None, interval=None):
    """Auto mode schedules feeds on the appliance and does not report them.

    Estimate one interval after the last observed feed while an Auto run is
    active: the last observed interval when it is plausible, else 24 h.
    """
    last = parse_time(last_feed)
    if mode != 'auto' or status not in AUTO_FEEDING_STATUSES or last is None:
        return None
    interval = interval or learned_interval(last_feed, previous_feed) or FEED_INTERVAL
    return last + interval


def format_interval(interval):
    minutes = int(interval.total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60} m" if minutes % 60 else f"{minutes // 60} h"


def timer_target_label(domain):
    tail = domain.removeprefix('cloud.smarthq.domain.')
    return {'feed': 'Next Feed', 'full': 'Crock Full At', 'complete': 'Goal Reached At'}.get(tail)


def timer_label(domain, key):
    tail = domain.removeprefix('cloud.smarthq.domain.')
    if tail == 'feed':
        return 'Until Next Feed' if key == 'secondsRemaining' else 'Since Last Feed'
    if tail == 'full':
        return 'Until Crock Full' if key == 'secondsRemaining' else 'Since Crock Full'
    if tail == 'complete':
        return 'Since Done'
    return 'Time Remaining' if key == 'secondsRemaining' else 'Time Elapsed'


def firmware_status(state):
    return str(state.get('upgradeStatus', '')).removeprefix('cloud.smarthq.type.upgrade.')


def firmware_install_error(service, item):
    """Validate freshly fetched device state before issuing an upgrade command."""
    if not is_sidekick(item):
        return 'This firmware control is limited to Sourdough Sidekick devices.'
    if item.get('presence') != 'ONLINE':
        return 'Sidekick must be online before installing firmware.'
    if UPGRADE not in (service.get('supportedCommands') or []):
        return 'This firmware service does not advertise the upgrade command.'
    if not all(service.get(key) for key in ('serviceType', 'domainType', 'serviceDeviceType')):
        return 'Firmware service metadata is incomplete.'
    state = service.get('state') or {}
    if state.get('disabled') is not False:
        return 'Firmware installation is disabled or its availability is unknown.'
    if firmware_status(state) not in ('available', 'error.busy'):
        return 'No installable firmware update is currently advertised.'
    main = next((s for s in item.get('services', []) if s.get('serviceType') == SOURDOUGH), {})
    run = (main.get('state') or {}).get('state', '')
    if run not in {f'cloud.smarthq.type.runstatus.{x}' for x in ('idle', 'off', 'stopped', 'standby')}:
        return 'Cancel the active Sidekick mode on the appliance before updating; an idle state must be confirmed.'
    return None


def mode_setting_command(service, item, token):
    """Validate a fresh sound/brightness/units service and construct its command."""
    if not service or not is_sidekick(item) or item.get('presence') != 'ONLINE':
        raise ValueError('Sidekick setting is unavailable or offline.')
    # In service.mode, disabled is optional. Omission does not disable an
    # advertised command. Explicit true and malformed values remain blocked.
    state = service.get('state') or {}
    if state.get('disabled') is True:
        raise ValueError('Sidekick reports this setting is disabled.')
    if 'disabled' in state and state['disabled'] is not False:
        raise ValueError('Sidekick returned an invalid setting availability flag.')
    if not all(service.get(k) for k in ('serviceType', 'domainType', 'serviceDeviceType')):
        raise ValueError('Sidekick setting metadata is incomplete.')
    modes = (service.get('config') or {}).get('supportedModes') or []
    tokens = [m if isinstance(m, str) else m.get('token') for m in modes if isinstance(m, (str, dict))]
    command = 'cloud.smarthq.command.mode.set'
    if service.get('serviceType') != 'cloud.smarthq.service.mode' or command not in (service.get('supportedCommands') or []) or token not in tokens:
        raise ValueError('The device does not advertise this setting option.')
    return {'commandType': command, 'mode': token}
