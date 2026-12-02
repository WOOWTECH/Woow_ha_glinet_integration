"""Constants for the WOOW GL.iNet integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "woow_glinet"

CONF_SCHEME = "scheme"
CONF_VERIFY_SSL = "verify_ssl"

DEFAULT_HOST = "192.168.8.1"
DEFAULT_USERNAME = "root"
DEFAULT_SCHEME = "https"
DEFAULT_VERIFY_SSL = False

UPDATE_INTERVAL = timedelta(seconds=30)
ADDRESSES_INTERVAL = 600  # s between reads of the public address (network.get_available_address_list)

BLACKLIST_MODE = "black"
WHITELIST_MODE = "white"

# netmode.get_mode 的回應值。router 模式才有自己的 WAN/DHCP,clients.get_list
# 才會只看到「接這台裝置的」裝置;router 以外的模式(ap/repeater/relay/wds/mesh/
# passthrough)下,這台裝置是橋接在共用網段上,clients.get_list 會看到整個網段
# 所有裝置(不是只有自己的),WAN 流量永遠是 0,固定 IP(DHCP)也不會真的生效。
MODE_ROUTER = "router"

OPERATE_ADD = "add"

MANUFACTURER = "GL.iNet"

SERVICE_ADD_STATIC_IP = "add_static_ip"
SERVICE_REMOVE_STATIC_IP = "remove_static_ip"
SERVICE_SET_CLIENT_NAME = "set_client_name"

# Writes that not every firmware takes. Once a router turns one down, its "object.method" goes into the coordinator's
# `unsupported` set and the panel stops offering it: a GL-SFT1200 on 4.8.3 answers "Invalid params" to every
# lan.remove_static_bind and has no clients.set_info; a GL-BE6500 on 4.9.2 does both.
METHOD_REMOVE_STATIC_BIND = "lan.remove_static_bind"
METHOD_SET_CLIENT_INFO = "clients.set_info"
CLIENT_NAME_MAX = 32  # characters: what the router's own admin UI allows for a device name

# Integration option: show the Wi-Fi passwords as the state of their text entities (readable by every user who can
# see entity states, and kept in the history database). Off by default; the panel never depends on it.
OPTION_EXPOSE_WIFI_PASSWORDS = "expose_wifi_passwords"

ATTR_MAC = "mac"
ATTR_IP = "ip"
ATTR_NAME = "name"

# Sidebar panel (a bundled web component served as a static file, like WOOW Serial / WOOW CAN).
PANEL_URL = "woow-glinet"
PANEL_ICON = "mdi:router-wireless"
PANEL_ELEMENT = "woow-glinet-panel"
PANEL_FILE = "woow-glinet-panel.js"
PANEL_STATIC = "/woow_glinet_static"

# While a browser has the panel open, traffic is polled this often (the entities keep their own 30 s).
LIVE_INTERVAL = 5
HISTORY_WAN_KEEP = 1500  # samples of WAN speed kept per router (~2 h at 5 s, ~12 h at 30 s)
HISTORY_CLIENT_KEEP = 360  # samples of speed kept per client
HISTORY_CLIENTS_MAX = 200  # clients with a history; the least recently seen are dropped beyond this
ACTIVITY_KEEP = 300  # entries of the activity log
