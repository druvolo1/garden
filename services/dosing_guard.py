# File: services/dosing_guard.py
"""
Safety guards for auto-dosing.

Four guards, all checked from perform_auto_dose() before a pump runs:

  1. Ineffective-dose lockout - N consecutive doses that did not move pH the
     way they should have.
  2. Rolling volume cap       - total ml per direction per 24 h.
  3. Reading plausibility     - pH outside sane bounds, or a jump the doses
     given cannot explain, is treated as a sensor/hardware fault.
  4. Direction reversal       - no dose in the opposite direction within N
     hours of the last dose (temporary block, not a lockout). It is shown on
     the dashboard as a pause and lifts by itself.

A lockout turns auto_dosing_enabled OFF in settings, sends a notification and
is shown on the dashboard and dosage page. It stays in force until someone
presses the resume button there (reset_lockout). Flipping the auto dosing
switch back on does NOT clear it - the switch is turned off again.

Manual doses are never blocked, but they are recorded so the cap and the
reversal guard see them.

State is kept in data/dosing_guard.json so it survives a service restart.
"""

import json
import os
from datetime import datetime, timedelta

from utils.settings_utils import load_settings, save_settings

STATE_FILE = os.path.join(os.path.dirname(__file__), '..', 'data', 'dosing_guard.json')

DEFAULTS = {
    "guard_ineffective_doses": 3,        # consecutive ineffective doses before lockout
    "guard_min_response_fraction": 0.2,  # dose must achieve this fraction of its expected pH change
    "guard_max_ml_per_24h": 15,          # per direction, rolling 24 h
    "guard_ph_min": 4.0,                 # readings outside min/max are not believed
    "guard_ph_max": 8.5,
    "guard_max_ph_jump": 1.0,            # max unexplained pH change between auto-dose checks
    "guard_reversal_hours": 24,          # no opposite-direction dose within this many hours
}

HISTORY_HOURS = 48            # how long dose records are kept
MIN_EVALUATION_MINUTES = 30   # don't judge a dose's effect sooner than this
REFERENCE_MAX_AGE_HOURS = 24  # an older reference reading is not used for the jump check

# Plain-language text shown in the UI for each lockout reason: (title, what to do)
REASON_HELP = {
    "ineffective_doses": (
        "pH is not responding to dosing",
        "Check that the pH Up and pH Down bottles are not empty, that the dosing tubes are not "
        "kinked, blocked or pulled out of the reservoir, and that the pH probe is sitting in the water.",
    ),
    "volume_cap": (
        "Daily dosing limit reached",
        "This zone has needed far more pH adjuster than normal. Test the pH by hand and check the "
        "reservoir and the pH probe before resuming.",
    ),
    "implausible_reading": (
        "The pH reading cannot be trusted",
        "Test the pH by hand. If the hand reading is normal, the probe needs cleaning, calibrating "
        "or replacing. If the pH really is that far off, change the water - do not resume dosing to fix it.",
    ),
    "implausible_jump": (
        "pH changed too fast to be real",
        "Test the pH by hand. Check that the pH probe is sitting in the water and that neither "
        "dosing pump is running or siphoning on its own.",
    ),
}

_state = None


def _cfg(settings, key):
    try:
        return float(settings.get(key, DEFAULTS[key]))
    except (TypeError, ValueError):
        return float(DEFAULTS[key])


def _new_state():
    return {
        "doses": [],              # [{"time", "type", "amount", "ph", "evaluated"}]
        "ineffective_count": 0,
        "reference": None,        # {"ph", "time"} - reading at the last auto-dose check
        "lockout": None,          # {"reason", "message", "time"}
        "cap_reset_time": None,   # doses before this don't count toward the 24 h cap
        "reversal_alerted": None, # time of the dose we already sent a reversal alert for
        "reversal_block": None,   # {"blocked_type", "last_type", "last_time", "until", "time"}
    }


def _load():
    global _state
    if _state is None:
        _state = _new_state()
        try:
            with open(STATE_FILE, 'r') as f:
                _state.update(json.load(f))
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[DosingGuard] Could not read state file, starting fresh: {e}")
    return _state


def _save():
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(_state, f)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"[DosingGuard] Could not save state file: {e}")


def _parse(ts):
    return datetime.fromisoformat(ts)


def _notify(text):
    try:
        from services.notification_service import _send_telegram_and_discord
        _send_telegram_and_discord(text)
    except Exception as e:
        print(f"[DosingGuard] Notification failed: {e}")


def _expected_change(dose_type, amount_ml, settings):
    """pH change a dose should produce, from the same model that sized it."""
    try:
        strength = float(settings.get("dosage_strength", {}).get(f"ph_{dose_type}", 1.0))
        volume = float(settings.get("system_volume", 0))
    except (TypeError, ValueError):
        return 0.0
    if strength <= 0 or volume <= 0:
        return 0.0
    return amount_ml / (strength * volume)


