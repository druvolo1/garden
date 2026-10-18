import os
import json
import eventlet
import serial
from eventlet import semaphore, event
from services.error_service import set_error, clear_error
from status_namespace import emit_status_update, emit_valve_update, is_debug_enabled
from datetime import datetime
import time
from collections import deque

# 8-channel ON commands
VALVE_ON_COMMANDS = {
    1: b'\xA0\x01\x01\xA2',
    2: b'\xA0\x02\x01\xA3',
    3: b'\xA0\x03\x01\xA4',
    4: b'\xA0\x04\x01\xA5',
    5: b'\xA0\x05\x01\xA6',
    6: b'\xA0\x06\x01\xA7',
    7: b'\xA0\x07\x01\xA8',
    8: b'\xA0\x08\x01\xA9'
}

# 8-channel OFF commands
VALVE_OFF_COMMANDS = {
    1: b'\xA0\x01\x00\xA1',
    2: b'\xA0\x02\x00\xA2',
    3: b'\xA0\x03\x00\xA3',
    4: b'\xA0\x04\x00\xA4',
    5: b'\xA0\x05\x00\xA5',
    6: b'\xA0\x06\x00\xA6',
    7: b'\xA0\x07\x00\xA7',
    8: b'\xA0\x08\x00\xA8'
}

# Local reflection of valve states
valve_status = {i: "off" for i in range(1, 9)}

# Relay controller health, as reported to the UI:
#   online         - the board answered the last status poll
#   not_reporting  - the port is open but the board answers nothing; the statuses
#                    below are the last commanded ones, not measured ones
#   offline        - the port errored or could not be opened
EMPTY_POLLS_BEFORE_NOT_REPORTING = 3
relay_health = {"state": "online", "detail": ""}
consecutive_empty_polls = 0

# Cooldown tracking
last_command_time = {i: 0.0 for i in range(1, 9)}
pending_commands = {i: deque(maxlen=20) for i in range(1, 9)}
is_processing = {i: False for i in range(1, 9)}

SETTINGS_FILE = os.path.join(os.getcwd(), "data", "settings.json")
DEBUG_SETTINGS_FILE = os.path.join(os.getcwd(), "data", "debug_settings.json")

# Global variables for persistent serial connection and thread management
serial_lock = semaphore.Semaphore()  # to synchronize USB access
valve_ser = None      # persistent serial port; None if not open
polling_thread = None # reference to the polling thread
stop_event_instance = None  # an Event to signal the polling thread to stop

def log_with_timestamp(msg):
    """Logs messages only if debugging is enabled for valve_relay_service."""
    if is_debug_enabled("valve_relay_service"):
        print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)

def set_relay_health(state, detail=""):
    """Record the controller health. Returns True if it changed."""
    if relay_health["state"] == state and relay_health["detail"] == detail:
        return False
    log_with_timestamp(f"[Valve] Relay health {relay_health['state']} -> {state} ({detail})")
    relay_health["state"] = state
    relay_health["detail"] = detail
    return True

def get_relay_health():
    """Health of the USB relay controller, for the API and status payload."""
    return dict(relay_health)

def get_valve_label(valve_id):
    """Get the label for a valve ID from settings."""
    try:
        with open(SETTINGS_FILE, "r") as f:
            settings = json.load(f)
        valve_labels = settings.get("valve_labels", {})
        return valve_labels.get(str(valve_id), f"Valve {valve_id}")
    except Exception as e:
        log_with_timestamp(f"[Valve] Error getting valve label: {e}")
        return f"Valve {valve_id}"

def get_valve_device_path():
    with open(SETTINGS_FILE, "r") as f:
        settings = json.load(f)
    valve_device = settings.get("usb_roles", {}).get("valve_relay")
    if not valve_device:
        raise RuntimeError("No valve relay device configured in settings.")
    return valve_device

def open_valve_serial():
    """
    Opens the serial port for the valve relay device and returns the Serial object.
    """
    global valve_ser
    device_path = get_valve_device_path()
    valve_ser = serial.Serial(device_path, baudrate=9600, timeout=1)
    clear_error("VALVE_RELAY_OFFLINE")
    log_with_timestamp(f"[Valve] Serial port opened on {device_path}")
    return valve_ser

