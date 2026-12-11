import frappe
from frappe.model.document import Document
from frappe.utils import to_timedelta


class HnsFaceBiometricSetting(Document):
    def validate(self):
        self._validate_unique_scope()
        self._validate_shift_windows()

    def _validate_unique_scope(self):
        filters = {
            "company": self.company,
            "branch": self.branch,
            "department": self.department,
        }
        if self.name:
            filters["name"] = ["!=", self.name]
        existing = frappe.db.get_value("Hns Face Biometric Setting", filters, "name")
        if existing:
            frappe.throw(
                f"Hns Face Biometric Setting '{existing}' already exists for Company '{self.company}', Branch '{self.branch}', Department '{self.department}'."
            )

    def _validate_shift_windows(self):
        seen_by_category = {}
        for idx, row in enumerate(self.face_biometric_shift_setting or [], start=1):
            from_val = row.get("from")
            to_val = row.to
            if from_val in (None, "") or to_val in (None, ""):
                frappe.throw(f"Row #{idx}: From and To times are required.")

            from_sec = int(to_timedelta(str(from_val)).total_seconds()) % 86400
            to_sec = int(to_timedelta(str(to_val)).total_seconds()) % 86400
            if from_sec >= to_sec:
                frappe.throw(f"Row #{idx}: From time must be earlier than To time.")

            repeat_delay = float(row.repeat_delay or 0)
            if repeat_delay < 0:
                frappe.throw(f"Row #{idx}: Repeat Delay cannot be negative.")

            category = row.punching_category or "Attendance"
            key = (row.shift_type, category)
            for prev_idx, prev_from, prev_to in seen_by_category.get(key, []):
                if from_sec < prev_to and to_sec > prev_from:
                    frappe.throw(
                        f"Row #{idx} ({row.shift_type} - {category}) overlaps with Row #{prev_idx}."
                    )
            seen_by_category.setdefault(key, []).append((idx, from_sec, to_sec))
