from datetime import timedelta
import base64
import binascii
import json
import math
import re
import requests
import warnings

try:
    import cv2
except ImportError:
    cv2 = None
import frappe
import numpy as np
from frappe.utils import format_time, get_datetime, now_datetime, to_timedelta, today

warnings.filterwarnings("ignore", category=FutureWarning, message=r".*estimate.*")
warnings.filterwarnings("ignore", category=FutureWarning, module=r".*insightface.*")

MATCH_THRESHOLD = 0.6
MAX_IMAGE_BYTES = 5 * 1024 * 1024

_face_app = None


def _get_face_app():
    global _face_app
    if _face_app is None:
        try:
            from insightface.app import FaceAnalysis
            _face_app = FaceAnalysis(
                name="buffalo_l",
                providers=["CPUExecutionProvider"],
                allowed_modules=["detection", "recognition"],
            )
            _face_app.prepare(ctx_id=-1, det_size=(480, 480))
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: model initialization failed")
            frappe.throw("Face model could not be initialized. Verify InsightFace installation and server logs.")
    return _face_app


def warmup_face_model():
    try:
        app = _get_face_app()
        dummy = np.zeros((240, 240, 3), dtype=np.uint8)
        app.get(dummy)
        return {"ok": True, "message": "Face model ready."}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: warmup failed")
        return {"ok": False, "message": "Model warmup failed."}


