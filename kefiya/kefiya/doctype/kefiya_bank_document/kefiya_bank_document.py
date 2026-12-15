# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from kefiya.utils import bank_documents


class KefiyaBankDocument(Document):
	def validate(self):
		# A record entered by hand gets its key and title the same way a
		# fetched one does, so the next fetch recognises it.
		if not self.document_key:
			self.document_key = bank_documents.document_key(
				self.bank_account, self.document_kind,
				year=self.statement_year, number=self.statement_number,
				external_id=None, content_hash=self.name)
		if not self.title:
			self.title = bank_documents.default_title(
				self.document_kind, self.statement_year,
				self.statement_number, self.period_from, self.period_to)
