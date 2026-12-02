"""Sensor platform for the WOOW GL.iNet integration."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MODE_ROUTER
from .coordinator import GlinetCoordinator
from .entity import GlinetClientEntity, GlinetEntity

# How a client is connected, from clients.get_list "iface" ("cable", "2.4G", "5G", "6G", "5G_Guest", "MLO" ...)
CONNECTION_KINDS = ["wired", "wifi_2_4", "wifi_5", "wifi_6", "guest_2_4", "guest_5", "guest_6", "iot", "mlo", "other"]
# tailscale.get_status "status", as the router's own Tailscale page reads it
TAILSCALE_STATES = {0: "off", 1: "needs_login", 2: "needs_approval", 3: "connected", 4: "connecting"}
BANDS = {"2g": "2.4 GHz", "5g": "5 GHz", "6g": "6 GHz"}


def connection_kind(iface: Any) -> str | None:
    """'5G_Guest' -> 'guest_5', 'cable' -> 'wired' ...; None when the router does not say."""
    text = str(iface or "").strip().lower()
    if not text:
        return None
    if "cable" in text or text in ("lan", "wired", "ethernet"):
        return "wired"
    if "mlo" in text:
        return "mlo"
    if "iot" in text:
        return "iot"
    band = "6" if "6g" in text else "5" if "5g" in text else "2_4" if ("2.4" in text or "2g" in text) else None
    if band is None:
        return "other"
    return f"guest_{band}" if "guest" in text else f"wifi_{band}"


def _system(coordinator: GlinetCoordinator) -> dict[str, Any]:
    system = (coordinator.data.system or {}).get("system")
    return system if isinstance(system, dict) else {}


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _cpu_temperature(coordinator: GlinetCoordinator) -> float | None:
    cpu = _system(coordinator).get("cpu")
    return _number(cpu.get("temperature")) if isinstance(cpu, dict) else None


def _router_sensors(coordinator: GlinetCoordinator, is_router: bool) -> Iterator[tuple[str, Callable[[], SensorEntity]]]:
    """The router sensors this firmware has data for, as (key, factory): only what it reports gets an entity."""
    data = coordinator.data
    system = _system(coordinator)
    if isinstance(system.get("load_average"), list) and system["load_average"]:
        yield "load", lambda: GlinetLoadSensor(coordinator)
    if _number(system.get("memory_total")):
        yield "memory", lambda: GlinetMemorySensor(coordinator)
    if coordinator.boot_time is not None:
        yield "last_boot", lambda: GlinetLastBootSensor(coordinator)
    if _cpu_temperature(coordinator) is not None:
        yield "cpu_temperature", lambda: GlinetCpuTemperatureSensor(coordinator)
    if data.fan:
        yield "fan", lambda: GlinetFanSpeedSensor(coordinator)
    if isinstance(data.addresses.get("pub_ip"), list) and data.addresses["pub_ip"]:
        yield "public_ip", lambda: GlinetPublicIpSensor(coordinator)
    if is_router and isinstance(data.wan_status.get("ipv4"), dict):
        yield "wan_ip", lambda: GlinetWanIpSensor(coordinator)
    if data.tailscale:
        yield "tailscale_status", lambda: GlinetTailscaleStatusSensor(coordinator)
        yield "tailscale_ip", lambda: GlinetTailscaleIpSensor(coordinator)
    for port in data.ports:
        yield f"port_{port['name']}", lambda port=port: GlinetPortSpeedSensor(coordinator, port["name"], str(port.get("label")))
    for radio in data.radios:
        if isinstance(radio.get("name"), str) and radio["name"]:
            band = BANDS.get(str(radio.get("band", "")).lower(), str(radio.get("band", "")).upper() or radio["name"])
            yield f"radio_{radio['name']}", lambda radio=radio, band=band: GlinetRadioChannelSensor(coordinator, radio["name"], band)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    """Set up router-level sensors, then track clients as they appear.

    `clients.get_list` only scopes to "devices actually connected to this
    device" when it's in router mode. In every other mode (ap/repeater/
    relay/wds/mesh/passthrough) it's bridged onto a shared network segment
    and the call returns *every* device on that whole segment, not just
    this device's own - so per-client entities are skipped there to avoid
    flooding HA with devices unrelated to this GL.iNet unit. Likewise WAN
    speed is always 0 outside router mode (there's no NAT/WAN to measure).
    """
    coordinator: GlinetCoordinator = entry.runtime_data.coordinator
    is_router = coordinator.data.mode == MODE_ROUTER

    entities: list[SensorEntity] = [GlinetModeSensor(coordinator), GlinetFirmwareSensor(coordinator)]
    if is_router:
        entities += [
            GlinetWanSpeedSensor(coordinator, "speed_rx"),
            GlinetWanSpeedSensor(coordinator, "speed_tx"),
            GlinetConnectedClientsSensor(coordinator),
        ]
    async_add_entities(entities)

    # the sensors only some firmware has data for: added as soon as the router reports it (also after a failed first read)
    added: set[str] = set()

    @callback
    def _async_add_router_sensors() -> None:
        new: list[SensorEntity] = []
        for key, make in _router_sensors(coordinator, is_router):
            if key not in added:
                added.add(key)
                new.append(make())
        if new:
            async_add_entities(new)

    entry.async_on_unload(coordinator.async_add_listener(_async_add_router_sensors))
    _async_add_router_sensors()

    if not is_router:
        return

    known_macs: set[str] = set()

    @callback
    def _async_add_new_clients() -> None:
        new_entities: list[SensorEntity] = []
        for client in coordinator.data.clients:
            mac = client.get("mac")
            if not mac or mac in known_macs:
                continue
            known_macs.add(mac)
            new_entities.append(GlinetClientSpeedSensor(coordinator, mac, "rx"))
            new_entities.append(GlinetClientSpeedSensor(coordinator, mac, "tx"))
            new_entities.append(GlinetClientIpSensor(coordinator, mac))
            new_entities.append(GlinetClientConnectionSensor(coordinator, mac))
            new_entities.append(GlinetClientOnlineSinceSensor(coordinator, mac))
            new_entities.append(GlinetClientTotalSensor(coordinator, mac, "rx"))
            new_entities.append(GlinetClientTotalSensor(coordinator, mac, "tx"))
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_clients))
    _async_add_new_clients()


class GlinetModeSensor(GlinetEntity, SensorEntity):
    """目前的上網模式(router/ap/repeater/...)，決定哪些其他 entity 會出現。"""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "mode"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_mode")

    @property
    def native_value(self) -> str:
        return self.coordinator.data.mode


class GlinetWanSpeedSensor(GlinetEntity, SensorEntity):
    """外網(WAN)即時流量。"""

    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfDataRate.BYTES_PER_SECOND

    def __init__(self, coordinator: GlinetCoordinator, key: str) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_wan_{key}")
        self._key = key
        self._attr_translation_key = {"speed_rx": "wan_download", "speed_tx": "wan_upload"}[key]

    @property
    def native_value(self) -> float | None:
        value = self.coordinator.data.wan_speed.get(self._key)
        return float(value) if value is not None else None


class GlinetConnectedClientsSensor(GlinetEntity, SensorEntity):
    """目前在線的區網裝置數。"""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "connected_clients"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_connected_clients")

    @property
    def native_value(self) -> int:
        return sum(1 for c in self.coordinator.data.clients if c.get("online"))

    @property
    def extra_state_attributes(self) -> dict[str, int]:
        """How the online devices are connected: wired, Wi-Fi 2.4 / 5 GHz, guest ..."""
        kinds = Counter(connection_kind(c.get("iface")) or "other" for c in self.coordinator.data.clients if c.get("online"))
        return {kind: kinds[kind] for kind in CONNECTION_KINDS if kinds[kind]}


class GlinetFirmwareSensor(GlinetEntity, SensorEntity):
    """韌體版本(診斷用)。"""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "firmware"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_firmware_version")

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.device_info.get("firmware_version")


class GlinetClientSpeedSensor(GlinetClientEntity, SensorEntity):
    """單一區網/WiFi 裝置的即時流量。"""

    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfDataRate.BYTES_PER_SECOND

    def __init__(self, coordinator: GlinetCoordinator, mac: str, key: str) -> None:
        super().__init__(coordinator, mac, f"{coordinator.config_entry.entry_id}_{mac}_{key}")
        self._key = key
        self._attr_translation_key = {"rx": "client_download", "tx": "client_upload"}[key]

    @property
    def available(self) -> bool:
        return super().available and self._client_data() is not None

    @property
    def native_value(self) -> float | None:
        client = self._client_data()
        if client is None:
            return None
        value = client.get(self._key)
        return float(value) if value is not None else None


class _ClientSensor(GlinetClientEntity, SensorEntity):
    """A client sensor: unavailable once the router no longer lists the device."""

    @property
    def available(self) -> bool:
        return super().available and self._client_data() is not None


class GlinetClientIpSensor(_ClientSensor):
    """單一區網/WiFi 裝置目前的 IP 位址（離線的裝置保留路由器記得的最後一個）；屬性說它是不是固定 IP。"""

    _attr_translation_key = "client_ip"
    _attr_icon = "mdi:ip-network"

    def __init__(self, coordinator: GlinetCoordinator, mac: str) -> None:
        super().__init__(coordinator, mac, f"{coordinator.config_entry.entry_id}_{mac}_ip")

    @property
    def native_value(self) -> str | None:
        client = self._client_data()
        return (client.get("ip") or None) if client else None

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        mac = self._mac.upper()
        return {"fixed": any(str(b.get("mac", "")).upper() == mac for b in self.coordinator.data.static_binds)}


class GlinetClientConnectionSensor(_ClientSensor):
    """這台裝置怎麼連上的：有線、Wi-Fi 2.4／5 GHz、訪客網路 ..."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = CONNECTION_KINDS
    _attr_translation_key = "client_connection"
    _attr_icon = "mdi:lan-connect"

    def __init__(self, coordinator: GlinetCoordinator, mac: str) -> None:
        super().__init__(coordinator, mac, f"{coordinator.config_entry.entry_id}_{mac}_connection")

    @property
    def native_value(self) -> str | None:
        client = self._client_data()
        return connection_kind(client.get("iface")) if client else None


class GlinetClientOnlineSinceSensor(_ClientSensor):
    """這台裝置這次是什麼時候連上的（離線時是未知）。預設停用：每台一個，裝置多時實體太多。"""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "client_online_since"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: GlinetCoordinator, mac: str) -> None:
        super().__init__(coordinator, mac, f"{coordinator.config_entry.entry_id}_{mac}_online_since")

    @property
    def native_value(self) -> datetime | None:
        client = self._client_data()
        if not client or not client.get("online"):
            return None
        since = _number(client.get("online_time"))
        return datetime.fromtimestamp(since + self.coordinator.clock_skew, UTC) if since else None


