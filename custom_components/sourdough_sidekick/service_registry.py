"""SmartHQ service and command types used by the Sourdough Sidekick."""
from __future__ import annotations

# Service types on the Sidekick
MODE_SERVICE = "cloud.smarthq.service.mode"
TEMPERATURE_SERVICE = "cloud.smarthq.service.temperature"
CYCLETIMER_SERVICE = "cloud.smarthq.service.cycletimer"
INTEGER_SERVICE = "cloud.smarthq.service.integer"
SOURDOUGHSTARTER_SERVICE = "cloud.smarthq.service.sourdoughstarter.v1"

# Commands the Sidekick accepts
CMD_MODE_SET = "cloud.smarthq.command.mode.set"
CMD_TEMPERATURE_SET = "cloud.smarthq.command.temperature.set"
CMD_INTEGER_SET = "cloud.smarthq.command.integer.set"


# Alert types older versions registered on every device; only used to remove
# those stale entities from the registry.
COMMON_ALERTS: frozenset[str] = frozenset({
    "cloud.smarthq.alert.contractormode.disabled",
    "cloud.smarthq.alert.ota.update.critical",
    "cloud.smarthq.alert.enhancedfeature.disabled",
    "cloud.smarthq.alert.enhancedfeature.enabled",
    "cloud.smarthq.alert.enhancedfeature.initialized",
    "cloud.smarthq.alert.enhancedfeature.supportedchanged",
    "cloud.smarthq.alert.ota.update",
})


def make_unique_id(device_id: str, service_id: str, suffix: str) -> str:
    """Build a stable, collision-free unique_id for an entity.

    Format: {device_id}_{service_id}_{suffix}
    """
    return f"{device_id}_{service_id}_{suffix}"
