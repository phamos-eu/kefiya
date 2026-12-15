// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt

frappe.ui.form.on("Kefiya Bank Document", {
	refresh: function (frm) {
		const field = frm.fields_dict.preview;
		if (!field || frm.is_new()) return;
		if (frm.doc.file && (frm.doc.file_format || "").toUpperCase() === "PDF") {
			field.$wrapper.html(`<iframe src="${encodeURI(frm.doc.file)}"
				style="width:100%;min-height:700px;border:0"></iframe>`);
		} else {
			field.$wrapper.empty();
		}
		if (!frm.doc.read_on) {
			frappe.call({
				method: "kefiya.utils.bank_documents.mark_read",
				args: { name: frm.doc.name },
			});
		}
		if (frm.doc.bank_account) {
			frm.add_custom_button(__("All documents of this account"), function () {
				kefiya.bank_documents.open(frm.doc.bank_account, frm.doc.name);
			});
		}
	},
});
