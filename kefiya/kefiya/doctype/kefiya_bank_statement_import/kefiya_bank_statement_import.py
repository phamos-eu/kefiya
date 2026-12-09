# Copyright (c) 2024, jHetzer and contributors
# For license information, please see license.txt

"""Import a statement file.

This document is a form and a status; the reading lives in
statement_formats.py and the booking in statement_import.py.

It used to hold both, twice: two near-identical methods that differed only in
the file's encoding, each with its own amount parser -- one of which divided
by a hundred whenever an amount carried no decimal separator. The encoding is
now handled once, the layout that needed them is declared as a profile, and
those 250 lines are gone with the bug in them.

The original (phamos, November 2026) added a second way beside it: a column
mapping for any CSV, with templates, a preview and Journal Entries as a
target, run in the background. Both are here; start_import picks by what it
is given. The original's fixed-position fallback for unknown files is not --
it is the code described above, and an unknown file now asks for a mapping.
"""

import csv
import hashlib
import json
import os

import chardet
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_files_path, strip_html
from frappe.utils.background_jobs import is_job_enqueued
from frappe.utils.synchronization import filelock

from kefiya.utils import auszug_einlesen, statement_import
from kefiya.utils.statement_import import importer, reader
from kefiya.utils.statement_import import mapping as statement_mapping
from kefiya.utils.statement_import import templates as statement_templates
from kefiya.utils.statement_import.guess import guess_mapping
from kefiya.utils.statement_import.presets import (  # noqa: F401 - imported from here by tests
	DKB_GIRO,
	DKB_HEADERS,
	DKB_VISA,
	PAYPAL,
	PAYPAL_COLUMNS,
	PRESETS,
)
from kefiya.utils.statement_import.transform import parse_german_amount, transform

#: The built-in mappings for which this app has a profile of its own, made for
#: the same export. Those profiles read it; the mapping is for the rest.
OWN_PROFILE_FOR = {DKB_GIRO: "dkb_giro", DKB_VISA: "dkb_visa"}

PREVIEW_SAMPLE_ROWS = 15
PREVIEW_MAX_ROWS = 500
IMPORT_LOG_LIMIT = 2000
IMPORT_TIMEOUT = 60 * 60
MAX_ROW_ACCOUNTS = 5000
PROGRESS_EVERY = 10


def detect_format(rawdata):
	"""Return the format of an export with a known header row, else the encoding chardet detects."""
	statement_format, _header_index = find_header(rawdata)
	if statement_format:
		return statement_format
	return chardet.detect(rawdata)['encoding']


def find_header(rawdata):
	"""Return (format, index of the header row) for a known header in the first lines, else (None, None)."""
	try:
		text = rawdata.decode('utf-8-sig')
	except UnicodeDecodeError:
		return None, None
	lines = text.splitlines()[:10]
	for index, row in enumerate(csv.reader(lines, delimiter=';')):
		cells = [cell.strip() for cell in row]
		for statement_format, header in DKB_HEADERS.items():
			if cells == header:
				return statement_format, index
	# A PayPal export starts with its header row and is separated by commas
	paypal_header = next(csv.reader(lines[:1]), [])
	if set(PAYPAL_COLUMNS) <= {cell.strip() for cell in paypal_header}:
		return PAYPAL, 0
	return None, None


def parse_statement(rawdata, errors=None):
	"""Return the transactions of a DKB or PayPal export as dicts, by the built-in mapping.

	DKB rows whose status is not 'Gebucht' (e.g. 'Vorgemerkt') are pending and left out,
	as are PayPal's 'Memo' rows. A row that can't be read (bad date or amount, missing
	columns) raises ValueError, unless an `errors` list is given: then the row is skipped
	and (file line, message) is appended.
	"""
	statement_format, header_index = find_header(rawdata)
	preset = statement_mapping.validate(PRESETS[statement_format])
	table = reader.read(rawdata, delimiter=preset['delimiter'], header_row=header_index)
	result = transform(table, preset)
	if result['errors']:
		if errors is None:
			raise ValueError(result['errors'][0][1])
		errors.extend(result['errors'])
	return [transaction for _line, transaction in result['transactions']]


