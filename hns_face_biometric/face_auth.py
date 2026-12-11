from datetime import timedelta
import base64
import binascii
import json
import math
import re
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

MATCH_THRESHOLD = 0.45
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

    if valid_embeddings:
        return np.vstack(valid_embeddings), valid_employees
    return np.empty((0, 512), dtype=np.float32), []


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

        if best_score >= MATCH_THRESHOLD:
            return {"employee": employees[best_idx], "similarity": best_score}
        return None
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: find_best_match error")
        return None


def get_employee_today_logs(employee):
    try:
        today_date = today()
        logs = frappe.db.get_all(
            "Hns Face Biometric Log",
            filters={
                "employee": employee,
                "action": ["!=", "Reject"],
                "time": [">=", f"{today_date} 00:00:00"],
            },
            fields=["name", "log_type", "time"],
            order_by="time asc, creation asc",
        )

        if not logs and frappe.db.exists("DocType", "Employee Checkin"):
            logs = frappe.db.get_all(
                "Employee Checkin",
                filters={
                    "employee": employee,
                    "time": [">=", f"{today_date} 00:00:00"],
                },
                fields=["name", "log_type", "time"],
                order_by="time asc, creation asc",
            )
        return logs or []
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_employee_today_logs error")
        return []


def check_today_attendance_status(employee, logs=None):
    try:
        today_logs = logs if logs is not None else get_employee_today_logs(employee)
        last_log_type = today_logs[-1].log_type if today_logs else None
        next_action = "OUT" if last_log_type == "IN" else "IN"
        return {
            "completed": False,
            "next_action": next_action,
            "message": None,
            "logs_count": len(today_logs),
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: check_today_attendance_status error")
        return {
            "completed": False,
            "next_action": "IN",
            "message": None,
            "logs_count": 0,
        }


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


def _find_current_shift_window(windows, now_sec, is_out_entry):
    for item in windows:
        extra_sec = item["extra_sec"] if is_out_entry else 0
        if _is_time_in_window(now_sec, item["from_sec"], item["to_sec"], extra_sec=extra_sec):
            return item
    return None


def _check_repeat_delay(today_logs, now_dt, repeat_delay, next_action):
    if repeat_delay <= 0 or not today_logs:
        return None
    last_log = today_logs[-1]
    last_log_dt = get_datetime(last_log.time)
    allowed_after = last_log_dt + timedelta(minutes=repeat_delay)
    if now_dt >= allowed_after:
        return None
    allowed_str = format_time(allowed_after, "hh:mm:ss a")
    last_str = format_time(last_log_dt, "hh:mm a")
    last_type = last_log.log_type or "IN"
    if next_action == "OUT":
        msg = f"IN punch already recorded at {last_str}. OUT punch allowed after {allowed_str}."
    else:
        msg = f"Last {last_type} punch recorded at {last_str}. Next {next_action} punch allowed after {allowed_str}."
    return {
        "valid": False,
        "out_time_blocked": True,
        "allowed_time": allowed_str,
        "last_punch_time": last_str,
        "last_log_type": last_type,
        "next_action": next_action,
        "message": msg,
    }


def validate_biometric_setting(employee_doc, next_action, punch_category=None, today_logs=None):
    try:
        if not frappe.db.exists("DocType", "Hns Face Biometric Setting"):
            return {"valid": True, "punch_category": punch_category}

        emp_label = f"{employee_doc.employee_name} ({employee_doc.name})" if employee_doc.employee_name else employee_doc.name
        company = employee_doc.company
        branch = employee_doc.branch
        department = employee_doc.department

        missing_fields = [
            label for label, val in (("Company", company), ("Branch", branch), ("Department", department))
            if not val
        ]
        if missing_fields:
            return {
                "valid": False,
                "message": f"Employee {emp_label} is missing {', '.join(missing_fields)}.",
            }

        setting_name = frappe.db.get_value(
            "Hns Face Biometric Setting",
            {"company": company, "branch": branch, "department": department},
            "name",
        )
        if not setting_name:
            return {
                "valid": False,
                "message": f"No Hns Face Biometric Setting found for Company '{company}', Branch '{branch}', Department '{department}'.",
            }

        emp_shift = employee_doc.default_shift
        if not emp_shift:
            return {
                "valid": False,
                "message": f"Employee {emp_label} has no default shift assigned.",
            }

        setting_doc = frappe.get_doc("Hns Face Biometric Setting", setting_name)
        shift_windows = _get_shift_windows(setting_doc, emp_shift)
        if not shift_windows:
            return {
                "valid": False,
                "message": f"Shift '{emp_shift}' is not configured in Hns Face Biometric Setting ({setting_name}).",
            }

        if punch_category:
            shift_windows = _get_shift_windows(setting_doc, emp_shift, punch_category=punch_category)
            if not shift_windows:
                return {
                    "valid": False,
                    "message": f"Punch category '{punch_category}' is not configured for shift '{emp_shift}' in {setting_name}.",
                }

        now_dt = now_datetime()
        now_sec = _time_to_seconds(now_dt.time())
        is_out_entry = (next_action or "").upper() == "OUT"
        matched_window = _find_current_shift_window(shift_windows, now_sec, is_out_entry)
        if not matched_window:
            return {
                "valid": False,
                "message": f"Punching at {format_time(now_dt, 'hh:mm a')} is outside allowed time for shift '{emp_shift}'.",
            }

        logs = today_logs if today_logs is not None else get_employee_today_logs(employee_doc.name)
        blocked = _check_repeat_delay(logs, now_dt, matched_window["repeat_delay"], next_action)
        if blocked:
            return blocked

        return {
            "valid": True,
            "punch_category": matched_window["punching_category"] or punch_category or "Attendance",
            "shift_type": emp_shift,
            "setting_name": setting_name,
        }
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


def record_attendance_log(employee, log_type, similarity=None, punch_category=None, employee_name=None, notes=None, longitude=None, latitude=None, log=None, designation=None, department=None, resolve_employee_fn=None):
    try:
        checkin_time = now_datetime()
        if not employee_name and resolve_employee_fn:
            emp_info = resolve_employee_fn(employee)
            employee_name = emp_info["employee_name"] if emp_info else employee
        if not punch_category:
            default_settings = frappe.get_single("Hns Face Biometric Default Setting")
            punch_category = default_settings.punching_category if default_settings and default_settings.punching_category else None
        if not punch_category:
            gate_settings = frappe.get_single("Hns Face Biometric Gate Punching")
            punch_category = gate_settings.punch_category if gate_settings and gate_settings.punch_category else "Attendance"

        activity_dict, eff_latitude, eff_longitude = extract_coordinates(log, latitude, longitude)

        log_data = {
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
            "log": json.dumps(activity_dict, indent=2),
        }
        if eff_longitude:
            log_data["longitude"] = eff_longitude
        if eff_latitude:
            log_data["latitude"] = eff_latitude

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
            "status": "warning",
            "already_enrolled": True,
            "employee": emp_info.name,
            "employee_name": emp_info.employee_name or emp_info.name,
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
        "status": "success",
        "employee": emp_info.name,
        "employee_name": emp_info.employee_name,
        "face_photo": face_photo_url,
        "message": f"Face profile enrolled successfully for {emp_info.name}.",
    }