class GlinetClientTotalSensor(_ClientSensor):
    """這台裝置累計的下載／上傳量（路由器清除流量統計或重開機後從 0 算起）。預設停用。"""

    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES
    _attr_suggested_unit_of_measurement = UnitOfInformation.GIGABYTES
    _attr_suggested_display_precision = 2
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: GlinetCoordinator, mac: str, key: str) -> None:
        super().__init__(coordinator, mac, f"{coordinator.config_entry.entry_id}_{mac}_total_{key}")
        self._key = f"total_{key}"
        self._attr_translation_key = {"rx": "client_total_download", "tx": "client_total_upload"}[key]

    @property
    def native_value(self) -> float | None:
        client = self._client_data()
        return _number(client.get(self._key)) if client else None


# ---- the router's own sensors that only some firmware has data for -------------------------------------------------
class GlinetLoadSensor(GlinetEntity, SensorEntity):
    """系統負載：1 分鐘平均，5、15 分鐘放屬性。"""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "load"
    _attr_icon = "mdi:gauge"
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_load")

    def _loads(self) -> list[float | None]:
        values = _system(self.coordinator).get("load_average")
        return [_number(v) for v in values] if isinstance(values, list) else []

    @property
    def native_value(self) -> float | None:
        loads = self._loads()
        return loads[0] if loads else None

    @property
    def extra_state_attributes(self) -> dict[str, float | None]:
        loads = self._loads()
        return {name: loads[i] for i, name in ((1, "load_5"), (2, "load_15")) if len(loads) > i}


