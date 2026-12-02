"""A GL-BE6500 (Flint 3e) on firmware 4.9.2: what differs from the GL-SFT1200 the integration was first written for.

The mock's "be6500" model answers the way one of these routers did on 2026-12-02: SHA-256 crypt at login, Wi-Fi
interfaces wifi2g/guest2g/iot2g + wifi5g/guest5g/iot5g, a client on the 5 GHz guest network ("5G_Guest"),
reservations listed as {mac (lower case), ip, tag}, lan.remove_static_bind that works with {mac, mode: 0}, and
clients.set_info {mac, alias, class} that renames a client (and its reservation).

The same features on a firmware that lacks them (the default, GL-SFT1200 model) are at the end of this file.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er
from mock_router import MockRouter
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.woow_glinet.actions import ActionError, GlinetActions
from custom_components.woow_glinet.activity import ActivityLog, Origin
from custom_components.woow_glinet.const import DOMAIN
from custom_components.woow_glinet.coordinator import GlinetCoordinator
from custom_components.woow_glinet.feed import router_snapshot
from testkit import HOST, HOST2, STRANGER_MAC, RouterWorld
from conftest import SetupRouter

PANEL = Origin("panel", user="Alice")
MAC0, MAC1, MAC2, MAC3 = (f"AA:BB:CC:00:00:0{i}" for i in range(4))  # 2 is offline; 3 is on the 5 GHz guest network
BIND1 = {"mac": "aa:bb:cc:00:00:01", "ip": "192.168.8.51", "tag": "Desk PC"}  # how this firmware lists a reservation


@pytest.fixture
def router(world: RouterWorld) -> MockRouter:
    """This module's router: a GL-BE6500 on 4.9.2 with 6 clients (0, 1, 3, 4 online; 2, 5 offline)."""
    return world.add(HOST, model="be6500")


@pytest.fixture
def actions(coordinator: GlinetCoordinator) -> GlinetActions:
    return coordinator.actions


def newest(activity: ActivityLog) -> dict[str, Any]:
    return activity.recent(1)[0]


def device_name(hass: HomeAssistant, entry: MockConfigEntry, mac: str) -> str | None:
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, f"client_{mac}"), entry.entry_id)
    return device.name if device else None


async def with_bind(coordinator: GlinetCoordinator, router: MockRouter, *binds: dict[str, str]) -> None:
    router.configure(static_binds=list(binds or [BIND1]))
    await coordinator.async_refresh()


async def ws(client: Any, type_: str, **payload: Any) -> dict[str, Any]:
    await client.send_json_auto_id({"type": type_, **payload})
    return await asyncio.wait_for(client.receive_json(), timeout=10)


# ===================================================================================== the router itself
async def test_it_logs_in_with_sha256_crypt_and_reports_its_model(coordinator: GlinetCoordinator, router: MockRouter,
                                                                  world: RouterWorld) -> None:
    assert (router.alg, router.hash_method) == (5, "sha256"), "what a GL-BE6500 on 4.9.2 asks for"
    assert coordinator.last_update_success
    assert world.count("login") == 1
    snapshot = router_snapshot(coordinator)
    assert (snapshot["model"], snapshot["firmware"]) == ("GL-BE6500", "4.9.2")