def close_valve_serial():
    """
    Closes the persistent valve serial port.
    """
    global valve_ser
    if valve_ser:
        try:
            valve_ser.close()
            log_with_timestamp("[Valve] Serial port closed.")
        except Exception as e:
            log_with_timestamp(f"[Valve] Error closing serial port: {e}")
        valve_ser = None

def parse_hardware_response(response):
    """
    Parses the first 8 bytes of the response (ignoring any trailing bytes)
    and updates valve_status accordingly.
    Expected response (example): {0x01}{0x00}{0x00}{0x00}{0x00}{0x00}{0x00}{0x01}{0xFF}
    """
    if is_debug_enabled("valve_relay_service"):
        log_with_timestamp(f"[Valve] parse_hardware_response received raw: {response.hex(' ')}")

    if not response:
        log_with_timestamp("[Valve] parse_hardware_response: Empty response, skipping update.")
        return
    data = response[:8]
    for i in range(1, 9):
        idx = i - 1
        valve_status[i] = "on" if idx < len(data) and data[idx] == 1 else "off"
    
    if is_debug_enabled("valve_relay_service"):
        log_with_timestamp(f"[Valve] Updated valve_status: {valve_status}")

def _reset_serial_connection():
    """Close any broken handle and re-open the relay serial port. The
    by-path symlink follows USB re-enumerations (e.g. ttyUSB1 -> ttyUSB2)
    so a fresh open() recovers from a USB hiccup. Returns True on success."""
    global valve_ser
    try:
        if valve_ser is not None:
            try:
                valve_ser.close()
            except Exception:
                pass
            valve_ser = None
        open_valve_serial()
        return True
    except Exception as e:
        log_with_timestamp(f"[Valve] reset serial failed: {e}")
        return False

def _flush_all_pending():
    """Drop any commands queued while the relay was offline and clear the
    is_processing flags so future commands can be dispatched fresh."""
    for vid in range(1, 9):
        n = len(pending_commands[vid])
        if n > 0:
            log_with_timestamp(f"[Valve] Flushing {n} stale command(s) for valve {vid}")
            pending_commands[vid].clear()
        is_processing[vid] = False

def valve_polling_loop():
    global valve_ser, consecutive_empty_polls
    log_with_timestamp("[Valve] Polling loop started.")

    # Keep a snapshot of what valve_status was last time
    old_status_snapshot = dict(valve_status)

    while not stop_event_instance.ready():
        with serial_lock:
            try:
                valve_ser.write(b'\xFF')
                eventlet.sleep(0.2)
                response = valve_ser.read(10)
                
                # Keep a copy of the old statuses
                old_status_snapshot_before = dict(valve_status)
                
                # Parse the new response
                parse_hardware_response(response)

                # A board that answers nothing leaves valve_status frozen on the
                # last commanded state, so say so instead of looking healthy.
                if response:
                    consecutive_empty_polls = 0
                    health_changed = set_relay_health("online")
                else:
                    consecutive_empty_polls += 1
                    health_changed = False
                    if consecutive_empty_polls >= EMPTY_POLLS_BEFORE_NOT_REPORTING:
                        health_changed = set_relay_health(
                            "not_reporting",
                            "Relay board is not answering status polls; showing last commanded state."
                        )
                        # A USB read stall ("urb stopped: -32") kills the receive side
                        # while writes still work; only a close/reopen restarts it.
                        consecutive_empty_polls = 0
                        if _reset_serial_connection():
                            log_with_timestamp("[Valve] No replies; serial port reopened.")

                # Compare old vs. new
                something_changed = health_changed
                for i in range(1, 9):
                    if valve_status[i] != old_status_snapshot_before[i]:
                        something_changed = True
                        if is_debug_enabled("valve_relay_service"):
                            log_with_timestamp(f"[Valve] Valve {i} changed from {old_status_snapshot_before[i]} to {valve_status[i]}")
                        break

                if something_changed:
                    log_with_timestamp("[Valve] Detected a local valve status change. Emitting status update.")
                    emit_status_update()

                if is_debug_enabled("valve_relay_service"):
                    log_with_timestamp(f"[Valve] Polling cycle complete, current valve_status: {valve_status}")

            except Exception as e:
                log_with_timestamp(f"[Valve] Polling error: {e}")
                set_error("VALVE_RELAY_OFFLINE")
                consecutive_empty_polls = 0
                if set_relay_health("offline", str(e)):
                    emit_status_update()
                if _reset_serial_connection():
                    _flush_all_pending()
                    clear_error("VALVE_RELAY_OFFLINE")
                    log_with_timestamp("[Valve] Serial reopened; pending queues flushed.")

        eventlet.sleep(0.5)  # Reduced from 1s to 0.5s for faster feedback

    log_with_timestamp("[Valve] Polling loop exiting.")

