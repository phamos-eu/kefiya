// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// Split an order before it is sent.
//
//   kefiya.offer_split(name, { changed: fn })
//
// The two split dialogs -- limit_way_out (days and accounts within the bank's
// limit) and funds_way_out (parts the account carries) -- opened only from the
// refusal of a send. This asks the server the same two questions first
// (split_check.check) and opens the dialog the refusal would have opened. An
// order that fits can be split all the same: the server says which dialog can
// plan it. changed() reloads whatever shows the orders.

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
		if (m.way === "limit" && kefiya.limit_way_out) {
			kefiya.limit_way_out(m, { changed: opts.changed });
			return;
		}
		if (kefiya.funds_way_out) {
			kefiya.funds_way_out(m, { changed: opts.changed });
		}
	});
};
