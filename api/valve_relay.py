from flask import Blueprint, request, jsonify
from services.valve_relay_service import (
    turn_on_valve, turn_off_valve, get_valve_status, get_relay_health
)
from utils.settings_utils import load_settings, save_settings
# NEW: Import emit_status_update
from status_namespace import emit_status_update
from datetime import datetime  # Added for timestamp
from services.water_level_service import get_water_level_status

valve_relay_blueprint = Blueprint('valve_relay', __name__)

# -------------------------
# Safety Check Helpers
# -------------------------
def check_fill_valve_safety(valve_id, valve_name):
    """
    Checks if it's safe to turn on a fill valve.
    Returns (is_safe, error_message)
    """
    settings = load_settings()

    # Determine if this valve is a fill valve
    is_fill_valve = False
    fill_valve_id_str = settings.get("fill_valve")
    fill_valve_label = settings.get("fill_valve_label")

    if fill_valve_id_str and int(fill_valve_id_str) == valve_id:
        is_fill_valve = True
    elif fill_valve_label and valve_name and fill_valve_label.lower() == valve_name.lower():
        is_fill_valve = True

    if not is_fill_valve:
        return (True, None)  # Not a fill valve, skip check

    # Check if full sensor is triggered
    water_status = get_water_level_status()
    fill_sensor_key = settings.get("fill_sensor", "sensor1")

    if fill_sensor_key in water_status:
        if water_status[fill_sensor_key]["triggered"]:
            return (False, f"Cannot turn on fill valve: full sensor ({water_status[fill_sensor_key]['label']}) is triggered")

    return (True, None)

def check_drain_valve_safety(valve_id, valve_name):
    """
    Checks if it's safe to turn on a drain valve.
    Returns (is_safe, error_message)
    """
    settings = load_settings()

    # Determine if this valve is a drain valve
    is_drain_valve = False
    drain_valve_id_str = settings.get("drain_valve")
    drain_valve_label = settings.get("drain_valve_label")

    if drain_valve_id_str and int(drain_valve_id_str) == valve_id:
        is_drain_valve = True
    elif drain_valve_label and valve_name and drain_valve_label.lower() == valve_name.lower():
        is_drain_valve = True

    if not is_drain_valve:
        return (True, None)  # Not a drain valve, skip check

    # Check if empty sensor is NOT triggered (meaning there's still water)
    water_status = get_water_level_status()
    drain_sensor_key = settings.get("drain_sensor", "sensor3")

    if drain_sensor_key in water_status:
        if not water_status[drain_sensor_key]["triggered"]:
            return (False, f"Cannot turn on drain valve: empty sensor ({water_status[drain_sensor_key]['label']}) indicates water is still present")

    return (True, None)

# -------------------------
# Numeric ID-based control
# -------------------------
@valve_relay_blueprint.route('/<int:valve_id>/on', methods=['POST'])
def valve_on(valve_id):
    try:
        # Safety check for fill valve
        is_safe, error_msg = check_fill_valve_safety(valve_id, None)
        if not is_safe:
            return jsonify({"status": "failure", "error": error_msg}), 400

        # Safety check for drain valve
        is_safe, error_msg = check_drain_valve_safety(valve_id, None)
        if not is_safe:
            return jsonify({"status": "failure", "error": error_msg}), 400

        turn_on_valve(valve_id)
        # Emit status_update so clients see changes immediately
        emit_status_update(force_emit=True)
        return jsonify({
            "status": "success",
            "valve_id": valve_id,
            "action": "on",
            "received_at": datetime.now().isoformat()
        })
    except Exception as e:
        return jsonify({"status": "failure", "error": str(e)}), 500

@valve_relay_blueprint.route('/<int:valve_id>/off', methods=['POST'])
def valve_off(valve_id):
    try:
        turn_off_valve(valve_id)
        emit_status_update(force_emit=True)
        return jsonify({
            "status": "success",
            "valve_id": valve_id,
            "action": "off",
            "received_at": datetime.now().isoformat()
        })
    except Exception as e:
        return jsonify({"status": "failure", "error": str(e)}), 500