def init_valve_thread():
    """
    Opens the valve serial port (if not already open) and starts the polling thread.
    Only runs if a device is assigned.
    """
    global valve_ser, polling_thread, stop_event_instance
    try:
        device_path = get_valve_device_path()
    except Exception as e:
        log_with_timestamp(f"[Valve] init_valve_thread: {e}")
        set_relay_health("offline", str(e))
        return
    if not device_path:
        log_with_timestamp("[Valve] No valve relay device assigned. Not starting thread.")
        set_relay_health("offline", "No valve relay device assigned.")
        return
    if valve_ser is None:
        try:
            open_valve_serial()
        except Exception as e:
            log_with_timestamp(f"[Valve] init_valve_thread: could not open {device_path}: {e}")
            set_relay_health("offline", str(e))
            raise
    # Create a new Event instance to signal thread stopping
    stop_event_instance = event.Event()
    polling_thread = eventlet.spawn(valve_polling_loop)
    log_with_timestamp("[Valve] Polling thread spawned.")

def stop_valve_thread():
    """
    Signals the polling thread to stop and closes the persistent serial port.
    """
    global polling_thread, stop_event_instance
    if polling_thread:
        log_with_timestamp("[Valve] Stopping polling thread...")
        stop_event_instance.send()  # signal the thread to exit
        eventlet.sleep(1)  # allow it to finish
        polling_thread = None
    close_valve_serial()

def poll_until_state_matches(valve_id, expected_state, max_retries=2, retry_delay=0.2):
    retries = 0
    while retries < max_retries:
        valve_ser.write(b'\xFF')
        eventlet.sleep(0.2)  # Reduced from 0.5s to 0.2s
        response = valve_ser.read(10)
        parse_hardware_response(response)
        current_state = valve_status.get(valve_id, "unknown")
        if current_state == expected_state:
            log_with_timestamp(f"[Valve] State matched {expected_state.upper()} for valve {valve_id} after {retries} retries.")
            return True
        log_with_timestamp(f"[Valve] State mismatch for valve {valve_id}: expected {expected_state}, got {current_state}. Retrying...")
        eventlet.sleep(retry_delay)  # Reduced from 0.5s to 0.2s
        retries += 1
    log_with_timestamp(f"[Valve] Failed to match state {expected_state.upper()} for valve {valve_id} after {max_retries} retries.")
    return False