def authenticate_face(image_data, resolve_employee_fn):
    probe = extract_embedding_from_file_or_data(image_data)
    match = find_best_match(probe)

    if not match:
        return {
            "ok": False,
            "matched": False,
            "message": "No enrolled employee matched confidently. Please adjust lighting or verify enrollment.",
        }

    matched_employee = match["employee"]
    emp_info = resolve_employee_fn(matched_employee)
    if not emp_info or emp_info.status != "Active":
        return {
            "ok": False,
            "matched": False,
            "message": "The matched employee is not active.",
        }

    emp_name = emp_info.employee_name or emp_info.name
    emp_dept = emp_info.department or ""
    emp_desig = emp_info.designation or ""

    today_logs = get_employee_today_logs(matched_employee)
    status = check_today_attendance_status(matched_employee, logs=today_logs)
    auto_action = status.get("next_action") or "IN"
    validation = validate_biometric_setting(emp_info, auto_action, today_logs=today_logs)
    if not validation.get("valid"):
        if validation.get("out_time_blocked"):
            return {
                "ok": True,
                "matched": True,
                "already_completed": True,
                "out_time_blocked": True,
                "allowed_time": validation.get("allowed_time"),
                "last_punch_time": validation.get("last_punch_time"),
                "last_log_type": validation.get("last_log_type"),
                "next_action": validation.get("next_action"),
                "employee": matched_employee,
                "employee_name": emp_name,
                "department": emp_dept,
                "designation": emp_desig,
                "message": validation.get("message"),
            }
        return {
            "ok": False,
            "matched": True,
            "validation_failed": True,
            "employee": matched_employee,
            "employee_name": emp_name,
            "department": emp_dept,
            "designation": emp_desig,
            "message": validation.get("message"),
        }

    return {
        "ok": True,
        "matched": True,
        "already_completed": False,
        "employee": matched_employee,
        "employee_name": emp_name,
        "department": emp_dept,
        "designation": emp_desig,
        "similarity": round(match["similarity"], 4),
        "auto_action": auto_action,
        "punch_category": validation.get("punch_category"),
    }
