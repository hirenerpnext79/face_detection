import json
import re

import frappe
from frappe.utils import now_datetime, today

from hns_face_biometric.face_auth import (
    authenticate_face,
    check_today_attendance_status,
    enroll_employee_face,
    extract_coordinates,
    record_attendance_log,
    validate_biometric_setting,
    warmup_face_model,
)

EMPLOYEE_FIELDS = [
    "name",
    "employee_name",
    "status",
    "designation",
    "department",
    "branch",
    "company",
    "user_id",
    "default_shift",
]


@frappe.whitelist(allow_guest=True)
def get_employee_details(employee=None, current_user=0):
    try:
        if employee:
            return frappe.db.get_value("Employee", employee, EMPLOYEE_FIELDS, as_dict=True)

        if frappe.utils.cint(current_user):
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
            fields=EMPLOYEE_FIELDS,
            order_by="employee_name asc",
        )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_employee_details error")
        return None if (employee or frappe.utils.cint(current_user)) else []


@frappe.whitelist(allow_guest=True)
def warmup_model():
    return warmup_face_model()


@frappe.whitelist(allow_guest=True)
def enroll_face(employee, image_data, re_enroll=0):
    try:
        if not employee:
            frappe.throw("A valid Employee ID is required.")
        emp_info = get_employee_details(employee)
        if not emp_info:
            frappe.throw("A valid Employee ID is required.")
        if emp_info.status != "Active":
            frappe.throw("Only active employees can be enrolled.")
        return enroll_employee_face(emp_info, image_data, re_enroll=re_enroll)
    except frappe.ValidationError as e:
        frappe.clear_messages()
        return {"ok": False, "status": "error", "message": _get_clean_error_message(e)}
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: enroll_face failed")
        return {"ok": False, "status": "error", "message": f"Enrollment failed: {_get_clean_error_message(e)}"}


@frappe.whitelist(allow_guest=True)
def identify_employee(image_data):
    try:
        return authenticate_face(image_data, get_employee_details)
    except frappe.ValidationError as e:
        frappe.clear_messages()
        return {"ok": False, "matched": False, "message": _get_clean_error_message(e)}
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: identify_employee failed")
        return {"ok": False, "matched": False, "message": f"Face identification failed: {_get_clean_error_message(e)}"}


@frappe.whitelist(allow_guest=True)
def confirm_attendance():
    try:
        data = frappe.form_dict
        employee = data.get("employee")
        punch_category = data.get("punch_category")
        notes = (data.get("notes") or "").strip()
        similarity = data.get("similarity")

        final_log_type = (data.get("log_type") or "IN").upper()
        if final_log_type not in ("IN", "OUT"):
            final_log_type = "IN"

        eff_similarity = float(similarity) if similarity not in (None, "") else None
        if not employee:
            frappe.throw("Valid employee record is required.")
        emp_info = get_employee_details(employee)
        if not emp_info:
            frappe.throw("Valid employee record is required.")
        if emp_info.status != "Active":
            frappe.throw("Only active employees can check in/out.")

        default_settings = frappe.get_single("Hns Face Biometric Default Setting")
        if frappe.utils.cint(default_settings.required_notes) and not notes:
            frappe.throw("Notes are required.")

        validation = validate_biometric_setting(emp_info, final_log_type, punch_category=punch_category)
        if not validation.get("valid"):
            frappe.throw(validation.get("message") or "Biometric setting validation failed.")

        effective_category = punch_category or validation.get("punch_category")
        log_emp_name = emp_info.employee_name or emp_info.name
        log_record = record_attendance_log(
            employee=emp_info.name,
            log_type=final_log_type,
            similarity=eff_similarity,
            punch_category=effective_category,
            employee_name=log_emp_name,
            notes=notes,
            longitude=data.get("longitude"),
            latitude=data.get("latitude"),
            log=data.get("log"),
            designation=emp_info.designation,
            department=emp_info.department,
            resolve_employee_fn=get_employee_details,
        )

        return {
            "ok": True,
            "status": "success",
            "name": log_record.name,
            "employee": emp_info.name,
            "employee_name": log_emp_name,
            "log_type": final_log_type,
            "punch_category": punch_category or log_record.punch_category,
            "time": str(log_record.time),
            "similarity": round(eff_similarity, 4) if eff_similarity else None,
            "message": f"Successfully marked {final_log_type} for {log_emp_name}",
        }
    except frappe.ValidationError as e:
        frappe.clear_messages()
        return {"ok": False, "status": "error", "message": _get_clean_error_message(e)}
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: confirm_attendance failed")
        return {"ok": False, "status": "error", "message": f"Failed to record attendance: {_get_clean_error_message(e)}"}


