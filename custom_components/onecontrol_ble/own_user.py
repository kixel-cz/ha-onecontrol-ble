"""Give Home Assistant its own device user, with its own packet counter.

The keys entered during setup belong to the user of the official app, so both share one
counter. The active user is stored at the top level of the entry data; the other one is
kept under APP_USER or OWN_USER, so that switching back needs no new keys.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .ble_client import ProtocolError, SoloMiniClient
from .protocol import SecurityData

_LOGGER = logging.getLogger(__name__)
APP_USER = "app_user"
OWN_USER = "own_user"
OWN_USER_NAME = "HA"
UNNAMED = ("", "NONAME")
PAIRED = "paired_with_pin"
USER_TYPE_ADMIN = 1


def security_from_data(data: Mapping[str, Any]) -> SecurityData:
    return SecurityData(
        ltk=bytes.fromhex(data["ltk"]),
        session_key=bytes.fromhex(data["session_key"]),
        session_id=bytes.fromhex(data["session_id"]),
        user_id=data.get("user_id", 0),
        last_cc=data.get("last_cc", 0),
    )


def security_to_data(security: SecurityData) -> dict[str, Any]:
    return {
        "ltk": security.ltk.hex(),
        "session_key": security.session_key.hex(),
        "session_id": security.session_id.hex(),
        "user_id": security.user_id,
        "last_cc": security.last_cc,
    }


async def async_create_own_user(
    hass: HomeAssistant, entry: ConfigEntry, client: SoloMiniClient
) -> None:
    """Create a user for Home Assistant, verify it and switch to it."""
    if APP_USER in entry.data or entry.data.get(PAIRED):
        raise HomeAssistantError("Home Assistant already uses its own user")
    try:
        user = await _find_or_create_user(hass, entry, client)
        own_client = client.for_user(user)
        await own_client.start_session()
        await async_name_own_user(own_client)
        _store_own_user(hass, entry, user)
        # Also proves that the session of the app still works
        await _check_permissions(client, user.user_id)
    except Exception as e:
        raise HomeAssistantError(
            f"Own user is not usable, keeping the current one: {e or type(e).__name__}"
        ) from e
    await _async_switch(hass, entry, client, user, activate=OWN_USER, keep=APP_USER)


async def async_use_app_user(
    hass: HomeAssistant, entry: ConfigEntry, client: SoloMiniClient
) -> None:
    """Switch back to the user shared with the official app."""
    if APP_USER not in entry.data:
        raise HomeAssistantError("Home Assistant already uses the user of the app")
    user = security_from_data(entry.data[APP_USER])
    await _async_switch(hass, entry, client, user, activate=APP_USER, keep=OWN_USER)


async def _find_or_create_user(
    hass: HomeAssistant, entry: ConfigEntry, client: SoloMiniClient
) -> SecurityData:
    """Reuse the user of an earlier attempt, the device has only a few slots."""
    if stored := entry.data.get(OWN_USER):
        users = (await client.fetch_all()).get("users")
        if users is None:
            raise ProtocolError("cannot read the users of the device")
        if any(
            user["uid"] == stored["user_id"] and user["name"] in (OWN_USER_NAME, *UNNAMED)
            for user in users
        ):
            return security_from_data(stored)
    user = await client.create_user()
    # Store the key right away, the device never reveals it again
    _store_own_user(hass, entry, user)
    _LOGGER.info("Created device user %d for Home Assistant", user.user_id)
    return user


async def async_name_own_user(client: SoloMiniClient) -> None:
    """Name the user of the client; the name only helps to recognize it in the app."""
    if not await client.set_user_name(client.security.user_id, OWN_USER_NAME):
        _LOGGER.warning("Device user %d could not be named", client.security.user_id)


def _store_own_user(hass: HomeAssistant, entry: ConfigEntry, user: SecurityData) -> None:
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, OWN_USER: security_to_data(user)}
    )


async def _check_permissions(client: SoloMiniClient, user_id: int) -> None:
    user = await client.get_user(user_id)
    if user is None:
        raise ProtocolError("cannot read the permissions of the new user")
    if user["type"] != USER_TYPE_ADMIN and not user["actions_mask"] >> client.action & 1:
        raise ProtocolError("the new user is not allowed to open the gate")


async def _async_switch(
    hass: HomeAssistant,
    entry: ConfigEntry,
    client: SoloMiniClient,
    user: SecurityData,
    *,
    activate: str,
    keep: str,
) -> None:
    previous = await client.replace_security(user)
    data = {key: value for key, value in entry.data.items() if key != activate}
    data[keep] = security_to_data(previous)
    hass.config_entries.async_update_entry(entry, data={**data, **security_to_data(user)})
    _LOGGER.info("Switched from device user %d to %d", previous.user_id, user.user_id)
