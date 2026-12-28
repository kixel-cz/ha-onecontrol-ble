"""Config flow for 1Control SoloMini BLE."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
)
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .ble_client import NoFreeSlotError, SoloMiniClient, WrongPinError
from .own_user import PAIRED, async_name_own_user, security_to_data
from .protocol import SecurityData, parse_mitm_log

_LOGGER = logging.getLogger(__name__)
DOMAIN = "onecontrol_ble"
PIN_LENGTH = 8
SOLOMINI_SERVICE_UUID = "d973f2e0-b19e-11e2-9e96-0800200c9a66"


def _is_hex(s: str, length: int) -> bool:
    s = s.strip().lower().replace(" ", "")
    return len(s) == length and all(c in "0123456789abcdef" for c in s)


class OneControlConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    VERSION = 1

    def __init__(self) -> None:
        self._parsed: dict = {}
        self._discovered_address: str = ""
        self._discovered_name: str = "SoloMini"
        self._discovered_devices: dict[str, str] = {}
        self._paired: SecurityData | None = None
        self._paired_address: str = ""

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> config_entries.ConfigFlowResult:
        address = discovery_info.address
        await self.async_set_unique_id(address)
        self._abort_if_unique_id_configured()
        self._discovered_address = address
        self._discovered_name = discovery_info.name or "SoloMini"
        self.context["title_placeholders"] = {
            "name": self._discovered_name,
            "address": address,
        }
        return await self.async_step_keys()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        for info in async_discovered_service_info(self.hass, connectable=True):
            if SOLOMINI_SERVICE_UUID in [s.lower() for s in info.service_uuids]:
                self._discovered_devices[info.address] = (
                    f"{info.name or 'SoloMini'} ({info.address})"
                )

        if self._discovered_devices:
            return await self.async_step_pick_device()
        return await self.async_step_keys()

    async def async_step_pick_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            address = user_input["address"]
            if address == "manual":
                return await self.async_step_keys()
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._discovered_address = address
            name = self._discovered_devices.get(address, "SoloMini")
            self._discovered_name = name.split(" (")[0]
            return await self.async_step_keys()

        options = [
            SelectOptionDict(value=address, label=label)
            for address, label in self._discovered_devices.items()
        ]
        options.append(SelectOptionDict(value="manual", label="Enter manually"))

        return self.async_show_form(
            step_id="pick_device",
            data_schema=vol.Schema(
                {
                    vol.Required("address"): SelectSelector(
                        SelectSelectorConfig(options=options, translation_key="device")
                    ),
                }
            ),
        )

    async def async_step_keys(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(step_id="keys", menu_options=["pin", "mitm"])

    async def async_step_pin(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Pair as a new user of the device, which needs nothing but its PIN."""
        errors: dict[str, str] = {}
        if user_input is not None:
            address = (self._discovered_address or user_input["address"]).upper().strip()
            pin = user_input["pin"].strip()
            if not (len(pin) == PIN_LENGTH and pin.isascii() and pin.isdigit()):
                errors["pin"] = "invalid_pin"
            else:
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                if error := await self._async_pair(address, pin):
                    errors["pin" if error == "wrong_pin" else "base"] = error
                else:
                    assert self._paired is not None
                    return self.async_create_entry(
                        title=self._discovered_name,
                        data={
                            "address": address,
                            "name": self._discovered_name,
                            "action": 0,
                            PAIRED: True,
                            **security_to_data(self._paired),
                        },
                    )

        schema: dict[Any, Any] = {
            vol.Required("pin"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
        }
        if not self._discovered_address:
            address = (user_input or {}).get("address", "")
            schema = {vol.Required("address", default=address): str, **schema}
        return self.async_show_form(step_id="pin", data_schema=vol.Schema(schema), errors=errors)

    async def _async_pair(self, address: str, pin: str) -> str | None:
        """Pair and verify the new user; return an error key if it failed."""
        ble_device = async_ble_device_from_address(self.hass, address, connectable=True)
        if ble_device is None:
            return "cannot_connect"
        client = SoloMiniClient(
            address, SecurityData(bytes(16), bytes(16), bytes(8)), ble_device=ble_device
        )
        try:
            if self._paired is None or self._paired_address != address:
                self._paired = await client.pair(pin)
                self._paired_address = address
        except WrongPinError as e:
            _LOGGER.error("Pairing failed: %s", e)
            return "wrong_pin"
        except NoFreeSlotError:
            return "no_free_slot"
        except Exception as e:
            _LOGGER.error("Pairing failed: %s", e or type(e).__name__)
            return "pairing_failed"

        # From here on a retry must not pair again, it would take another user slot
        client = client.for_user(self._paired)
        try:
            await client.verify_session()
        except Exception as e:
            _LOGGER.error("Verifying the new user failed: %s", e or type(e).__name__)
            return "verification_failed"
        await async_name_own_user(client)
        return None

    async def async_step_mitm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            mitm_log = user_input.get("mitm_log", "").strip()
            if mitm_log:
                parsed = parse_mitm_log(mitm_log)
                if parsed.get("ltk") and parsed.get("session_key") and parsed.get("session_id"):
                    self._parsed = parsed
                else:
                    errors["mitm_log"] = "parse_failed"
            if not errors:
                return await self.async_step_device()

        return self.async_show_form(
            step_id="mitm",
            data_schema=vol.Schema(
                {
                    vol.Optional("mitm_log", default=""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            address = user_input["address"].upper().strip()
            ltk = user_input["ltk"].strip().lower().replace(" ", "")
            sk = user_input["session_key"].strip().lower().replace(" ", "")
            sid = user_input["session_id"].strip().lower().replace(" ", "")

            if not _is_hex(ltk, 32):
                errors["ltk"] = "invalid_hex"
            elif not _is_hex(sk, 32):
                errors["session_key"] = "invalid_hex"
            elif not _is_hex(sid, 16):
                errors["session_id"] = "invalid_hex"
            else:
                if not self._discovered_address:
                    await self.async_set_unique_id(address)
                    self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input.get("name", self._discovered_name),
                    data={
                        "address": address,
                        "name": user_input.get("name", self._discovered_name),
                        "ltk": ltk,
                        "session_key": sk,
                        "session_id": sid,
                        "user_id": user_input.get("user_id", 0),
                        "action": user_input.get("action", 0),
                        "last_cc": self._parsed.get("last_cc", 0),
                    },
                )

        default_address = self._discovered_address if self._discovered_address != "manual" else ""

        schema = vol.Schema(
            {
                vol.Required("address", default=default_address): str,
                vol.Optional("name", default=self._discovered_name): str,
                vol.Required("ltk", default=self._parsed.get("ltk", "")): str,
                vol.Required("session_key", default=self._parsed.get("session_key", "")): str,
                vol.Required("session_id", default=self._parsed.get("session_id", "")): str,
                vol.Optional("user_id", default=0): int,
                vol.Optional("action", default=0): int,
            }
        )
        return self.async_show_form(
            step_id="device",
            data_schema=schema,
            errors=errors,
        )
