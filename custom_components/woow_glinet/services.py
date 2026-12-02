"""Services for the WOOW GL.iNet integration."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .activity import Origin
from .const import (
    ATTR_IP,
    ATTR_MAC,
    ATTR_NAME,
    DOMAIN,
    SERVICE_ADD_STATIC_IP,
    SERVICE_REMOVE_STATIC_IP,
    SERVICE_SET_CLIENT_NAME,
)

_LOGGER = logging.getLogger(__name__)

ATTR_DEVICE_ID = "device_id"

ADD_STATIC_IP_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_MAC): cv.string,
        vol.Required(ATTR_IP): cv.string,
        vol.Required(ATTR_NAME): cv.string,
    }
)

REMOVE_STATIC_IP_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_MAC): cv.string,
    }
)

SET_CLIENT_NAME_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_MAC): cv.string,
        vol.Required(ATTR_NAME): cv.string,
    }
)


def async_register_services(hass: HomeAssistant) -> None:
    """Register the woow_glinet services once, even with multiple routers."""
    if hass.services.has_service(DOMAIN, SERVICE_ADD_STATIC_IP):
        return

    # imported here to avoid a circular import with __init__.py at module load time
    from . import async_get_coordinator_for_device

    async def _resolve(call: ServiceCall):
        coordinator = async_get_coordinator_for_device(hass, call.data[ATTR_DEVICE_ID])
        if coordinator is None:
            raise HomeAssistantError(f"找不到對應的 GL.iNet 路由器裝置：{call.data[ATTR_DEVICE_ID]}")
        return coordinator

    async def _async_add_static_ip(call: ServiceCall) -> None:
        # 固定 IP 是這台裝置自己的 DHCP server 的設定，只有 router 模式下才有意義，
        # 這個檢查（和 MAC／IP 格式、網段、重複綁定的檢查）都在 actions 裡。
        coordinator = await _resolve(call)
        await coordinator.actions.add_static_ip(
            call.data[ATTR_MAC],
            call.data[ATTR_IP],
            call.data[ATTR_NAME],
            origin=Origin("service", call.context),
        )

    async def _async_remove_static_ip(call: ServiceCall) -> None:
        # lan.remove_static_bind wants {mac, mode: 0} (what the router's own admin UI sends; a GL-BE6500 on 4.9.2 takes
        # it). A GL-SFT1200 on 4.8.3 answers "Invalid params" to anything: then the error explains the manual way (SSH).
        coordinator = await _resolve(call)
        await coordinator.actions.remove_static_ip(call.data[ATTR_MAC], origin=Origin("service", call.context))

    async def _async_set_client_name(call: ServiceCall) -> None:
        coordinator = await _resolve(call)
        await coordinator.actions.rename_client(
            call.data[ATTR_MAC], call.data[ATTR_NAME], origin=Origin("service", call.context)
        )

    # Changing the router is for administrators only (a read-only user must not reserve addresses through the API).
    async_register_admin_service(
        hass, DOMAIN, SERVICE_ADD_STATIC_IP, _async_add_static_ip, schema=ADD_STATIC_IP_SCHEMA
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REMOVE_STATIC_IP,
        _async_remove_static_ip,
        schema=REMOVE_STATIC_IP_SCHEMA,
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_SET_CLIENT_NAME, _async_set_client_name, schema=SET_CLIENT_NAME_SCHEMA
    )
