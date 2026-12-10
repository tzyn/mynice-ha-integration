"""
Constants for the Nice Garage (MyNice) integration.

These mirror the values reverse-engineered from the MyNice app.
"""
from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "mynice"
# Entry-data keys added by the local mode (all optional, so existing entries keep working).
CONF_DOORS = "doors"  # cached discovery result incl. accessory credentials
CONF_INVALID_CALIBRATIONS = "invalid_calibrations"
# Options (all in seconds): how long Home Assistant stays away after another client
# (the MyNice app) took over the module's single session.
CONF_YIELD_INITIAL = "yield_initial"
CONF_YIELD_MAX = "yield_max"
CONF_YIELD_RESET = "yield_reset"
DEFAULT_YIELD_INITIAL = 60
DEFAULT_YIELD_MAX = 300
DEFAULT_YIELD_RESET = 600  # a session that lasted this long clears the takeover count
PLATFORMS = [
    Platform.COVER, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SELECT,
    Platform.NUMBER,
]

# --- Cloud REST (OAuth2) ---------------------------------------------------- #
BASE_URL = "https://integration.niceappdomain.com/myNiceCloud/"
CLIENT_ID = "android-client-id"
CLIENT_SECRET = "android-client-id_21"

# Headers the app always sends (cosmetic, but mirror the app).
COMMON_HEADERS = {
    "OS": "Android",
    "OSVersion": "13",
    "DeviceModel": "Google Pixel pixel",
    "Accept-Language": "en",
    "Accept-Encoding": "gzip, deflate",
}

# --- NHK device socket ------------------------------------------------------ #
PROXY_HOST = "integration.niceappdomain.com"
PROXY_PORT = 7890
LOCAL_PORT = 443  # the Wi-Fi module itself speaks the same NHK protocol over TLS
STX = 0x02
ETX = 0x03

# --- Config entry keys ------------------------------------------------------ #
CONF_TOKEN = "token"  # cached OAuth token dict (access/refresh/_expires_at)

# --- Door state vocabulary (DoorStatus values) ------------------------------ #
STATE_OPEN = "open"
STATE_CLOSED = "closed"
STATE_OPENING = "opening"
STATE_CLOSING = "closing"
STATE_STOPPED = "stopped"
MOVING_STATES = {STATE_OPENING, STATE_CLOSING, "stopping"}
SETTLED_STATES = {STATE_OPEN, STATE_CLOSED, STATE_STOPPED}

# Dispatcher signals to cover entities (formatted with the automation id).
SIGNAL_STATE = f"{DOMAIN}_state_{{}}"
SIGNAL_OBSTRUCTION = f"{DOMAIN}_obstruction_{{}}"
SIGNAL_POSITION_ESTIMATE = f"{DOMAIN}_position_estimate_{{}}"
SIGNAL_CALIBRATION = f"{DOMAIN}_calibration_{{}}"
SIGNAL_AVAILABLE = f"{DOMAIN}_avail_{{}}"
SIGNAL_CONNECTION = f"{DOMAIN}_connection_{{}}"
SIGNAL_T4 = f"{DOMAIN}_t4_{{}}"
SIGNAL_COMMAND = f"{DOMAIN}_command_{{}}"
DOOR_ACTIONS = ("open", "close", "stop")

# Routine IT4WIFI actions, keyed by their bit position in T4_allowed.
T4_ACTIONS = {
    "step_by_step": 1,
    "remote_stop": 2,
    "remote_open": 3,
    "remote_close": 4,
    "partial_open_1": 5,
    "partial_open_2": 6,
    "partial_open_3": 7,
    "courtesy_light_timer": 17,
    "courtesy_light_toggle": 18,
    "master_step_by_step": 19,
    "master_open": 20,
    "master_close": 21,
    "slave_step_by_step": 22,
    "slave_open": 23,
    "slave_close": 24,
}

# Timings.
KEEPALIVE_INTERVAL = 15.0  # seconds; module drops sessions idle for ~30 s (measured)
RECONNECT_BACKOFF = 5.0  # seconds between socket reconnect attempts
RECONNECT_BACKOFF_MAX = 300.0
PROTOCOL_ERROR_PAUSE = 300.0  # pause after 3 consecutive module/session errors
PROTOCOL_ERRORS_BEFORE_PAUSE = 3
READ_POLL_INTERVAL = 5.0  # how long one read waits before keepalive/timeout checks
CONNECT_REPLY_TIMEOUT = 15.0  # wait for the CONNECT reply
STATUS_REPLY_TIMEOUT = 10.0  # wait for the first STATUS reply after CONNECT
CLOUD_RETRY_LOCAL_INTERVAL = 300.0  # while on the cloud path, try local again this often
# NHK error codes meaning "signature/session not accepted": re-CONNECT is the cure.
SESSION_ERROR_CODES = frozenset({3, 4})
DEVICE_CACHE_TTL = 6 * 3600  # device structure rarely changes