def process_queue(valve_id):
    now = time.time()
    sleep_time = 5 - (now - last_command_time[valve_id])
    log_with_timestamp(f"[Valve] Initial cooldown for queue of valve {valve_id}: sleeping {sleep_time} seconds.")
    if sleep_time > 0:
        eventlet.sleep(sleep_time)
    try:
        while pending_commands[valve_id]:
            with serial_lock:
                if pending_commands[valve_id]:  # Check again in case queue changed
                    state = pending_commands[valve_id].popleft()
                    cmd = VALVE_ON_COMMANDS[valve_id] if state == 'on' else VALVE_OFF_COMMANDS[valve_id]
                    if is_debug_enabled("valve_relay_service"):
                        log_with_timestamp(f"[Valve] Sending queued {state.upper()} command for valve {valve_id}: {cmd.hex(' ')}")

                    # OPTIMIZATION: Send optimistic update immediately
                    label = get_valve_label(valve_id)
                    emit_valve_update(valve_id, label, state)

                    last_command_time[valve_id] = time.time()  # Update before execution to account for execution time in next cooldown
                    valve_ser.write(cmd)
                    eventlet.sleep(0.2)  # Reduced from 0.5s to 0.2s
                    # Initial poll
                    valve_ser.write(b'\xFF')
                    eventlet.sleep(0.2)  # Reduced from 0.5s to 0.2s
                    response = valve_ser.read(10)
                    parse_hardware_response(response)

                    # OPTIMIZATION: Emit after first successful poll
                    final_state = valve_status.get(valve_id, "unknown")
                    log_with_timestamp(f"[Valve] Valve {valve_id} polled as {final_state.upper()} (requested {state.upper()}).")
                    emit_status_update(force_emit=True)  # Emit after first poll for fast feedback

                    # Verify state with retries (if needed)
                    if final_state != state:
                        poll_until_state_matches(valve_id, state)
                        final_state = valve_status.get(valve_id, "unknown")
                        log_with_timestamp(f"[Valve] Valve {valve_id} verified as {final_state.upper()} after retries.")
                        emit_status_update(force_emit=True)  # Update again if state changed after retries
    except Exception as e:
        log_with_timestamp(f"[Valve] process_queue({valve_id}) error: {e}; flushing pending commands")
        pending_commands[valve_id].clear()
        set_error("VALVE_RELAY_OFFLINE")
        set_relay_health("offline", str(e))
    finally:
        log_with_timestamp(f"[Valve] Queue processing complete for valve {valve_id}.")
        is_processing[valve_id] = False

def set_valve_state(valve_id, state):
    global valve_ser
    if valve_id < 1 or valve_id > 8:
        raise ValueError(f"Invalid valve_id {valve_id}, must be 1..8")
    if valve_ser is None:
        raise RuntimeError("Valve serial port is not open.")
    now = time.time()
    time_since_last = now - last_command_time[valve_id]
    if time_since_last >= 5 and not is_processing[valve_id] and not pending_commands[valve_id]:
        log_with_timestamp(f"[Valve] Executing immediately for valve {valve_id} (time since last: {time_since_last:.2f}s)")
        with serial_lock:
            cmd = VALVE_ON_COMMANDS[valve_id] if state == 'on' else VALVE_OFF_COMMANDS[valve_id]
            if is_debug_enabled("valve_relay_service"):
                log_with_timestamp(f"[Valve] Sending {state.upper()} command for valve {valve_id}: {cmd.hex(' ')}")

            # OPTIMIZATION: Send optimistic update immediately
            label = get_valve_label(valve_id)
            emit_valve_update(valve_id, label, state)

            last_command_time[valve_id] = time.time()  # Update before execution to account for execution time in next cooldown
            valve_ser.write(cmd)
            eventlet.sleep(0.2)  # Reduced from 0.5s to 0.2s
            # Initial poll
            valve_ser.write(b'\xFF')
            eventlet.sleep(0.2)  # Reduced from 0.5s to 0.2s
            response = valve_ser.read(10)
            parse_hardware_response(response)

            # OPTIMIZATION: Emit after first successful poll
            final_state = valve_status.get(valve_id, "unknown")
            log_with_timestamp(f"[Valve] Valve {valve_id} polled as {final_state.upper()} (requested {state.upper()}).")
            emit_status_update(force_emit=True)  # Emit after first poll for fast feedback

            # Verify state with retries (if needed)
            if final_state != state:
                poll_until_state_matches(valve_id, state)
                final_state = valve_status.get(valve_id, "unknown")
                log_with_timestamp(f"[Valve] Valve {valve_id} verified as {final_state.upper()} after retries.")
                emit_status_update(force_emit=True)  # Update again if state changed after retries
    else:
        pending_commands[valve_id].append(state)
        log_with_timestamp(f"[Valve] Queued {state.upper()} for valve {valve_id} (queue size now: {len(pending_commands[valve_id])}, time since last: {time_since_last:.2f}s)")
        if not is_processing[valve_id]:
            is_processing[valve_id] = True
            eventlet.spawn(process_queue, valve_id)

def turn_on_valve(valve_id):
    set_valve_state(valve_id, "on")

def turn_off_valve(valve_id):
    set_valve_state(valve_id, "off")

def get_valve_status(valve_id):
    status = valve_status.get(valve_id, "unknown")
    #if is_debug_enabled("valve_relay_service"):
        #log_with_timestamp(f"[Valve] get_valve_status for valve {valve_id}: {status}")
    return status