class GlinetMemorySensor(GlinetEntity, SensorEntity):
    """記憶體使用率（扣掉快取）。"""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_translation_key = "memory_used"
    _attr_icon = "mdi:memory"
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_memory_used")

    @property
    def native_value(self) -> float | None:
        system = _system(self.coordinator)
        total, free = _number(system.get("memory_total")), _number(system.get("memory_free"))
        if not total or free is None:
            return None
        cache = _number(system.get("memory_buff_cache")) or 0.0
        return round(max(0.0, min(100.0, (total - free - cache) / total * 100)), 1)


class GlinetLastBootSensor(GlinetEntity, SensorEntity):
    """路由器上次開機的時間。"""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "last_boot"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_last_boot")

    @property
    def native_value(self) -> datetime | None:
        boot = self.coordinator.boot_time
        return datetime.fromtimestamp(boot, UTC) if boot is not None else None


class GlinetCpuTemperatureSensor(GlinetEntity, SensorEntity):
    """CPU 溫度。"""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_translation_key = "cpu_temperature"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_cpu_temperature")

    @property
    def native_value(self) -> float | None:
        return _cpu_temperature(self.coordinator)


class GlinetFanSpeedSensor(GlinetEntity, SensorEntity):
    """風扇轉速（沒在轉是 0）；屬性說它有沒有在運轉。"""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = REVOLUTIONS_PER_MINUTE
    _attr_translation_key = "fan_speed"
    _attr_icon = "mdi:fan"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_fan_speed")

    @property
    def native_value(self) -> float | None:
        return _number(self.coordinator.data.fan.get("speed"))

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        return {"running": bool(self.coordinator.data.fan.get("status"))}