class KefiyaBankStatementImport(Document):

	def read_file(self) -> bytes:
		# get_file_from_url returns only the path of a File the user may read, and only
		# when it lies inside the site's files folders
		with open(self.get_file_from_url(self.import_file), 'rb') as f:  # nosemgrep
			return f.read()

	@frappe.whitelist()
	def plan_import(self, file_url: str, bank_account: str | None = None):
		"""Report what an import would do, without writing anything.

		A bulk insert of bookings is the kind of write that should be looked
		at before it happens, not explained afterwards: which format was
		recognised, how the first bookings were understood -- above all which
		way round the signs came out -- and how many rows are already present.
		"""
		frappe.has_permission(
			"Kefiya Bank Statement Import", ptype="read", doc=self, throw=True)
		summary = statement_import.plan(
			file_url, bank_account or self.bank_account)
		summary["same_file_imported_as"] = self.same_file_imported_as(
			summary.get("file_hash"))
		return statement_import.without_entries(summary)

	@frappe.whitelist()
	def get_preview(self, mapping: str | dict | None = None, template: str | None = None,
					import_as: str | None = None):
		"""Show what an import with this mapping would do; nothing is written.

		Without a mapping, the given template is used, else the one that fits the file,
		else a mapping guessed from the column names.
		"""
		self.check_permission('read')
		rawdata = self.read_file()
		candidates = statement_templates.get_candidates()
		template_key = None
		if mapping:
			clean = statement_mapping.validate(mapping)
			template_key = template
		elif template:
			candidate = next((c for c in candidates if c['key'] == template), None)
			if not candidate:
				frappe.throw(_('Template {0} not found.').format(template))
			fitting = statement_templates.suggest(rawdata, [candidate])
			clean = (fitting or candidate)['mapping']
			template_key = template
		else:
			fitting = statement_templates.suggest(rawdata, candidates)
			if fitting:
				clean, template_key = fitting['mapping'], fitting['key']
			else:
				clean = guess_mapping(reader.read(rawdata))

		table = reader.read(rawdata, clean.get('delimiter'), clean.get('header_row'))
		clean = dict(clean, delimiter=table['delimiter'], header_row=table['header_row'])
		preview = {
			'file': {
				'encoding': table['encoding'],
				'delimiter': table['delimiter'],
				'header_row': table['header_row'],
				'header': table['header'],
				'sample': [{'line': line, 'cells': row} for line, row in table['rows'][:PREVIEW_SAMPLE_ROWS]],
				'row_count': len(table['rows']),
			},
			'templates': [{'key': c['key'], 'label': c['label'], 'builtin': c['builtin']} for c in candidates],
			'template': template_key,
			'mapping': clean,
			'mapping_error': None,
			'rows': [],
			'totals': {},
			'options': {
				'targets': statement_mapping.COLUMN_TARGETS,
				'date_formats': statement_mapping.DATE_FORMATS,
				'number_formats': statement_mapping.NUMBER_FORMATS,
			},
		}
		try:
			clean = statement_mapping.validate(clean, table['header'])
		except statement_mapping.MappingError as e:
			preview['mapping_error'] = str(e)
			return preview

		result = transform(table, clean)
		entries = importer.classify(
			result['transactions'], result['errors'], self.bank_account, import_as or self.import_as or importer.BANK_TRANSACTION
		)
		preview['rows'] = [preview_row(entry) for entry in entries[:PREVIEW_MAX_ROWS]]
		preview['totals'] = preview_totals(entries, result['skipped'])
		preview['totals']['other_transactions_in_period'] = other_transactions_in_period(self.bank_account, entries)
		return preview

	@frappe.whitelist(methods=["POST"])
	def start_import(self, file_url: str | None = None, bank_account: str | None = None,
					 company: str | None = None, mapping: str | dict | None = None,
					 template: str | None = None, import_as: str | None = None,
					 counter_account: str | None = None, fee_account: str | None = None,
					 row_accounts: str | dict | None = None):
		"""Import this doc's file into this doc's bank account.

		Two ways, one entry point:

		- with a column mapping or a template (the wizard), or into Journal
		  Entries: the original's mapped import, run in the background;
		- otherwise by the format the file is recognised as (camt.053, MT940,
		  the bank profiles) -- see start_profile_import.

		The first three arguments come from the client and are only checked
		against the doc, so a caller cannot import another file or into another
		account (taken over from the original, #61).
		"""
		self.check_start(file_url, bank_account, company)
		if mapping or template or (import_as and import_as != importer.BANK_TRANSACTION) or self.only_a_preset_reads_it():
			return self.start_mapped_import(mapping, template, import_as, counter_account, fee_account, row_accounts)
		return self.start_profile_import()

	def only_a_preset_reads_it(self):
		"""A file the original's built-in mappings recognise by its header, and
		no profile of ours is made for: a PayPal export.

		Our generic sepa_csv profile does take a PayPal export -- and reads none
		of its rows. Where we have a profile made for the format (the two DKB
		exports), that profile stays in charge.
		"""
		rawdata = self.read_file()
		preset = find_header(rawdata)[0]
		return bool(preset) and statement_import.format_of(rawdata) != OWN_PROFILE_FOR.get(preset)

	def check_start(self, file_url, bank_account, company):
		"""Throw unless this import may start: for both ways, before they part."""
		# frm.call sends the whole form, and run_doc_method builds this doc from it, so its
		# file, bank account and company are the client's. Only the saved values count.
		self.reload()
		self.check_permission('write')
		for value, fieldname in ((file_url, 'import_file'), (bank_account, 'bank_account'), (company, 'company')):
			if value and value != self.get(fieldname):
				frappe.throw(_('{0} does not match this import.').format(_(self.meta.get_label(fieldname))))
		if self.status in ('Queued', 'In Progress') and is_job_enqueued(self.job_id()):
			frappe.throw(_('This import is running already.'))
		# A file read by its format is no reason to import into another company's bank
		# account; the check used to sit on the mapped way only.
		if frappe.db.get_value('Bank Account', self.bank_account, 'company') != self.company:
			frappe.throw(_('Bank Account {0} does not belong to company {1}.').format(self.bank_account, self.company))

	def start_mapped_import(self, mapping, template, import_as, counter_account, fee_account, row_accounts):
		"""The wizard's way: a column mapping, checked here and run in the background."""
		rawdata = self.read_file()
		mapping, template = self.resolve_mapping(rawdata, mapping, template)
		settings = self.check_import(rawdata, mapping, import_as, counter_account, fee_account, row_accounts)
		settings.update({
			'template': template,
			'file_hash': hashlib.sha256(rawdata).hexdigest(),
			'status': 'Queued',
			'payload_count': 0,
			'imported_records': 0,
			'skipped_records': 0,
			'failed_records': 0,
			'import_log': None,
		})
		self.db_set(settings)
		self.publish_status()
		frappe.enqueue(
			run_import,
			queue='long',
			timeout=IMPORT_TIMEOUT,
			job_id=self.job_id(),
			deduplicate=not frappe.flags.in_test,
			enqueue_after_commit=not frappe.flags.in_test,
			now=bool(frappe.flags.in_test),
			docname=self.name,
		)

	@staticmethod
	def resolve_mapping(rawdata, mapping, template):
		"""The mapping to import with, and the template it came from.

		Given as is; else the template's, fitted to this file; else the built-in
		one for a DKB or PayPal export recognised by its header.
		"""
		if mapping:
			return mapping, template
		if template:
			candidate = statement_templates.get_candidate(template)
			if not candidate:
				frappe.throw(_('Template {0} not found.').format(template))
			return (statement_templates.suggest(rawdata, [candidate]) or candidate)['mapping'], template
		statement_format, header_index = find_header(rawdata)
		if not statement_format:
			frappe.throw(_('Choose a column mapping for this file.'))
		return (dict(PRESETS[statement_format], header_row=header_index),
				statement_templates.BUILTIN_PREFIX + statement_format)

	def start_profile_import(self):
		"""Book the file by the format it was recognised as (camt.053, MT940,
		the bank profiles of statement_formats). Synchronous, as it always was.

		The company comes from each booking's own Bank Account -- a file
		covering twenty accounts covers a dozen companies with them, and one
		field on this form cannot speak for all of them.
		"""
		summary = statement_import.plan(
			self.import_file, self.bank_account, dry_run=False)

		# The import log: what was read, how it was recognised, and what
		# became of every row. Written before the status, so an import that
		# ends in "Error" still names the file it could not read.
		self.db_set({
			"file_hash": summary.get("file_hash"),
			"file_format": summary.get("label") or summary.get("format"),
			"payload_count": summary.get("total") or 0,
			"imported_records": summary.get("created") or 0,
			"duplicate_records": summary.get("duplicates") or 0,
			"skipped_records": summary.get("skipped") or 0,
		})

		# One status, set once. It used to be set to Error or Partial Success
		# and then overwritten with Success whenever no line was unreadable.
		if not summary.get("profile"):
			self.update_status('Error')
		elif any(summary.get(key) for key in (
				"failed", "unreadable", "currency_mismatch")):
			self.update_status('Partial Success')
		else:
			self.update_status('Success')

		if summary.get("unreadable_lines"):
			# Skipped, not guessed at -- and said where, so the row can be
			# found in the file.
			frappe.msgprint(_(
				"These lines could not be read and were skipped: {0}"
			).format(", ".join(str(n) for n in summary["unreadable_lines"])))

		if self.submit_after_success:
			# Deliberately not submitted. Submitting a booking is an approval,
			# and an approval is given at the document, not by a checkbox on an
			# import that ran unattended. Said out loud rather than ignored, so
			# the setting does not look as if it worked.
			frappe.msgprint(_(
				"{0} bookings were created as drafts. Submitting them is left"
				" to the Bank Transaction list."
			).format(summary.get("created") or 0))

		return statement_import.without_entries(summary)

	def job_id(self):
		return f'kefiya_statement_import::{self.name}'

	def check_import(self, rawdata, mapping, import_as, counter_account, fee_account, row_accounts) -> dict:
		"""Throw unless the mapping fits the file and the target can be booked; return the settings to keep."""
		try:
			clean = statement_mapping.validate(mapping)
			table = reader.read(rawdata, clean.get('delimiter'), clean.get('header_row'))
			clean = statement_mapping.validate(
				dict(clean, delimiter=table['delimiter'], header_row=table['header_row']), table['header'])
		except statement_mapping.MappingError as e:
			frappe.throw(str(e), title=_('Invalid column mapping'))

		import_as = import_as or self.import_as or importer.BANK_TRANSACTION
		if import_as not in importer.TARGETS:
			frappe.throw(_('Unknown import target: {0}').format(import_as))
		row_accounts = load_row_accounts(row_accounts)

		if import_as == importer.JOURNAL_ENTRY:
			bank = importer.bank_account_details(self.bank_account, self.company)
			importer.check_journal_entry_setup(
				self.company, bank, counter_account, fee_account, row_accounts, False)
			if row_accounts:
				ids = {transaction['transaction_id'] for _line, transaction in transform(table, clean)['transactions']}
				unknown = [transaction_id for transaction_id in row_accounts if transaction_id not in ids]
				if unknown:
					frappe.throw(_('These rows are not in the file: {0}').format(', '.join(unknown[:5])))
		else:
			counter_account = fee_account = None
			row_accounts = {}

		return {
			'mapping': json.dumps(clean, ensure_ascii=False),
			'import_as': import_as,
			'counter_account': counter_account,
			'fee_account': fee_account,
			'row_accounts': json.dumps(row_accounts) if row_accounts else None,
		}

	def run(self):
		"""Import the file by the mapping kept on the doc; runs as a background job."""
		self.db_set('status', 'In Progress')
		self.publish_status()
		entries = []
		try:
			rawdata = self.read_file()
			if hashlib.sha256(rawdata).hexdigest() != self.file_hash:
				frappe.throw(_('The file was changed after the import was started.'))
			# Checked again: the doc may have been changed since the import was started
			self.check_import(rawdata, self.mapping, self.import_as, self.counter_account, self.fee_account,
							  self.row_accounts)
			clean = statement_mapping.validate(self.mapping)
			table = reader.read(rawdata, clean.get('delimiter'), clean.get('header_row'))
			result = transform(table, clean)

			# One import per bank account at a time, so two of them cannot both find a row new
			with filelock(f'kefiya_statement_import_{frappe.scrub(self.bank_account)}', timeout=IMPORT_TIMEOUT):
				entries = importer.classify(result['transactions'], result['errors'], self.bank_account, self.import_as)
				self.db_set('payload_count', len(result['transactions']) + len(result['errors']))
				self.import_entries(entries, load_row_accounts(self.row_accounts))
		except Exception as e:
			if not frappe.flags.in_test:
				frappe.db.rollback()
			self.finish(entries, [{'line': None, 'status': importer.ERROR, 'message': strip_html(str(e))}])
			if not isinstance(e, frappe.ValidationError):
				frappe.log_error(title=_('Bank statement import {0} failed').format(self.name))
			return
		self.finish(entries, [])

	def import_entries(self, entries, row_accounts):
		journal_entries = self.import_as == importer.JOURNAL_ENTRY
		bank = importer.bank_account_details(self.bank_account, self.company)
		# Drafts, as in the format import: submitting is an approval, given at
		# the document by a person, not by a checkbox on an unattended import.
		# finish() says so when the checkbox is set.
		submit = False
		total = len(entries)
		for index, entry in enumerate(entries):
			if entry['status'] == importer.NEW:
				transaction = entry['transaction']
				savepoint = 'kefiya_statement_row'
				frappe.db.savepoint(savepoint)
				try:
					if journal_entries:
						account = importer.counter_account_for(
							transaction, self.counter_account, self.fee_account, row_accounts)
						name = importer.make_journal_entry(transaction, bank, self.company, account, submit)
					else:
						name = importer.make_bank_transaction(transaction, self.bank_account, self.company, submit)
					entry.update(status=importer.IMPORTED, doctype=self.import_as, name=name)
				except Exception as e:
					# A failed submit must not leave a half-written document behind
					frappe.db.rollback(save_point=savepoint)
					entry.update(status=importer.ERROR, message=strip_html(str(e)) or type(e).__name__)
				# Each row is its own document: keep the rows done so far, even if the
				# background job dies later, and let the progress shown in the form be true
				if not frappe.flags.in_test:
					frappe.db.commit()  # nosemgrep
			if (index + 1) % PROGRESS_EVERY == 0 or index + 1 == total:
				frappe.publish_realtime(
					'kefiya_statement_import_progress',
					{'docname': self.name, 'current': index + 1, 'total': total},
					user=frappe.session.user,
				)

	def finish(self, entries, extra_log):
		def count(status):
			return sum(1 for entry in entries if entry['status'] == status)

		imported, failed = count(importer.IMPORTED), count(importer.ERROR) + len(extra_log)
		# Problems first, so they are within the limit
		log = extra_log + [import_log_row(entry) for entry in entries if entry['status'] != importer.IMPORTED]
		log += [import_log_row(entry) for entry in entries if entry['status'] == importer.IMPORTED]
		self.db_set({
			'imported_records': imported,
			'skipped_records': count(importer.DUPLICATE) + count(importer.SKIPPED),
			'failed_records': failed,
			'import_log': json.dumps(log[:IMPORT_LOG_LIMIT], ensure_ascii=False, default=str),
			'status': 'Success' if not failed else ('Partial Success' if imported else 'Error'),
		})
		self.publish_status()
		if imported and self.submit_after_success:
			frappe.publish_realtime(
				'msgprint',
				_('{0} documents were created as drafts. Submitting them is left to their list.').format(imported),
				user=frappe.session.user, after_commit=True,
			)

	def publish_status(self):
		frappe.publish_realtime(
			'update_import_status', {'docname': self.name, 'status': self.status},
			user=frappe.session.user, after_commit=True,
		)

	def update_status(self, status):
		self.db_set('status', status)
		self.publish_status()

	@frappe.whitelist()
	def plan_rebuild(self, file_url: str, bank_account: str | None = None):
		"""What rebuilding the account from this statement would do.

		Not an import: an import adds what is missing and keeps what is
		there. A rebuild replaces the account's bookings for the period the
		statement speaks for, and says beforehand how many go and how many
		come -- see auszug_einlesen.
		"""
		frappe.has_permission(
			"Kefiya Bank Statement Import", ptype="write", doc=self, throw=True)
		return auszug_einlesen.plan(file_url, bank_account or self.bank_account)

	@frappe.whitelist()
	def start_rebuild(self, file_url: str, bank_account: str | None = None):
		frappe.has_permission(
			"Kefiya Bank Statement Import", ptype="write", doc=self, throw=True)
		return auszug_einlesen.start(
			file_url, bank_account or self.bank_account, docname=self.name)

	def same_file_imported_as(self, file_hash):
		"""Earlier imports of exactly this file, by content.

		Not a refusal: the duplicate check would hold every row back anyway.
		But "this file was imported on Tuesday" is the faster answer to why
		nothing is new, and it is the one a reviewer of the log asks first.
		"""
		if not file_hash:
			return []
		return frappe.get_all(
			"Kefiya Bank Statement Import",
			filters={
				"file_hash": file_hash, "name": ["!=", self.name],
				"status": ["in", ["Success", "Partial Success"]]},
			pluck="name", limit=5)

	def get_file_from_url(self, file_url):
		"""Return the path of the uploaded File with this url; it must lie in the site's files folders."""
		file_name = frappe.db.get_value('File', {'file_url': file_url}, 'name') if file_url else None
		if not file_name:
			frappe.throw(_('File not found: {0}').format(file_url))
		file_doc = frappe.get_doc('File', file_name)
		file_doc.check_permission('read')

		file_path = os.path.realpath(file_doc.get_full_path())
		files_folders = [os.path.realpath(get_files_path(is_private=is_private)) for is_private in (0, 1)]
		if not any(file_path.startswith(folder + os.sep) for folder in files_folders):
			frappe.throw(_('File not found: {0}').format(file_url))
		if not os.path.exists(file_path):
			frappe.throw(_('File not found: {0}').format(file_url))

		return file_path

	def format_amount_iso(self, amount):
		"""Split a German amount such as '"-1.234,56"' into [deposit, withdrawal].

		Kept for the original's tests; the import itself reads amounts in
		statement_formats.
		"""
		amount = parse_german_amount(amount.replace('"', ''))
		if amount >= 0:
			return [amount, 0]
		return [0, abs(amount)]


