// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// The way out of "the account does not cover this".
//
//   kefiya.funds_way_out(answer, { resend: fn, changed: fn, sendNow: fn })
//
// answer is what the send came back with (over_funds, names, kefiya_login,
// total, left, can_split, message). On the spot:
//
//   * the account is fetched and the order checked again -- the balance it
//     was judged against may be hours old;
//   * a dated transfer -- the bank holds it until the day and refuses it
//     itself if the money is not there; resend() then sends it again;
//   * split into parts -- the one split table (kefiya.limit_way_out), where
//     every part has the day it goes to the bank and the day it is executed.
//     This dialog had a second table of its own until 18.12.2026.

frappe.provide("kefiya");

kefiya.funds_way_out = function (answer, opts) {
	opts = opts || {};
	const m = answer || {};
	const esc = frappe.utils.escape_html;
	const today = frappe.datetime.get_today();

	// Tomorrow: the bank takes dated orders for any day.
	const later = frappe.datetime.add_days(today, 1);

	const fields = [
		{ fieldtype: "HTML", fieldname: "why",
			options: "<div class='alert alert-warning' style='margin-bottom:12px'>"
				+ esc(m.message || "") + "</div>" },
		{ fieldtype: "Section Break", label: __("As a dated transfer") },
		{ fieldtype: "HTML", fieldname: "dated_note",
			options: "<p class='text-muted small'>"
				+ __("The bank keeps the order until that day and refuses it"
					+ " itself if the money is not there by then. It is not"
					+ " checked against the balance here.") + "</p>" },
		{ fieldtype: "Date", fieldname: "execution_date",
			label: __("Execution date"), default: later, reqd: 1 },
	];

	const d = new frappe.ui.Dialog({
		title: __("The account does not cover this order"),
		size: "small",
		fields: fields,
		primary_action_label: __("Send as a dated transfer"),
		primary_action: function (values) {
			if (!values.execution_date || values.execution_date <= today) {
				frappe.msgprint(__("A dated transfer needs a day after today."));
				return;
			}
			frappe.call({
				method: "kefiya.utils.funds_way_out.make_dated",
				args: { transfer_names: JSON.stringify(m.names || []),
					execution_date: values.execution_date },
				freeze: true,
			}).then(function (r) {
				const res = (r && r.message) || {};
				if (res.status !== "ok") {
					frappe.msgprint({ title: __("Not changed"), indicator: "red",
						message: esc(res.message || "") });
					return;
				}
				d.hide();
				if (opts.resend) opts.resend();
				else if (opts.changed) opts.changed();
			});
		},
	});

	if (m.can_split && kefiya.limit_way_out) {
		d.set_secondary_action_label(__("Split into parts"));
		d.set_secondary_action(function () {
			d.hide();
			kefiya.limit_way_out(m, opts);
		});
	}

	// The balance it was judged against may be hours old. So the account's
	// current bookings are fetched at once -- the ordinary fetch, with its TAN
	// box if the bank wants one -- and the order is checked again on the
	// fresh figures (18.12.2026). Covered now: it can be sent from here.
	function fetchAndCheck() {
		const login = m.kefiya_login;
		const box = d.fields_dict.why.$wrapper;
		if (!login || !kefiya.bank_refresh || !(m.names || []).length) return;
		const note = $("<div class='text-muted small' style='margin-top:-6px;"
			+ "margin-bottom:12px'></div>").text(
			__("Fetching the current bookings of this account …"));
		box.append(note);
		kefiya.bank_refresh({
			only: [login],
			onDone: function () {
				frappe.call({
					method: "kefiya.utils.funds_way_out.covered",
					args: { transfer_names: JSON.stringify(m.names) },
				}).then(function (r) {
					const res = (r && r.message) || {};
					note.remove();
					if (!d.display) return;
					if (res.ok) {
						box.html("<div class='alert alert-success'"
							+ " style='margin-bottom:12px'>"
							+ esc(res.message || "") + "</div>");
						if (opts.resend) {
							d.set_primary_action(__("Send now"), function () {
								d.hide();
								opts.resend();
							});
						}
						return;
					}
					box.html("<div class='alert alert-warning'"
						+ " style='margin-bottom:12px'>"
						+ esc(res.message || m.message || "") + "</div>"
						+ "<div class='text-muted small' style='margin-top:-6px;"
						+ "margin-bottom:12px'>"
						+ esc(__("Checked again after fetching the account."))
						+ "</div>");
				});
			},
		});
	}

	d.show();
	if (m.over_funds) fetchAndCheck();
	return d;
};
