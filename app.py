import socket
import eventlet
eventlet.monkey_patch()
import sys
import signal
from datetime import datetime, timedelta
import os
import subprocess
import requests
import time
from flask import Flask, render_template, jsonify, request
from flask_cors import CORS
from flask_socketio import SocketIO

# Blueprints
from api.ph import ph_blueprint
from api.pump_relay import relay_blueprint
from api.settings import settings_blueprint
from api.logs import log_blueprint
from api.dosing import dosing_blueprint
from api.update_code import update_code_blueprint
from api.debug import debug_blueprint
from api.notifications import notifications_blueprint
from api.valve_relay import valve_relay_blueprint
from api.plant_info import plant_info_blueprint  # New blueprint

# Import the aggregator's set_socketio_instance + our /status namespace
from status_namespace import StatusNamespace, set_socketio_instance
from status_namespace import is_debug_enabled, get_status_payload  # Added get_status_payload

# Services
from services.auto_dose_state import auto_dose_state
from services.auto_dose_utils import reset_auto_dose_timer
from services.ph_service import get_latest_ph_reading, serial_reader, get_ph_calibration_mode
from services.ec_service import get_latest_ec_reading, ec_serial_reader
from services.dosage_service import get_dosage_info, perform_auto_dose, manual_dispense  # Added manual_dispense
from services import dosing_guard
from services.error_service import check_for_hardware_errors
from utils.settings_utils import load_settings

# Changelog dependencies
import markdown

# Added imports for remote WS
import uuid
import json
from queue import Queue
import threading
import asyncio
import websockets

# Added: Import emit_status_update for immediate triggers
from status_namespace import emit_status_update

# Added: Import change tracker for granular updates
import change_tracker

########################################################################
# Added globals for remote WS
########################################################################
send_queue = Queue()
ws_connected = False
device_id = None
api_key = None
server_url = 'wss://garden.ruvolo.loseyourip.com/ws/devices'  # e.g., 'wss://your-server.com/ws/devices'
ws_thread = None  # Track the WebSocket thread
ws_stop_event = threading.Event()  # Event to signal stopping the WebSocket

########################################################################
# Added config loading (device_id, api_key, server_url)
########################################################################
SETTINGS_FILE = os.path.join(os.getcwd(), "data", "settings.json")

def load_config():
    global device_id, api_key, server_url
    settings = {}
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, 'r') as f:
                settings = json.load(f)
                print(f"[CONFIG] Settings loaded from {SETTINGS_FILE}")
        
        # Generate/load device_id
        if 'device_id' in settings:
            device_id = settings['device_id']
            print(f"[CONFIG] Device ID loaded: {device_id}")
        else:
            device_id = str(uuid.uuid4())
            settings['device_id'] = device_id
            with open(SETTINGS_FILE, 'w') as f:
                json.dump(settings, f, indent=4)
            print(f"[CONFIG] New Device ID generated and saved: {device_id}")
        
        # Load api_key and server_url if present
        api_key = settings.get('api_key')
        server_url = settings.get('server_url')
        server_enabled = settings.get('server_enabled', False)
        
        if api_key and server_url and server_enabled:
            print("[CONFIG] API key, server URL, and enabled flag loaded; will connect to remote server.")
        else:
            print("[CONFIG] Missing API key, server URL, or not enabled; remote sync disabled.")
        
        return device_id, api_key, server_url
    except Exception as e:
        print(f"[CONFIG ERROR] Failed to load or save config: {e}")
        return None, None, None

def run_ws_client_loop():
    """Run the websocket client with thread-level retry logic."""
    while not ws_stop_event.is_set():
        try:
            asyncio.run(ws_client())
        except Exception as e:
            print(f"[WS] Thread-level exception: {e}")
            import traceback
            traceback.print_exc()

        # Check if we should retry
        if not ws_stop_event.is_set():
            settings = load_settings()
            if settings.get('server_enabled', False):
                print("[WS] Restarting websocket client in 10 seconds...")
                time.sleep(10)
            else:
                print("[WS] Server disabled, exiting websocket thread")
                break
        else:
            print("[WS] Stop event detected, exiting websocket thread")
            break

def start_ws_client():
    """Start the WebSocket client if server is enabled and credentials exist."""
    global ws_thread, ws_stop_event
    settings = load_settings()
    if settings.get('server_enabled', False) and api_key and server_url:
        ws_stop_event.clear()  # Clear stop event
        ws_thread = threading.Thread(target=run_ws_client_loop)
        ws_thread.daemon = True
        ws_thread.start()
        print("[WS] WebSocket client thread started")
    else:
        print("[WS] WebSocket client not started (disabled or missing credentials)")