@valve_relay_blueprint.route('/<int:valve_id>/status', methods=['GET'])
def valve_status(valve_id):
    try:
        status = get_valve_status(valve_id)
        return jsonify({"status": "success", "valve_id": valve_id, "valve_status": status})
    except Exception as e:
        return jsonify({"status": "failure", "error": str(e)}), 500

@valve_relay_blueprint.route('/<int:valve_id>/toggle', methods=['POST'])
def valve_toggle(valve_id):
    try:
        status = get_valve_status(valve_id)
        if status == "on":
            turn_off_valve(valve_id)
            action = "off"
        else:
            # Safety checks before turning on
            is_safe, error_msg = check_fill_valve_safety(valve_id, None)
            if not is_safe:
                return jsonify({"status": "failure", "error": error_msg}), 400

            is_safe, error_msg = check_drain_valve_safety(valve_id, None)
            if not is_safe:
                return jsonify({"status": "failure", "error": error_msg}), 400

            turn_on_valve(valve_id)
            action = "on"
        emit_status_update(force_emit=True)
        return jsonify({"status": "success", "valve_id": valve_id, "action": action})
    except Exception as e:
        return jsonify({"status": "failure", "error": str(e)}), 500

# -------------------------
# Name-based control
# -------------------------
@valve_relay_blueprint.route('/<string:valve_name>/on', methods=['POST'])
def valve_on_by_name(valve_name):
    """
    1) Try to handle valve locally by name.
    2) If not found, pass through to remote water_valve_ip if assigned.
    """
    from services.valve_relay_service import turn_on_valve
    import requests
    settings = load_settings()

    # Attempt local
    local_id = get_valve_id_by_name(valve_name)
    if local_id is not None:
        try:
            # Safety checks before turning on
            is_safe, error_msg = check_fill_valve_safety(local_id, valve_name)
            if not is_safe:
                return jsonify({"status": "failure", "error": error_msg}), 400

            is_safe, error_msg = check_drain_valve_safety(local_id, valve_name)
            if not is_safe:
                return jsonify({"status": "failure", "error": error_msg}), 400

            turn_on_valve(local_id)
            emit_status_update(force_emit=True)
            return jsonify({
                "status": "success",
                "valve_name": valve_name,
                "action": "on",
                "received_at": datetime.now().isoformat()
            })
        except Exception as e:
            return jsonify({"status": "failure", "error": str(e)}), 500

    # No local match => forward to remote
    remote_ip = settings.get("water_valve_ip")
    if not remote_ip:
        return jsonify({
            "status": "failure",
            "error": f"No local valve named '{valve_name}' and no water_valve_ip configured."
        }), 404

    forward_url = f"http://{remote_ip}:8000/api/valve_relay/{valve_name}/on"
    try:
        resp = requests.post(forward_url)
    except Exception as e:
        return jsonify({"status":"failure","error":f"Remote request failed: {str(e)}"}), 500

    # If we got a response, attempt to parse JSON
    try:
        data = resp.json()
    except Exception:
        return jsonify({
            "status":"failure",
            "error": f"Remote system returned non-JSON response (HTTP {resp.status_code})"
        }), 500

    # Evaluate the remote’s response
    if resp.status_code == 200 and data.get("status") == "success":
        emit_status_update(force_emit=True)
        return jsonify(data), 200
    else:
        # forward remote error or fallback
        return jsonify({
            "status": "failure",
            "error": data.get("error", f"Remote call failed with status {resp.status_code}")
        }), resp.status_code

@valve_relay_blueprint.route('/rename', methods=['POST'])
def rename_valve():
    data = request.get_json() or {}
    old_label = data.get("old_label")
    new_label = data.get("new_label")
    if not old_label or not new_label:
        return jsonify({"status": "failure", "error": "Missing old_label or new_label"}), 400

    # Find numeric ID by old_label
    valve_id = get_valve_id_by_name(old_label)
    if valve_id is None:
        return jsonify({"status": "failure", "error": f"No valve found with name {old_label}"}), 404

    # Save new label in settings
    settings = load_settings()
    if "valve_labels" not in settings:
        settings["valve_labels"] = {}
    settings["valve_labels"][str(valve_id)] = new_label
    save_settings(settings)

    emit_status_update(force_emit=True)  # Force update after rename
    return jsonify({"status": "success"})

