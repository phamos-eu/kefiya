// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// The documents the bank handed over for this account, inside the form
// (field custom_bank_documents_html, set up by kefiya.setup.install).

frappe.ui.form.on("Bank Account", {
	refresh: function (frm) {
		const field = frm.fields_dict.custom_bank_documents_html;
		if (!field || frm.is_new() || !kefiya.bank_documents) return;
		kefiya.bank_documents.render(field.$wrapper, frm.doc.name);
	},
});
