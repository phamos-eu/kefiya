// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// The filters above the columns of the outgoing list (asked for on
// 18.12.2026: "beim Status nur Entwurf und Freigegeben").
//
//   kefiya.OUTBOX_FILTERS                     one filter per column key
//   kefiya.outbox_passes(row, filters, today)  does a row pass them all?
//   kefiya.outbox_filter_row(rows, filters, openKey)   the <tr> of controls
//   kefiya.outbox_bind_filters(root, set(key, value), opened(key))
//
// Their own file, out of payment_outbox.js: a filter knows a row and nothing
// of sending, and the list was past 1,700 lines with them inside.
//
// A filter is {type, value(row, today), options(rows)}: "set" several
// choices, "choice" one, "text" a substring, "min" a lower bound. The value
// kept per column is a list, a string, a string, a number.

frappe.provide("kefiya");

kefiya.OUTBOX_FILTERS = {
	state: { type: "set",
		value: function (r) { return kefiya.outbox_state(r).key; },
		options: function () {
			return kefiya.OUTBOX_STATES.map(function (key) {
				return { id: key,
					label: kefiya.outbox_state(kefiya.OUTBOX_STATE_SAMPLE[key])
						.label };
			});
		} },
	account: { type: "choice",
		value: function (r) { return r.bank_account || ""; },
		options: function (rows) {
			const seen = {};
			rows.forEach(function (r) { seen[r.bank_account || ""] = 1; });
			return Object.keys(seen).sort().map(function (k) {
				return { id: k, label: k || "—" };
			});
		} },
	recipient: { type: "text",
		value: function (r) {
			return [r.name, kefiya.outbox_recipient(r)].concat(
				(r.items || []).map(function (i) {
					return (i.purpose || "") + " " + (i.recipient_iban || "");
				})).join(" ");
		} },
	due: { type: "choice",
		value: function (r, today) {
			return (!r.execution_date || r.execution_date <= today)
				? "now" : "later";
		},
		options: function () {
			return [{ id: "now", label: __("Due by today") },
				{ id: "later", label: __("Later") }];
		} },
	amount: { type: "min",
		value: function (r) { return Number(r.total_amount || 0); } },
	receipt: { type: "choice",
		value: function (r) { return Number(r.receipts || 0) ? "with" : "without"; },
		options: function () {
			return [{ id: "with", label: __("With receipt") },
				{ id: "without", label: __("Without receipt") }];
		} },
	note: { type: "choice",
		value: function (r) {
			return (r.blocked || r.short || (r.doubles || []).length)
				? "stuck" : "free";
		},
		options: function () {
			return [{ id: "free", label: __("Nothing in the way") },
				{ id: "stuck", label: __("Something in the way") }];
		} },
};

//: The states, in the order an order lives through them, for the filter.
kefiya.OUTBOX_STATES = ["draft", "approved", "vop", "hold", "failed", "bank",
	"sent"];

//: One row per state, only to name it the way the list does.
kefiya.OUTBOX_STATE_SAMPLE = {
	draft: { docstatus: 0 },
	approved: { docstatus: 1, status: "Approved" },
	vop: { docstatus: 1, vop_pending: 1 },
	hold: { docstatus: 1, on_hold: 1 },
	failed: { docstatus: 1, status: "Failed" },
	bank: { docstatus: 1, status: "Scheduled at Bank" },
	sent: { docstatus: 1, status: "Sent" },
};

kefiya.outbox_passes = function (r, filters, today) {
	filters = filters || {};
	return Object.keys(kefiya.OUTBOX_FILTERS).every(function (key) {
		const f = kefiya.OUTBOX_FILTERS[key];
		const want = filters[key];
		if (want === undefined || want === null || want === ""
				|| (Array.isArray(want) && !want.length)) return true;
		const have = f.value(r, today);
		if (f.type === "set") return want.indexOf(have) !== -1;
		if (f.type === "text") {
			return String(have).toLowerCase().indexOf(
				String(want).toLowerCase()) !== -1;
		}
		if (f.type === "min") return Number(have) >= Number(want);
		return String(have) === String(want);
	});
};

// One control above each column, in the order of kefiya.OUTBOX_COLUMNS.
// openKey: the "set" whose choices stay open over a redraw.
kefiya.outbox_filter_row = function (rows, filters, openKey) {
	const esc = frappe.utils.escape_html;
	let h = "<tr class='zk-filters'><th class='zk-cx'></th>";
	kefiya.OUTBOX_COLUMNS.forEach(function (c) {
		h += "<th>" + kefiya.outbox_filter_control(c.key, rows,
			(filters || {})[c.key], openKey === c.key, esc) + "</th>";
	});
	return h + "</tr>";
};

kefiya.outbox_filter_control = function (key, rows, want, open, esc) {
	const f = kefiya.OUTBOX_FILTERS[key];
	if (!f) return "";
	if (f.type === "set") {
		const chosen = Array.isArray(want) ? want : [];
		const options = f.options(rows);
		return "<details data-filter-set='" + esc(key) + "'"
			+ (open ? " open" : "") + "><summary>" + esc(chosen.length
				? options.filter(function (o) {
					return chosen.indexOf(o.id) !== -1;
				}).map(function (o) { return o.label; }).join(", ")
				: __("All")) + "</summary><div class='zk-fset'>"
			+ options.map(function (o) {
				return "<label><input type='checkbox' data-fset='" + esc(key)
					+ "' value='" + esc(o.id) + "'"
					+ (chosen.indexOf(o.id) !== -1 ? " checked" : "")
					+ "> " + esc(o.label) + "</label>";
			}).join("") + "</div></details>";
	}
	if (f.type === "choice") {
		return "<select data-filter='" + esc(key) + "'><option value=''>"
			+ esc(__("All")) + "</option>"
			+ f.options(rows).map(function (o) {
				return "<option value='" + esc(o.id) + "'"
					+ (String(want || "") === o.id ? " selected" : "")
					+ ">" + esc(o.label) + "</option>";
			}).join("") + "</select>";
	}
	return "<input data-filter='" + esc(key) + "'"
		+ (f.type === "min"
			? " type='number' step='0.01' placeholder='" + esc(__("from")) + "'"
			: " placeholder='" + esc(__("Filter")) + "'")
		+ " value=\"" + esc(want === undefined || want === null
			? "" : String(want)) + "\">";
};

// set(key, value) applies a filter; opened(key | null) keeps track of the
// open "set".
kefiya.outbox_bind_filters = function (root, set, opened) {
	root.querySelectorAll("[data-filter]").forEach(function (el) {
		const key = el.getAttribute("data-filter");
		// stopPropagation: the desk binds single keys as shortcuts.
		el.onkeydown = function (e) {
			e.stopPropagation();
			if (e.key === "Enter") set(key, el.value);
		};
		el.onchange = function () { set(key, el.value); };
	});
	root.querySelectorAll("details[data-filter-set]").forEach(function (d) {
		const key = d.getAttribute("data-filter-set");
		d.ontoggle = function () { opened(d.open ? key : null); };
	});
	root.querySelectorAll("[data-fset]").forEach(function (el) {
		el.onchange = function () {
			const key = el.getAttribute("data-fset");
			const chosen = [];
			root.querySelectorAll("[data-fset='" + key + "']:checked")
				.forEach(function (x) { chosen.push(x.value); });
			opened(key);
			set(key, chosen);
		};
	});
};
