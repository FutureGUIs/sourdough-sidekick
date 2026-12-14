"""Security helpers for the Sourdough Sidekick LLM tools.

Deterministic checks applied by every control tool before it acts, independent
of the LLM so they cannot be reasoned around by prompt injection: entities in
sensitive domains (locks, alarms, cameras) are always refused.
"""
from __future__ import annotations

from homeassistant.core import split_entity_id

from .const import LLM_BLOCKED_DOMAINS


def is_entity_blocked(entity_id: str) -> bool:
    """Return True if the entity belongs to a domain that must never be controlled."""
    try:
        domain = split_entity_id(entity_id)[0]
    except ValueError:
        return True  # malformed entity id -> block by default
    return domain in LLM_BLOCKED_DOMAINS
