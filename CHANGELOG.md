# Changelog

## 1.9.2

- **Notification switches:** tested on a real Sidekick, the SmartHQ cloud rejects every way of changing a notification setting. The correct request (`PUT` with `ruleEnabled`) returns a server error, and GE's own SmartHQ integration reports the same. The integration now sends only that one request instead of trying several formats, and a failed change shows "SmartHQ's cloud currently can't change notification settings; use the SmartHQ app". The switches still show each setting's current state and will work without changes if SmartHQ fixes the server.

## 1.9.1

Fixes from a code review after the 1.9.0 refactor.

- **Timers no longer drop out every few minutes.** The firmware entities polled every 5 minutes and replaced the Sidekick's stored state with raw cloud data, losing the time each timer reading was taken. Crock Full At, Goal Reached At and the countdowns could go unknown until the next push. The firmware entities now share the 10-minute refresh (they still poll while an install runs), and every refresh merges instead of replacing.
- **Other appliances are fully ignored.** Live pushes for other SmartHQ devices on the account were still added to the integration's data and showed up in the Assist/AI tools, diagnostics and the settings refresh.
- **Fixed the temperature offset in Celsius.** The offset was converted like a temperature (−10 °F became −23 °C) instead of a difference (−6 °C), so the options and the values sent were wrong when the Sidekick is set to Celsius.
- **Fixed new alert types being added from a worker thread** when they first arrive.
- **Sign-in problems now ask you to re-authenticate.** A rejected or unrefreshable token on the live connection starts the re-authentication flow instead of retrying forever, and setup failures caused by credentials are reported as such.
- **Notification switches report failures** instead of silently snapping back. Setting changes only try updates on the setting's own URL and stop on real errors.
- **Ambient temperature always reports °F** and Home Assistant converts it to your display unit. Its unit no longer flips when the Sidekick's unit setting changes, which disrupted long-term statistics.
- A failed settings fetch at startup now retries setup instead of starting without the notification switches.
- The integration can be added once per Home Assistant instance.
- REST requests have a 30-second timeout; network errors are reported consistently.
- Internal: per-entry data moved to `entry.runtime_data`, one shared device-info and data-access module, the setting/timer refresh is a scheduled interval, unloading only cleans up after the platforms unload, and unused appliance code paths were removed. 16 new tests cover these fixes.

## 1.9.0

**Sourdough Sidekick only.** The integration now supports only the Sourdough Sidekick; other SmartHQ appliances on the account are ignored and get no devices or entities. It also includes the follow-up sweep for the same kinds of issues raised in the default-repository review.

### Scope

- Removed all code for other SmartHQ appliances (ovens, ranges, smokers, refrigerators, laundry, dishwashers, water heaters, thermostats, lights and so on): the `number`, `button`, `climate`, `water_heater`, `light` and `text` platforms, their commands and service mappings. The Sidekick's own entities and their IDs are unchanged.
- Removed the `set_cavity_light_mode` action (ovens only).
- Removed the **Configure** options (alternative temperature units), which no entity used.
- The Assist / LLM tools describe and control only the Sidekick (its selects and switches). The cooking-appliance confirmation step, which could never apply to a Sidekick, was removed; sensitive domains are still always refused.
- Removed the dashboard generator (`tools/make_dashboard.py`) and its dashboard images (`www/sourdough_sidekick`). The theme and notification blueprint remain.

### Review follow-ups

- **Diagnostics instead of debug actions.** Removed the `dump`, `diagnose`, `alert_snapshot`, `enable_debug_alerts` and `disable_debug_alerts` actions, which wrote the full device store (including account, adapter and gateway IDs) to warning-level logs and to notifications, and two of which did nothing. Use **Download diagnostics** on the integration instead; identifiers are redacted.
- **Repair issue instead of a notification** when the live SmartHQ connection keeps failing. It shows the error type only and is removed automatically when the connection recovers.
- **Uses Home Assistant's shared HTTP session** for the WebSocket instead of creating its own, and runs the connection as a Home Assistant background task so it stops cleanly.
- **Quieter logs:** routine messages (connections, subscriptions, commands) are now debug level.
- Fixed the WebSocket client using a separate state store when the device list was empty at startup.

## 1.8.0

Changes from the Home Assistant default-repository review.

- **Credentials are never logged or shown.** The WebSocket URL carries the access token, so only its host is logged. HTTP debug logging no longer includes response bodies or query strings, error messages carry the HTTP status instead of response text, and connection-failure logs and the connection notification name the error type only. Removed unused legacy command code that referenced a token attribute.
- **Removed the assistant convenience layer.** The integration no longer exposes its entities to Assist on every start (exposure is your choice in Settings > Voice assistants), no longer adds its LLM API to another integration's conversation agent, and the Telegram bridge is gone. The related options were removed; the options flow keeps only alternative temperature units.
- **Removed the `create_completion_automation` LLM tool**, which wrote model-generated automations to `automations.yaml`.
- **Fixed the LLM API prompt and tool descriptions** to use the real tool names (`sourdough_sidekick_*`), and documented the optional LLM API and Assist use in the README.

