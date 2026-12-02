"""A GL-BE6500 (Flint 3e) on firmware 4.9.2: what differs from the GL-SFT1200 the integration was first written for.

The mock's "be6500" model answers the way one of these routers did on 2026-12-02: SHA-256 crypt at login, Wi-Fi
interfaces wifi2g/guest2g/iot2g + wifi5g/guest5g/iot5g, a client on the 5 GHz guest network ("5G_Guest"),
reservations listed as {mac (lower case), ip, tag}, lan.remove_static_bind that works with {mac, mode: 0}, and
clients.set_info {mac, alias, class} that renames a client (and its reservation).

The same features on a firmware that lacks them (the default, GL-SFT1200 model) are at the end of this file.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

import pytest
from homeassistant.const import STATE_UNKNOWN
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
from mock_router import RpcError
from testkit import HOST, HOST2, STRANGER_MAC, RouterWorld, override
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


# ===================================================================================== the extra sensors (only some firmware has the data)
def state(hass: HomeAssistant, domain: str, entry: MockConfigEntry, key: str) -> Any:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_{key}")
    assert entity_id, f"no {domain} entity {key}"
    return hass.states.get(entity_id)


async def refresh(hass: HomeAssistant, coordinator: GlinetCoordinator) -> None:
    await coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_the_router_says_whether_it_is_on_line_and_through_what(hass: HomeAssistant, entry: MockConfigEntry,
                                                                     coordinator: GlinetCoordinator) -> None:
    internet = state(hass, "binary_sensor", entry, "internet")
    assert (internet.state, internet.attributes["links"]) == ("on", ["wan"]), "every interface says online; only wan is up"
    assert router_snapshot(coordinator)["wan"]["links"] == ["wan"], "and the panel says the same (it used to list them all)"


async def test_the_wan_and_public_addresses(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    wan = state(hass, "sensor", entry, "wan_ip")
    assert wan.state == "192.0.2.103", "without the /24"
    assert (wan.attributes["gateway"], wan.attributes["dns"], wan.attributes["protocol"]) == ("192.0.2.1", ["192.0.2.1"], "dhcp")
    assert state(hass, "sensor", entry, "public_ip").state == "198.51.100.7"


async def test_the_public_address_is_read_every_ten_minutes(freezer: Any, hass: HomeAssistant, coordinator: GlinetCoordinator,
                                                            world: RouterWorld) -> None:
    before = world.count("network.get_available_address_list")
    for _ in range(3):
        await coordinator.async_refresh()
    assert world.count("network.get_available_address_list") == before
    freezer.tick(601)
    await coordinator.async_refresh()
    assert world.count("network.get_available_address_list") == before + 1


async def test_each_port_shows_its_link_speed_under_its_printed_name(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    wan = state(hass, "sensor", entry, "port_wan_speed")
    assert (float(wan.state), wan.attributes["duplex"], wan.attributes["used_as"]) == (100.0, "full", "wan")
    assert "WAN" in wan.name and wan.attributes["unit_of_measurement"] == "Mbit/s"
    lan1 = state(hass, "sensor", entry, "port_secondwan_speed")
    assert (float(lan1.state), lan1.attributes["used_as"]) == (1000.0, "lan") and "LAN1" in lan1.name, "the WAN/LAN port, used as LAN"
    lan4 = state(hass, "sensor", entry, "port_port4_speed")
    assert float(lan4.state) == 0.0 and "LAN4" in lan4.name, "nothing plugged in"


async def test_temperature_fan_load_and_memory(hass: HomeAssistant, entry: MockConfigEntry, coordinator: GlinetCoordinator,
                                               router: MockRouter) -> None:
    assert float(state(hass, "sensor", entry, "cpu_temperature").state) == 55.0
    fan = state(hass, "sensor", entry, "fan_speed")
    assert (float(fan.state), fan.attributes["running"]) == (0.0, False)
    router.configure(fan_speed=2100, cpu_temperature=71)
    await refresh(hass, coordinator)
    fan = state(hass, "sensor", entry, "fan_speed")
    assert (float(fan.state), fan.attributes["running"], fan.attributes["unit_of_measurement"]) == (2100.0, True, "rpm")
    assert float(state(hass, "sensor", entry, "cpu_temperature").state) == 71.0
    load = state(hass, "sensor", entry, "load")
    assert (float(load.state), load.attributes["load_5"], load.attributes["load_15"]) == (0.5, 0.6, 0.55)
    assert float(state(hass, "sensor", entry, "memory_used").state) == 76.4, "(total - free - cache) / total"


async def test_the_boot_time_holds_still_and_follows_a_reboot(hass: HomeAssistant, entry: MockConfigEntry, coordinator: GlinetCoordinator,
                                                              router: MockRouter) -> None:
    first = coordinator.boot_time
    assert first is not None and abs(first - router.boot) < 5
    shown = datetime.fromisoformat(state(hass, "sensor", entry, "last_boot").state)
    assert abs(shown.timestamp() - router.boot) < 5
    router.boot -= 30  # the uptime reads 30 s longer: polling jitter, not a reboot
    await refresh(hass, coordinator)
    assert coordinator.boot_time == first
    router.boot = time.time() - 60  # restarted a minute ago
    await refresh(hass, coordinator)
    assert abs(coordinator.boot_time - router.boot) < 5


async def test_each_radio_shows_its_channel(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    five = state(hass, "sensor", entry, "radio_wifi1_channel")
    assert (five.state, five.attributes["state"]) == ("36", "ready") and "5 GHz" in five.name
    two = state(hass, "sensor", entry, "radio_wifi0_channel")
    assert two.state == "11" and "2.4 GHz" in two.name


@pytest.mark.parametrize(
    ("status", "expected", "address"),
    [(3, "connected", "100.64.0.1"), (1, "needs_login", STATE_UNKNOWN), (2, "needs_approval", STATE_UNKNOWN),
     (4, "connecting", STATE_UNKNOWN), (0, "off", STATE_UNKNOWN), (9, "unknown", STATE_UNKNOWN)],
)
async def test_tailscale(hass: HomeAssistant, entry: MockConfigEntry, coordinator: GlinetCoordinator, router: MockRouter,
                         status: int, expected: str, address: str) -> None:
    router.configure(tailscale_status=status)
    await refresh(hass, coordinator)
    assert state(hass, "sensor", entry, "tailscale_status").state == expected
    assert state(hass, "sensor", entry, "tailscale_ip").state == address


async def test_each_device_shows_how_it_is_connected(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    for mac, kind in {MAC0: "wired", MAC1: "wifi_2_4", MAC2: "wifi_5", MAC3: "guest_5"}.items():
        assert state(hass, "sensor", entry, f"{mac}_connection").state == kind
    online = state(hass, "sensor", entry, "connected_clients")
    assert online.state == "4"
    assert {k: online.attributes.get(k) for k in ("wired", "wifi_2_4", "wifi_5", "guest_5")} == {
        "wired": 2, "wifi_2_4": 1, "wifi_5": None, "guest_5": 1}, "only the online ones, and no zero entries"


@pytest.mark.parametrize(
    ("iface", "kind"),
    [("cable", "wired"), ("2.4G", "wifi_2_4"), ("5G", "wifi_5"), ("6G", "wifi_6"), ("2.4G_Guest", "guest_2_4"), ("5G_Guest", "guest_5"),
     ("6G_Guest", "guest_6"), ("MLO", "mlo"), ("2.4G_IoT", "iot"), ("something new", "other"), ("", None), (None, None)],
)
def test_connection_kinds(iface: Any, kind: str | None) -> None:
    from custom_components.woow_glinet.sensor import CONNECTION_KINDS, connection_kind

    assert connection_kind(iface) == kind
    assert kind is None or kind in CONNECTION_KINDS


async def test_the_ip_address_says_whether_it_is_fixed(hass: HomeAssistant, entry: MockConfigEntry, coordinator: GlinetCoordinator,
                                                       router: MockRouter) -> None:
    assert state(hass, "sensor", entry, f"{MAC1}_ip").attributes["fixed"] is False
    await with_bind(coordinator, router)
    await hass.async_block_till_done()
    assert state(hass, "sensor", entry, f"{MAC1}_ip").attributes["fixed"] is True, "the reservation's lower-case MAC still matches"


async def test_online_since_and_the_totals(entity_registry_enabled_by_default: None, hass: HomeAssistant, entry: MockConfigEntry,
                                           coordinator: GlinetCoordinator, router: MockRouter) -> None:
    since = datetime.fromisoformat(state(hass, "sensor", entry, f"{MAC0}_online_since").state)
    assert abs(since.timestamp() - (router.clients[0]["online_time"] + coordinator.clock_skew)) < 2
    assert state(hass, "sensor", entry, f"{MAC2}_online_since").state == STATE_UNKNOWN, "offline"
    down = state(hass, "sensor", entry, f"{MAC0}_total_rx")
    assert down.attributes["unit_of_measurement"] == "GB"
    assert abs(float(down.state) - int(router.clients[0]["total_rx"]) / 1e9) < 0.01
    up = state(hass, "sensor", entry, f"{MAC0}_total_tx")
    assert abs(float(up.state) - int(router.clients[0]["total_tx"]) / 1e9) < 0.01


async def test_a_failing_sensor_only_call_leaves_the_rest_alone(hass: HomeAssistant, entry: MockConfigEntry, coordinator: GlinetCoordinator,
                                                                router: MockRouter) -> None:
    router.configure(error_methods={"fan.get_status": (-32603, "Internal error"), "cable.get_status": (-32603, "Internal error")})
    await refresh(hass, coordinator)
    assert coordinator.last_update_success
    assert state(hass, "sensor", entry, "fan_speed").state == STATE_UNKNOWN
    assert state(hass, "sensor", entry, "wan_ip").state == STATE_UNKNOWN
    assert state(hass, "sensor", entry, f"{MAC0}_ip").state == "192.168.8.10", "everything else is read as before"
    router.configure(error_methods={})
    await refresh(hass, coordinator)
    assert state(hass, "sensor", entry, "wan_ip").state == "192.0.2.103"


async def test_a_sensor_whose_data_comes_later_is_added_then(hass: HomeAssistant, setup_router: SetupRouter, world: RouterWorld) -> None:
    router = world.add("192.0.2.30", model="be6500")
    router.configure(error_methods={"fan.get_status": (-32603, "Internal error")})
    entry = await setup_router("192.0.2.30", router=router)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_fan_speed") is None
    router.configure(error_methods={})
    await refresh(hass, entry.runtime_data.coordinator)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_fan_speed") is not None


async def test_firmware_without_the_extra_data_gets_no_such_sensors_and_is_asked_once(hass: HomeAssistant, setup_router: SetupRouter,
                                                                                      world: RouterWorld) -> None:
    """The default (GL-SFT1200) model has none of the sensor-only methods."""
    entry = await setup_router(HOST2)
    coordinator = entry.runtime_data.coordinator
    e = entry.entry_id
    ids = {x.unique_id for x in er.async_entries_for_config_entry(er.async_get(hass), e)}
    for key in ("wan_ip", "public_ip", "cpu_temperature", "fan_speed", "tailscale_status", "tailscale_ip", "port_wan_speed",
                "radio_wifi0_channel"):
        assert f"{e}_{key}" not in ids, key
    assert {f"{e}_load", f"{e}_memory_used", f"{e}_last_boot", f"{e}_internet"} <= ids, "these come from system.get_status"
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert world.count("fan.get_status", HOST2) == 1, "a method the firmware does not have is asked once"
    assert "fan.get_status" in coordinator.missing and "fan.get_status" not in coordinator.unsupported


async def test_odd_sensor_data_is_taken_for_what_it_is(hass: HomeAssistant, setup_router: SetupRouter, world: RouterWorld) -> None:
    """No port labels, a nameless port and radio, Lua's [] for an empty table, a port that goes away."""
    router = world.add("192.0.2.30", model="be6500")
    override(router, "cable.get_ports_config", lambda p: {"ports": []})
    override(router, "cable.get_ports_status", lambda p: {"ports": [{"name": "wan", "speed": 1000}, {"speed": 10}, {"name": ""}]})
    override(router, "wifi.get_status", lambda p: {"res": [{"band": "5g", "channel": 36}, {"name": "wifi0", "band": "2g", "channel": 6}]})
    entry = await setup_router("192.0.2.30", router=router)
    coordinator = entry.runtime_data.coordinator
    wan = state(hass, "sensor", entry, "port_wan_speed")
    assert float(wan.state) == 1000.0 and "wan" in wan.name, "no label: the port's own name"
    assert [p["name"] for p in coordinator.data.ports] == ["wan"], "nameless ports are left out"
    assert [r.get("name") for r in coordinator.data.radios] == [None, "wifi0"]
    assert state(hass, "sensor", entry, "radio_wifi0_channel").state == "6"
    override(router, "wifi.get_status", lambda p: [])  # Lua serialises an empty table as []
    override(router, "cable.get_ports_status", lambda p: {"ports": []})
    await refresh(hass, coordinator)
    assert coordinator.data.radios == []
    assert state(hass, "sensor", entry, "port_wan_speed").state == "unavailable", "the port is gone"
    assert state(hass, "sensor", entry, "radio_wifi0_channel").state == "unavailable"


async def test_a_refused_login_during_a_sensor_only_call_still_asks_for_new_credentials(hass: HomeAssistant, entry: MockConfigEntry,
                                                                                       coordinator: GlinetCoordinator,
                                                                                       router: MockRouter) -> None:
    def password_changed_meanwhile(params: dict) -> dict:
        router.configure(password="changed-on-the-router")  # ends every session too
        raise RpcError(-1, "Access denied")

    override(router, "cable.get_status", password_changed_meanwhile)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.auth_failed is True
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()), "re-authentication starts"
