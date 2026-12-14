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
    "is_admin_user": 0,
}


def _is_biometric_admin_user():
    user = frappe.session.user
    if not user or user == "Guest":
        return False
    try:
        default_settings = frappe.get_cached_doc("Hns Face Biometric Default Setting")
        admin_users = {
            row.user for row in (default_settings.hns_face_biometric_admin_user or []) if row.user
        }
        return user in admin_users
    except Exception:
        return False


def _api_error(err, title="", prefix="", extra=None):
    msg = str(err)
    if isinstance(err, frappe.ValidationError):
        frappe.clear_messages()
    elif isinstance(err, Exception):
        frappe.log_error(frappe.get_traceback(), title or "Hns Face Biometric: API error")
        msg = f"{prefix}{msg}"

    return {"ok": False, "message": msg, **(extra or {})}


def _normalize_log_type(value, default=None):
    action = (value or "").strip().upper()
    return action if action in ("IN", "OUT") else default


def _get_active_employee(employee, missing_msg, inactive_msg):
    emp = get_employee_details(employee) if employee else None
    if not emp:
        frappe.throw(missing_msg)
    if emp.status != "Active":
        frappe.throw(inactive_msg)
    return emp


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

        if not _is_biometric_admin_user():
            curr = get_employee_details(current_user=1)
            return [curr] if curr else []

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
        emp = _get_active_employee(
            employee,
            "A valid Employee ID is required.",
            "Only active employees can be enrolled.",
        )
        if not _is_biometric_admin_user():
            if not frappe.session.user or frappe.session.user == "Guest" or emp.user_id != frappe.session.user:
                frappe.throw("You do not have permission to enroll other employees.")
        return enroll_employee_face(emp, image_data, re_enroll=re_enroll)
    except Exception as e:
        return _api_error(e, "Hns Face Biometric: enroll_face failed", prefix="Enrollment failed: ")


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
        return _api_error(
            e,
            "Hns Face Biometric: identify_employee failed",
            prefix="Face identification failed: ",
        )


@frappe.whitelist(allow_guest=True)
def confirm_attendance():
    try:
        data = frappe.form_dict
        emp = _get_active_employee(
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

        validation = validate_biometric_setting(emp, requested_log_type, punch_category=punch_category)
        if not validation.get("valid"):
            return _api_error(
                validation.get("message") or "Biometric setting validation failed.",
                extra={"details": validation.get("details")} if validation.get("details") else None,
            )

        final_log_type = validation.get("next_action") or "IN"
        effective_category = validation.get("punch_category") or punch_category
        log_emp_name = emp.employee_name or emp.name

        log_record = record_attendance_log(
            emp,
            {
                **data,
                "log_type": final_log_type,
                "punch_category": effective_category,
                "notes": notes,
            },
        )
        return {
            "ok": True,
            "message": f"Successfully marked {final_log_type} for {log_emp_name}",
            "data": {
                "name": log_record.name,
                "employee": emp.name,
                "log_type": final_log_type,
                "punch_category": log_record.punch_category,
            },
        }
    except Exception as e:
        return _api_error(e, "Hns Face Biometric: confirm_attendance failed", prefix="Failed to record attendance: ")


@frappe.whitelist(allow_guest=True)
def record_rejected_punch():
    try:
        data = frappe.form_dict
        employee = data.get("employee")
        emp = get_employee_details(employee) if employee else None

        log_data = attach_device_telemetry(
            {
                "doctype": "Hns Face Biometric Log",
                "employee": emp.name if emp else None,
                "employee_name": (emp.employee_name or emp.name) if emp else "Unidentified Person",
                "department": emp.department if emp else None,
                "designation": emp.designation if emp else None,
                "log_type": _normalize_log_type(data.get("log_type"), default="IN"),
                "action": "Reject",
                "punch_category": data.get("punch_category") or "Attendance",
                "time": now_datetime(),
                "notes": data.get("reason") or "",
            },
            data,
        )
        log_doc = frappe.get_doc(log_data)
        log_doc.insert(ignore_permissions=True)
        frappe.db.commit()
        return {"ok": True, "message": "Rejection logged successfully.", "data": {"name": log_doc.name}}
    except Exception as e:
        return _api_error(e, "Hns Face Biometric: record_rejected_punch failed", prefix="Failed to record rejection log: ")


@frappe.whitelist(allow_guest=True)
def get_face_profile_status(employee=None):
    try:
        if not employee:
            curr = get_employee_details(current_user=1)
            employee = curr.name if curr else None
        if not employee:
            return {
                "ok": False,
                "enrolled": False,
                "employee": None,
                "message": "No active employee found for the current logged-in user.",
            }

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
            "is_admin_user": 1 if _is_biometric_admin_user() else 0,
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_kiosk_settings failed")
        return dict(DEFAULT_KIOSK_SETTINGS)


@frappe.whitelist(allow_guest=True)
def get_hns_face_biometric_logs(log_date=None, limit=50, employee=None):
    try:
        target_date = log_date or today()
        filters = {"time": ["between", [f"{target_date} 00:00:00", f"{target_date} 23:59:59"]]}
        if _is_biometric_admin_user():
            if employee:
                filters["employee"] = employee
        else:
            curr = get_employee_details(current_user=1)
            if not curr:
                return {
                    "ok": True,
                    "formatted_date": formatdate(target_date),
                    "logs": [],
                    "count": 0,
                }
            filters["employee"] = curr.name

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
        return _api_error(
            e,
            "Hns Face Biometric: get_face_biometric_logs failed",
            prefix="Failed to load attendance logs: ",
            extra={"logs": [], "count": 0},
        )