## 1.7.2

- **Last Feed** also detects feeds from the starter amount going up, not just from the status changing to "feeding". The cloud does not always push the short "feeding" status (a Dec 9 feed was missed), but the new starter amount always arrives; the feed is timed by the cloud's own timestamp for that change when available. A status change and an amount change within two hours count as one feed, and a drop in the amount (starter removed by hand) is not a feed.
- **Next Feed** in Auto goal mode now uses the observed interval between the last two feeds (about 21 h 40 m on a real run) instead of a flat 24 hours. Intervals outside 4-30 hours, which mean a feed was missed, fall back to 24 hours. The `source` attribute shows which was used, and Last Feed has `previous_feed` and `feed_interval_minutes` attributes.

## 1.7.1

- **Last Feed**: new timestamp sensor recording when the Sidekick last finished feeding (the status leaving "feeding"). It is restored across restarts and stays empty until the first feeding is seen.
- **Next Feed** now estimates the next feeding in Auto goal mode as Last Feed + 24 hours, because Auto mode schedules feeds on the appliance and the cloud reports no feed timer. The `estimated` and `source` attributes say whether the value is an estimate; a running feed timer from the cloud always takes precedence.
- Fixed Goal Reached At / Since Done drifting forward on every refresh. The cloud's completion timer is a static value with no timestamp, so timers without a known reading time now report unknown instead of being anchored to "now".

## 1.7.0

- Timer sensors are now anchored to the time SmartHQ says each reading was valid (`lastStateTime`) and count down locally, instead of freezing at the value loaded at startup. Idle timers report unknown instead of `0`.
- New timestamp sensors: **Next Feed**, **Crock Full At**, **Goal Reached At**, and **Next Goal** (the next date/time of the weekly goal).
- Sidekick service state is re-read over REST every 10 minutes, because the cloud does not push timer progress over the WebSocket.
- Starter Status and Starter Mode are enum sensors with readable names ("In progress", "Auto goal"). The underlying state for "in progress" changes from `in.progress` to `in_progress`; update any automations that compared against the old value. The original token is kept in the `raw_value` attribute.
- Removed the duplicate "Mode" sensor that showed the temperature unit (use the Temperature Unit select).
- **Entity cleanup** (replaced entities are removed from the registry automatically):
  - Goal Day, Goal Hour, Goal Minute and Goal Schedule are replaced by the single **Next Goal** timestamp.
  - Flour/Water/Starter Ratio, Flour/Water/Starter Amount and Feeding Frequency are replaced by **Feeding Recipe**, a readable summary for the active mode ("Auto goal, 450 g", "1:5:5 starter:flour:water, every 12 h", "45 g starter, 225 g flour, 225 g water, every 12 h") with the numbers as attributes. The cloud only sends the fields the current mode uses, so separate sensors were mostly unavailable.
  - The "Until Next Feed" / "Until Crock Full" / "Since Done" countdowns are disabled by default; the timestamp sensors are the primary entities.
  - RSSI is now **Signal Strength**, a diagnostic sensor disabled by default.
  - Ambient Temperature drops the "(°F)" suffix and uses the temperature device class, so it graphs and converts like other temperature sensors.
  - Alert binary sensors come from the alert types the Sidekick advertises (for example "Alert: Crock Full") instead of seven generic appliance alerts (contractor mode, enhanced features, OTA) that never fire on a Sidekick. Event alerts are no longer marked as problems.
  - Names no longer repeat the device name ("Sourdough Sidekick Sourdough Sidekick Crock Full" becomes "Crock Full notification"); the offset select is **Temperature Offset** under Configuration.
- Packaging: removed upstream test files, an unused constants module, and duplicate icons from the installed folder; synced translations; quieter settings logging.

## 1.6.1

- Climate and water heater entities use the `native_` temperature properties introduced in Home Assistant 2026.11, removing the deprecation warnings ahead of the 2027.11 removal.
- Minimum Home Assistant version is now 2026.11.0.

## 1.6.0

- Dedicated `sourdough_sidekick` integration domain and folder.
- Sourdough Sidekick branding with local light/dark icons and wordmarks.
- Status, recipe, goal schedule, crock presence, and named timer sensors.
- Capability-driven sound, brightness, and temperature settings.
- Optional mode-service `disabled` flag handled correctly.
- Manual firmware installation with eligibility checks and completion monitoring.
- Optional dashboard generator, theme, and notification blueprint.
- HACS repository metadata and validation workflows.

Sound, brightness, and firmware installation have been confirmed on the owner's device. Other capabilities depend on the cloud services exposed by each device.
