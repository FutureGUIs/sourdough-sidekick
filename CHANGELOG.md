# Changelog

## 1.7.0

- Timer sensors are now anchored to the time SmartHQ says each reading was valid (`lastStateTime`) and count down locally, instead of freezing at the value loaded at startup. Idle timers report unknown instead of `0`.
- New timestamp sensors: **Next Feed**, **Crock Full At**, **Goal Reached At**, and **Next Goal** (the next date/time of the weekly goal).
- Sidekick service state is re-read over REST every 10 minutes, because the cloud does not push timer progress over the WebSocket.
- Starter Status, Starter Mode, and Goal Day are enum sensors with readable names ("In progress", "Auto goal", "Friday"). The underlying state for "in progress" changes from `in.progress` to `in_progress`; update any automations that compared against the old value. The original token is kept in the `raw_value` attribute.
- Removed the duplicate "Mode" sensor that showed the temperature unit (use the Temperature Unit select).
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
