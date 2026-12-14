import re

import frappe
from frappe.utils import cint, format_datetime, format_time, formatdate, now_datetime, today

from hns_face_biometric.face_auth import (
    attach_device_telemetry,
    authenticate_face,
    enroll_employee_face,
    record_attendance_log,
    validate_biometric_setting,
    warmup_face_model,
)

EMPLOYEE_FIELDS = (
    "name",
    "employee_name",
    "status",
    "designation",
    "department",
    "branch",
    "company",
    "user_id",
    "default_shift",
)

DEFAULT_KIOSK_SETTINGS = {
    "is_face_biometric_setting_apply": 1,
    "auto_detect": 0,
    "manual_mode": 1,
    "auto_confirm": 0,
    "required_notes": 0,
    "mode": "IN",
    "punch_category": "Attendance",
    "refresh_log_seconds": 10,
}


def _success_response(message="", data=None):
    res = {"ok": True, "message": message}
    if data is not None:
        res["data"] = data
    return res


def _error_response(message="", details=None, extra=None):
    res = {"ok": False, "message": message}
    if details:
        res["details"] = details
    if extra:
        res.update(extra)
    return res


def _get_clean_error_message(e):
    error_msg = str(e)
    if "TimestampMismatchError" in repr(e) or "has been modified" in error_msg:
        match = re.search(r"Error: Document has been modified.*?Please refresh to get the latest document\.", error_msg)
        return match.group(0) if match else "Document has been modified after you opened it. Please refresh to get the latest document."
    if "PermissionError" in repr(e) or "Does not have permission" in error_msg:
        return "Permission Denied: You do not have access to this document."
    return error_msg


def _handle_api_error(e, log_title, prefix="", extra=None):
    if isinstance(e, frappe.ValidationError):
        frappe.clear_messages()
        return _error_response(_get_clean_error_message(e), extra=extra)
    frappe.log_error(frappe.get_traceback(), log_title)
    return _error_response(f"{prefix}{_get_clean_error_message(e)}", extra=extra)


def _normalize_log_type(value, default=None):
    action = (value or "").strip().upper()
    return action if action in ("IN", "OUT") else default


def _get_active_employee(employee, missing_msg, inactive_msg):
    emp_info = get_employee_details(employee) if employee else None
    if not emp_info:
        frappe.throw(missing_msg)
    if emp_info.status != "Active":
        frappe.throw(inactive_msg)
    return emp_info


@frappe.whitelist(allow_guest=True)
def get_employee_details(employee=None, current_user=0):
    try:
        if employee:
            return frappe.db.get_value("Employee", employee, EMPLOYEE_FIELDS, as_dict=True)

        if cint(current_user):
            if not frappe.session.user or frappe.session.user == "Guest":
                return None
            return frappe.db.get_value(
                "Employee",
                {"user_id": frappe.session.user, "status": "Active"},
                EMPLOYEE_FIELDS,
                as_dict=True,
            )

        return frappe.db.get_all(
            "Employee",
            filters={"status": "Active"},
            fields=list(EMPLOYEE_FIELDS),
            order_by="employee_name asc",
        )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_employee_details error")
        return None if (employee or cint(current_user)) else []


@frappe.whitelist(allow_guest=True)
def warmup_model():
    return warmup_face_model()


@frappe.whitelist(allow_guest=True)
def enroll_face(employee, image_data, re_enroll=0):
    try:
        emp_info = _get_active_employee(
            employee,
            "A valid Employee ID is required.",
            "Only active employees can be enrolled.",
        )
        return enroll_employee_face(emp_info, image_data, re_enroll=re_enroll)
    except Exception as e:
        return _handle_api_error(e, "Hns Face Biometric: enroll_face failed", prefix="Enrollment failed: ")


@frappe.whitelist(allow_guest=True)
def identify_employee(image_data, punch_category=None, log_type=None):
    try:
        return authenticate_face(
            image_data,
            get_employee_details,
            punch_category=punch_category,
            log_type=log_type,
        )
    except Exception as e:
        return _handle_api_error(
            e,
            "Hns Face Biometric: identify_employee failed",
            prefix="Face identification failed: ",
            extra={"matched": False},
        )


@frappe.whitelist(allow_guest=True)
def confirm_attendance():
    try:
        data = frappe.form_dict
        emp_info = _get_active_employee(
            data.get("employee"),
            "Valid employee record is required.",
            "Only active employees can check in/out.",
        )
        notes = (data.get("notes") or "").strip()
        default_settings = frappe.get_cached_doc("Hns Face Biometric Default Setting")
        if cint(default_settings.required_notes) and not notes:
            frappe.throw("Notes are required.")

        requested_log_type = _normalize_log_type(data.get("log_type"))
        punch_category = data.get("punch_category")

        validation = validate_biometric_setting(emp_info, requested_log_type, punch_category=punch_category)
        if not validation.get("valid"):
            return _error_response(
                validation.get("message") or "Biometric setting validation failed.",
                details=validation.get("details"),
            )

        final_log_type = validation.get("next_action") or "IN"
        effective_category = validation.get("punch_category") or punch_category
        log_emp_name = emp_info.employee_name or emp_info.name
        similarity = data.get("similarity")

        log_record = record_attendance_log(
            employee=emp_info.name,
            log_type=final_log_type,
            similarity=float(similarity) if similarity not in (None, "") else None,
            punch_category=effective_category,
            employee_name=log_emp_name,
            notes=notes,
            longitude=data.get("longitude"),
            latitude=data.get("latitude"),
            log=data.get("log"),
            designation=emp_info.designation,
            department=emp_info.department,
            battery_percentage=data.get("battery_percentage"),
            ip_address=data.get("ip_address"),
        )
        return _success_response(
            f"Successfully marked {final_log_type} for {log_emp_name}",
            {
                "name": log_record.name,
                "employee": emp_info.name,
                "log_type": final_log_type,
                "punch_category": log_record.punch_category,
            },
        )
    except Exception as e:
        return _handle_api_error(e, "Hns Face Biometric: confirm_attendance failed", prefix="Failed to record attendance: ")


