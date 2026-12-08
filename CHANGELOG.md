# Changelog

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