async def test_every_wifi_interface_gets_a_switch_including_the_iot_networks(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    for name in ("wifi2g", "guest2g", "iot2g", "wifi5g", "guest5g", "iot5g"):
        assert registry.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_wifi_{name}"), name
    entity_id = registry.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_wifi_iot2g")
    assert hass.states.get(entity_id).state == "off", "the IoT network is off, as the router says"


async def test_a_client_on_the_guest_network_is_tracked_like_the_others(hass: HomeAssistant, entry: MockConfigEntry,
                                                                         coordinator: GlinetCoordinator) -> None:
    assert device_name(hass, entry, MAC3) == "Hue Bridge"
    record = next(c for c in router_snapshot(coordinator)["clients"] if c["mac"] == MAC3)
    assert (record["iface"], record["ip"], record["online"]) == ("5G_Guest", "192.168.9.13", True)


# ===================================================================================== reservation names (`tag`)
async def test_a_reservation_is_named_after_its_tag(coordinator: GlinetCoordinator, router: MockRouter) -> None:
    await with_bind(coordinator, router)
    assert coordinator.data.static_binds[0]["name"] == "Desk PC"
    snapshot = router_snapshot(coordinator)
    assert snapshot["static_binds"] == [{"mac": "aa:bb:cc:00:00:01", "ip": "192.168.8.51", "name": "Desk PC"}]
    record = next(c for c in snapshot["clients"] if c["mac"] == MAC1)
    assert record["static_ip"] == "192.168.8.51", "the lower-case MAC of the reservation still matches the client"


async def test_a_reservation_added_here_comes_back_with_its_name(actions: GlinetActions, coordinator: GlinetCoordinator,
                                                                 router: MockRouter) -> None:
    await actions.add_static_ip(MAC1, "192.168.8.51", "Desk PC", origin=PANEL)
    assert router.static_binds == [BIND1]
    assert [(b["ip"], b["name"]) for b in coordinator.data.static_binds] == [("192.168.8.51", "Desk PC")]


async def test_a_second_reservation_for_the_same_device_is_still_refused(actions: GlinetActions, coordinator: GlinetCoordinator,
                                                                         router: MockRouter) -> None:
    await with_bind(coordinator, router)
    with pytest.raises(ActionError) as err:
        await actions.add_static_ip("aa-bb-cc-00-00-01", "192.168.8.52", "Again", origin=PANEL)
    assert err.value.code == "mac_already_bound"
    assert "192.168.8.51" in str(err.value), "it says which address the device has"


# ===================================================================================== removing a fixed IP
async def test_remove_static_ip_removes_the_reservation(actions: GlinetActions, coordinator: GlinetCoordinator, router: MockRouter,
                                                       world: RouterWorld, activity: ActivityLog) -> None:
    await with_bind(coordinator, router)
    await actions.remove_static_ip("aa-bb-cc-00-00-01", origin=PANEL)
    assert router.static_binds == []
    assert world.calls("lan.remove_static_bind")[-1].args == {"mac": "aa:bb:cc:00:00:01", "mode": 0}, (
        "the MAC as the router listed it, and the mode its own admin UI sends")
    assert coordinator.data.static_binds == [], "the list is read again"
    entry = newest(activity)
    assert (entry["msg"], entry["ok"]) == ("static_ip_removed", True)
    assert {"name": "Desk PC", "mac": MAC1, "ip": "192.168.8.51"}.items() <= entry["args"].items()


async def test_remove_static_ip_of_a_device_without_one_is_refused(actions: GlinetActions, world: RouterWorld,
                                                                   activity: ActivityLog) -> None:
    with pytest.raises(ActionError) as err:
        await actions.remove_static_ip(MAC1, origin=PANEL)
    assert err.value.code == "not_bound"
    assert world.count("lan.remove_static_bind") == 0
    entry = newest(activity)
    assert (entry["msg"], entry["ok"], entry["args"]["code"]) == ("static_ip_remove_failed", False, "not_bound")


async def test_remove_static_ip_refuses_a_malformed_mac(actions: GlinetActions, world: RouterWorld, activity: ActivityLog) -> None:
    with pytest.raises(ActionError) as err:
        await actions.remove_static_ip("not-a-mac", origin=PANEL)
    assert err.value.code == "invalid_mac"
    assert newest(activity)["msg"] == "static_ip_remove_failed"
    assert world.count("lan.remove_static_bind") == 0


async def test_remove_static_ip_needs_router_mode(setup_router: SetupRouter, world: RouterWorld) -> None:
    entry = await setup_router("192.0.2.30", model="be6500", mode="ap", static_binds=[BIND1])
    with pytest.raises(ActionError) as err:
        await entry.runtime_data.coordinator.actions.remove_static_ip(MAC1, origin=PANEL)
    assert err.value.code == "not_router_mode"
    assert world.count("lan.remove_static_bind", "192.0.2.30") == 0


async def test_remove_static_ip_passes_on_other_router_errors(actions: GlinetActions, coordinator: GlinetCoordinator,
                                                              router: MockRouter, world: RouterWorld) -> None:
    await with_bind(coordinator, router)
    router.configure(error_methods={"lan.remove_static_bind": (-32603, "Internal error")})
    with pytest.raises(ActionError) as err:
        await actions.remove_static_ip(MAC1, origin=PANEL)
    assert err.value.code == "api_error"
    assert router_snapshot(coordinator)["features"]["static_ip_remove"] is True, "only 'Invalid params' means unsupported"


async def test_the_remove_static_ip_service_removes_it(hass: HomeAssistant, coordinator: GlinetCoordinator, router: MockRouter) -> None:
    await with_bind(coordinator, router)
    await hass.services.async_call(DOMAIN, "remove_static_ip", {"device_id": coordinator.router_device_id, "mac": MAC1}, blocking=True)
    assert router.static_binds == []


async def test_the_panel_removes_a_fixed_ip(hass: HomeAssistant, hass_ws_client: WebSocketGenerator, entry: MockConfigEntry,
                                            coordinator: GlinetCoordinator, router: MockRouter) -> None:
    await with_bind(coordinator, router)
    client = await hass_ws_client(hass)
    response = await ws(client, "woow_glinet/static_ip/remove", entry_id=entry.entry_id, mac=MAC1)
    assert response["success"] is True, response
    assert router.static_binds == []
    response = await ws(client, "woow_glinet/static_ip/remove", entry_id=entry.entry_id, mac=MAC1)
    assert (response["success"], response["error"]["code"]) == (False, "not_bound")


async def test_the_panel_offers_removing_and_renaming_on_this_firmware(coordinator: GlinetCoordinator) -> None:
    features = router_snapshot(coordinator)["features"]
    assert features["static_ip_remove"] is True
    assert features["client_rename"] is True


# ===================================================================================== renaming a device
async def test_renaming_writes_the_name_to_the_router_and_home_assistant_follows(
        hass: HomeAssistant, entry: MockConfigEntry, actions: GlinetActions, router: MockRouter, world: RouterWorld,
        activity: ActivityLog) -> None:
    await actions.rename_client(MAC1, "  Desk PC  ", origin=PANEL)
    assert router.clients[1]["alias"] == "Desk PC", "trimmed"
    assert world.calls("clients.set_info")[-1].args == {"mac": MAC1, "alias": "Desk PC", "class": ""}
    assert device_name(hass, entry, MAC1) == "Desk PC"
    entry_ = newest(activity)
    assert (entry_["msg"], entry_["ok"]) == ("client_renamed", True)
    assert {"old": "MacBook Pro", "name": "Desk PC", "mac": MAC1}.items() <= entry_["args"].items()


async def test_renaming_a_device_renames_its_reservation_too(actions: GlinetActions, coordinator: GlinetCoordinator,
                                                             router: MockRouter) -> None:
    await with_bind(coordinator, router)
    await actions.rename_client(MAC1, "Ann's PC", origin=PANEL)
    assert router.static_binds[0]["tag"] == "Ann's PC"
    assert coordinator.data.static_binds[0]["name"] == "Ann's PC"


async def test_an_offline_device_can_be_renamed(actions: GlinetActions, router: MockRouter) -> None:
    await actions.rename_client(MAC2, "Spare TV", origin=PANEL)
    assert router.clients[2]["alias"] == "Spare TV"


@pytest.mark.parametrize(
    ("name", "code"),
    [("", "bad_name"), ("   ", "bad_name"), ("x" * 33, "bad_client_name"), ("a,b", "bad_client_name"), ('a"b', "bad_client_name"),
     ("tab\there", "bad_client_name"), ("bell\x07", "bad_client_name")],
)
async def test_a_name_the_router_would_refuse_is_refused_here(actions: GlinetActions, world: RouterWorld, activity: ActivityLog,
                                                              name: str, code: str) -> None:
    with pytest.raises(ActionError) as err:
        await actions.rename_client(MAC1, name, origin=PANEL)
    assert err.value.code == code
    assert world.count("clients.set_info") == 0
    entry = newest(activity)
    assert (entry["msg"], entry["ok"], entry["args"]["code"]) == ("rename_failed", False, code)


@pytest.mark.parametrize("name", ["x" * 32, "會議室電視" * 6, "Ann's MacBook Air (M2)"])
async def test_names_up_to_32_characters_are_accepted(actions: GlinetActions, router: MockRouter, name: str) -> None:
    await actions.rename_client(MAC1, name, origin=PANEL)
    assert router.clients[1]["alias"] == name


async def test_renaming_a_device_the_router_does_not_know_is_refused(actions: GlinetActions, world: RouterWorld) -> None:
    with pytest.raises(ActionError) as err:
        await actions.rename_client(STRANGER_MAC, "Ghost", origin=PANEL)
    assert err.value.code == "no_such_client"
    assert world.count("clients.set_info") == 0


async def test_renaming_passes_on_other_router_errors_and_keeps_offering_it(actions: GlinetActions, coordinator: GlinetCoordinator,
                                                                           router: MockRouter) -> None:
    router.configure(error_methods={"clients.set_info": (-32603, "Internal error")})
    with pytest.raises(ActionError) as err:
        await actions.rename_client(MAC1, "Desk PC", origin=PANEL)
    assert err.value.code == "api_error"
    assert router_snapshot(coordinator)["features"]["client_rename"] is True, "only 'Method not found' means unsupported"


async def test_the_set_client_name_service_renames(hass: HomeAssistant, coordinator: GlinetCoordinator, router: MockRouter) -> None:
    await hass.services.async_call(DOMAIN, "set_client_name", {"device_id": coordinator.router_device_id, "mac": "aa:bb:cc:00:00:01",
                                                                "name": "Desk PC"}, blocking=True)
    assert router.clients[1]["alias"] == "Desk PC"


async def test_the_set_client_name_service_is_for_administrators(hass: HomeAssistant, coordinator: GlinetCoordinator,
                                                                 hass_read_only_user: MockUser, router: MockRouter) -> None:
    from homeassistant.core import Context

    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "set_client_name", {"device_id": coordinator.router_device_id, "mac": MAC1, "name": "x"},
                                       blocking=True, context=Context(user_id=hass_read_only_user.id))
    assert router.clients[1]["alias"] == "MacBook Pro"


