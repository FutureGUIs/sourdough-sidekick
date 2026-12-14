"""Constants for the Sourdough Sidekick integration."""

DOMAIN = "sourdough_sidekick"

# Branding
MANUFACTURER = "GE Appliances"
DEFAULT_NAME = "Sourdough Sidekick"

# OAuth
OAUTH2_AUTHORIZE = "https://accounts.brillion.geappliances.com/oauth2/auth"
OAUTH2_TOKEN     = "https://accounts.brillion.geappliances.com/oauth2/token"
OAUTH2_SCOPE     = ""  # SmartHQ requires empty scope

# Digital Twin (Client) API base
API_BASE = "https://client.mysmarthq.com"

# REST endpoints
DEVICES_URL               = f"{API_BASE}/v2/device"
DEVICE_PRESENCE_URL       = f"{API_BASE}/v2/device/{{device_id}}/presence"
DEVICE_SETTINGS_URL       = f"{API_BASE}/v2/device/{{device_id}}/setting"
DEVICE_SETTING_DETAIL_URL = f"{API_BASE}/v2/device/{{device_id}}/setting/{{rule_id}}"

# ---------------------------------------------------------------------------
# LLM tools / messaging control
# ---------------------------------------------------------------------------
# Identifier of the custom LLM API this integration registers with HA.
LLM_API_ID = "sourdough_sidekick"
LLM_API_NAME = "Sourdough Sidekick"

# HA entity domains that must never be exposed to LLM-driven control through
# this integration's tools. Defense-in-depth: even if a user exposes these to
# Assist, the Sidekick tools refuse to act on them.
LLM_BLOCKED_DOMAINS: frozenset[str] = frozenset(
    {
        "lock",
        "alarm_control_panel",
        "camera",
    }
)