@frappe.whitelist(allow_guest=True)
def record_rejected_punch():
    try:
        data = frappe.form_dict
        employee = data.get("employee")

        final_log_type = (data.get("log_type") or "IN").upper()
        if final_log_type not in ("IN", "OUT"):
            final_log_type = "IN"

        emp_info = get_employee_details(employee) if employee else None
        employee_name = (emp_info.employee_name or emp_info.name) if emp_info else "Unidentified Person"

        activity_dict, eff_latitude, eff_longitude = extract_coordinates(
            data.get("log"),
            data.get("latitude"),
            data.get("longitude"),
        )

        log_data = {
            "doctype": "Hns Face Biometric Log",
            "employee": emp_info.name if emp_info else None,
            "employee_name": employee_name,
            "department": emp_info.department if emp_info else None,
            "designation": emp_info.designation if emp_info else None,
            "log_type": final_log_type,
            "action": "Reject",
            "punch_category": data.get("punch_category") or "Attendance",
            "time": now_datetime(),
            "notes": data.get("reason") or "",
            "log": json.dumps(activity_dict, indent=2),
        }
        if eff_longitude:
            log_data["longitude"] = eff_longitude
        if eff_latitude:
            log_data["latitude"] = eff_latitude

        log_doc = frappe.get_doc(log_data)
        log_doc.insert(ignore_permissions=True)
        frappe.db.commit()

        return {
            "ok": True,
            "status": "success",
            "name": log_doc.name,
            "message": "Rejection logged successfully.",
        }
    except frappe.ValidationError as e:
        frappe.clear_messages()
        return {"ok": False, "status": "error", "message": _get_clean_error_message(e)}
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: record_rejected_punch failed")
        return {"ok": False, "status": "error", "message": f"Failed to record rejection log: {_get_clean_error_message(e)}"}


@frappe.whitelist(allow_guest=True)
def get_master_options():
    try:
        return {
            "designations": frappe.get_all("Designation", pluck="name", order_by="name asc"),
            "departments": frappe.get_all("Department", pluck="name", order_by="name asc"),
        }
    except Exception:
        return {"designations": [], "departments": []}


