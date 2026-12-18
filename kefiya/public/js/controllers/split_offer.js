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

// A collective order into one order per payment (order_split.
// into_single_orders), asked for on 18.12.2026: one booking over the total
// tells the bookkeeping nothing. row: the order as the list knows it (name,
// docstatus, items). Asks first -- and says so when an approved order is
// cancelled and entered again.
kefiya.unbundle_order = function (row, opts) {
	opts = opts || {};
	const esc = frappe.utils.escape_html;
	const items = (row && row.items) || [];
	if (!row || items.length < 2) return;
	const list = "<ul style='margin-top:8px'>" + items.map(function (i) {
		return "<li>" + esc(i.recipient_name || "") + " · "
			+ esc(format_currency(Number(i.amount || 0))) + "</li>";
	}).join("") + "</ul>";
	const question = (row.docstatus === 1
		? __("{0} is approved. It will be cancelled and entered again as {1} drafts, one per payment. Each of them has to be approved and sent again. Continue?",
			[esc(row.name), items.length])
		: __("Split {0} into {1} orders, one per payment?",
			[esc(row.name), items.length])) + list;
	frappe.confirm(question, function () {
		frappe.call({
			method: "kefiya.utils.order_split.into_single_orders",
			args: { transfer_name: row.name,
				reopen: row.docstatus === 1 ? 1 : 0 },
			freeze: true,
		}).then(function (r) {
			const res = (r && r.message) || {};
			if (res.status !== "ok") {
				frappe.msgprint({ title: __("Not split"), indicator: "red",
					message: esc(res.message || "") });
				return;
			}
			frappe.msgprint({ title: __("Split into single orders"),
				indicator: "green",
				message: (res.cancelled
					? "<p>" + __("{0} was cancelled.", [esc(res.cancelled)])
						+ "</p>" : "")
					+ "<p>" + esc(res.documents.join(", ")) + "</p>" });
			if (opts.changed) opts.changed();
		});
	});
};