def stop_ws_client():
    """Stop the WebSocket client gracefully."""
    global ws_connected, ws_thread, ws_stop_event
    print("[WS] Stopping WebSocket client...")
    ws_stop_event.set()  # Signal the thread to stop
    ws_connected = False
    
    # Wait for thread to finish (with timeout)
    if ws_thread and ws_thread.is_alive():
        ws_thread.join(timeout=5)
        if ws_thread.is_alive():
            print("[WS] WARNING: WebSocket thread did not stop cleanly")
        else:
            print("[WS] WebSocket thread stopped")
    ws_thread = None

def restart_ws_client():
    """Restart the WebSocket client with new configuration."""
    global device_id, api_key, server_url
    print("[WS] Restarting WebSocket client...")
    
    # Stop existing client
    stop_ws_client()
    
    # Reload configuration
    load_config()
    
    # Start new client
    start_ws_client()
    print("[WS] WebSocket client restarted")

load_config()

########################################################################
# Added remote WS client
########################################################################
async def ws_client():
    global ws_connected
    uri = f"{server_url}/{device_id}?api_key={api_key}"
    try:
        async with websockets.connect(uri) as ws:
            ws_connected = True
            print(f"Connected to remote server WS at {uri}")

            # Reset change tracker on connect
            change_tracker.reset_tracker()

            # Send device info for auto-detection (FIRST MESSAGE)
            device_info = {
                'type': 'device_info',
                'device_type': 'feeding_system',
                'capabilities': {
                    'sensors': ['ph', 'ec'],
                    'controls': ['ph_up_pump', 'ph_down_pump'],
                    'features': ['auto_dosing', 'manual_dosing', 'calibration']
                },
                'firmware_version': '1.0',
                'hardware': 'Raspberry Pi'
            }
            await ws.send(json.dumps(device_info))
            print(f"Sent device_info: {json.dumps(device_info)}")

            # Send initial full status on connect
            initial_payload = get_status_payload()
            if initial_payload:
                send_queue.put({'type': 'full_sync', 'data': initial_payload})
                print("Sent initial full_sync on WS connect")

            while True:
                # Check if we should stop
                if ws_stop_event.is_set():
                    print("[WS] Stop event detected, closing connection")
                    break

                try:
                    # Send from queue
                    if not send_queue.empty():
                        data = send_queue.get()
                        print(f"Sending to remote WS: {json.dumps(data)}")
                        await ws.send(json.dumps(data))

                    # Receive commands
                    data = await asyncio.wait_for(ws.recv(), timeout=0.1)
                    payload = json.loads(data)
                    print(f"Received from remote WS: {json.dumps(payload)}")
                    
                    # Handle incoming commands
                    if payload.get('type') == 'request_refresh':
                        # User clicked refresh - send full status
                        print("[WS] Refresh requested by user")
                        full_payload = get_status_payload()
                        if full_payload:
                            send_queue.put({'type': 'full_sync', 'data': full_payload})
                            print("Queued full_sync for refresh request")
                    
                    elif payload.get('command') == 'manual_dose':
                        params = payload.get('params', {})
                        dispense_type = params.get('dispense_type')
                        amount = params.get('amount', 0.0)
                        
                        # Call the local API endpoint to properly start the dosing task
                        try:
                            import requests
                            url = f"http://127.0.0.1:8000/api/dosage/manual"
                            resp = requests.post(url, json={'type': dispense_type, 'amount': amount}, timeout=5)
                            if resp.status_code == 200:
                                data = resp.json()
                                print(f"Remote manual dose executed: {dispense_type} {amount}ml - {data.get('message')}")
                                reset_auto_dose_timer()
                                auto_dose_state["last_dose_time"] = datetime.now()
                                auto_dose_state["last_dose_type"] = dispense_type
                                auto_dose_state["last_dose_amount"] = amount
                            else:
                                print(f"[ERROR] Remote dose failed: HTTP {resp.status_code}")
                        except Exception as ex:
                            print(f"[ERROR] Remote dose API call failed: {ex}")
                    
                    elif payload.get('command') == 'valve_control':
                        # Handle valve control commands (supports both local and remote)
                        params = payload.get('params', {})
                        valve_label = params.get('valve_label')
                        action = params.get('action')

                        if valve_label and action in ['on', 'off']:
                            print(f"[WS] Valve control command: {valve_label} -> {action}")
                            settings = load_settings()

                            # First check if this is a fill or drain valve with special configuration
                            fill_label = settings.get('fill_valve_label')
                            drain_label = settings.get('drain_valve_label')

                            valve_mode = None
                            valve_ip = None
                            valve_id = None

                            if valve_label == fill_label:
                                valve_mode = settings.get('fill_valve_mode', 'local')
                                valve_ip = settings.get('fill_valve_ip', '')
                                valve_id = settings.get('fill_valve', '')
                            elif valve_label == drain_label:
                                valve_mode = settings.get('drain_valve_mode', 'local')
                                valve_ip = settings.get('drain_valve_ip', '')
                                valve_id = settings.get('drain_valve', '')
                            else:
                                # Not a special fill/drain valve - check if it's in valve_labels
                                valve_labels = settings.get('valve_labels', {})
                                # Find the valve ID by matching the label
                                for vid, vlabel in valve_labels.items():
                                    if vlabel == valve_label:
                                        valve_id = vid
                                        valve_mode = 'local'  # All valves in valve_labels are local
                                        break

                            if valve_mode == 'local' and valve_id:
                                # LOCAL MODE: Direct serial control
                                if not valve_id.isdigit():
                                    print(f"[WS ERROR] Invalid valve ID for local control: {valve_id}")
                                else:
                                    try:
                                        from services.valve_relay_service import turn_on_valve, turn_off_valve
                                        valve_num = int(valve_id)
                                        if action == 'on':
                                            turn_on_valve(valve_num)
                                            print(f"[WS] Turned ON local valve {valve_num} ({valve_label})")
                                        else:
                                            turn_off_valve(valve_num)
                                            print(f"[WS] Turned OFF local valve {valve_num} ({valve_label})")

                                        # Force immediate status update
                                        emit_status_update(force_emit=True)
                                    except Exception as ex:
                                        print(f"[WS ERROR] Local valve control failed: {ex}")

                            elif valve_mode == 'remote':
                                # REMOTE MODE: HTTP request to remote IP
                                if not valve_ip:
                                    print(f"[WS ERROR] No valve_ip configured for remote valve: {valve_label}")
                                else:
                                    try:
                                        from utils.network_utils import standardize_host_ip
                                        import requests

                                        # Resolve .local names if needed
                                        final_ip = standardize_host_ip(valve_ip)
                                        if final_ip:
                                            valve_ip = final_ip

                                        url = f"http://{valve_ip}:8000/api/valve_relay/{valve_label}/{action}"
                                        print(f"[WS] Calling remote valve API: {url}")

                                        resp = requests.post(url, timeout=5)
                                        if resp.status_code == 200:
                                            data = resp.json()
                                            if data.get("status") == "success":
                                                print(f"[WS] Remote valve {valve_label} {action} success")
                                            else:
                                                print(f"[WS ERROR] Remote valve error: {data.get('error')}")
                                        else:
                                            print(f"[WS ERROR] Remote valve returned HTTP {resp.status_code}")

                                        # Force immediate status update
                                        emit_status_update(force_emit=True)
                                    except Exception as ex:
                                        print(f"[WS ERROR] Remote valve control failed: {ex}")
                            else:
                                print(f"[WS ERROR] Could not identify valve: {valve_label}")
                        else:
                            print(f"[WS ERROR] Invalid valve control params: {params}")

                    elif payload.get('command') == 'update_software':
                        # Handle remote software update request
                        print("[WS] Received update_software command from remote server")
                        try:
                            import requests
                            url = "http://127.0.0.1:8000/api/settings/apply_update"
                            print(f"[WS] Calling local update API: {url}")
                            resp = requests.post(url, timeout=5)
                            if resp.status_code == 200:
                                data = resp.json()
                                if data.get('status') == 'success':
                                    print("[WS] Software update initiated successfully")
                                else:
                                    print(f"[WS ERROR] Update API returned error: {data.get('error')}")
                            else:
                                print(f"[WS ERROR] Update API returned HTTP {resp.status_code}")
                        except Exception as ex:
                            print(f"[WS ERROR] Update command failed: {ex}")

                    elif payload.get('command') == 'restart_service':
                        # Handle remote service restart request
                        print("[WS] Received restart_service command from remote server")
                        try:
                            import subprocess
                            print("[WS] Restarting garden.service...")
                            # Use subprocess.Popen so it doesn't wait for completion (service will restart this process)
                            subprocess.Popen(['sudo', 'systemctl', 'restart', 'garden.service'],
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                            print("[WS] Service restart command issued")
                        except Exception as ex:
                            print(f"[WS ERROR] Service restart command failed: {ex}")

                    elif payload.get('command') == 'reboot_system':
                        # Handle remote system reboot request
                        print("[WS] Received reboot_system command from remote server")
                        try:
                            import subprocess
                            print("[WS] Rebooting system...")
                            # Use subprocess.Popen so it doesn't block
                            subprocess.Popen(['sudo', 'reboot'],
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                            print("[WS] System reboot command issued")
                        except Exception as ex:
                            print(f"[WS ERROR] System reboot command failed: {ex}")

                    elif payload.get('command') == 'server_info':
                        # Handle server owner info from server
                        print("[WS] Received server_info command from remote server")
                        try:
                            owner_email = payload.get('owner_email')
                            owner_name = payload.get('owner_name')

                            print(f"[WS] Server owner: {owner_email}")

                            # Update local settings with owner info
                            settings = load_settings()
                            settings['server_owner_email'] = owner_email
                            settings['server_owner_name'] = owner_name
                            save_settings(settings)

                            print(f"[WS] Server owner info saved to local settings")

                        except Exception as ex:
                            print(f"[WS ERROR] Failed to save server owner info: {ex}")

                    elif payload.get('command') == 'assign_plant':
                        # Handle plant assignment from server
                        print("[WS] Received assign_plant command from remote server")
                        try:
                            plant_id = payload.get('plant_id')
                            plant_name = payload.get('plant_name')
                            phase = payload.get('phase')
                            system_id = payload.get('system_id')

                            print(f"[WS] Assigning plant: {plant_name} (ID: {plant_id}, Phase: {phase})")

                            # Update local settings with plant info
                            settings = load_settings()
                            settings['plant_info'] = {
                                'plant_id': plant_id,
                                'name': plant_name,
                                'start_date': datetime.datetime.now().strftime('%Y-%m-%d'),
                                'system_id': system_id,
                                'phase': phase
                            }
                            save_settings(settings)

                            print(f"[WS] Plant assignment saved to local settings")

                            # Emit status update to show new plant assignment
                            payload_data = emit_status_update(force_emit=True)
                            if payload_data:
                                send_queue.put({'type': 'status_update', 'data': payload_data})

                        except Exception as ex:
                            print(f"[WS ERROR] Plant assignment failed: {ex}")

                    elif payload.get('command') == 'unassign_plant':
                        # Handle plant unassignment from server
                        print("[WS] Received unassign_plant command from remote server")
                        try:
                            plant_id = payload.get('plant_id')
                            print(f"[WS] Unassigning plant ID: {plant_id}")

                            # Clear plant info from local settings
                            settings = load_settings()
                            if 'plant_info' in settings:
                                del settings['plant_info']
                            save_settings(settings)

                            print(f"[WS] Plant unassigned from local settings")

                            # Emit status update to show plant removed
                            payload_data = emit_status_update(force_emit=True)
                            if payload_data:
                                send_queue.put({'type': 'status_update', 'data': payload_data})

                        except Exception as ex:
                            print(f"[WS ERROR] Plant unassignment failed: {ex}")

                    elif payload.get('type') == 'request_refresh':
                        print("[WS] Handling request_refresh")
                        payload_data = emit_status_update(force_emit=True)
                        if payload_data:
                            send_queue.put({'type': 'status_update', 'data': payload_data})
                            print("[WS] Queued forced status_update for remote send")
                            # Force immediate send to avoid delay
                            if not send_queue.empty():
                                data = send_queue.get()
                                print(f"[WS Immediate] Sending forced update: {json.dumps(data)}")
                                await ws.send(json.dumps(data))
                
                except asyncio.TimeoutError:
                    pass
                except websockets.exceptions.ConnectionClosedError as e:
                    print(f"[WS] Server closed connection (code {e.code}): {e.reason or 'No reason provided'}")
                    break
                except websockets.exceptions.ConnectionClosed as e:
                    print(f"[WS] Connection closed (code {e.code}): {e.reason or 'No reason provided'}")
                    break
                except Exception as e:
                    print(f"WS inner error: {e}")
                    import traceback
                    traceback.print_exc()
                    break
    except websockets.exceptions.InvalidStatusCode as e:
        print(f"[WS] Server rejected connection: HTTP {e.status_code}")
    except websockets.exceptions.WebSocketException as e:
        print(f"[WS] WebSocket error: {e}")
    except Exception as e:
        print(f"[WS] Connection error: {e}")

    ws_connected = False

    # Check if we should retry or exit
    if ws_stop_event.is_set():
        print("[WS] Stop event is set, not retrying connection")
        return

    # Check if server communication is still enabled
    settings = load_settings()
    if not settings.get('server_enabled', False):
        print("[WS] Server communication disabled, not retrying connection")
        return

    # Only retry if still enabled and not stopped
    print("WS disconnected; retrying in 10s...")
    await asyncio.sleep(10)

    # Double-check before retry
    if not ws_stop_event.is_set():
        await ws_client()  # Retry
    else:
        print("[WS] Stop event detected during retry wait, exiting")

########################################################################
# 1) Create the global SocketIO instance
########################################################################
socketio = SocketIO(
    async_mode="eventlet",
    cors_allowed_origins="*"
)

def log_with_timestamp(msg):
    if is_debug_enabled("websocket"):
        print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)

def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip

########################################################################
# 2) Create the Flask app and init SocketIO
########################################################################
app = Flask(__name__)
CORS(app)
socketio.init_app(app, async_mode="eventlet", cors_allowed_origins="*")

# Let status_namespace.py have our main SocketIO reference
set_socketio_instance(socketio)

# Now register the /status namespace
socketio.on_namespace(StatusNamespace('/status'))

########################################################################
# 3) Background tasks
########################################################################
def broadcast_ph_readings():
    log_with_timestamp("Inside function for broadcasting pH readings")
    last_emitted_value = None
    while True:
        try:
            ph_value = get_latest_ph_reading()
            if ph_value is not None:
                ph_value = round(ph_value, 2)
                # During calibration the user is actively watching the probe
                # stabilise in a buffer solution — emit every reading so the
                # calibration log shows live activity. Outside calibration the
                # change-dedupe keeps traffic quiet.
                in_cal = get_ph_calibration_mode()
                if ph_value != last_emitted_value or in_cal:
                    last_emitted_value = ph_value
                    socketio.emit('ph_update', {'ph': ph_value})
                    log_with_timestamp(f"[Broadcast] Emitting pH update: {ph_value}")
                    # Added: Forward to remote server if connected
                    if ws_connected:
                        send_queue.put({'type': 'ph_update', 'ph': ph_value})
                    # Added: Trigger full status update to mirror index.html's usage (via "status_update")
                    #emit_status_update()
            eventlet.sleep(0.5)  # Reduced for faster updates
        except Exception as e:
            log_with_timestamp(f"[Broadcast] Error broadcasting pH value: {e}")

def broadcast_ec_readings():
    log_with_timestamp("Inside function for broadcasting EC readings")
    last_emitted_value = None
    while True:
        try:
            ec_value = get_latest_ec_reading()
            if ec_value is not None:
                ec_value = round(ec_value, 2)
                # Only emit if value changed by at least 0.01 (same threshold as ec_service.py)
                if last_emitted_value is None or abs(ec_value - last_emitted_value) >= 0.01:
                    last_emitted_value = ec_value
                    socketio.emit('ec_update', {'ec': ec_value})
                    log_with_timestamp(f"[Broadcast] Emitting EC update: {ec_value}")
                    # Forward to remote server if connected
                    if ws_connected:
                        send_queue.put({'type': 'ec_update', 'ec': ec_value})
                    # Trigger full status update to mirror index.html's usage (via "status_update")
                    #emit_status_update()
            eventlet.sleep(0.5)  # Match pH update rate
        except Exception as e:
            log_with_timestamp(f"[Broadcast] Error broadcasting EC value: {e}")

def broadcast_status():
    """ 
    Periodically emit status updates.
    For local clients: sends full status if changed.
    For remote server: sends granular updates only for what changed.
    """
    from status_namespace import emit_status_update, get_status_payload
    log_with_timestamp("Inside function for broadcasting status updates")
    while True:
        try:
            # Emit to local WebSocket clients (will only emit if changed)
            payload = emit_status_update()
            
            # For remote server: send granular updates
            if ws_connected:
                # Get current full status
                current_status = get_status_payload()
                if current_status:
                    # Check what changed and send granular updates
                    changes = change_tracker.get_all_changes(current_status)
                    for change in changes:
                        send_queue.put(change)
                        log_with_timestamp(f"[broadcast_status] Queued granular update: {change.get('type')}")
            
            eventlet.sleep(0.5)  # Check for updates frequently
        except Exception as e:
            log_with_timestamp(f"[broadcast_status] Error: {e}")
            eventlet.sleep(0.5)

def auto_dose_loop():
    """
    Auto-dosing loop that respects the dosing interval timer.
    Checks every 5 minutes to see if it's time to dose based on last_dose_time.
    """
    while True:
        settings = load_settings()
        dosing_interval_hours = settings.get("dosing_interval", 1.0)

        # Dosing guards: note feedings, and clear a lockout when auto dosing is turned back on
        dosing_guard.tick(settings)

        if settings.get("auto_dosing_enabled", False):
            # Check if enough time has passed since last dose (manual or auto)
            last_dose_time = auto_dose_state.get("last_dose_time")

            if last_dose_time is None:
                # No previous dose recorded, perform dose now
                print("[AutoDoseLoop] No previous dose recorded; performing auto dose.")
                if is_debug_enabled("auto_dosing"):
                    print("[DEBUG AutoDose] auto_dose_loop - No previous dose, calling perform_auto_dose()...")

                direction, dose_ml = perform_auto_dose(settings)
                if direction != "none":
                    # Update state with the dose we just performed
                    if is_debug_enabled("auto_dosing"):
                        print(f"[DEBUG AutoDose] auto_dose_loop - Dose performed: {direction}, {dose_ml}ml")
                        print(f"[DEBUG AutoDose] Calling reset_auto_dose_timer({direction}, {dose_ml})...")
                    reset_auto_dose_timer(direction, dose_ml)
                else:
                    # No dose needed, but still initialize the timer so we wait for the interval
                    if is_debug_enabled("auto_dosing"):
                        print("[DEBUG AutoDose] auto_dose_loop - No dose needed, but initializing timer for interval")
                    reset_auto_dose_timer(None, 0.0)
            else:
                # Calculate time elapsed since last dose
                time_elapsed = datetime.now() - last_dose_time
                elapsed_hours = time_elapsed.total_seconds() / 3600

                if elapsed_hours >= dosing_interval_hours:
                    # Enough time has passed, perform auto dose
                    print(f"[AutoDoseLoop] {elapsed_hours:.2f} hours elapsed since last dose; performing auto dose.")
                    if is_debug_enabled("auto_dosing"):
                        print(f"[DEBUG AutoDose] auto_dose_loop - Time elapsed: {elapsed_hours:.2f}h >= {dosing_interval_hours}h")
                        print("[DEBUG AutoDose] Calling perform_auto_dose()...")

                    direction, dose_ml = perform_auto_dose(settings)
                    if direction != "none":
                        # Update state with the dose we just performed
                        if is_debug_enabled("auto_dosing"):
                            print(f"[DEBUG AutoDose] auto_dose_loop - Dose performed: {direction}, {dose_ml}ml")
                            print(f"[DEBUG AutoDose] Calling reset_auto_dose_timer({direction}, {dose_ml})...")
                        reset_auto_dose_timer(direction, dose_ml)
                    else:
                        # No dose needed, but still reset the timer so we wait another interval
                        if is_debug_enabled("auto_dosing"):
                            print("[DEBUG AutoDose] auto_dose_loop - No dose needed, but resetting timer for next interval")
                        reset_auto_dose_timer(None, 0.0)
                else:
                    # Not enough time has passed yet
                    time_remaining = dosing_interval_hours - elapsed_hours
                    print(f"[AutoDoseLoop] Only {elapsed_hours:.2f} hours elapsed; waiting {time_remaining:.2f} more hours.")

        # Sleep for a fraction of the dosing interval to check frequently enough
        # Use minimum of: half the interval or 60 seconds (don't check more than once per minute)
        dosing_interval_seconds = dosing_interval_hours * 3600
        sleep_time = min(max(dosing_interval_seconds / 2, 5), 60)  # Between 5 and 60 seconds

        if is_debug_enabled("auto_dosing"):
            print(f"[DEBUG AutoDose] auto_dose_loop sleeping for {sleep_time:.1f} seconds (interval: {dosing_interval_seconds:.1f}s)")

        eventlet.sleep(sleep_time)

def start_threads():
    settings = load_settings()
    # Broadcast latest pH to websockets
    log_with_timestamp("Spawning broadcast_ph_readings…")
    eventlet.spawn(broadcast_ph_readings)

    # Broadcast latest EC to websockets (new)
    log_with_timestamp("Spawning broadcast_ec_readings…")
    eventlet.spawn(broadcast_ec_readings)

    # Serial reader from services.ph_service import serial_reader
    log_with_timestamp("Spawning pH serial reader…")
    eventlet.spawn(serial_reader)

    # Status broadcaster
    log_with_timestamp("Spawning status broadcaster…")
    eventlet.spawn(broadcast_status)

    # Hardware error checker
    log_with_timestamp("Spawning hardware error checker…")
    eventlet.spawn(check_for_hardware_errors)

    # Auto-dosing loop
    log_with_timestamp("Spawning auto-dosing loop…")
    eventlet.spawn(auto_dose_loop)

    # Power control loop
    from services.power_control_service import power_control_main_loop
    log_with_timestamp("Spawning power control loop…")
    eventlet.spawn(power_control_main_loop)

    # Water level monitoring
    from services.water_level_service import monitor_water_level_sensors
    log_with_timestamp("Spawning water level sensor monitor…")
    eventlet.spawn(monitor_water_level_sensors)

    # Valve relay polling
    from services.valve_relay_service import init_valve_thread
    log_with_timestamp("Initializing valve relay service…")
    init_valve_thread()

    # EC serial reader
    from services.ec_service import ec_serial_reader
    log_with_timestamp("Spawning EC serial reader…")
    eventlet.spawn(ec_serial_reader)

    # Added: Start remote WS client if configured
    start_ws_client()
    

########################################################################
# Register Blueprints
########################################################################
app.register_blueprint(ph_blueprint, url_prefix='/api/ph')
app.register_blueprint(relay_blueprint, url_prefix='/api/relay')
app.register_blueprint(settings_blueprint, url_prefix='/api/settings')
app.register_blueprint(log_blueprint, url_prefix='/api/logs')
app.register_blueprint(dosing_blueprint, url_prefix="/api/dosage")
app.register_blueprint(update_code_blueprint, url_prefix='/api/system')
app.register_blueprint(debug_blueprint, url_prefix='/debug')
app.register_blueprint(notifications_blueprint, url_prefix='/api/notifications')
app.register_blueprint(valve_relay_blueprint, url_prefix='/api/valve_relay')
app.register_blueprint(plant_info_blueprint, url_prefix='/api/plant_info')  # New blueprint

########################################################################
# Routes
########################################################################
@app.route('/')
def index():
    pi_ip = get_local_ip()
    return render_template('index.html', pi_ip=pi_ip, device_id=device_id)  # Added device_id

@app.route('/settings')
def settings_page():
    pi_ip = get_local_ip()
    return render_template('settings.html', pi_ip=pi_ip, device_id=device_id)

@app.route('/calibration')
def calibration():
    return render_template('calibration.html')

@app.route('/configuration')
def configuration():
    return render_template('configuration.html')

@app.route('/valves')
def valves_page():
    return render_template('valves.html')

@app.route('/changelog')
def show_changelog():
    changelog_path = os.path.join(os.path.dirname(__file__), 'CHANGELOG.md')  # Adjust path if needed
    if os.path.exists(changelog_path):
        with open(changelog_path, 'r') as f:
            md_content = f.read()
        html_content = markdown.markdown(md_content, extensions=['fenced_code', 'tables'])  # Add extensions for better formatting
    else:
        html_content = "<p>No changelog available.</p>"
    return render_template('changelog.html', changelog_html=html_content)

@socketio.on('connect')
def handle_connect():
    """ Basic connect handler for the default namespace. """
    log_with_timestamp("Client connected (default namespace)")
    ph_value = get_latest_ph_reading()
    if ph_value is not None:
        socketio.emit('ph_update', {'ph': ph_value})

@app.route('/api/ph/latest', methods=['GET'])
def get_ph_latest():
    ph_value = get_latest_ph_reading()
    if ph_value is not None:
        return jsonify({"status": "success", "ph": ph_value}), 200
    else:
        return jsonify({"status": "failure", "message": "No pH reading available."}), 404

@app.route('/dosage', methods=['GET'])
def dosage_page():
    from services.dosage_service import get_dosage_info
    dosage_data = get_dosage_info()

    if is_debug_enabled("auto_dosing"):
        print(f"[DEBUG AutoDose] Dosage page requested. Current auto_dose_state:")
        print(f"  - last_dose_time: {auto_dose_state.get('last_dose_time')}")
        print(f"  - last_dose_type: {auto_dose_state.get('last_dose_type')}")
        print(f"  - last_dose_amount: {auto_dose_state.get('last_dose_amount')}")
        print(f"  - next_dose_time: {auto_dose_state.get('next_dose_time')}")

    if auto_dose_state.get("last_dose_time"):
        dosage_data["last_dose_time"] = auto_dose_state["last_dose_time"].strftime("%Y-%m-%d %H:%M:%S")
    else:
        dosage_data["last_dose_time"] = "Never"
    dosage_data["last_dose_type"] = auto_dose_state.get("last_dose_type") or "N/A"
    dosage_data["last_dose_amount"] = auto_dose_state.get("last_dose_amount")

    if auto_dose_state.get("next_dose_time"):
        dosage_data["next_dose_time"] = auto_dose_state["next_dose_time"].strftime("%Y-%m-%d %H:%M:%S")
    else:
        dosage_data["next_dose_time"] = "Not Scheduled"

    if is_debug_enabled("auto_dosing"):
        print(f"[DEBUG AutoDose] Dosage data being sent to template:")
        print(f"  - last_dose_time: {dosage_data['last_dose_time']}")
        print(f"  - last_dose_type: {dosage_data['last_dose_type']}")
        print(f"  - last_dose_amount: {dosage_data['last_dose_amount']}")
        print(f"  - next_dose_time: {dosage_data['next_dose_time']}")

    return render_template('dosage.html', dosage_data=dosage_data)

@app.route('/api/dosage/manual', methods=['POST'])
def api_manual_dosage():
    from services.dosage_service import manual_dispense
    data = request.get_json()
    dispense_type = data.get('type', 'none')
    amount = data.get('amount', 0.0)

    if is_debug_enabled("auto_dosing"):
        print(f"[DEBUG AutoDose] Manual dispense endpoint (app.py) called:")
        print(f"  - type: {dispense_type}, amount: {amount}")

    manual_dispense(dispense_type, amount)

    if is_debug_enabled("auto_dosing"):
        print(f"[DEBUG AutoDose] Calling reset_auto_dose_timer({dispense_type}, {amount})...")

    reset_auto_dose_timer(dispense_type, amount)
    return jsonify({"status": "success", "message": f"Dispensed {amount} ml of pH {dispense_type}."})

@app.route("/api/device/timezones", methods=["GET"])
def device_timezones():
    try:
        output = subprocess.check_output(["timedatectl", "list-timezones"]).decode().splitlines()
        all_timezones = sorted(output)
        return jsonify({"status": "success", "timezones": all_timezones}), 200
    except Exception as e:
        return jsonify({"status": "failure", "message": str(e)}), 500

@app.route('/notifications')
def notifications_page():
    return render_template('notifications.html')

@app.route('/logs')
def logs_page():
    return render_template('logs.html')

@app.route('/plant_info')
def plant_info_page():
    return render_template('plant_info.html')

# Initialization logic (moved from post_fork for consistency)
print("[WSGI] Initializing. Starting threads and registering mDNS...")
try:
    start_threads()
    print("[WSGI] Background threads started successfully.")
    s = load_settings()
    system_name = s.get("system_name", "Garden")
    # 1) Register the system_name-pc mDNS (hostname-based)
    # register_mdns_pc_hostname(system_name, service_port=8000)
    # 2) Also register the pure system name
    #from mdsn import register_mdns_pure_system_name
    #register_mdns_pure_system_name(system_name, service_port=8000)
    #print(f"[WSGI] Completed mDNS registration for '{system_name}'.")
except Exception as e:
    print(f"[WSGI] Error in top-level startup code: {e}")

########################################################################
# MAIN
########################################################################
if __name__ == "__main__":
    # Added: Load config early
    load_config()
    log_with_timestamp("[WSGI] Running in local development mode...")

    # Check if we should use HTTPS
    settings = load_settings()
    use_https = settings.get("use_https", False)

    if use_https:
        import ssl
        import os

        # Path to SSL certificates
        cert_dir = os.path.join(os.getcwd(), "certs")
        cert_file = os.path.join(cert_dir, "cert.pem")
        key_file = os.path.join(cert_dir, "key.pem")

        # Check if certificates exist
        if os.path.exists(cert_file) and os.path.exists(key_file):
            log_with_timestamp(f"[HTTPS] Using SSL certificates from {cert_dir}")
            ssl_context = (cert_file, key_file)
            socketio.run(app, host="0.0.0.0", port=8000, debug=False, ssl_context=ssl_context)
        else:
            log_with_timestamp(f"[HTTPS] SSL certificates not found at {cert_dir}")
            log_with_timestamp("[HTTPS] To generate self-signed certificates, run:")
            log_with_timestamp(f"  mkdir -p {cert_dir}")
            log_with_timestamp(f"  openssl req -x509 -newkey rsa:4096 -nodes -out {cert_file} -keyout {key_file} -days 365")
            log_with_timestamp("[HTTPS] Falling back to HTTP...")
            socketio.run(app, host="0.0.0.0", port=8000, debug=False)
    else:
        log_with_timestamp("[HTTP] Running on HTTP (set 'use_https': true in settings to enable HTTPS)")
        socketio.run(app, host="0.0.0.0", port=8000, debug=False)