@valve_relay_blueprint.route('/<string:valve_name>/off', methods=['POST'])
def valve_off_by_name(valve_name):
    """
    1) Try to handle valve locally by name.
    2) If not found, pass through to remote water_valve_ip if assigned.
    """
    from services.valve_relay_service import turn_off_valve
    import requests
    settings = load_settings()

    # Attempt local
    local_id = get_valve_id_by_name(valve_name)
    if local_id is not None:
        try:
            turn_off_valve(local_id)
            emit_status_update(force_emit=True)
            return jsonify({
                "status": "success",
                "valve_name": valve_name,
                "action": "off",
                "received_at": datetime.now().isoformat()
            })
        except Exception as e:
            return jsonify({"status": "failure", "error": str(e)}), 500

    # No local match => forward to remote
    remote_ip = settings.get("water_valve_ip")
    if not remote_ip:
        return jsonify({
            "status": "failure",
            "error": f"No local valve named '{valve_name}' and no water_valve_ip configured."
        }), 404

    forward_url = f"http://{remote_ip}:8000/api/valve_relay/{valve_name}/off"
    try:
        resp = requests.post(forward_url)
    except Exception as e:
        return jsonify({"status":"failure","error":f"Remote request failed: {str(e)}"}), 500

    # Attempt to parse JSON
    try:
        data = resp.json()
    except Exception:
        return jsonify({
            "status":"failure",
            "error": f"Remote system returned non-JSON response (HTTP {resp.status_code})"
        }), 500

    # Evaluate the remote’s response
    if resp.status_code == 200 and data.get("status") == "success":
        emit_status_update(force_emit=True)
        return jsonify(data), 200
    else:
        return jsonify({
            "status": "failure",
            "error": data.get("error", f"Remote call failed with status {resp.status_code}")
        }), resp.status_code

@valve_relay_blueprint.route('/<string:valve_name>/status', methods=['GET'])
def valve_status_by_name(valve_name):
    try:
        valve_id = get_valve_id_by_name(valve_name)
        if valve_id is None:
            return jsonify({"status": "failure", "error": f"No valve found with name '{valve_name}'"}), 404
        status = get_valve_status(valve_id)
        return jsonify({"status": "success", "valve_name": valve_name, "valve_status": status})
    except Exception as e:
        return jsonify({"status": "failure", "error": str(e)}), 500

@valve_relay_blueprint.route('/<string:valve_name>/toggle', methods=['POST'])
def valve_toggle_by_name(valve_name):
    """
    1) Try to handle valve locally by name.
    2) If not found, pass through to remote water_valve_ip if assigned.
    """
    from services.valve_relay_service import turn_on_valve, turn_off_valve, get_valve_status
    import requests
    settings = load_settings()

    # Attempt local
    local_id = get_valve_id_by_name(valve_name)
    if local_id is not None:
        try:
            status = get_valve_status(local_id)
            if status == "on":
                turn_off_valve(local_id)
                action = "off"
            else:
                # Safety checks before turning on
                is_safe, error_msg = check_fill_valve_safety(local_id, valve_name)
                if not is_safe:
                    return jsonify({"status": "failure", "error": error_msg}), 400

                is_safe, error_msg = check_drain_valve_safety(local_id, valve_name)
                if not is_safe:
                    return jsonify({"status": "failure", "error": error_msg}), 400

                turn_on_valve(local_id)
                action = "on"
            emit_status_update(force_emit=True)
            return jsonify({"status": "success", "valve_name": valve_name, "action": action})
        except Exception as e:
            return jsonify({"status": "failure", "error": str(e)}), 500

    # No local match => forward to remote
    remote_ip = settings.get("water_valve_ip")
    if not remote_ip:
        return jsonify({
            "status": "failure",
            "error": f"No local valve named '{valve_name}' and no water_valve_ip configured."
        }), 404

    forward_url = f"http://{remote_ip}:8000/api/valve_relay/{valve_name}/toggle"
    try:
        resp = requests.post(forward_url)
    except Exception as e:
        return jsonify({"status":"failure","error":f"Remote request failed: {str(e)}"}), 500

    # Attempt to parse JSON
    try:
        data = resp.json()
    except Exception:
        return jsonify({
            "status":"failure",
            "error": f"Remote system returned non-JSON response (HTTP {resp.status_code})"
        }), 500

    # Evaluate the remote’s response
    if resp.status_code == 200 and data.get("status") == "success":
        emit_status_update(force_emit=True)
        return jsonify(data), 200
    else:
        return jsonify({
            "status": "failure",
            "error": data.get("error", f"Remote call failed with status {resp.status_code}")
        }), resp.status_code

