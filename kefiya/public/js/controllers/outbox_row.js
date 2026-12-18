// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// What one row of the outgoing list says about its order, beyond the cells:
// the paying account's IBAN and what it still carries, why the order cannot
// go out as it stands (the row's tooltip), and whether it can be split.
//
// Pure functions of the row and of what the server sent along (payers,
// funds, can). Their own file, out of payment_outbox.js (review of
// 18.12.2026): none of this knows anything of sending.

frappe.provide("kefiya");

(function () {
	"use strict";

	const esc = function (v) { return frappe.utils.escape_html(v); };
	const money = function (v) { return format_currency(Number(v || 0)); };

	// The paying account's IBAN, from the payers the server sent along.
	kefiya.outbox_paying_iban = function (r, payers) {
		const p = (payers || []).find(function (x) {
			return x.login === r.kefiya_login;
		});
		return (p && p.iban) || "";
	};

	// What the account's figure is made of. f: the server's funds entry --
	// there only for a reader who may see balances and a recent balance.
	// What the figure is made of, one line each: the account, then the
	// bank's limit where one is known.
	function fundsDetail(f) {
		const lines = [__("Balance {0}", [money(f.balance)])
			+ (f.credit_line
				? " · " + __("overdraft {0}", [money(f.credit_line)]) : "")
			+ (f.in_flight
				? " · " + __("already on its way {0}", [money(f.in_flight)])
				: "")
			+ " = " + __("available {0}", [money(f.left)])];
		if (f.limit !== null && f.limit !== undefined) {
			lines.push(__("Limit {0}", [money(f.limit)])
				+ (f.limit_used
					? " · " + __("already sent {0}", [money(f.limit_used)])
					: "")
				+ " = " + __("left of the limit {0}", [money(f.limit_left)]));
		} else {
			lines.push(__("No transfer limit known"));
		}
		if (f.as_of) {
			lines.push(__("as at {0}", [frappe.datetime.str_to_user(f.as_of)]));
		}
		return lines.join("\n");
	}

	// The most one transfer from the paying account can be right now: the
	// smaller of what the account carries (balance plus overdraft, less what
	// is on its way) and what the bank's limit leaves today (18.12.2026).
	// The figures behind it in the tooltip. Nothing without f: a zero would
	// be a statement about money.
	kefiya.outbox_funds_line = function (f) {
		if (!f) return "";
		const most = (f.max === undefined || f.max === null) ? f.left : f.max;
		return "<div class='zk-sub' title=\"" + esc(fundsDetail(f)) + "\""
			+ (most < 0 ? " style='color:#A32D2D'" : "") + ">"
			+ esc(__("at most {0}", [money(most)])) + "</div>";
	};

	// Why this order cannot go out as it stands, one reason per line. The
	// same words the server answers with: held back, not due yet, payee
	// check open, the bank's limit used up, not covered, or apparently paid
	// already in another order.
	kefiya.outbox_why_not = function (r) {
		const out = [];
		if (r.blocked) out.push(r.blocked);
		if (r.short === "limit") {
			out.push(r.short_reason || __("Over the bank's limit"));
		} else if (r.short === "funds") {
			out.push(r.short_reason || __("More than the account still carries"));
		}
		if ((r.doubles || []).length) {
			out.push(__("Possibly a double payment: same recipient, amount and purpose as {0}.",
				[r.doubles.join(", ")]));
		}
		return out;
	};

	// The row's tooltip: the order, why it cannot go out as it stands, and
	// what the paying account still carries (asked for on 18.12.2026).
	kefiya.outbox_row_title = function (r, f) {
		const parts = [r.name];
		const reasons = kefiya.outbox_why_not(r);
		if (reasons.length) {
			parts.push(__("Cannot go out as it stands:") + "\n• "
				+ reasons.join("\n• "));
		}
		if (f) {
			parts.push(__("At most from the paying account: {0}",
				[money((f.max === undefined || f.max === null)
					? f.left : f.max)]) + "\n" + fundsDetail(f));
		}
		parts.push(__("Open this order"));
		return parts.join("\n\n");
	};

	// Splitting is offered on every order still here with one payment --
	// before it is sent, not only once a send was refused.
	kefiya.outbox_may_split = function (r, can) {
		if (r.docstatus === 2 || r.status === "Sent"
				|| r.status === "Scheduled at Bank") return false;
		if ((r.items || []).length !== 1) return false;
		return r.docstatus === 1 ? !!(can || {}).submit : !!(can || {}).write;
	};

	// Marked where the server already sees that the limit or the account
	// will not carry it.
	kefiya.outbox_split_button = function (r, can) {
		if (!kefiya.outbox_may_split(r, can)) return "";
		const why = r.short === "limit"
			? (r.short_reason || __("Over the bank's limit"))
			: r.short === "funds"
				? __("More than the account still carries")
				: __("Split this order into parts");
		return "<div><button class='btn btn-xs "
			+ (r.short ? "btn-warning" : "btn-default")
			+ "' data-split='" + esc(r.name) + "' title=\"" + esc(why) + "\">"
			+ esc(__("Split")) + "</button></div>";
	};
	// A collective order can be split into one order per payment.
	kefiya.outbox_may_unbundle = function (r, can) {
		if (r.docstatus === 2 || r.status === "Sent"
				|| r.status === "Scheduled at Bank") return false;
		if ((r.items || []).length < 2) return false;
		return r.docstatus === 1 ? !!(can || {}).submit : !!(can || {}).write;
	};

	kefiya.outbox_unbundle_button = function (r, can) {
		if (!kefiya.outbox_may_unbundle(r, can)) return "";
		return "<div><button class='btn btn-xs btn-default' data-unbundle='"
			+ esc(r.name) + "' title=\""
			+ esc(__("One order per payment, so the bookkeeping can tell them apart"))
			+ "\">" + esc(__("Into single orders")) + "</button></div>";
	};
})();