def _lockout(reason, message):
    state = _load()
    title, action = REASON_HELP.get(reason, ("Auto dosing stopped", "Check the reservoir, probe and pumps."))
    state["lockout"] = {
        "reason": reason,
        "title": title,
        "message": message,
        "action": action,
        "time": datetime.now().isoformat(),
    }
    _save()
    print(f"[DosingGuard] LOCKOUT ({reason}): {message}")

    settings = load_settings()
    settings["auto_dosing_enabled"] = False
    save_settings(settings)
    try:
        from status_namespace import emit_status_update
        emit_status_update()
    except Exception as e:
        print(f"[DosingGuard] Status update failed: {e}")

    _notify(
        f"AUTO DOSING STOPPED - {title}\n{message}\n{action}\n"
        f"Auto dosing stays off until someone presses the resume button on the dashboard."
    )


def get_status():
    """Guard info for the status payload / UI. Each entry is None when not active."""
    try:
        state = _load()
        block = state["reversal_block"]
        if block and block["until"] <= datetime.now().isoformat():
            block = None
        return {"lockout": state["lockout"], "reversal_block": block}
    except Exception as e:
        print(f"[DosingGuard] get_status error: {e}")
        return {"lockout": None, "reversal_block": None}


def clear_reversal_block():
    """Called when auto-dosing no longer wants to dose (pH back in range)."""
    try:
        state = _load()
        if state["reversal_block"]:
            state["reversal_block"] = None
            _save()
    except Exception as e:
        print(f"[DosingGuard] clear_reversal_block error: {e}")


def reset_lockout():
    """
    Clear the lockout, start the guards fresh and turn auto dosing back on.
    Only called from the resume button in the UI. Returns True if there was
    a lockout to clear.
    """
    state = _load()
    old = state["lockout"]
    if not old:
        return False

    print("[DosingGuard] Lockout cleared from the UI; resetting guards and resuming auto dosing.")
    for d in state["doses"]:
        d["evaluated"] = True
    state["lockout"] = None
    state["ineffective_count"] = 0
    state["reference"] = None
    state["reversal_alerted"] = None
    state["reversal_block"] = None
    state["cap_reset_time"] = datetime.now().isoformat()
    _save()

    settings = load_settings()
    settings["auto_dosing_enabled"] = True
    save_settings(settings)
    try:
        from status_namespace import emit_status_update
        emit_status_update()
    except Exception as e:
        print(f"[DosingGuard] Status update failed: {e}")

    _notify(
        f"Auto dosing RESUMED from the web page.\n"
        f"It had been stopped for: {old.get('title', old.get('reason'))}"
    )
    return True


def record_dose(dose_type, amount_ml, ph):
    """Record every dose (auto or manual) that was dispensed."""
    try:
        state = _load()
        now = datetime.now()
        cutoff = (now - timedelta(hours=HISTORY_HOURS)).isoformat()
        state["doses"] = [d for d in state["doses"] if d["time"] >= cutoff]
        state["doses"].append({
            "time": now.isoformat(),
            "type": dose_type,
            "amount": float(amount_ml),
            "ph": ph,
            "evaluated": False,
        })
        state["reversal_block"] = None
        _save()
    except Exception as e:
        print(f"[DosingGuard] Could not record dose: {e}")


def tick(settings):
    """
    Called on every pass of the auto-dose loop.
      - A feeding replaces the reservoir contents, so readings and doses from
        before it say nothing about what happens after it.
      - Auto dosing switched back on while locked out is switched off again;
        only reset_lockout() (the resume button) clears a lockout.
    """
    try:
        import api.settings
        state = _load()

        if api.settings.feeding_in_progress:
            pending = [d for d in state["doses"] if not d.get("evaluated")]
            if state["reference"] is not None or state["ineffective_count"] or pending:
                for d in pending:
                    d["evaluated"] = True
                state["reference"] = None
                state["ineffective_count"] = 0
                _save()

        if state["reversal_block"] and not settings.get("auto_dosing_enabled", False):
            state["reversal_block"] = None
            _save()

        if state["lockout"] and settings.get("auto_dosing_enabled", False):
            print("[DosingGuard] Auto dosing was switched on during a lockout; switching it back off.")
            fresh = load_settings()
            fresh["auto_dosing_enabled"] = False
            save_settings(fresh)
            try:
                from status_namespace import emit_status_update
                emit_status_update()
            except Exception as e:
                print(f"[DosingGuard] Status update failed: {e}")
    except Exception as e:
        print(f"[DosingGuard] tick error: {e}")


