# MyNice Home Assistant integration

This is an integration for adding Nice brand devices from the MyNice app to Home Assistant. It was made by reverse engineering the protocol of the mobile app.

Tested on **CU_WIFI** devices (i have the **SPIDER800W** garage opener and the **ROBUSR10** gate opener WiFi module, both tested and working), support for other types is unknown.

You need set up a MyNice and go through the process of pairing them to the app, which is quite a pain. It unfortunately does not work without a cloud account.

## Session recovery

The integration refreshes expired cloud tokens automatically and falls back to
the saved account credentials if the refresh token is rejected. Device socket
reconnects fetch fresh accessory credentials from the cloud. If a connected
accessory stops returning status updates for 45 seconds, the integration closes
the socket and reconnects. Opening the MyNice app should not be necessary for
these recovery paths.

After repeated failures, reconnect delays increase from 5 seconds to 10, 20, 40,
80, 160, then a maximum of 300 seconds between attempts. A valid device status
reply resets the delay to 5 seconds. Waiting retries are cancelled immediately
when the integration stops.

After updating the integration, restart Home Assistant to load the changes.
For troubleshooting, enable debug logging for `custom_components.mynice` and
look for connection-loss and accessory-connection messages.

The recovery regression tests run without Home Assistant installed:

```sh
python3 -m pip install aiohttp
python3 -m unittest discover -s tests -v
```

## Local control (optional)

Besides the cloud proxy, the Wi-Fi module itself listens on **TCP 443** (TLS 1.2,
self-signed certificate) and speaks the same NHK protocol. If you enter the module's
IP address, the integration connects to it directly and uses the cloud proxy only as a
fallback. State and movement arrive as push events, normally within a second.

- Set the IP in *Settings -> Devices & services -> MyNice -> Configure*, or when adding
  the integration. Leave it empty to use the cloud only. Saving an IP only checks that
  the port is reachable; it does not open a session. If the module was never given an
  IP, Home Assistant may learn it from DHCP (MAC prefix `00:0B:6C`).
- The first setup still needs the Nice cloud once, to fetch the module credentials.
  They are stored in the config entry and used without the cloud afterwards.
- A reconnect falls back from local to cloud at once. While on the cloud path, the local
  module is probed again every 5 minutes.
- Local control is used only when the account has a single controllable module.
- Each device has a diagnostic **Connection** sensor showing `local`, `cloud`, or
  `disconnected`. To see command routes in the Home Assistant log, set
  `custom_components.mynice` to `info` or `debug` in the logger configuration.
  Command log entries indicate an attempt to send, not confirmation that the gate moved.

### Connection diagnostics

The device's Diagnostics section shows the configured local IP and whether local
control is enabled, and the current session's start time and duration. Session
duration updates on status events.
It also shows the last disconnect time and reason, suspected app takeovers, and
any scheduled reconnect and delay. These values and the last status received for
that accessory are also available as attributes of the Connection entity.

Local diagnostics include the last attempt and its result, the last failure and
its time, consecutive local failures, and the next local retry while using the
cloud proxy. Cloud API diagnostics include the last successful request, last
error and its time, and the cached token's expiry. These cloud API observations
are shared across the account and do not indicate current cloud availability:
the API is only contacted when needed, independently of the cloud proxy.

Times are UTC; unavailable or not-yet-observed values are empty. History and
counters reset when the integration reloads; token expiry comes from the cached
token. Suspected app takeovers are inferred from session errors, not confirmed.
No additional network probes are performed for these diagnostics.

The **Reconnect** button in Diagnostics restarts the shared account connection
immediately, even during a takeover wait. It tries local first when configured,
then falls back to the cloud if local fails; it does not force the cloud route.
Pressing it can interrupt the MyNice app's session. The button starts a connection
attempt; check the Connection sensor or logs for the result.

### IT4WIFI controls

After connecting, the integration requests device information on the existing
session. The **Command** dropdown always offers open, close and stop. If the device
advertises a writable T4 service, its supported routine actions also appear, including
step-by-step, partial openings, courtesy light and individual leaves where supported.
Selecting an option does not move the gate: press **Execute command** to send it.
No command is selected after a reload; a T4 selection is cleared when support is lost.
If capabilities are absent or invalid, only the normal commands are offered.
The T4 capabilities diagnostic shows whether a mask was reported or is unknown.
Existing cover controls are unchanged.

T4 commands have not been tested with your device. Availability in the dropdown
does not guarantee that the controller supports a command as expected. Test only
when the gate is visible and its path is clear.

The **Obstruction** sensor shows the obstruction flag reported by the controller.
It is unknown until a valid value is received and unavailable while disconnected.
It does not identify the cause and is not a replacement for the gate's safety system.

The read-only **Reported gate state** sensor exposes the controller's actual
status, including **Stopped**. Home Assistant's standard cover has no stopped
state, so it displays **Open** for a stationary gate that is not closed; this
does not necessarily mean fully open. The reported-state sensor is unknown
until a status is received and unavailable while disconnected.

