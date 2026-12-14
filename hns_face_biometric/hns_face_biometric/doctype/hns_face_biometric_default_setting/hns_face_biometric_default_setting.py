# Copyright (c) 2026, Hns Face Biometric and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import cint


class HnsFaceBiometricDefaultSetting(Document):
	def validate(self):
		self._sync_mode_flags()
		self._validate_similarity_score()

	def _sync_mode_flags(self):
		if cint(self.is_face_biometric_setting_apply):
			self.manual_mode = 0
			self.auto_detect = 1
		elif cint(self.manual_mode):
			self.is_face_biometric_setting_apply = 0
			self.auto_detect = 0

	def _validate_similarity_score(self):
		if self.similarity_score is not None:
			score = float(self.similarity_score)
			if score <= 0 or score > 1:
				frappe.throw("Similarity Score must be greater than 0 and at most 1 (for example, 0.60).")