def check_reading(ph, settings):
    """
    Guards 3 and 1. Called at every auto-dose check, before deciding whether
    to dose. Returns True if auto-dosing may continue.
    """
    try:
        state = _load()
        now = datetime.now()

        if state["lockout"]:
            return False

        # --- Guard 3a: absolute bounds ---
        ph_min = _cfg(settings, "guard_ph_min")
        ph_max = _cfg(settings, "guard_ph_max")
        if ph < ph_min or ph > ph_max:
            _lockout("implausible_reading",
                     f"pH reading {ph:.2f} is outside the plausible range "
                     f"({ph_min:.1f} - {ph_max:.1f}). Not dosing on it.")
            return False

        # --- Guard 3b: jump the doses given cannot explain ---
        ref = state["reference"]
        if ref and (now - _parse(ref["time"])) <= timedelta(hours=REFERENCE_MAX_AGE_HOURS):
            change = ph - ref["ph"]
            direction = "up" if change > 0 else "down"
            explained = sum(
                _expected_change(d["type"], d["amount"], settings)
                for d in state["doses"]
                if d["type"] == direction and d["time"] >= ref["time"]
            )
            allowed = _cfg(settings, "guard_max_ph_jump") + explained
            if abs(change) > allowed:
                _lockout("implausible_jump",
                         f"pH went from {ref['ph']:.2f} to {ph:.2f} since the last check; "
                         f"the doses given explain at most {allowed:.2f}. "
                         f"Possible probe fault or uncommanded pump.")
                return False

        # --- Guard 1: did the last dose do anything? ---
        pending = [d for d in state["doses"] if not d.get("evaluated")]
        if pending:
            last = pending[-1]
            if (now - _parse(last["time"])) >= timedelta(minutes=MIN_EVALUATION_MINUTES):
                for d in pending:
                    d["evaluated"] = True
                expected = _expected_change(last["type"], last["amount"], settings)
                if last.get("ph") is not None and expected > 0:
                    moved = (ph - last["ph"]) if last["type"] == "up" else (last["ph"] - ph)
                    if moved < _cfg(settings, "guard_min_response_fraction") * expected:
                        state["ineffective_count"] += 1
                        print(f"[DosingGuard] Dose of {last['amount']} ml pH {last['type']} moved pH "
                              f"{moved:+.2f} (expected ~{expected:.2f}); "
                              f"ineffective count = {state['ineffective_count']}")
                    else:
                        state["ineffective_count"] = 0

                limit = int(_cfg(settings, "guard_ineffective_doses"))
                if limit > 0 and state["ineffective_count"] >= limit:
                    _save()
                    _lockout("ineffective_doses",
                             f"The last {state['ineffective_count']} doses had no real effect on pH "
                             f"(now {ph:.2f}). Possible empty bottle, blocked line, "
                             f"pump fault or probe fault.")
                    return False

        state["reference"] = {"ph": ph, "time": now.isoformat()}
        _save()
        return True
    except Exception as e:
        print(f"[DosingGuard] check_reading error; blocking auto-dose: {e}")
        return False


def check_dose(dose_type, dose_ml, settings):
    """
    Guards 4 and 2. Called once a dose has been calculated, just before the
    pump runs. Returns True if the dose may be dispensed.
    """
    try:
        state = _load()
        now = datetime.now()

        if state["lockout"]:
            return False

        # --- Guard 4: direction reversal (temporary block) ---
        reversal_hours = _cfg(settings, "guard_reversal_hours")
        if reversal_hours > 0 and state["doses"]:
            last = state["doses"][-1]
            age = now - _parse(last["time"])
            if last["type"] != dose_type and age < timedelta(hours=reversal_hours):
                hours_left = reversal_hours - age.total_seconds() / 3600
                print(f"[DosingGuard] Blocking pH {dose_type}: pH {last['type']} was dosed "
                      f"{age.total_seconds() / 3600:.1f} h ago; {hours_left:.1f} h remaining.")
                block = state["reversal_block"]
                if not block or block["last_time"] != last["time"] or block["blocked_type"] != dose_type:
                    state["reversal_block"] = {
                        "blocked_type": dose_type,
                        "last_type": last["type"],
                        "last_time": last["time"],
                        "until": (_parse(last["time"]) + timedelta(hours=reversal_hours)).isoformat(),
                        "time": now.isoformat(),
                    }
                    _save()
                    try:
                        from status_namespace import emit_status_update
                        emit_status_update()
                    except Exception as e:
                        print(f"[DosingGuard] Status update failed: {e}")
                if state["reversal_alerted"] != last["time"]:
                    state["reversal_alerted"] = last["time"]
                    _save()
                    _notify(
                        f"Auto dosing wants to dose pH {dose_type}, but pH {last['type']} was "
                        f"dosed {age.total_seconds() / 3600:.1f} h ago. Paused for another "
                        f"{hours_left:.1f} h; it will resume by itself."
                    )
                return False
        if state["reversal_block"]:
            state["reversal_block"] = None
            _save()

        # --- Guard 2: rolling 24 h volume cap ---
        cap = _cfg(settings, "guard_max_ml_per_24h")
        if cap > 0:
            since = (now - timedelta(hours=24)).isoformat()
            if state["cap_reset_time"] and state["cap_reset_time"] > since:
                since = state["cap_reset_time"]
            used = sum(d["amount"] for d in state["doses"]
                       if d["type"] == dose_type and d["time"] >= since)
            if used + dose_ml > cap:
                _lockout("volume_cap",
                         f"{used:.1f} ml of pH {dose_type} dosed in the last 24 h; another "
                         f"{dose_ml:.1f} ml would exceed the {cap:.1f} ml limit.")
                return False

        return True
    except Exception as e:
        print(f"[DosingGuard] check_dose error; blocking auto-dose: {e}")
        return False
