// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// Split an order before it is sent.
//
//   kefiya.offer_split(name, { changed: fn, sendNow: fn(name) })
//   kefiya.split_done(res, firstDay, opts)   what the split came to
//
// The two split dialogs -- limit_way_out (days and accounts within the bank's
// limit) and funds_way_out (parts the account carries) -- opened only from the
// refusal of a send. This asks the server the same two questions first
// (split_check.check) and opens the dialog the refusal would have opened. An
// order that fits can be split all the same, in the same table. changed()
// reloads whatever shows the orders.

frappe.provide("kefiya");

kefiya.offer_split = function (name, opts) {
	opts = opts || {};
	if (!name) return;
	frappe.call({
		method: "kefiya.utils.split_check.check",
		args: { transfer_name: name },
		freeze: true,
		freeze_message: __("Checking the limit and the account …"),
	}).then(function (r) {
		const m = (r && r.message) || {};
		if (!m.can_split) {
			frappe.msgprint({ title: __("Not split"), indicator: "orange",
				message: frappe.utils.escape_html(m.message || "") });
			return;
		}
		const pass = { changed: opts.changed, sendNow: opts.sendNow };
		// Not covered: first the account is fetched and checked again, with
		// a dated transfer and the split table on offer. Otherwise straight
		// to the one split table.
		if (m.over_funds && kefiya.funds_way_out) {
			kefiya.funds_way_out(m, pass);
			return;
		}
		kefiya.limit_way_out(m, pass);
	});
};

// What a split came to, and the next step where there is one. Asked for on
// 18.12.2026: after splitting, the first part is meant to go now -- and the
// box only said "approve and send each on its day", sending the person back
// to the list to find it.
//
// res = {documents, cancelled}; firstDay = the day of documents[0], the
// earliest part. opts.sendNow(name) sends it the way the list sends: with its
// confirmation, approval and TAN. Without it the box offers to open the part.
kefiya.split_done = function (res, firstDay, opts) {
	opts = opts || {};
	const esc = frappe.utils.escape_html;
	const docs = res.documents || [];
	const first = docs[0];
	const dueNow = first && firstDay
		&& firstDay <= frappe.datetime.get_today();
	const d = new frappe.ui.Dialog({
		title: __("Order split"),
		fields: [{ fieldtype: "HTML", fieldname: "body",
			options: (res.cancelled
				? "<p>" + __("{0} was cancelled.", [esc(res.cancelled)]) + "</p>"
				: "")
				+ "<p>" + __("{0} drafts: {1}. Approve and send each of them on its day.",
					[docs.length, docs.map(esc).join(", ")]) + "</p>" }],
	});
	if (dueNow && opts.sendNow) {
		d.set_primary_action(__("Approve and send the first part now"),
			function () { d.hide(); opts.sendNow(first); });
	} else if (first) {
		d.set_primary_action(__("Open the first part"), function () {
			d.hide();
			frappe.set_route("Form", "Kefiya Transfer", first);
		});
	}
	d.show();
	if (opts.changed) opts.changed();
	return d;
};
