"""Pure helpers for capability-driven Sidekick features."""
from datetime import datetime, time, timedelta, timezone
from math import isfinite

SOURDOUGH = 'cloud.smarthq.service.sourdoughstarter.v1'
FIRMWARE = 'cloud.smarthq.service.firmware.v1'
UPGRADE = 'cloud.smarthq.command.firmware.v1.upgrade'


def is_sidekick(item):
    return item.get('deviceType') == 'cloud.smarthq.device.sourdoughstarter' or any(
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


def parse_time(value):
    """Parse an ISO-8601 timestamp into an aware UTC datetime, or None."""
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
    if parse_time(svc.get('lastStateTime')) is not None:
        full[STATE_TIME_KEY] = svc['lastStateTime']
    return full


FEED_INTERVAL = timedelta(hours=24)
FEEDING = 'feeding'
# Statuses during which Auto mode keeps feeding toward the goal.
AUTO_FEEDING_STATUSES = ('in_progress', FEEDING)


def feed_finished(previous_status, status):
    """A feeding ended: the status left `feeding` (one feed can pulse several times)."""
    return previous_status == FEEDING and status not in (None, FEEDING)


def estimate_next_feed(mode, status, last_feed, interval=FEED_INTERVAL):
    """Auto mode schedules feeds on the appliance and does not report them.

    Estimate one interval after the last observed feed while an Auto run is
    active; otherwise there is no basis for a guess.
    """
    last = parse_time(last_feed)
    if mode != 'auto' or status not in AUTO_FEEDING_STATUSES or last is None:
        return None
    return last + interval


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