### Estimated gate state

The read-only **Estimated gate state** sensor shows **Uncalibrated** when no
valid opening time is available. After calibration, it shows **Closed** when the
controller reports the gate is closed, and **Opening** or **Closing** during
observed movement. When an opening observed from closed ends in **Open** or
**Stopped**, it is classified as **Partially opened** or **Fully opened** using
its elapsed time, whether initiated in Home Assistant or by a remote.

If closing from an estimated fully open position ends in **Stopped** before the
controller reports closed, the estimate is **Partially opened**. If the starting
position or movement is unknown, the stopped position remains unknown. The
separate **Reported gate state** still shows the controller's actual state.

The **Full opening threshold** sets the percentage of the calibrated time needed
to estimate fully open. It defaults to 95% and can be adjusted from 1% to 100%.
Shorter openings are estimated as partially open. The threshold is saved across
restarts. An open or stopped gate's position is unknown if the required movement
was not observed or was obstructed or interrupted. While disconnected the sensor
is unavailable. After a restart, a restored calibration remains valid, but an
open gate's estimated position is unknown until another opening is observed.

The value is an estimate based on timing, not a measured position. Speed changes,
missed events, unreported obstructions, or external commands may make it inaccurate.
It must not be used to guarantee the gate's position or safety.

#### Automatic calibration

**Warning: calibration moves the gate automatically.** Keep it in view and its
path clear for the entire sequence. Close the gate first and wait for a valid
non-obstructed status, then press **Calibrate gate states**.
Automatic calibration is available only for device ID `1`, because the existing
normal open/close commands target that device.

The sequence opens fully and then closes the gate. A stopped state during either
movement, obstruction, disconnect, another movement
command, unexpected state or timeout aborts the sequence; no further automatic
commands are sent. Check **Calibration status** and its error attribute for the
result. On interruption the gate may still be moving; watch it and use the normal
stop control if needed.

The read-only **Full opening time (calibrated)** sensor shows the elapsed time
between the reported opening and open states. **Full closing time (calibrated)**
shows the elapsed time between the reported closing and closed states. Each is
unknown until observed by a successful calibration and saved across restarts.
If you calibrated before the closing-time sensor was added, run calibration again
to measure it. Only a completely successful calibration replaces the previous
times; ordinary movements do not change them. Closing time is informational and
does not affect the current open-state estimate.

**Calibration status** is **Uncalibrated** without a saved opening time,
**Valid** with a usable opening time, **Invalid** if validation failed, and
**Running** during calibration. After a restart it reflects the restored
calibration. If calibration is interrupted, the previous validity is retained
and details are shown in the error attribute for the current session and in the log.

After a standard full-open command from Home Assistant while closed, the
integration checks the opening and closing times if both calibrated times are
available and it observes an uninterrupted complete cycle.
Closing may be automatic or commanded in Home Assistant. Validation is skipped
if opening does not start within 30 seconds, obstruction status is unknown,
movement is stopped or obstructed, the gate disconnects, another movement
command interrupts it, or the cycle is not observed completely. Validation
does not move the gate or update the saved times.
The controller does not identify whether closing was automatic or remote-initiated,
and an unreported interruption may make this comparison unreliable.

If either duration differs by more than 5% from its saved time, **Calibration
status** becomes **Invalid**, with details in its error attribute and the Home
Assistant log. The estimated state is unknown, even when closed. Invalidity
persists after a restart until a supervised calibration succeeds; that calibration
replaces both times without comparing them to the old values.

After upgrading from the previous partial-calibration feature, run calibration
again: its old times and threshold are not reused because ordinary openings could
previously overwrite the full-opening time. The old partial sensors and selector
are removed.

### Session conflicts with the MyNice app

The module accepts **one NHK session per identity**, and the MyNice app and Home
Assistant share that identity. Whoever connects last kicks the other with error 3 or 4.
The module also accepts only one local TLS client at a time, and drops a session that
is idle for about 30 seconds (the integration sends a keepalive every 15 seconds).

When Home Assistant notices it was kicked after a session had worked, it logs a
warning, marks the gate unavailable and waits before reconnecting, so the app can
finish what it is doing: 60 s, then 120 s, 240 s, up to 300 s. A session that lasts
at least 600 s resets the counter. All three times are options. This is a device
limit, it cannot be avoided while the app is open.

### Behaviour changes

- Accessory credentials are cached in the config entry, so the integration starts
  without the cloud. They are re-fetched only after a session was rejected before it
  ever worked, instead of on every reconnect.
- Repeated protocol errors back off 5 s, 10 s, then pause for 5 minutes, to stay away
  from the module and the account.
- The cover wraps device errors in `HomeAssistantError`, so a failed command shows up
  in the UI.