class GlinetWanIpSensor(GlinetEntity, SensorEntity):
    """WAN 埠拿到的 IP；閘道、DNS 和連線類型（dhcp／pppoe／static）放屬性。"""

    _attr_translation_key = "wan_ip"
    _attr_icon = "mdi:wan"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_wan_ip")

    def _ipv4(self) -> dict[str, Any]:
        ipv4 = self.coordinator.data.wan_status.get("ipv4")
        return ipv4 if isinstance(ipv4, dict) else {}

    @property
    def native_value(self) -> str | None:
        address = str(self._ipv4().get("ip") or "")
        return address.split("/")[0] or None  # "192.0.2.103/24" -> "192.0.2.103"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        ipv4 = self._ipv4()
        dns = ipv4.get("dns")
        return {"gateway": ipv4.get("gateway"), "dns": [str(d) for d in dns] if isinstance(dns, list) else [],
                "protocol": self.coordinator.data.wan_status.get("protocol")}


class GlinetPublicIpSensor(GlinetEntity, SensorEntity):
    """對外（公網）IP：網際網路看到的這台路由器的位址。每 10 分鐘讀一次。"""

    _attr_translation_key = "public_ip"
    _attr_icon = "mdi:earth"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_public_ip")

    @property
    def native_value(self) -> str | None:
        addresses = self.coordinator.data.addresses.get("pub_ip")
        return str(addresses[0]) if isinstance(addresses, list) and addresses else None


class GlinetPortSpeedSensor(GlinetEntity, SensorEntity):
    """一個網孔協商到的速度（Mbit/s，沒接線是 0），以機身上印的名稱（WAN、LAN1 ...）命名。"""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_native_unit_of_measurement = UnitOfDataRate.MEGABITS_PER_SECOND
    _attr_translation_key = "port_speed"

    def __init__(self, coordinator: GlinetCoordinator, name: str, label: str) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_port_{name}_speed")
        self._name = name
        self._attr_translation_placeholders = {"port": label}

    def _port(self) -> dict[str, Any] | None:
        return next((p for p in self.coordinator.data.ports if p.get("name") == self._name), None)

    @property
    def available(self) -> bool:
        return super().available and self._port() is not None

    @property
    def native_value(self) -> float | None:
        return _number((self._port() or {}).get("speed")) or 0.0  # no "speed": nothing plugged in

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        port = self._port() or {}
        return {"duplex": port.get("duplex"), "used_as": port.get("mode")}


class GlinetRadioChannelSensor(GlinetEntity, SensorEntity):
    """一個 Wi-Fi 頻段目前用的頻道（自動選頻時看實際選到哪個）。"""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "radio_channel"
    _attr_icon = "mdi:wifi"

    def __init__(self, coordinator: GlinetCoordinator, name: str, band: str) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_radio_{name}_channel")
        self._name = name
        self._attr_translation_placeholders = {"band": band}

    def _radio(self) -> dict[str, Any] | None:
        return next((r for r in self.coordinator.data.radios if r.get("name") == self._name), None)

    @property
    def available(self) -> bool:
        return super().available and self._radio() is not None

    @property
    def native_value(self) -> int | None:
        channel = _number((self._radio() or {}).get("channel"))
        return int(channel) if channel else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"state": (self._radio() or {}).get("state")}


class GlinetTailscaleStatusSensor(GlinetEntity, SensorEntity):
    """Tailscale 的狀態：已連線、要登入、等核准 ..."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [*TAILSCALE_STATES.values(), "unknown"]
    _attr_translation_key = "tailscale_status"
    _attr_icon = "mdi:vpn"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_tailscale_status")

    @property
    def native_value(self) -> str:
        status = _number(self.coordinator.data.tailscale.get("status"))
        return TAILSCALE_STATES.get(int(status), "unknown") if status is not None else "unknown"


class GlinetTailscaleIpSensor(GlinetEntity, SensorEntity):
    """這台路由器在 Tailscale 上的 IP（沒連上時是未知）。"""

    _attr_translation_key = "tailscale_ip"
    _attr_icon = "mdi:ip-network-outline"

    def __init__(self, coordinator: GlinetCoordinator) -> None:
        super().__init__(coordinator, f"{coordinator.config_entry.entry_id}_tailscale_ip")

    @property
    def native_value(self) -> str | None:
        return str(self.coordinator.data.tailscale.get("address_v4") or "") or None