async def test_the_set_client_name_service_reports_a_refused_name(hass: HomeAssistant, coordinator: GlinetCoordinator) -> None:
    with pytest.raises(HomeAssistantError, match="32"):
        await hass.services.async_call(DOMAIN, "set_client_name", {"device_id": coordinator.router_device_id, "mac": MAC1,
                                                                    "name": "x" * 40}, blocking=True)


async def test_the_panel_renames_a_device(hass: HomeAssistant, hass_ws_client: WebSocketGenerator, entry: MockConfigEntry,
                                          router: MockRouter) -> None:
    client = await hass_ws_client(hass)
    response = await ws(client, "woow_glinet/client/rename", entry_id=entry.entry_id, mac=MAC1, name="Desk PC")
    assert response["success"] is True, response
    assert router.clients[1]["alias"] == "Desk PC"
    response = await ws(client, "woow_glinet/client/rename", entry_id=entry.entry_id, mac=MAC1, name="a,b")
    assert (response["success"], response["error"]["code"]) == (False, "bad_client_name")


# ===================================================================================== the same on firmware without them
async def test_on_firmware_that_rejects_the_remove_call_it_explains_the_manual_way_once(
        hass: HomeAssistant, setup_router: SetupRouter, world: RouterWorld) -> None:
    """A GL-SFT1200 on 4.8.3 answers "Invalid params" to every lan.remove_static_bind: asked once, then the panel stops offering it."""
    entry = await setup_router(HOST2, static_binds=[{"mac": MAC1, "ip": "192.168.8.51", "name": "Desk PC"}])
    coordinator = entry.runtime_data.coordinator
    assert router_snapshot(coordinator)["features"]["static_ip_remove"] is True, "not known yet"
    heard: list[bool] = []
    unsubscribe = coordinator.async_add_listener(lambda: heard.append(router_snapshot(coordinator)["features"]["static_ip_remove"]))
    for _ in range(2):
        with pytest.raises(ActionError) as err:
            await coordinator.actions.remove_static_ip(MAC1, origin=PANEL)
        assert err.value.code == "static_ip_remove_unsupported"
        assert "uci delete" in str(err.value) and "dnsmasq" in str(err.value), "the manual way out is spelled out"
    assert world.count("lan.remove_static_bind", HOST2) == 1, "the second time it does not ask again"
    assert world.routers[HOST2].static_binds, "nothing was removed"
    assert router_snapshot(coordinator)["features"]["static_ip_remove"] is False
    assert heard == [False], "the open panels hear it at once (not at the next poll), and only once"
    unsubscribe()


async def test_on_firmware_without_set_info_renaming_is_switched_off(hass: HomeAssistant, setup_router: SetupRouter,
                                                                     world: RouterWorld) -> None:
    entry = await setup_router(HOST2)
    coordinator = entry.runtime_data.coordinator
    heard: list[bool] = []
    unsubscribe = coordinator.async_add_listener(lambda: heard.append(router_snapshot(coordinator)["features"]["client_rename"]))
    for _ in range(2):
        with pytest.raises(ActionError) as err:
            await coordinator.actions.rename_client(MAC1, "Desk PC", origin=PANEL)
        assert err.value.code == "rename_unsupported"
    assert world.count("clients.set_info", HOST2) == 1
    assert router_snapshot(coordinator)["features"]["client_rename"] is False
    assert heard == [False], "the open panels hear it at once"
    unsubscribe()
