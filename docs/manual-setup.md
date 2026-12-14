# Manual setup and extras

HACS is the recommended way to install the integration (see the [README](../README.md)). This page covers a manual install, the optional theme and the notification blueprint.

This integration supports only the Sourdough Sidekick. Other SmartHQ appliances on the same account are ignored.

## Manual installation

1. Download the latest release ZIP and copy its `custom_components/sourdough_sidekick` folder to `/config/custom_components/sourdough_sidekick`.
2. Restart Home Assistant.
3. Under Settings → Devices & services → Application credentials, add credentials for **Sourdough Sidekick** with your SmartHQ developer app's Client ID and Client Secret.
4. Add the **Sourdough Sidekick** integration and complete account authorization.

The SmartHQ developer app callback is exactly `https://my.home-assistant.io/redirect/oauth`. When My Home Assistant asks, choose your own Home Assistant URL. Keep secrets out of chat, issues and source files.

### Replacing the earlier `smarthq`-domain build

1. Remove the earlier integration entry under Settings → Devices & services. Its display name may already be Sourdough Sidekick, but it belongs to the old `smarthq` domain.
2. Remove the old `/config/custom_components/smarthq` folder.
3. Install this integration as above.

Entity IDs may change because this is a new integration entry, so reselect entities in existing dashboards and automations. Do not leave both integrations enabled for the same device.

## Theme

1. Copy `themes/sourdough_sidekick.yaml` to `/config/themes/sourdough_sidekick.yaml`.
2. If themes are not already configured, merge this into the existing `frontend:` section of `configuration.yaml`:

   ```yaml
   frontend:
     themes: !include_dir_merge_named themes
   ```

3. Restart Home Assistant, or run the `frontend.reload_themes` action if the themes directory was already configured.

The theme uses the website's cream `#F0EBE1`, brown `#A39382` and beige `#E2D3C0`. The DM Sans font has system-font fallbacks.

## Notifications

Copy `blueprints/automation/sourdough_sidekick/sidekick_notifications.yaml` to the same path under `/config/blueprints/`. Create an automation from the blueprint, choose the Starter Status sensor and the optional crock full alert sensor, and choose your notification actions. The default is a Home Assistant persistent notification; for mobile push, use `{{ sidekick_message }}` as the message of your mobile app action. Initial unknown/unavailable transitions are ignored, and the blueprint sends no commands to the Sidekick.

## Validation

Run the portable tests from the repository root:

```text
python -m unittest discover -s tests -v
```

## Source and branding

Based on GE Appliances' SmartHQ integration at commit `6e52439b1366a4edb77118ae446c11bf6e0570d3`: https://github.com/geappliances/geappliances-smarthq-integration

The upstream BSD-3-Clause license and README are preserved as LICENSE and UPSTREAM_README.md. This package is not an official GE release. Brand artwork comes from the logo assets on https://www.sourdoughsidekick.com/, resized without redrawing.

API references: https://docs.smarthq.com/data-model/devices/sourdough-starter/ and https://docs.smarthq.com/data-model/services/cloud.smarthq.service.firmware.v1/