def run_import(docname):
	"""Background job of start_import."""
	frappe.get_doc('Kefiya Bank Statement Import', docname).run()


def load_row_accounts(row_accounts) -> dict:
	"""Return {transaction id: account} from the browser or the doc, checked for its shape."""
	if not row_accounts:
		return {}
	if isinstance(row_accounts, str):
		try:
			row_accounts = json.loads(row_accounts)
		except ValueError:
			frappe.throw(_('The row accounts are not valid JSON.'))
	if not isinstance(row_accounts, dict) or len(row_accounts) > MAX_ROW_ACCOUNTS or not all(
		isinstance(key, str) and isinstance(value, str) and value for key, value in row_accounts.items()
	):
		frappe.throw(_('The row accounts must map transaction ids to accounts.'))
	return row_accounts


def preview_row(entry) -> dict:
	row = {'line': entry['line'], 'status': entry['status'], 'message': entry['message']}
	transaction = entry['transaction']
	if transaction:
		row.update({key: transaction.get(key) for key in (
			'date', 'amount', 'currency', 'party_name', 'description', 'reference_number', 'party_iban',
			'transaction_id',
		)})
	return row


def preview_totals(entries, skipped_rows) -> dict:
	totals = {status: 0 for status in (importer.NEW, importer.DUPLICATE, importer.ERROR, importer.SKIPPED)}
	deposits = withdrawals = 0
	dates = []
	for entry in entries:
		totals[entry['status']] += 1
		transaction = entry['transaction']
		if transaction:
			dates.append(transaction['date'])
		if entry['status'] == importer.NEW:
			if transaction['amount'] > 0:
				deposits += transaction['amount']
			else:
				withdrawals -= transaction['amount']
	totals.update({
		'rows': len(entries),
		'filtered_rows': skipped_rows,
		'deposits': flt(deposits, 2),
		'withdrawals': flt(withdrawals, 2),
		'from_date': min(dates) if dates else None,
		'to_date': max(dates) if dates else None,
	})
	return totals