#@valve_relay_blueprint.route('/list_names', methods=['GET'])
#def list_names():
#    """
#    Return just a list of all valves' labels.
#    Example: ["Fill", "Drain", "Left Corner", ...]
#    """
    # Suppose you read from settings or from valve_status
    # If you want the IDs plus labels, you might do:
    # return ["Valve #1", "Valve #2", ...]
    # or a dictionary. Up to you.
#    vals = []
#    for v_id, state in valve_status.items():
#        label = get_label_from_settings(v_id)  # or however you store them
#        vals.append(label or f"Valve {v_id}")
#    return jsonify(vals)


# -------------------------
# Label Management & Status
# -------------------------
@valve_relay_blueprint.route('/all_status', methods=['GET'])
def all_valve_status():
    """
    Returns a dictionary of all valves (1..8) with label + status.
    Example:
      {
        "status": "success",
        "valves": {
          "1": {"label": "Fill Valve", "status": "on"},
          "2": {"label": "Drain Valve", "status": "off"},
          ...
          "8": {"label": "", "status": "off"}
        }
      }
    """
    settings = load_settings()
    valve_labels = settings.get("valve_labels", {})  # e.g. {"1":"Fill","2":"Drain"}
    result = {}

    # Always include valves 1..8
    for i in range(1, 9):
        valve_id_str = str(i)
        label = valve_labels.get(valve_id_str, "")
        status = get_valve_status(i)   # e.g. "on" or "off"
        result[valve_id_str] = {"label": label, "status": status}

    return jsonify({"status": "success", "valves": result, "relay_health": get_relay_health()})


@valve_relay_blueprint.route('/label/<int:valve_id>', methods=['POST'])
def set_valve_label(valve_id):
    """
    Assigns a custom name/label to the given valve ID.
    JSON payload: {"label": "Fill Valve"}
    """
    data = request.get_json() or {}
    new_label = data.get("label")
    if not new_label:
        return jsonify({"status": "failure", "error": "No label provided"}), 400

    try:
        settings = load_settings()
        if "valve_labels" not in settings:
            settings["valve_labels"] = {}
        # Store as a string
        settings["valve_labels"][str(valve_id)] = new_label
        save_settings(settings)
        emit_status_update(force_emit=True)  # Force update after rename
        return jsonify({"status": "success", "valve_id": valve_id, "label": new_label})
    except Exception as e:
        return jsonify({"status": "failure", "error": str(e)}), 500

# -------------------------
# New API: List Valve Names
# -------------------------
@valve_relay_blueprint.route('/list_names', methods=['GET'])
def list_valve_names():
    """
    Returns a list of all valve names/labels.
    Example:
      {
        "status": "success",
        "valve_names": ["Fill Valve", "Drain Valve", ...]
      }
    """
    settings = load_settings()
    valve_labels = settings.get("valve_labels", {})  # e.g. {"1": "Fill", "2": "Drain"}
    valve_names = list(valve_labels.values())  # Extract the names/labels

    return jsonify({"status": "success", "valve_names": valve_names})

# -------------------------
# Helpers
# -------------------------
def get_valve_id_by_name(valve_name):
    """
    If the label is found in local settings["valve_labels"], return numeric ID.
    Otherwise return None.
    """
    settings = load_settings()
    labels = settings.get("valve_labels", {})
    for valve_id_str, label in labels.items():
        if label.lower() == valve_name.lower():
            return int(valve_id_str)
    return None