def _decode_image_bytes(image_data):
    if not isinstance(image_data, str) or not image_data:
        frappe.throw("Image data is required.")

    ext = "jpg"
    if image_data.startswith("data:"):
        match = re.match(r"^data:image/(jpeg|jpg|png|webp);base64,(.*)$", image_data, re.I | re.S)
        if not match:
            frappe.throw("Unsupported image format. Send a JPEG, PNG, or WebP data URL.")
        ext = "jpg" if match.group(1).lower() == "jpeg" else match.group(1).lower()
        image_data = match.group(2)

    if len(image_data) > ((MAX_IMAGE_BYTES * 4 // 3) + 16):
        frappe.throw("Image is too large. Maximum size is 5 MB.")

    try:
        raw = base64.b64decode(image_data, validate=True)
    except (binascii.Error, ValueError):
        frappe.throw("Invalid base64 image data.")

    if not raw or len(raw) > MAX_IMAGE_BYTES:
        frappe.throw("Image is empty or exceeds the 5 MB limit.")

    return raw, ext


def _decode_image(image_data):
    raw, _ = _decode_image_bytes(image_data)

    if cv2 is None:
        frappe.throw("OpenCV (cv2) is not installed in the server environment. Please ensure 'opencv-python-headless' is installed on the bench.")

    arr = np.frombuffer(raw, dtype=np.uint8)
    image = cv2.imdecode(arr, cv2.IMREAD_COLOR)

    if image is None:
        try:
            from io import BytesIO
            from PIL import Image, ImageOps
            pil_image = Image.open(BytesIO(raw))
            pil_image = ImageOps.exif_transpose(pil_image)
            if pil_image.mode != "RGB":
                pil_image = pil_image.convert("RGB")
            image = cv2.cvtColor(np.array(pil_image), cv2.COLOR_RGB2BGR)
        except Exception:
            pass

    if image is None:
        frappe.throw("Could not decode the image.")

    height, width = image.shape[:2]
    if width < 120 or height < 120:
        frappe.throw("Image resolution is too low. Ensure face is clearly visible.")

    max_dim = max(height, width)
    if max_dim > 480:
        scale = 480.0 / max_dim
        image = cv2.resize(image, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA)

    return image


def _extract_embedding_from_array(image):
    faces = _get_face_app().get(image)
    if not faces:
        frappe.throw("No face detected. Center one face clearly in the camera and try again.")
    if len(faces) != 1:
        frappe.throw("More than one face detected. Ensure only one person is in the frame.")

    embedding = np.asarray(faces[0].normed_embedding, dtype=np.float32)
    norm = float(np.linalg.norm(embedding))
    if not math.isfinite(norm) or norm <= 0:
        frappe.throw("Could not create a valid face embedding.")

    return embedding / norm


def extract_embedding_from_file_or_data(image_input):
    if not image_input or not isinstance(image_input, str):
        frappe.throw("Valid image input is required.")
    image = _decode_image(image_input)
    return _extract_embedding_from_array(image)


def _load_active_profiles():
    profiles = frappe.get_all(
        "Hns Face Biometric Employee Profile",
        filters={"active": 1, "is_enrolled": 1},
        fields=["employee", "embedding"],
        limit_page_length=10000,
    )

    valid_embeddings = []
    valid_employees = []
    for profile in profiles:
        try:
            if not profile.embedding:
                continue
            arr = np.asarray(json.loads(profile.embedding), dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm > 0:
                valid_embeddings.append(arr / norm)
                valid_employees.append(profile.employee)
        except Exception:
            continue

    matrix = np.vstack(valid_embeddings) if valid_embeddings else np.empty((0, 512), dtype=np.float32)
    return matrix, valid_employees


def _get_similarity_threshold():
    try:
        settings = frappe.get_cached_doc("Hns Face Biometric Default Setting")
        score = float(settings.similarity_score or 0)
        if 0 < score <= 1:
            return score
    except Exception:
        pass
    return MATCH_THRESHOLD


def find_best_match(probe_embedding):
    try:
        matrix, employees = _load_active_profiles()
        if matrix.shape[0] == 0:
            return None

        probe_norm = float(np.linalg.norm(probe_embedding))
        if probe_norm <= 0:
            return None
        normed_probe = probe_embedding / probe_norm

        scores = np.dot(matrix, normed_probe)
        best_idx = int(np.argmax(scores))
        best_score = float(scores[best_idx])
        threshold = _get_similarity_threshold()

        if best_score >= threshold:
            return {"employee": employees[best_idx], "similarity": best_score}
        return None
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: find_best_match error")
        return None


def get_employee_today_logs(employee, punch_category=None):
    try:
        today_date = today()
        filters = {
            "employee": employee,
            "action": ["!=", "Reject"],
            "time": [">=", f"{today_date} 00:00:00"],
        }
        if punch_category:
            filters["punch_category"] = punch_category
        return frappe.db.get_all(
            "Hns Face Biometric Log",
            filters=filters,
            fields=["name", "log_type", "time", "punch_category"],
            order_by="time desc, creation desc",
        ) or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_employee_today_logs error")
        return []


def _filter_logs_by_category(logs, punch_category=None):
    if not logs or not punch_category:
        return logs or []
    return [row for row in logs if (row.get("punch_category") or "Attendance") == punch_category]


def _filter_logs_for_window(logs, matched_window):
    category = matched_window["punching_category"]
    cat_logs = _filter_logs_by_category(logs, category)
    if category == "Attendance":
        return cat_logs
    scoped = []
    for row in cat_logs:
        if not row.get("time"):
            continue
        log_sec = _time_to_seconds(get_datetime(row.time).time())
        if log_sec is not None and _is_time_in_window(
            log_sec,
            matched_window["from_sec"],
            matched_window["to_sec"],
            extra_sec=matched_window["extra_sec"],
        ):
            scoped.append(row)
    return scoped


def _time_to_seconds(time_val):
    if time_val is None or time_val == "":
        return None
    if isinstance(time_val, timedelta):
        return int(time_val.total_seconds()) % 86400
    if hasattr(time_val, "hour") and hasattr(time_val, "minute"):
        return (time_val.hour * 3600) + (time_val.minute * 60) + getattr(time_val, "second", 0)
    td = to_timedelta(str(time_val))
    return int(td.total_seconds()) % 86400


def _is_time_in_window(now_sec, from_sec, to_sec, extra_sec=0):
    end_sec = to_sec + extra_sec
    if from_sec <= to_sec:
        if end_sec < 86400:
            return from_sec <= now_sec <= end_sec
        return now_sec >= from_sec or now_sec <= (end_sec % 86400)
    return now_sec >= from_sec or now_sec <= (end_sec % 86400)


def _window_duration_sec(item):
    from_sec = item["from_sec"]
    to_sec = item["to_sec"]
    return (to_sec - from_sec) if to_sec >= from_sec else (86400 - from_sec + to_sec)


def _get_shift_windows(setting_doc, shift_type, punch_category=None):
    windows = []
    for row in (setting_doc.face_biometric_shift_setting or []):
        if row.shift_type != shift_type:
            continue
        if punch_category and row.punching_category != punch_category:
            continue
        from_sec = _time_to_seconds(row.get("from"))
        to_sec = _time_to_seconds(row.to)
        if from_sec is None or to_sec is None:
            continue
        repeat_delay = float(row.repeat_delay or 0)
        windows.append({
            "shift_type": row.shift_type,
            "from_sec": from_sec,
            "to_sec": to_sec,
            "repeat_delay": repeat_delay,
            "extra_sec": int(repeat_delay * 60),
            "punching_category": row.punching_category or "Attendance",
        })
    windows.sort(key=lambda item: (item["from_sec"], item["to_sec"]))
    return windows


def _find_current_shift_window(windows, now_sec, all_today_logs=None):
    candidates = [
        item for item in windows
        if _is_time_in_window(now_sec, item["from_sec"], item["to_sec"], extra_sec=item["extra_sec"])
    ]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    def _priority(item):
        cat_logs = _filter_logs_for_window(all_today_logs, item)
        has_open_in = bool(cat_logs and (cat_logs[0].log_type or "").upper() == "IN")
        in_core_range = _is_time_in_window(now_sec, item["from_sec"], item["to_sec"], extra_sec=0)
        return (
            0 if has_open_in else 1,
            0 if in_core_range else 1,
            _window_duration_sec(item),
            item["from_sec"],
        )

    candidates.sort(key=_priority)
    return candidates[0]


def _format_sec_hhmm(sec):
    total = int(sec) % 86400
    hours24 = total // 3600
    minutes = (total % 3600) // 60
    ampm = "PM" if hours24 >= 12 else "AM"
    hours12 = hours24 % 12 or 12
    return f"{hours12:02d}:{minutes:02d} {ampm}"


def _build_window_logic_details(setting_name, emp_shift, effective_action, punch_category, now_dt, matched_window=None, rule_text=None):
    details = {
        "setting": setting_name,
        "shift": emp_shift,
        "mode": (effective_action or "AUTO").upper(),
        "category": (matched_window["punching_category"] if matched_window else punch_category) or "Any configured category",
        "current_time": format_time(now_dt, "hh:mm a"),
    }
    if rule_text:
        details["rule"] = rule_text
    elif matched_window:
        is_out = (effective_action or "").upper() == "OUT"
        details["rule"] = (
            "OUT punch requires time between From and (To + Repeat Delay) and Repeat Delay elapsed after last punch."
            if is_out
            else "IN punch requires time strictly between From and To (before grace period)."
        )
    else:
        details["rule"] = f"No configured range covers {format_time(now_dt, 'hh:mm a')} for shift '{emp_shift}'."
    return details


def _check_repeat_delay(window_logs, now_dt, repeat_delay, matched_window, setting_name="", emp_shift=""):
    if repeat_delay <= 0 or not window_logs:
        return None
    last_log = window_logs[0]
    last_log_dt = get_datetime(last_log.time)
    allowed_after = last_log_dt + timedelta(minutes=repeat_delay)
    if now_dt >= allowed_after:
        return None
    allowed_str = format_time(allowed_after, "hh:mm a")
    last_str = format_time(last_log_dt, "hh:mm a")
    category = matched_window["punching_category"]
    msg = f"{category} IN recorded at {last_str}. OUT allowed after {allowed_str}."
    rule_text = (
        f"Current range {category} ({_format_sec_hhmm(matched_window['from_sec'])} - {_format_sec_hhmm(matched_window['to_sec'])}) "
        f"requires {int(repeat_delay)}m repeat delay after IN at {last_str} (OUT allowed at {allowed_str})."
    )
    return {
        "valid": False,
        "out_time_blocked": True,
        "allowed_time": allowed_str,
        "last_punch_time": last_str,
        "last_log_type": "IN",
        "next_action": "OUT",
        "message": msg,
        "details": _build_window_logic_details(
            setting_name,
            emp_shift,
            "OUT",
            category,
            now_dt,
            matched_window=matched_window,
            rule_text=rule_text,
        ),
    }


def _resolve_employee_setting(employee_doc):
    emp_label = f"{employee_doc.employee_name} ({employee_doc.name})" if employee_doc.employee_name else employee_doc.name
    missing_fields = [
        label for label, val in (("Company", employee_doc.company), ("Branch", employee_doc.branch), ("Department", employee_doc.department))
        if not val
    ]
    if missing_fields:
        return None, None, None, {
            "valid": False,
            "message": f"Employee {emp_label} is missing {', '.join(missing_fields)}.",
            "details": {
                "rule": f"Employee record must have Company ({employee_doc.company or 'Missing'}), Branch ({employee_doc.branch or 'Missing'}), and Department ({employee_doc.department or 'Missing'})."
            },
        }

    setting_name = frappe.db.get_value(
        "Hns Face Biometric Setting",
        {"company": employee_doc.company, "branch": employee_doc.branch, "department": employee_doc.department},
        "name",
    )
    if not setting_name:
        return None, None, None, {
            "valid": False,
            "message": f"No Hns Face Biometric Setting found for Company '{employee_doc.company}', Branch '{employee_doc.branch}', Department '{employee_doc.department}'.",
            "details": {
                "rule": f"Matched against Hns Face Biometric Setting where Company='{employee_doc.company}', Branch='{employee_doc.branch}', Department='{employee_doc.department}'."
            },
        }

    emp_shift = employee_doc.default_shift
    if not emp_shift:
        return None, None, None, {
            "valid": False,
            "message": f"Employee {emp_label} has no default shift assigned.",
            "details": {
                "setting": setting_name,
                "rule": "Employee record requires a Default Shift to resolve allowed punch windows.",
            },
        }

    setting_doc = frappe.get_cached_doc("Hns Face Biometric Setting", setting_name)
    shift_windows = _get_shift_windows(setting_doc, emp_shift)
    if not shift_windows:
        return None, None, None, {
            "valid": False,
            "message": f"Shift '{emp_shift}' is not configured in Hns Face Biometric Setting ({setting_name}).",
            "details": {
                "setting": setting_name,
                "shift": emp_shift,
                "rule": f"No rows with Shift Type='{emp_shift}' found in {setting_name}.",
            },
        }
    return setting_name, emp_shift, shift_windows, None


def _validate_matched_window(setting_name, emp_shift, matched_window, all_today_logs, now_dt, now_sec):
    window_category = matched_window["punching_category"]
    window_logs = _filter_logs_for_window(all_today_logs, matched_window)
    last_cat_type = (window_logs[0].log_type or "").upper() if window_logs else ""
    effective_action = "OUT" if last_cat_type == "IN" else "IN"

    from_str = _format_sec_hhmm(matched_window["from_sec"])
    to_str = _format_sec_hhmm(matched_window["to_sec"])
    grace_str = _format_sec_hhmm((matched_window["to_sec"] + matched_window["extra_sec"]) % 86400)
    in_core_window = _is_time_in_window(now_sec, matched_window["from_sec"], matched_window["to_sec"], extra_sec=0)

    if effective_action == "IN" and not in_core_window:
        now_str = format_time(now_dt, "hh:mm a")
        rule_text = (
            f"IN is allowed only between {from_str} and {to_str}. "
            f"Current time {now_str} is in the OUT-only extension ({to_str} - {grace_str}) with no active {window_category} IN entry."
        )
        return {
            "valid": False,
            "message": f"{window_category} IN is only allowed between {from_str} and {to_str} (OUT allowed until {grace_str} after an IN punch).",
            "details": _build_window_logic_details(
                setting_name,
                emp_shift,
                "IN",
                window_category,
                now_dt,
                matched_window=matched_window,
                rule_text=rule_text,
            ),
        }

    if effective_action == "OUT":
        blocked = _check_repeat_delay(
            window_logs,
            now_dt,
            matched_window["repeat_delay"],
            matched_window,
            setting_name=setting_name,
            emp_shift=emp_shift,
        )
        if blocked:
            return blocked

    return {
        "valid": True,
        "punch_category": window_category or "Attendance",
        "next_action": effective_action,
        "shift_type": emp_shift,
        "setting_name": setting_name,
        "setting_applied": True,
    }


def validate_biometric_setting(employee_doc, next_action=None, punch_category=None, today_logs=None):
    try:
        default_settings = frappe.get_cached_doc("Hns Face Biometric Default Setting")
        is_setting_apply = frappe.utils.cint(default_settings.is_face_biometric_setting_apply)
        requested_action = (next_action or "").strip().upper()
        requested_category = (punch_category or "").strip()

        if not is_setting_apply:
            resolved_category = requested_category or default_settings.punching_category or "Attendance"
            if frappe.utils.cint(default_settings.manual_mode):
                resolved_action = requested_action if requested_action in ("IN", "OUT") else (default_settings.mode or "IN").upper()
            else:
                logs_pool = today_logs if today_logs is not None else get_employee_today_logs(employee_doc.name, punch_category=resolved_category)
                scoped_logs = _filter_logs_by_category(logs_pool, resolved_category)
                if scoped_logs:
                    last_type = (scoped_logs[0].log_type or "").upper()
                    resolved_action = "OUT" if last_type == "IN" else "IN"
                else:
                    resolved_action = (default_settings.mode or "IN").upper()
            return {
                "valid": True,
                "punch_category": resolved_category,
                "next_action": resolved_action,
                "setting_applied": False,
            }

        setting_name, emp_shift, shift_windows, error_res = _resolve_employee_setting(employee_doc)
        if error_res:
            return error_res

        now_dt = now_datetime()
        now_sec = _time_to_seconds(now_dt.time())
        all_today_logs = today_logs if today_logs is not None else get_employee_today_logs(employee_doc.name)
        matched_window = _find_current_shift_window(shift_windows, now_sec, all_today_logs=all_today_logs)

        if not matched_window:
            now_str = format_time(now_dt, "hh:mm a")
            return {
                "valid": False,
                "message": f"Punching at {now_str} is outside allowed time for shift '{emp_shift}'.",
                "details": _build_window_logic_details(
                    setting_name,
                    emp_shift,
                    "AUTO",
                    None,
                    now_dt,
                    matched_window=None,
                    rule_text=f"Current time {now_str} does not fall inside any configured range for shift '{emp_shift}'.",
                ),
            }

        return _validate_matched_window(setting_name, emp_shift, matched_window, all_today_logs, now_dt, now_sec)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: validate_biometric_setting failed")
        return {
            "valid": False,
            "message": "Failed to validate Hns Face Biometric Setting.",
        }


def parse_activity_log(log_input):
    if not log_input:
        return {}
    if isinstance(log_input, dict):
        return dict(log_input)
    try:
        return frappe.parse_json(log_input) or {}
    except Exception:
        return {"raw": str(log_input)}


def extract_coordinates(log_input, latitude=None, longitude=None):
    activity_dict = parse_activity_log(log_input)
    loc = activity_dict.get("location") if isinstance(activity_dict.get("location"), dict) else {}
    eff_lat = loc.get("latitude") if loc.get("latitude") is not None else latitude
    eff_lon = loc.get("longitude") if loc.get("longitude") is not None else longitude
    lat_str = str(eff_lat).strip() if eff_lat is not None and str(eff_lat).strip() else None
    lon_str = str(eff_lon).strip() if eff_lon is not None and str(eff_lon).strip() else None
    return activity_dict, lat_str, lon_str


def extract_battery_percentage(log_input, battery_percentage=None):
    activity_dict = log_input if isinstance(log_input, dict) else parse_activity_log(log_input)
    val = battery_percentage if battery_percentage not in (None, "") else activity_dict.get("battery_percentage")
    if val in (None, "") and isinstance(activity_dict.get("battery"), dict):
        batt = activity_dict.get("battery")
        val = batt.get("percentage") if batt.get("percentage") not in (None, "") else batt.get("level")
    if val in (None, ""):
        return None
    text = str(val).strip()
    if text and not text.endswith("%") and text.replace(".", "", 1).isdigit():
        text = f"{text}%"
    return text or None


def _format_nominatim_address(data):
    if not isinstance(data, dict):
        return None
    lines = []
    addr = data.get("address")
    if isinstance(addr, dict):
        for key, val in addr.items():
            if not val:
                continue
            key_str = str(key)
            if key_str == "country_code" or key_str.startswith("ISO3166"):
                continue
            label = key_str.replace("_", " ").title()
            lines.append(f"{label}: {val}")
    display_name = data.get("display_name")
    if display_name:
        lines.append(f"Full Address: {display_name}")
    return "\n".join(lines) or None


def fetch_formatted_address(latitude, longitude):
    if latitude in (None, "") or longitude in (None, ""):
        return None
    try:
        lat_val = float(latitude)
        lon_val = float(longitude)
    except (TypeError, ValueError):
        return None

    cache_key = f"hns_face_biometric:addr:{round(lat_val, 5)}:{round(lon_val, 5)}"
    cached_addr = frappe.cache.get_value(cache_key)
    if cached_addr:
        return cached_addr

    try:
        url = "https://nominatim.openstreetmap.org/reverse"
        params = {
            "format": "json",
            "lat": lat_val,
            "lon": lon_val,
            "zoom": 18,
            "addressdetails": 1,
        }
        headers = {"User-Agent": "HNS Support App/1.0"}
        response = requests.get(url, params=params, headers=headers, timeout=5)
        response.raise_for_status()
        data = response.json()
        formatted = _format_nominatim_address(data)
        if formatted:
            frappe.cache.set_value(cache_key, formatted, expires_in_sec=86400)
        return formatted
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: reverse geocode failed")
        return None


def extract_ip_address(log_input=None, ip_address=None):
    if ip_address not in (None, ""):
        text = str(ip_address).strip()
        if text:
            return text

    request_ip = None
    try:
        request_ip = frappe.local.request_ip
    except Exception:
        request_ip = None

    if not request_ip:
        try:
            forwarded = frappe.get_request_header("X-Forwarded-For")
            if forwarded:
                request_ip = forwarded.split(",")[0].strip()
            elif getattr(frappe, "request", None):
                request_ip = frappe.request.remote_addr
        except Exception:
            request_ip = None

    if request_ip and str(request_ip).strip() not in ("127.0.0.1", "::1"):
        return str(request_ip).strip()

    activity_dict = log_input if isinstance(log_input, dict) else parse_activity_log(log_input)
    loc = activity_dict.get("location") if isinstance(activity_dict.get("location"), dict) else {}
    client_ip = activity_dict.get("ip_address") or activity_dict.get("ip") or loc.get("ip")
    if client_ip not in (None, ""):
        text = str(client_ip).strip()
        if text:
            return text

    return str(request_ip).strip() if request_ip else None


def attach_device_telemetry(log_data, log_input=None, latitude=None, longitude=None, battery_percentage=None, ip_address=None):
    activity_dict, eff_latitude, eff_longitude = extract_coordinates(log_input, latitude, longitude)
    eff_battery = extract_battery_percentage(activity_dict, battery_percentage)
    eff_ip = extract_ip_address(activity_dict, ip_address)
    log_data["log"] = json.dumps(activity_dict, indent=2)
    if eff_ip:
        log_data["ip_address"] = eff_ip
    if eff_longitude:
        log_data["longitude"] = eff_longitude
    if eff_latitude:
        log_data["latitude"] = eff_latitude
    if eff_latitude and eff_longitude:
        formatted_address = fetch_formatted_address(eff_latitude, eff_longitude)
        if formatted_address:
            log_data["address"] = formatted_address
    if eff_battery:
        log_data["battery_percentage"] = eff_battery
    return log_data


def record_attendance_log(employee, log_type, similarity=None, punch_category=None, employee_name=None, notes=None, longitude=None, latitude=None, log=None, designation=None, department=None, battery_percentage=None, ip_address=None):
    try:
        checkin_time = now_datetime()
        if not employee_name:
            employee_name = frappe.db.get_value("Employee", employee, "employee_name") or employee
        if not punch_category:
            default_settings = frappe.get_cached_doc("Hns Face Biometric Default Setting")
            punch_category = default_settings.punching_category or "Attendance"

        log_data = attach_device_telemetry(
            {
                "doctype": "Hns Face Biometric Log",
                "employee": employee,
                "employee_name": employee_name or employee,
                "department": department,
                "designation": designation,
                "log_type": log_type,
                "action": "Confirm",
                "punch_category": punch_category,
                "time": checkin_time,
                "similarity_score": similarity,
                "notes": notes or "",
            },
            log_input=log,
            latitude=latitude,
            longitude=longitude,
            battery_percentage=battery_percentage,
            ip_address=ip_address,
        )

        log_doc = frappe.get_doc(log_data)
        log_doc.insert(ignore_permissions=True)

        if frappe.db.exists("DocType", "Employee Checkin"):
            employee_checkin = frappe.get_doc({
                "doctype": "Employee Checkin",
                "employee": employee,
                "time": checkin_time,
                "log_type": log_type,
                "device_id": "Face Biometric",
            })
            employee_checkin.insert(ignore_permissions=True)

        frappe.db.commit()
        return log_doc
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: failed to record attendance")
        raise


def _save_enrolled_face_photo(profile_name, image_data):
    from frappe.utils.file_manager import save_file

    raw_bytes, ext = _decode_image_bytes(image_data)
    file_doc = save_file(
        f"{profile_name}_face.{ext}",
        raw_bytes,
        "Hns Face Biometric Employee Profile",
        profile_name,
        is_private=1,
        df="face_photo",
    )
    frappe.db.set_value(
        "Hns Face Biometric Employee Profile",
        profile_name,
        "face_photo",
        file_doc.file_url,
        update_modified=False,
    )
    return file_doc.file_url


def enroll_employee_face(emp_info, image_data, re_enroll=0):
    existing_profile = frappe.db.get_value(
        "Hns Face Biometric Employee Profile",
        {"employee": emp_info.name},
        ["name", "is_enrolled", "embedding"],
        as_dict=True,
    )

    if existing_profile and existing_profile.is_enrolled and existing_profile.embedding and not frappe.utils.cint(re_enroll):
        return {
            "ok": False,
            "already_enrolled": True,
            "message": f"Face profile is already enrolled for this employee ({emp_info.name}).",
        }

    embedding = extract_embedding_from_file_or_data(image_data)
    profile_name = existing_profile.name if existing_profile else None
    emp_name = emp_info.employee_name or emp_info.name

    values = {
        "employee": emp_info.name,
        "employee_name": emp_name,
        "active": 1,
        "is_enrolled": 1,
        "embedding": json.dumps(embedding.tolist(), separators=(",", ":")),
        "enrolled_by": frappe.session.user if frappe.session.user != "Guest" else "Kiosk Enrollment",
        "enrolled_on": now_datetime(),
    }

    if profile_name:
        profile = frappe.get_doc("Hns Face Biometric Employee Profile", profile_name)
        profile.update(values)
        profile.save(ignore_permissions=True)
    else:
        profile = frappe.get_doc({"doctype": "Hns Face Biometric Employee Profile", **values})
        profile.insert(ignore_permissions=True)

    face_photo_url = _save_enrolled_face_photo(profile.name, image_data)
    frappe.db.commit()
    return {
        "ok": True,
        "message": f"Face profile enrolled successfully for {emp_info.name}.",
        "data": {
            "employee": emp_info.name,
            "face_photo": face_photo_url,
        },
    }


def authenticate_face(image_data, resolve_employee_fn, punch_category=None, log_type=None):
    probe = extract_embedding_from_file_or_data(image_data)
    match = find_best_match(probe)

    if not match:
        return {
            "ok": False,
            "matched": False,
            "face_detected": True,
            "message": "No enrolled employee matched confidently. Please adjust lighting or verify enrollment.",
        }

    matched_employee = match["employee"]
    emp_info = resolve_employee_fn(matched_employee)
    if not emp_info or emp_info.status != "Active":
        return {
            "ok": False,
            "matched": False,
            "face_detected": True,
            "message": "The matched employee is not active.",
        }

    emp_name = emp_info.employee_name or emp_info.name
    emp_dept = emp_info.department or ""
    emp_desig = emp_info.designation or ""

    today_logs = get_employee_today_logs(matched_employee)
    requested_action = (log_type or "").strip().upper()
    target_action = requested_action if requested_action in ("IN", "OUT") else None
    validation = validate_biometric_setting(
        emp_info,
        target_action,
        punch_category=punch_category or None,
        today_logs=today_logs,
    )
    resolved_action = validation.get("next_action") or target_action or "IN"
    if not validation.get("valid"):
        if validation.get("out_time_blocked"):
            return {
                "ok": False,
                "matched": True,
                "out_time_blocked": True,
                "employee": matched_employee,
                "employee_name": emp_name,
                "allowed_time": validation.get("allowed_time"),
                "last_punch_time": validation.get("last_punch_time"),
                "last_log_type": validation.get("last_log_type"),
                "next_action": resolved_action,
                "message": validation.get("message"),
                "details": validation.get("details"),
            }
        return {
            "ok": False,
            "matched": True,
            "validation_failed": True,
            "employee": matched_employee,
            "employee_name": emp_name,
            "message": validation.get("message"),
            "details": validation.get("details"),
        }

    return {
        "ok": True,
        "matched": True,
        "employee": matched_employee,
        "employee_name": emp_name,
        "department": emp_dept,
        "designation": emp_desig,
        "similarity": round(match["similarity"], 4),
        "auto_action": resolved_action,
        "punch_category": validation.get("punch_category"),
    }
