# Changelog

All notable changes to this project will be documented in this file.

## [1.0.97] - 2026-12-25
- auto dosing safety guards. Before every automatic dose the system now checks four things, and stops rather than dosing if any fails:
  - ineffective doses: 3 doses in a row that did not move the pH the way they should (empty bottle, blocked line, failed pump, bad probe)
  - volume limit: more than 15 ml of pH Up or of pH Down in any 24 hours
  - implausible reading: a pH below 4.0 or above 8.5, or a change of more than 1.0 since the last check that the doses given cannot explain, is treated as a probe or pump fault and never dosed on
  - direction reversal: no pH Up within 24 hours of a pH Down dose, or the other way round
- the first three stop auto dosing: the zone's card on the dashboard turns red, on this device and on any dashboard that lists it, with what went wrong and what to check, and a notification is sent. Auto dosing stays off until someone presses the resume button on that card and confirms; switching Auto Dosing back on does not clear it. A notification is sent when it is resumed
- the direction reversal is a pause, not a stop: the card turns amber, says when dosing will start again, and clears by itself
- the same banner is shown on the Dosage page
- manual doses are never blocked, but they count toward the 24 hour limit and the reversal wait
- a feeding resets the checks, since the reservoir contents have changed
- the limits can be changed in settings.json (guard_ineffective_doses, guard_min_response_fraction, guard_max_ml_per_24h, guard_ph_min, guard_ph_max, guard_max_ph_jump, guard_reversal_hours); there is no settings page for them yet

## [1.0.96] - 2026-12-13
- new switch on the settings page (General Settings): "Block pH dosing when no water is detected". The dry-sensor block on manual and auto pH dosing now only applies when it is on. It defaults to on, so existing units behave as before; turn it off on a unit with no water level sensors attached, where the unwired sensor pin reads dry and dosing was always refused

## [1.0.95] - 2026-11-29
- auto fill no longer triggers during an intentional drain when the drain valve is on another device. The check added in 1.0.87 asked the drain controller for the valve state by its .local name, which cannot be resolved inside the app, so the request failed every time and the drain was always assumed to be off. The name is now resolved first
- manual pH up/down dosing is refused when the drain (low) sensor is configured and reading dry, matching what auto dosing already did. Dose commands sent from the server use the same path and are refused too

## [1.0.94] - 2026-10-18
- valve relay feedback recovers from a USB read stall: after 3 empty status polls the serial port is closed and reopened. A stall (kernel "urb stopped: -32") kills the receive side while commands still go out, so valves kept working but their reported states froze on the last real reading until the board was unplugged
- valve relay health is reported to the UI (online / not_reporting / offline), so a board that stops answering is no longer shown as if its frozen states were live

## [1.0.93] - 2026-07-26
- finishing a plant no longer requires the server. The log upload and the server finish call are both best-effort now; if either fails, or the server is not in use, the plant is still finished on this device and the dialog says exactly what did not happen. Previously uploadPendingLogs() threw on a failed upload and aborted the whole operation before the finish call was even made, so with the server down a plant could be started but never finished
- clearing plant info locally is now checked rather than assumed

## [1.0.92] - 2026-07-26
- starting a plant no longer requires the server: if the server is not in use, or is unreachable, the plant is saved to this device with a locally generated id and the dialog says so. Previously the form was only offered when server_enabled was false, yet the handler demanded credentials and a successful cloud POST, so it could never succeed in the one case it was shown
- the local save is now checked rather than assumed, so a failure to write settings is reported instead of being silently swallowed

## [1.0.91] - 2026-07-26
- settings page "Apply Update" now works on devices whose working tree has local modifications; it delegates to the same reset-then-pull used by /api/system/apply_update instead of running a bare git pull that git refuses
- the update modal now waits for the real result, shows the actual error on failure, and only reloads on success (it previously ran a fake progress bar to 100% and reloaded regardless, so a failed update looked identical to a successful one)
- local JSONL logs are trimmed to the last 14 days, checked on boot and once a day
- added git update and apply-dry-run diagnostic scripts

## [1.0.90] - 2026-05-18
- version bump only, no functional change

## [1.0.89] - 2026-05-18
- granular valve changes now emit as `valve_update` instead of being sent under the `status_update` event name with a truncated payload, which could be misread by clients expecting a full status
- aggregator socket.io client now connects with an explicit `/status` namespace and a 5 second wait timeout

## [1.0.88] - 2025-11-08
- fixed auto dosing not working from improper water sensor interpretation
- added Application Restart and PC Reboot on the settings page on the Application Update Card. 
- added logic for continuous retry of server connection if configured and server is unreachable

## [1.0.87] - 2025-10-16
- if auto fill is set it will not trigger during draining

## [1.0.86] - 2025-10-12
- added calibration mode to bypass ph logic for filtering readings

## [1.0.85] - 2025-10-02
- improved software update user experience
- valve commands received within 5 seconds will queue so the valve can finish turning
- added seperate plant-info html page so Murad wouldn't be intimidated by the settings page.
- added date picker for dosing pump calibration
- added counters for ph up and down pump to track usage.

## [1.0.84] - 2025-09-29
- inverted water sensor feedback to be more logical in backend code

## [1.0.83] - 2025-09-22
- fixed error loading auto dosing loop time at start
- fixed first run script that was referencing old gunicorn config file no longer being used
- added ahavi mdns to first run script to fix dns issues in the virtual environment.

## [1.0.82] - 2025-09-21
- added option for "Remote Feeding" in settings
- fixed websocket for PH to be rouded to 2 decimal places instead of 3 thus reducing socket updates

## [1.0.81] - 2025-09-21
- added 2 hours timeout for "Feeding in Progress"

## [1.0.80] - 2025-09-21
- added API command to toggle valve by name

## [1.0.79] - 2025-09-20
- added additional info container on main page

## [1.0.78] - 2025-09-20
- added "feeding in progress" to prevent ph from adjusting during feeding. Also prevents notifications from being sent.
- modified index page to have expaint HTML container for "feeding in progress" which disables notifications and auto valve triggering"
- added ability to save pump calibration dates for dosing pumps

## [1.0.77] - 2025-08-15
- fixed install script for permissions

## [1.0.76] - 2025-08-14

### Added
- Logic to prevent pH dosing if none of the water sensors detect water.
- Plant name color change based on pH range: green for good, red for high or low.
- Modified log logic to support multiple log files for different things.
- 6-hour logging interval to track pH.
- system will not dispense ph up/down if the bucket is empty
- added color coding to index page to visually indicate if pH is within range