@frappe.whitelist(allow_guest=True)
def get_today_attendance(employee=None):
    try:
        if not employee:
            curr = get_employee_details(current_user=1)
            employee = curr.name if curr else None
        filters = {"action": ["!=", "Reject"], "time": [">=", f"{today()} 00:00:00"]}
        if employee:
            filters["employee"] = employee

        logs = frappe.get_all(
            "Hns Face Biometric Log",
            filters=filters,
            fields=["name", "employee", "employee_name", "log_type", "time", "similarity_score"],
            order_by="time asc",
            limit_page_length=50,
        )

        status = check_today_attendance_status(employee, logs=logs) if employee else {}
        return {
            "employee": employee,
            "logs": logs,
            "next_action": status.get("next_action") if employee else ("OUT" if logs and logs[-1].log_type == "IN" else "IN"),
            "already_completed": False,
            "message": None,
            "count": len(logs),
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_today_attendance failed")
        raise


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
            ["name", "employee", "employee_name", "active", "is_enrolled", "enrolled_on", "embedding"],
            as_dict=True,
        )

        if not profile:
            return {"enrolled": False, "employee": employee}

        enrolled_on_val = profile.enrolled_on
        if enrolled_on_val:
            try:
                enrolled_on_val = frappe.utils.format_datetime(enrolled_on_val, "dd-MM-yyyy hh:mm a")
            except Exception:
                enrolled_on_val = str(enrolled_on_val).split(".")[0]

        return {
            "enrolled": bool(profile.is_enrolled and profile.active and profile.embedding),
            "employee": profile.employee,
            "employee_name": profile.employee_name,
            "enrolled_on": enrolled_on_val,
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_face_profile_status failed")
        raise


@frappe.whitelist(allow_guest=True)
def get_kiosk_settings():
    try:
        default_settings = frappe.get_single("Hns Face Biometric Default Setting")
        mode = default_settings.mode or ""
        punch_category = default_settings.punching_category or ""
        if (not mode or not punch_category) and frappe.db.exists("DocType", "Hns Face Biometric Gate Punching"):
            gate_settings = frappe.get_single("Hns Face Biometric Gate Punching")
            mode = mode or gate_settings.mode or ""
            punch_category = punch_category or gate_settings.punch_category or ""
        return {
            "auto_detect": frappe.utils.cint(default_settings.auto_detect),
            "manual_mode": frappe.utils.cint(default_settings.manual_mode),
            "auto_confirm": frappe.utils.cint(default_settings.auto_confirm),
            "required_notes": frappe.utils.cint(default_settings.required_notes),
            "mode": mode or "IN",
            "punch_category": punch_category or "Attendance",
            "punching_category": punch_category or "Attendance",
            "refresh_log_seconds": frappe.utils.cint(default_settings.refresh_log_seconds),
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_kiosk_settings failed")
        return {
            "auto_detect": 0,
            "manual_mode": 1,
            "auto_confirm": 0,
            "required_notes": 0,
            "mode": "IN",
            "punch_category": "Attendance",
            "punching_category": "Attendance",
            "refresh_log_seconds": 10,
        }


@frappe.whitelist(allow_guest=True)
def update_kiosk_settings(
    auto_detect=None,
    manual_mode=None,
    auto_confirm=None,
    required_notes=None,
    mode=None,
    punch_category=None,
    refresh_log_seconds=None,
):
    try:
        default_settings = frappe.get_single("Hns Face Biometric Default Setting")
        if auto_detect is not None:
            default_settings.auto_detect = frappe.utils.cint(auto_detect)
        if manual_mode is not None:
            default_settings.manual_mode = frappe.utils.cint(manual_mode)
        if auto_confirm is not None:
            default_settings.auto_confirm = frappe.utils.cint(auto_confirm)
        if required_notes is not None:
            default_settings.required_notes = frappe.utils.cint(required_notes)
        if mode is not None:
            default_settings.mode = mode
        if punch_category is not None:
            default_settings.punching_category = punch_category
        if refresh_log_seconds is not None:
            default_settings.refresh_log_seconds = max(0, frappe.utils.cint(refresh_log_seconds))
        default_settings.save(ignore_permissions=True)

        frappe.db.commit()
        return {
            "ok": True,
            "auto_detect": frappe.utils.cint(default_settings.auto_detect),
            "manual_mode": frappe.utils.cint(default_settings.manual_mode),
            "auto_confirm": frappe.utils.cint(default_settings.auto_confirm),
            "required_notes": frappe.utils.cint(default_settings.required_notes),
            "mode": default_settings.mode or "IN",
            "punch_category": default_settings.punching_category or "Attendance",
            "punching_category": default_settings.punching_category or "Attendance",
            "refresh_log_seconds": frappe.utils.cint(default_settings.refresh_log_seconds),
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: update_kiosk_settings failed")
        raise


@frappe.whitelist(allow_guest=True)
def get_hns_face_biometric_logs(log_date=None, limit=50, employee=None):
    return _get_face_logs(log_date, limit, employee=employee)


@frappe.whitelist(allow_guest=True)
def get_face_biometric_logs(log_date=None, limit=50, employee=None):
    return _get_face_logs(log_date, limit, employee=employee)


@frappe.whitelist(allow_guest=True)
def get_hns_face_detection_logs(log_date=None, limit=50, employee=None):
    return _get_face_logs(log_date, limit, employee=employee)


@frappe.whitelist(allow_guest=True)
def get_face_detection_logs(log_date=None, limit=50, employee=None):
    return _get_face_logs(log_date, limit, employee=employee)


def _extract_reject_reason(notes):
    if not notes:
        return ""
    try:
        notes_obj = json.loads(notes)
        if isinstance(notes_obj, dict):
            return notes_obj.get("reject_reason") or notes_obj.get("reason", "")
        if isinstance(notes_obj, str):
            return notes_obj
    except Exception:
        pass
    return str(notes)


def _resolve_missing_employee_names(logs):
    missing_ids = list({row.employee for row in logs if row.employee and not row.employee_name})
    if not missing_ids:
        return {}
    rows = frappe.db.get_all(
        "Employee",
        filters={"name": ["in", missing_ids]},
        fields=["name", "employee_name"],
    )
    return {r.name: (r.employee_name or r.name) for r in rows}


def _get_face_logs(log_date=None, limit=50, employee=None):
    try:
        target_date = log_date or today()
        filters = {"time": ["between", [f"{target_date} 00:00:00", f"{target_date} 23:59:59"]]}
        if employee:
            filters["employee"] = employee
        logs = frappe.db.get_all(
            "Hns Face Biometric Log",
            filters=filters,
            fields=["name", "employee", "employee_name", "department", "designation", "time", "log_type", "punch_category", "action", "notes", "log"],
            order_by="time desc, creation desc",
            limit_page_length=frappe.utils.cint(limit) or 100,
        )

        employee_names = _resolve_missing_employee_names(logs)
        formatted_logs = []
        for row in logs:
            emp = row.employee
            emp_name = row.employee_name or employee_names.get(emp, emp)
            time_str = frappe.utils.format_time(row.time, "hh:mm:ss a") if row.time else ""
            is_rejected = (row.action == "Reject")
            formatted_logs.append({
                "name": row.name,
                "employee": emp,
                "employee_name": emp_name,
                "department": row.department or "",
                "designation": row.designation or "",
                "time": time_str,
                "log_type": row.log_type,
                "action": row.action or ("Reject" if is_rejected else "Confirm"),
                "category": row.punch_category or "Attendance",
                "is_rejected": is_rejected,
                "reject_reason": _extract_reject_reason(row.notes),
            })

        return {
            "ok": True,
            "date": target_date,
            "formatted_date": frappe.utils.formatdate(target_date),
            "logs": formatted_logs,
            "count": len(formatted_logs),
        }
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Hns Face Biometric: get_face_biometric_logs failed")
        return {
            "ok": False,
            "date": log_date or today(),
            "formatted_date": frappe.utils.formatdate(log_date or today()),
            "logs": [],
            "count": 0,
            "message": f"Failed to load attendance logs: {_get_clean_error_message(e)}",
        }


def _get_clean_error_message(e):
    error_msg = str(e)
    if "TimestampMismatchError" in repr(e) or "has been modified" in error_msg:
        match = re.search(r"Error: Document has been modified.*?Please refresh to get the latest document\.", error_msg)
        if match:
            return match.group(0)
        return "Document has been modified after you opened it. Please refresh to get the latest document."
    if "PermissionError" in repr(e) or "Does not have permission" in error_msg:
        return "Permission Denied: You do not have access to this document or printer."
    return error_msg