def other_transactions_in_period(bank_account, entries) -> int:
	"""Count Bank Transactions of the account in the file's period that no row of the file matches.

	FinTS imports and other files give rows other ids, so a row booked that way is not
	recognised as a duplicate; this count is a hint to look closer.
	"""
	transactions = [entry['transaction'] for entry in entries if entry['transaction']]
	if not transactions:
		return 0
	ids = {transaction['transaction_id'] for transaction in transactions}
	existing = frappe.get_all(
		'Bank Transaction',
		filters={
			'bank_account': bank_account,
			'docstatus': ['<', 2],
			'date': ['between', [min(t['date'] for t in transactions), max(t['date'] for t in transactions)]],
		},
		pluck='transaction_id',
	)
	return sum(1 for transaction_id in existing if transaction_id not in ids)


def import_log_row(entry) -> dict:
	"""One line of the import log: no file contents beyond the date, amount and id."""
	transaction = entry.get('transaction') or {}
	return {
		'line': entry.get('line'),
		'status': entry['status'],
		'message': entry.get('message') or '',
		'transaction_id': transaction.get('transaction_id'),
		'date': transaction.get('date'),
		'amount': transaction.get('amount'),
		'doctype': entry.get('doctype'),
		'name': entry.get('name'),
	}


@frappe.whitelist(methods=["POST"])
def save_import_template(template_name: str, mapping: str | dict,
						 header_columns: str | list | None = None):
	"""Save a column mapping as a template, or update the template of this name."""
	if isinstance(header_columns, str):
		header_columns = json.loads(header_columns)
	values = {
		'mapping': json.dumps(statement_mapping.load(mapping), ensure_ascii=False),
		'header_columns': '\n'.join(str(column) for column in (header_columns or [])[:200]),
	}
	if frappe.db.exists('Kefiya Statement Import Template', template_name):
		doc = frappe.get_doc('Kefiya Statement Import Template', template_name)
		doc.update(values)
		doc.save()
	else:
		doc = frappe.get_doc(dict(values, doctype='Kefiya Statement Import Template', template_name=template_name))
		doc.insert()
	return doc.name


def get_bank_account_data(IBAN):
	"""The party behind a counterparty IBAN, as (party, party_type)."""
	return statement_import.party_for_iban(IBAN)