@frappe.whitelist(allow_guest=True)
def record_rejected_punch():
    try:
        data = frappe.form_dict
        employee = data.get("employee")
        emp_info = get_employee_details(employee) if employee else None

        log_data = attach_device_telemetry(
            {
                "doctype": "Hns Face Biometric Log",
                "employee": emp_info.name if emp_info else None,
                "employee_name": (emp_info.employee_name or emp_info.name) if emp_info else "Unidentified Person",
                "department": emp_info.department if emp_info else None,
                "designation": emp_info.designation if emp_info else None,
                "log_type": _normalize_log_type(data.get("log_type"), default="IN"),
                "action": "Reject",
                "punch_category": data.get("punch_category") or "Attendance",
                "time": now_datetime(),
                "notes": data.get("reason") or "",
            },
            log_input=data.get("log"),
            latitude=data.get("latitude"),
            longitude=data.get("longitude"),
            battery_percentage=data.get("battery_percentage"),
            ip_address=data.get("ip_address"),
        )
        log_doc = frappe.get_doc(log_data)
        log_doc.insert(ignore_permissions=True)
        frappe.db.commit()
        return _success_response("Rejection logged successfully.", {"name": log_doc.name})
    except Exception as e:
        return _handle_api_error(e, "Hns Face Biometric: record_rejected_punch failed", prefix="Failed to record rejection log: ")


@frappe.whitelist(allow_guest=True)
def get_face_profile_status(employee=None):
    try:
        if not employee:
            curr = get_employee_details(current_user=1)
            employee = curr.name if curr else None
        if not employee:
            frappe.throw("Employee is required.")

        profile = frappe.db.get_value(
            "Hns Face Biometric Employee Profile",
            {"employee": employee},
            ["employee", "active", "is_enrolled", "enrolled_on", "embedding"],
            as_dict=True,
        )
        if not profile:
            return {"ok": True, "enrolled": False, "employee": employee}

        enrolled_on_val = profile.enrolled_on
        if enrolled_on_val:
            try:
                enrolled_on_val = format_datetime(enrolled_on_val, "dd-MM-yyyy hh:mm a")
            except Exception:
                enrolled_on_val = str(enrolled_on_val).split(".")[0]

        return {
            "ok": True,
            "enrolled": bool(profile.is_enrolled and profile.active and profile.embedding),
            "employee": profile.employee,
            "enrolled_on": enrolled_on_val,
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_face_profile_status failed")
        raise


@frappe.whitelist(allow_guest=True)
def get_kiosk_settings():
    try:
        default_settings = frappe.get_cached_doc("Hns Face Biometric Default Setting")
        return {
            "is_face_biometric_setting_apply": cint(default_settings.is_face_biometric_setting_apply),
            "auto_detect": cint(default_settings.auto_detect),
            "manual_mode": cint(default_settings.manual_mode),
            "auto_confirm": cint(default_settings.auto_confirm),
            "required_notes": cint(default_settings.required_notes),
            "mode": default_settings.mode or "IN",
            "punch_category": default_settings.punching_category or "Attendance",
            "refresh_log_seconds": cint(default_settings.refresh_log_seconds),
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_kiosk_settings failed")
        return dict(DEFAULT_KIOSK_SETTINGS)


@frappe.whitelist(allow_guest=True)
def get_hns_face_biometric_logs(log_date=None, limit=50, employee=None):
    try:
        target_date = log_date or today()
        filters = {"time": ["between", [f"{target_date} 00:00:00", f"{target_date} 23:59:59"]]}
        if employee:
            filters["employee"] = employee

        logs = frappe.db.get_all(
            "Hns Face Biometric Log",
            filters=filters,
            fields=["name", "employee", "employee_name", "time", "log_type", "punch_category", "action"],
            order_by="time desc, creation desc",
            limit_page_length=cint(limit) or 100,
        )
        formatted_logs = [
            {
                "name": row.name,
                "employee": row.employee,
                "employee_name": row.employee_name or row.employee,
                "time": format_time(row.time, "hh:mm:ss a") if row.time else "",
                "log_type": row.log_type,
                "category": row.punch_category or "Attendance",
                "is_rejected": row.action == "Reject",
            }
            for row in logs
        ]
        return {
            "ok": True,
            "formatted_date": formatdate(target_date),
            "logs": formatted_logs,
            "count": len(formatted_logs),
        }
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_face_biometric_logs failed")
        return _error_response(
            f"Failed to load attendance logs: {_get_clean_error_message(e)}",
            extra={"logs": [], "count": 0},
        )
