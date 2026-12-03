// Copyright (c) 2019, jHetzer and contributors
// For license information, please see license.txt

frappe.ui.form.on('Kefiya Import', {
	onload: function(frm) {
		kefiya.interactive.progressbar(frm);
		if(frm.doc.docstatus == 1){
			frm.toggle_display("import_transaction",false);
			frm.toggle_display("import_details_section",true);
		}
		if(frm.doc.docstatus == 0 && !(frm.doc.to_date)){
			frm.set_value(
				"to_date",
				frappe.datetime.add_days(frappe.datetime.nowdate(),-1)
			);
		}
	},
	/* setup: function(frm) {
		frm.set_value(
			"to_date",
			frappe.datetime.add_days(frappe.datetime.nowdate(),-1)
		);
	},*/
	refresh: function(frm) {
		if(frm.doc.__islocal == null){
			frm.toggle_display("import_transaction",true);
			if(frm.doc.kefiya_login && frm.doc.docstatus == 0){
				frm.page.set_primary_action(__("Start Import"), function() {
					frm.events.call_import_transaction(frm);
				}).addClass('btn btn-primary');
				frm.page.set_secondary_action(__("Save"), function() {
					frm.save();
				});
			}
		}else{
			frm.toggle_display("import_transaction",false);
		}
	},
	kefiya_login: function(frm) {
		if(frm.doc.kefiya_login){
			frm.save();
		}
	},
	from_date: function(frm) {
		if(frm.doc.kefiya_login){
			if(frm.doc.from_date){
				frm.save();
			}
		}
	},
	to_date: function(frm) {
		if(frm.doc.kefiya_login){
			if(frm.doc.to_date){
				frm.save();
			}
		}
	},
	import_transaction: function(frm){
		// frappe.show_progress(frm.docname,1,100,"Connect via FinTS")
		frm.events.call_import_transaction(frm);
		/*
		if (frm.doc.__unsaved){
			frm.save().then(() => {
				frm.events.call_import_transaction(frm);
			})
		}else{
			frm.events.call_import_transaction(frm);
			//frappe.hide_progress();
		}
		*/

	},
	call_import_transaction: function(frm){
		// frappe.show_progress(frm.docname,1,100,"Connect via FinTS")
		kefiya.interactive.start_progress(frm);
		frappe.call({
			method:"kefiya.utils.client.import_fints_transactions",
			args: {
				'kefiya_import': frm.docname,
				'kefiya_login': frm.doc.kefiya_login,
				'user_scope': frm.docname,
			},
			always: () => kefiya.interactive.finish_progress(frm),
			callback: function(r) {
				// the bank wants a TAN first: the prompt comes by socket and
				// starts the import again (kefiya.interactive.continue_after_tan)
				if (r.message && r.message.tan_required) {
					// also says what's going on if the socket prompt got lost
					frappe.show_alert({
						message: __("Your bank asks for a TAN before the import. Confirm it in the TAN dialog."),
						indicator: "orange",
					}, 10);
					return;
				}
				frm.reload_doc();
			}
		});
	}
});
