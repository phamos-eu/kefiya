// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt

// The outgoing-payments list: every order between "entered" and "at the bank".
//
// This used to live as a 19 KB script inside a stored Custom HTML Block on one
// site. That made it invisible to review, untestable, unversioned, and every
// change a 19 KB round trip through the database. It is the page that moves
// money -- of everything in this app it had the weakest safety net. So it lives
// here now and the block is a bootstrap of a few lines.
//
// What the list does beyond showing rows:
//
//   * sorts by any column, and remembers that per user;
//   * opens an order by clicking anywhere in its row, rather than through a
//     row of small buttons that repeated on every line;
//   * acts on a selection: approve, hold, release, delete, send.
//
// The batch actions are the reason the selection exists at all. Approving
// thirty orders one at a time is thirty identical decisions; approving them
// together is the one decision that was actually made. Sending stays a
// separate, confirmed step -- approval locks an order, it does not move money.

frappe.provide("kefiya");

//: The columns, as data: the header, the sort key and the cell all read from
//: the same entry, so a column cannot be sortable by something other than what
//: it shows.
kefiya.OUTBOX_COLUMNS = [
	{
		// Shown as "Status" (de.csv). The source stays "Order state": the
		// framework claims "Status" and "State" ("Bundesland").
		key: "state", label: __("Order state"),
		sort: function (r) { return kefiya.outbox_state(r).rank; },
		// Several states at once -- "only drafts and approved" is the one
		// asked for.
		filter: { type: "set",
			value: function (r) { return kefiya.outbox_state(r).key; },
			options: function () {
				return kefiya.OUTBOX_STATES.map(function (key) {
					return { id: key,
						label: kefiya.outbox_state(kefiya.OUTBOX_STATE_SAMPLE[key])
							.label };
				});
			} },
	},
	{
		key: "account", label: __("Paying account"),
		sort: function (r) { return (r.bank_account || "").toLowerCase(); },
		filter: { type: "choice",
			value: function (r) { return r.bank_account || ""; },
			options: function (rows) {
				const seen = {};
				rows.forEach(function (r) { seen[r.bank_account || ""] = 1; });
				return Object.keys(seen).sort().map(function (k) {
					return { id: k, label: k || "—" };
				});
			} },
	},
	{
		key: "recipient", label: __("Recipient / Reference"),
		sort: function (r) {
			return kefiya.outbox_recipient(r).toLowerCase();
		},
		filter: { type: "text",
			value: function (r) {
				return [r.name, kefiya.outbox_recipient(r)].concat(
					(r.items || []).map(function (i) {
						return (i.purpose || "") + " " + (i.recipient_iban || "");
					})).join(" ");
			} },
	},
	{
		key: "due", label: __("Due on"),
		// No date means "as soon as possible", which is sooner than any date.
		sort: function (r) { return r.execution_date || "0000-00-00"; },
		filter: { type: "choice",
			value: function (r, today) {
				return (!r.execution_date || r.execution_date <= today)
					? "now" : "later";
			},
			options: function () {
				return [{ id: "now", label: __("Due by today") },
					{ id: "later", label: __("Later") }];
			} },
	},
	{
		key: "amount", label: __("Amount"), right: true,
		sort: function (r) { return Number(r.total_amount || 0); },
		filter: { type: "min",
			value: function (r) { return Number(r.total_amount || 0); } },
	},
	{
		// The original receipt, counted where the payment is looked at. It is
		// counted across the documents the purpose names, not only the ones
		// hanging on the order itself -- the travel expense PDF lives on the
		// Business Trip and never moves.
		key: "receipt", label: __("Receipts"), right: true,
		sort: function (r) { return Number(r.receipts || 0); },
		filter: { type: "choice",
			value: function (r) { return Number(r.receipts || 0) ? "with" : "without"; },
			options: function () {
				return [{ id: "with", label: __("With receipt") },
					{ id: "without", label: __("Without receipt") }];
			} },
	},
	{
		key: "note", label: __("Remark", null, "Kefiya Transfer"),
		sort: function (r) { return (r.blocked || "").toLowerCase(); },
		filter: { type: "choice",
			value: function (r) {
				return (r.blocked || r.short || (r.doubles || []).length)
					? "stuck" : "free";
			},
			options: function () {
				return [{ id: "free", label: __("Nothing in the way") },
					{ id: "stuck", label: __("Something in the way") }];
			} },
	},
];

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

//: Does a row pass every column filter? filters = {column key: value}:
//: a list for "set", a string for "choice" and "text", a number for "min".
kefiya.outbox_passes = function (r, filters, today) {
	filters = filters || {};
	return kefiya.OUTBOX_COLUMNS.every(function (c) {
		const want = filters[c.key];
		if (!c.filter || want === undefined || want === null || want === ""
				|| (Array.isArray(want) && !want.length)) return true;
		const have = c.filter.value(r, today);
		if (c.filter.type === "set") return want.indexOf(have) !== -1;
		if (c.filter.type === "text") {
			return String(have).toLowerCase().indexOf(
				String(want).toLowerCase()) !== -1;
		}
		if (c.filter.type === "min") return Number(have) >= Number(want);
		return String(have) === String(want);
	});
};

//: The state of an order in one word, plus the colours it is shown in and the
//: rank it sorts by. The rank follows the life of an order rather than the
//: alphabet: a draft comes before an approved order, and a sent one is done.
kefiya.outbox_state = function (r) {
	if (!r) return { key: "draft", label: "", rank: 0, fg: "", bg: "" };
	if (r.docstatus === 0) {
		return { key: "draft", label: __("Draft"), rank: 0,
			fg: "#854F0B", bg: "#FDF3E3" };
	}
	if (r.status === "Failed") {
		return { key: "failed", label: __("Failed to send"), rank: 1,
			fg: "#A32D2D", bg: "#FBEDED" };
	}
	// Not a failure and not on its way: the bank is holding the order until
	// somebody confirms the payee check. Saying "approved for sending" here
	// would leave a parked order looking like every other one in the list.
	if (r.vop_pending && r.status !== "Sent") {
		return { key: "vop", label: __("Payee check open"), rank: 2,
			fg: "#854F0B", bg: "#FDF3E3" };
	}
	if (r.on_hold) {
		return { key: "hold", label: __("Held back"), rank: 2,
			fg: "#A32D2D", bg: "#FBEDED" };
	}
	if (r.status === "Sent") {
		return { key: "sent", label: __("Sent to the bank"), rank: 5,
			fg: "#3B6D11", bg: "#EFF6E8" };
	}
	if (r.status === "Scheduled at Bank") {
		return { key: "bank", label: __("At the bank"), rank: 4,
			fg: "#14532d", bg: "#EDF3EE" };
	}
	return { key: "approved", label: __("Approved for sending"), rank: 3,
		fg: "#14532d", bg: "#EDF3EE" };
};

//: Everything a person needs to say yes to, before the money leaves.
//:
//: The confirmation used to be a recipient name and an amount. That is not
//: enough to check anything: it does not say which account is debited, it
//: does not show the recipient's IBAN, it does not name the reference, and it
//: does not say whether the order goes out today or on a date. The person
//: pressing this button is often not the person who entered the order --
//: which is the whole reason the payee check moved to entry time -- so what
//: they confirm has to be readable on its own.
//:
//: The execution and the kind come from kefiya.execution_sentence() and
//: kefiya.transfer_kind(), the same two the detail view uses. A confirmation
//: that described the execution differently from the box the order was
//: entered in would be worse than a short one.
kefiya.outbox_confirm_html = function (rows, payer) {
	const esc = frappe.utils.escape_html;
	const money = function (v) { return format_currency(Number(v || 0)); };
	const line = function (label, value) {
		return "<div class='zk-cf'><span>" + esc(label) + "</span><b>"
			+ value + "</b></div>";
	};

	let out = "<div class='zk-confirm'>";

	// --- who pays -----------------------------------------------------------
	out += "<div class='zk-cbox'><div class='zk-ch'>"
		+ __("Ordering party") + "</div>"
		+ line(__("Paying account"), esc((payer && payer.bank_account)
			|| (rows[0] && rows[0].bank_account) || ""));
	if (payer && payer.iban) {
		out += line(__("IBAN"), "<span class='zk-mono'>"
			+ esc(kefiya.iban_pretty(payer.iban)) + "</span>");
	}
	if (payer && payer.company) {
		out += line(__("Company"), esc(payer.company));
	}
	out += "</div>";

	// --- what leaves --------------------------------------------------------
	// One block per payment, not per order: a collective order carries several
	// recipients, and a row per order would hide all but the first.
	rows.forEach(function (row) {
		(row.items || []).forEach(function (item) {
			out += "<div class='zk-cbox'>"
				+ line(__("Recipient"), esc(item.recipient_name || "—"))
				+ line(__("IBAN"), "<span class='zk-mono'>"
					+ esc(kefiya.iban_pretty(item.recipient_iban)) + "</span>")
				+ (item.recipient_bic
					? line(__("BIC"), esc(item.recipient_bic)) : "")
				+ line(__("Amount"), money(item.amount))
				+ line(__("Reference", null, "Kefiya Transfer"), esc(item.purpose || "—"))
				+ line(__("Execution"), esc(kefiya.execution_sentence(row)))
				+ line(__("Transfer type"), esc(kefiya.transfer_kind(row)))
				+ "<div class='zk-cref'>" + esc(row.name)
				+ (Number(row.receipts) > 0
					? " · " + __("{0} receipts", [row.receipts])
					: " · " + __("No receipt")) + "</div>"
				+ "</div>";
		});
	});

	let sum = 0;
	rows.forEach(function (r) { sum += Number(r.total_amount || 0); });
	if (rows.length > 1) {
		out += "<div class='zk-csum'>" + __("Total") + ": <b>"
			+ money(sum) + "</b></div>";
	}

	// The style travels with the markup. This is rendered by frappe.confirm,
	// which puts it in a modal in the main document -- not inside the page's
	// shadow root, where the outbox stylesheet lives and could not reach it.
	return out + "</div><style>"
		+ ".zk-confirm{max-height:52vh;overflow-y:auto;margin-top:10px}"
		+ ".zk-confirm .zk-cbox{border:1px solid var(--border-color);"
		+ "border-radius:6px;padding:8px 10px;margin-bottom:8px;"
		+ "background:var(--card-bg)}"
		+ ".zk-confirm .zk-ch{font-size:11px;text-transform:uppercase;"
		+ "letter-spacing:.04em;color:var(--text-muted);margin-bottom:4px}"
		+ ".zk-confirm .zk-cf{display:flex;justify-content:space-between;"
		+ "gap:12px;font-size:12px;padding:2px 0;border-bottom:1px solid "
		+ "var(--border-color)}"
		+ ".zk-confirm .zk-cf:last-of-type{border-bottom:0}"
		+ ".zk-confirm .zk-cf>span{color:var(--text-muted);white-space:nowrap}"
		+ ".zk-confirm .zk-cf>b{text-align:right;word-break:break-word}"
		+ ".zk-confirm .zk-mono{font-family:ui-monospace,Menlo,monospace}"
		+ ".zk-confirm .zk-cref{margin-top:5px;font-size:11px;"
		+ "color:var(--text-muted)}"
		+ ".zk-confirm .zk-csum{text-align:right;font-size:13px;padding:2px 2px"
		+ " 6px}"
		+ "</style>";
};

//: A draft that would go out today if somebody approved it.
//:
//: The server's answer, not a second opinion. It was written here first --
//: docstatus, on_hold and a date comparison -- which made three copies of
//: "is this order due yet": one in outbox.py, one in client.py, one here. The
//: browser copy decided which drafts the send button offered to approve and
//: the server copy decided whether to refuse the send, so the day they
//: disagreed the user would confirm a batch, watch it be approved, and then
//: be told it could not go. sendable_if_approved is the same function that
//: writes `blocked`, asked with the approval assumed.
kefiya.outbox_only_lacks_approval = function (r) {
	return !!(r && r.sendable_if_approved);
};

//: Approved, kept here, due on a later day -- and held up by nothing else.
//: What "Send now" may bring forward. The same conditions the server's
//: _not_due_yet and _blocked_reason use, so the button never offers what
//: pay_now then leaves alone.
kefiya.outbox_not_due_yet = function (r) {
	if (!r || r.docstatus !== 1 || r.on_hold || r.vop_pending) return false;
	if (r.status === "Sent" || r.status === "Scheduled at Bank") return false;
	if (!r.manage_due_date || !r.execution_date) return false;
	return String(r.execution_date) > frappe.datetime.get_today();
};

kefiya.outbox_recipient = function (r) {
	const items = (r && r.items) || [];
	if (items.length > 1) {
		return items.map(function (i) { return i.recipient_name || ""; })
			.join(", ");
	}
	return (items[0] && items[0].recipient_name) || "";
};

// What the user chose, kept for the next visit.
//
// Written to both stores on purpose. The framework's user settings follow the
// user to another browser, which is what "remembered" should mean; localStorage
// is what still answers when the framework has not loaded settings for this
// DocType yet. Reading prefers the framework, so the two cannot disagree for
// long.
kefiya.outbox_settings = {
	doctype: "Kefiya Transfer",
	key: "kefiya_payment_outbox",

	read: function () {
		try {
			const stored = (frappe.model.user_settings || {})[this.doctype];
			if (stored && stored[this.key]) return stored[this.key];
		} catch (ignored) {}
		try {
			const raw = window.localStorage.getItem(this.key);
			if (raw) return JSON.parse(raw);
		} catch (ignored) {}
		return {};
	},

	write: function (value) {
		try {
			window.localStorage.setItem(this.key, JSON.stringify(value));
		} catch (ignored) {}
		try {
			frappe.model.user_settings.save(this.doctype, this.key, value);
		} catch (ignored) {}
	},
};

kefiya.payment_outbox = function (root) {
	if (!root) return null;
	kefiya.outbox_style(root);

	// The orders waiting to be sent, and nothing else. The standing orders
	// have a page of their own (kefiya.standing_orders_panel), asked for on
	// 18.12.2026: two lists on one page, and a tick to tell them apart.

	const esc = frappe.utils.escape_html;
	const kept = kefiya.outbox_settings.read();

	const view = {
		rows: [], payers: [], funds: {}, can: {}, today: "",
		query: "", selected: {},
		showSent: !!kept.show_sent,
		filters: kept.filters || {},
		// The filter whose choices are open, kept over a redraw.
		openFilter: null,
		sortBy: kept.sort_by || null,
		sortDir: kept.sort_dir === "desc" ? "desc" : "asc",
		busy: false,
		// {login, names} while a TAN for orders sent from here may arrive.
		tanFor: null,
		// Set while "one after another" waits for a typed TAN: told by the
		// TAN box whether the bank took it (see sendOneByOne).
		afterTan: null,
	};

	function money(v) { return format_currency(Number(v || 0)); }

	function dmy(d) { return d ? frappe.datetime.str_to_user(d) : ""; }

	// What the paying account still carries: balance plus overdraft, less
	// what has left since the balance was read -- the figure a send is
	// checked against. Nothing where this reader may not see it or nobody
	// fetched the account: a zero would be a statement about money.
	// The paying account's IBAN, from the payers the server sent along.
	function payingIban(r) {
		const p = (view.payers || []).find(function (x) {
			return x.login === r.kefiya_login;
		});
		return (p && p.iban) || "";
	}

	// The liquidity line of the tooltip: what the account still carries and
	// what that is made of. Nothing where the reader may not see balances.
	function liquidityText(r) {
		const f = view.funds[r.kefiya_login];
		if (!f) return "";
		return __("Available on the paying account: {0}", [money(f.left)])
			+ "\n" + fundsDetail(f);
	}

	function fundsDetail(f) {
		return __("Balance {0}", [money(f.balance)])
			+ (f.credit_line
				? " · " + __("overdraft {0}", [money(f.credit_line)]) : "")
			+ (f.in_flight
				? " · " + __("already on its way {0}", [money(f.in_flight)])
				: "")
			+ (f.as_of
				? " · " + __("as at {0}",
					[frappe.datetime.str_to_user(f.as_of)]) : "");
	}

	function fundsLine(r) {
		const f = view.funds[r.kefiya_login];
		if (!f) return "";
		const title = fundsDetail(f);
		return "<div class='zk-sub' title=\"" + esc(title) + "\""
			+ (f.left < 0 ? " style='color:#A32D2D'" : "") + ">"
			+ esc(__("available {0}", [money(f.left)])) + "</div>";
	}

	// Splitting is offered on every order still here with one payment --
	// before it is sent, not only once a send was refused. Marked where the
	// server already sees that the limit or the account will not carry it.
	function maySplit(r) {
		if (r.docstatus === 2 || r.status === "Sent"
				|| r.status === "Scheduled at Bank") return false;
		if ((r.items || []).length !== 1) return false;
		return r.docstatus === 1 ? !!view.can.submit : !!view.can.write;
	}

	// Why this order cannot go out as it stands, one reason per line -- the
	// row's tooltip. The same words the server answers with: held back, not
	// due yet, payee check open, the bank's limit used up, not covered, or
	// apparently paid already in another order.
	function whyNot(r) {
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
	}

	// The row's tooltip: the order, why it cannot go out as it stands, and
	// what the paying account still carries (asked for on 18.12.2026).
	function rowTitle(r) {
		const parts = [r.name];
		const reasons = whyNot(r);
		if (reasons.length) {
			parts.push(__("Cannot go out as it stands:") + "\n• "
				+ reasons.join("\n• "));
		}
		const liquidity = liquidityText(r);
		if (liquidity) parts.push(liquidity);
		parts.push(__("Open this order"));
		return parts.join("\n\n");
	}

	function splitButton(r) {
		if (!maySplit(r)) return "";
		const why = r.short === "limit"
			? (r.short_reason || __("Over the bank's limit"))
			: r.short === "funds"
				? __("More than the account still carries")
				: __("Split this order into parts");
		return "<div><button class='btn btn-xs "
			+ (r.short ? "btn-warning" : "btn-default")
			+ "' data-split='" + esc(r.name) + "' title=\"" + esc(why) + "\">"
			+ esc(__("Split")) + "</button></div>";
	}

	function errText(r) {
		const fromServer = kefiya.server_message && kefiya.server_message(r);
		if (fromServer) return fromServer;
		const m = (r && r.message) || "";
		return typeof m === "string" && m ? m : "";
	}

	// A second box saying "Unknown error." under the bank's own explanation is
	// worse than no second box.
	//
	// That is what a person saw: frappe.throw on the server renders its own
	// dialog -- "the bank asked for no TAN, but requires 1 signature ..." --
	// and then this catch added a box that knew nothing, because the thrown
	// message does not come back through _server_messages on the rejected
	// value. The reader is left wondering which of the two is the real answer.
	// So: say something only when there IS something to say.
	function reportFailure(title, r) {
		const text = errText(r);
		if (!text) return;
		frappe.msgprint({ title: title, indicator: "red", message: esc(text) });
	}

	function remember() {
		kefiya.outbox_settings.write({
			sort_by: view.sortBy, sort_dir: view.sortDir,
			show_sent: view.showSent ? 1 : 0,
			filters: view.filters,
		});
	}

	// --- data ---------------------------------------------------------------

	function load() {
		root.innerHTML = "<div class='zk-load'>" + __("Loading …") + "</div>";
		return frappe.call({
			// In the app, not a Server Script stored on one site. That script
			// wrote its reasons as German literals typed without umlauts, and
			// nothing in a stored script notices; here every one of them is a
			// source string with a translation a test reads.
			method: "kefiya.utils.outbox.outbox_data",
			args: { q: view.query, show_sent: view.showSent ? 1 : 0 },
		}).then(function (r) {
			const m = (r && r.message) || {};
			view.rows = m.rows || [];
			view.payers = m.payers || [];
			view.funds = m.funds || {};
			view.can = m.can || {};
			view.today = m.today || "";
			// Which way the send dialog offers first. It still asks.
			view.sendDefault = m.send_default || "One after another";
			// An order that is gone must not stay selected: it would be
			// counted in the footer sum and sent to an endpoint that then
			// refuses the whole batch.
			const alive = {};
			view.rows.forEach(function (row) { alive[row.name] = 1; });
			Object.keys(view.selected).forEach(function (name) {
				if (!alive[name]) delete view.selected[name];
			});
			render();
		}).catch(function (r) {
			root.innerHTML = "<div class='zk-err'>"
				+ __("The outgoing payments could not be loaded.")
				+ "<br>" + esc(errText(r) || __("Unknown error.")) + "</div>";
		});
	}

	// The rows the column filters let through.
	function visible() {
		return view.rows.filter(function (r) {
			return kefiya.outbox_passes(r, view.filters, view.today);
		});
	}

	function sorted() {
		if (!view.sortBy) return visible();
		const column = kefiya.OUTBOX_COLUMNS.find(function (c) {
			return c.key === view.sortBy;
		});
		if (!column) return visible();
		const sign = view.sortDir === "desc" ? -1 : 1;
		return visible().sort(function (a, b) {
			const x = column.sort(a);
			const y = column.sort(b);
			if (x < y) return -sign;
			if (x > y) return sign;
			return 0;
		});
	}

	function rowOf(name) {
		return view.rows.find(function (r) { return r.name === name; }) || null;
	}

	function selection() {
		return view.rows.filter(function (r) { return view.selected[r.name]; });
	}

	// What a given action may actually touch. Every batch button reads its
	// count from here, so a button can never offer more than it will do.
	function applicable(what) {
		return selection().filter(function (r) {
			if (what === "approve") return r.docstatus === 0;
			if (what === "delete") return r.docstatus === 0;
			if (what === "hold") {
				return r.docstatus === 1 && !r.on_hold && r.status !== "Sent";
			}
			if (what === "release") {
				return r.docstatus === 1 && !!r.on_hold;
			}
			// Sending takes a draft as well: the send button approves what it
			// is about to send. Two buttons for one intention was a step
			// people took by rote, and a step taken by rote is not an
			// approval -- it is a click. "Approve for sending" stays for the
			// case where somebody really only wants to approve.
			if (what === "send") {
				return !!r.sendable || kefiya.outbox_only_lacks_approval(r);
			}
			if (what === "approve_to_send") {
				return !r.sendable && kefiya.outbox_only_lacks_approval(r);
			}
			// Approved, kept here for a later day, and nothing else in the
			// way: "Send now" brings the date forward to today and sends.
			if (what === "send_now") {
				return kefiya.outbox_not_due_yet(r);
			}
			return false;
		});
	}

	// --- rendering ----------------------------------------------------------

	function header() {
		let h = "<div class='zk-bar'>";
		if (view.can.create) {
			h += "<button class='zk-primary' data-act='new'>"
				+ __("New transfer") + "</button>";
		}
		h += "<input data-act='q' placeholder='"
			+ esc(__("Search — recipient, IBAN, reference, amount")) + "'"
			+ " value=\"" + esc(view.query) + "\">";
		h += "<label class='zk-chk'><input type='checkbox' data-act='sent'"
			+ (view.showSent ? " checked" : "") + "> "
			+ __("show sent") + "</label>";
		// No "Refresh": the browser reloads the page.
		h += "</div>";
		return h;
	}

	// Whether there is a receipt, at a glance. An order without one is the one
	// worth stopping at, so the absence is stated rather than left as an empty
	// cell that could equally mean "not loaded".
	function receiptCell(r) {
		const count = Number(r.receipts || 0);
		if (!count) {
			return "<span class='zk-nodoc' title=\"" + esc(__("No receipt"))
				+ "\">—</span>";
		}
		return "<span class='zk-doc' title=\"" + esc(__("Open the order to"
			+ " see the receipts")) + "\">\u{1F4CE} " + count + "</span>";
	}

	// One control above each column: the state as several choices, the
	// account, due and receipt as one, recipient as text, amount as a lower
	// bound. Kept in the user settings like the sort order.
	function filterRow() {
		let h = "<tr class='zk-filters'><th class='zk-cx'></th>";
		kefiya.OUTBOX_COLUMNS.forEach(function (c) {
			const f = c.filter;
			const want = view.filters[c.key];
			h += "<th>";
			if (f && f.type === "set") {
				const chosen = Array.isArray(want) ? want : [];
				h += "<details data-filter-set='" + esc(c.key) + "'"
					+ (view.openFilter === c.key ? " open" : "") + ">"
					+ "<summary>" + esc(chosen.length
						? f.options(view.rows).filter(function (o) {
							return chosen.indexOf(o.id) !== -1;
						}).map(function (o) { return o.label; }).join(", ")
						: __("All")) + "</summary><div class='zk-fset'>"
					+ f.options(view.rows).map(function (o) {
						return "<label><input type='checkbox' data-fset='"
							+ esc(c.key) + "' value='" + esc(o.id) + "'"
							+ (chosen.indexOf(o.id) !== -1 ? " checked" : "")
							+ "> " + esc(o.label) + "</label>";
					}).join("") + "</div></details>";
			} else if (f && f.type === "choice") {
				h += "<select data-filter='" + esc(c.key) + "'><option value=''>"
					+ esc(__("All")) + "</option>"
					+ f.options(view.rows).map(function (o) {
						return "<option value='" + esc(o.id) + "'"
							+ (String(want || "") === o.id ? " selected" : "")
							+ ">" + esc(o.label) + "</option>";
					}).join("") + "</select>";
			} else if (f && (f.type === "text" || f.type === "min")) {
				h += "<input data-filter='" + esc(c.key) + "'"
					+ (f.type === "min"
						? " type='number' step='0.01' placeholder='"
							+ esc(__("from")) + "'"
						: " placeholder='" + esc(__("Filter")) + "'")
					+ " value=\"" + esc(want === undefined || want === null
						? "" : String(want)) + "\">";
			}
			h += "</th>";
		});
		return h + "</tr>";
	}

	function setFilter(key, value) {
		if (value === "" || value === null
				|| (Array.isArray(value) && !value.length)) {
			delete view.filters[key];
		} else {
			view.filters[key] = value;
		}
		// What is filtered out is no longer selected: Send would otherwise
		// carry orders nobody sees.
		const shown = {};
		visible().forEach(function (r) { shown[r.name] = 1; });
		Object.keys(view.selected).forEach(function (name) {
			if (!shown[name]) delete view.selected[name];
		});
		remember();
		render();
	}

	function table() {
		const arrow = function (key) {
			if (view.sortBy !== key) return "";
			return view.sortDir === "asc" ? " ▲" : " ▼";
		};
		let h = "<table class='zk-tb'><thead><tr>";
		h += "<th class='zk-cx'><input type='checkbox' data-act='all'"
			+ " title=\"" + esc(__("Select all listed orders")) + "\"></th>";
		kefiya.OUTBOX_COLUMNS.forEach(function (c) {
			h += "<th class='zk-sortable" + (c.right ? " r" : "") + "'"
				+ " data-col='" + esc(c.key) + "'"
				+ " title=\"" + esc(__("Sort by this column. Clicking the"
					+ " sorted column again reverses it, once more restores"
					+ " the default order.")) + "\">"
				+ esc(c.label) + arrow(c.key) + "</th>";
		});
		h += "</tr>" + filterRow() + "</thead><tbody>";

		sorted().forEach(function (r) {
			const st = kefiya.outbox_state(r);
			const items = r.items || [];
			const many = items.length > 1;
			const who = many
				? __("{0} recipients", [items.length])
				: (kefiya.outbox_recipient(r) || "—");
			const sub = many
				? esc(kefiya.outbox_recipient(r)).slice(0, 110)
				: (esc((items[0] && items[0].purpose) || "")
					+ (items[0] && items[0].recipient_iban
						? "<br><span class='zk-iban'>"
							+ esc(kefiya.iban_pretty(items[0].recipient_iban))
							+ "</span>"
						: ""));
			let due;
			if (!r.execution_date) {
				due = "<span class='zk-sub'>" + __("as soon as possible")
					+ "</span>";
			} else {
				due = dmy(r.execution_date) + "<div class='zk-sub'>"
					+ (r.manage_due_date
						? __("held here")
						: __("dated at the bank"))
					+ "</div>";
			}

			h += "<tr class='zk-row' data-n='" + esc(r.name) + "' tabindex='0'"
				+ " title=\"" + esc(rowTitle(r)) + "\">"
				+ "<td class='zk-cx'><input type='checkbox' data-pick='"
					+ esc(r.name) + "'"
					+ (view.selected[r.name] ? " checked" : "") + "></td>"
				+ "<td><span class='zk-badge' style='color:" + st.fg
					+ ";background:" + st.bg + "'>" + esc(st.label)
					+ "</span></td>"
				+ "<td>" + esc(r.bank_account || "")
					+ (payingIban(r)
						? "<div class='zk-sub zk-iban'>"
							+ esc(kefiya.iban_pretty(payingIban(r))) + "</div>"
						: "")
					+ "<div class='zk-sub'>" + esc(r.company || "")
					+ "</div>" + fundsLine(r)
					+ "<div class='zk-sub'>" + esc(r.name) + "</div></td>"
				+ "<td><b>" + esc(who) + "</b><div class='zk-sub'>" + sub
					+ "</div></td>"
				+ "<td>" + due + "</td>"
				+ "<td class='r'>" + money(r.total_amount) + "</td>"
				+ "<td class='r'>" + receiptCell(r) + "</td>"
				+ "<td class='zk-sub'>" + esc(r.blocked || "")
					+ (r.short === "limit"
						? "<div style='color:#A32D2D'>"
							+ esc(__("Over the bank's limit")) + "</div>"
						: r.short === "funds"
							? "<div style='color:#A32D2D'>"
								+ esc(__("More than the account still carries"))
								+ "</div>"
							: "")
					+ ((r.doubles || []).length
						? "<div style='color:#A32D2D'>"
							+ esc(__("Possibly a double payment")) + "</div>"
						: "")
					+ (r.instant_payment
						? "<div>" + __("Instant payment") + "</div>" : "")
					+ splitButton(r)
					+ "</td></tr>";
		});
		return h + "</tbody></table>";
	}

	function footer() {
		const sel = selection();
		let sum = 0;
		sel.forEach(function (r) { sum += Number(r.total_amount || 0); });
		let open = 0;
		view.rows.forEach(function (r) {
			if (r.docstatus === 1 && r.status !== "Sent") {
				open += Number(r.total_amount || 0);
			}
		});

		let h = "<div class='zk-foot'><div class='zk-sums'>"
			+ "<div>" + __("Selected: {0} orders · {1}",
				[sel.length, money(sum)]) + "</div>"
			+ "<div class='zk-sub'>"
			+ __("Approved and still here: {0}", [money(open)])
			+ "</div></div><div class='zk-acts'>";

		const button = function (act, label, count, cls) {
			return "<button data-act='" + act + "' class='" + (cls || "") + "'"
				+ (count ? "" : " disabled") + ">"
				+ esc(label) + (count ? " (" + count + ")" : "") + "</button>";
		};

		if (view.can.delete) {
			h += button("delete", __("Delete"), applicable("delete").length);
		}
		if (view.can.submit) {
			h += button("release", __("Cancel hold"),
				applicable("release").length);
			h += button("hold", __("Hold back"), applicable("hold").length);
			h += button("approve", __("Approve for sending"),
				applicable("approve").length);
			// The button says what it will do. With a draft in the selection
			// that is two things, and a button that only says "Send" would
			// approve one without ever mentioning it.
			h += button("send",
				applicable("approve_to_send").length
					? __("Approve and send")
					: __("Send"),
				// Orders kept here for a later day count as well: Send asks
				// whether they go today (bringLaterForward) -- one button
				// for one intention, not a second one beside it.
				applicable("send").length + applicable("send_now").length,
				"zk-send");
		} else {
			h += "<div class='zk-sub'>"
				+ __("Sending needs the right to approve.") + "</div>";
		}
		return h + "</div></div>";
	}

	function render() {
		let h = header();
		if (!view.rows.length) {
			h += "<div class='zk-empty'>" + (view.query
				? __("Nothing found.")
				: __("There is nothing to send. Transfers collect here until"
					+ " they go out.")) + "</div>";
			root.innerHTML = h;
			bind();
			return;
		}
		root.innerHTML = h + table() + footer();
		bind();
	}

	// --- events -------------------------------------------------------------

	function bind() {
		const q = root.querySelector("[data-act='q']");
		if (q) {
			// stopPropagation: the desk binds single keys as shortcuts, and
			// typing an IBAN would otherwise trigger them.
			q.onkeydown = function (e) {
				e.stopPropagation();
				if (e.key === "Enter") { view.query = q.value; load(); }
			};
			q.onchange = function () { view.query = q.value; load(); };
		}

		root.querySelectorAll("[data-act]").forEach(function (el) {
			const act = el.getAttribute("data-act");
			if (act === "q") return;
			if (act === "sent") {
				el.onchange = function () {
					view.showSent = el.checked;
					remember();
					load();
				};
				return;
			}
			if (act === "all") {
				el.onchange = function () {
					// What is listed -- a filtered-out order is not selected
					// behind the person's back.
					visible().forEach(function (r) {
						if (el.checked) view.selected[r.name] = true;
						else delete view.selected[r.name];
					});
					render();
				};
				return;
			}
			el.onclick = function () { act_on(act); };
		});

		root.querySelectorAll("[data-pick]").forEach(function (el) {
			el.onchange = function () {
				const name = el.getAttribute("data-pick");
				if (el.checked) view.selected[name] = true;
				else delete view.selected[name];
				render();
			};
		});

		root.querySelectorAll("[data-filter]").forEach(function (el) {
			const key = el.getAttribute("data-filter");
			// stopPropagation: the desk binds single keys as shortcuts.
			el.onkeydown = function (e) {
				e.stopPropagation();
				if (e.key === "Enter") setFilter(key, el.value);
			};
			el.onchange = function () { setFilter(key, el.value); };
		});
		root.querySelectorAll("details[data-filter-set]").forEach(function (d) {
			d.ontoggle = function () {
				if (d.open) view.openFilter = d.getAttribute("data-filter-set");
				else if (view.openFilter === d.getAttribute("data-filter-set")) {
					view.openFilter = null;
				}
			};
		});
		root.querySelectorAll("[data-fset]").forEach(function (el) {
			el.onchange = function () {
				const key = el.getAttribute("data-fset");
				const chosen = [];
				root.querySelectorAll("[data-fset='" + key + "']:checked")
					.forEach(function (x) { chosen.push(x.value); });
				view.openFilter = key;
				setFilter(key, chosen);
			};
		});

		root.querySelectorAll("th.zk-sortable").forEach(function (th) {
			th.onclick = function () { sortBy(th.getAttribute("data-col")); };
		});

		root.querySelectorAll("[data-split]").forEach(function (b) {
			b.onclick = function (e) {
				e.preventDefault();
				e.stopPropagation();
				kefiya.offer_split(b.getAttribute("data-split"),
					{ changed: load, sendNow: sendNow });
			};
		});

		root.querySelectorAll("tr.zk-row").forEach(function (tr) {
			const open = function (e) {
				// The checkbox is in the row and does something else, and so
				// does the split button.
				if (e.target && e.target.closest
						&& (e.target.closest(".zk-cx")
							|| e.target.closest("[data-split]"))) return;
				details(tr.getAttribute("data-n"));
			};
			tr.onclick = open;
			tr.onkeydown = function (e) {
				if (e.target && e.target.closest
						&& e.target.closest("[data-split]")) return;
				if (e.key === "Enter" || e.key === " ") {
					e.preventDefault();
					open(e);
				}
			};
		});
	}

	// Three states, not two: ascending, descending, and back to the order the
	// server sends -- which is the useful one (drafts first, then by due date)
	// and would otherwise be unreachable once a column had been clicked.
	function sortBy(key) {
		if (view.sortBy !== key) {
			view.sortBy = key;
			view.sortDir = "asc";
		} else if (view.sortDir === "asc") {
			view.sortDir = "desc";
		} else {
			view.sortBy = null;
			view.sortDir = "asc";
		}
		remember();
		render();
	}

	function act_on(act) {
		if (act === "new") return newTransfer();
		if (act === "approve") return approve();
		if (act === "delete") return remove();
		if (act === "hold") return hold(1);
		if (act === "release") return hold(0);
		if (act === "send") return send();
	}

	function details(name) {
		const r = rowOf(name);
		if (!r) return;
		kefiya.transfer_details(r, {
			payers: view.payers,
			canWrite: !!view.can.write,
			canSplit: maySplit(r),
			sendNow: sendNow,
			funds: view.funds[r.kefiya_login] || null,
			onChanged: load,
		});
	}

	function newTransfer() {
		kefiya.transfer_form({ payers: view.payers, onSaved: load });
	}

	// --- the actions --------------------------------------------------------

	// Approving is the step the page is asked about most often, so it says
	// what it does rather than asking "are you sure": amounts and recipients
	// are locked from here on, and nothing is paid yet.
	function approve() {
		const rows = applicable("approve");
		if (!rows.length || view.busy) return;
		const names = rows.map(function (r) { return r.name; });
		let sum = 0;
		rows.forEach(function (r) { sum += Number(r.total_amount || 0); });

		frappe.confirm(
			"<div>" + __("Approve {0} orders over {1}?",
				[rows.length, money(sum)]) + "</div>"
			+ "<div class='text-muted small' style='margin-top:8px'>"
			+ __("Approving locks the amounts and the recipients. No money"
				+ " moves: sending is the next, separate step and the bank"
				+ " asks for a TAN then.") + "</div>",
			function () {
				view.busy = true;
				frappe.call({
					method: "kefiya.utils.client.approve_transfers",
					args: { transfer_names: JSON.stringify(names) },
					freeze: true,
					freeze_message: __("Approving …"),
				}).then(function (r) {
					view.busy = false;
					const m = (r && r.message) || {};
					reportBatch(m.approved || [], m.refused || [],
						__("Approved: {0}", [(m.approved || []).length]),
						__("Not approved"));
					load();
				}).catch(function (r) {
					view.busy = false;
					reportFailure(__("Not approved"), r);
					load();
				});
			});
	}

	function hold(on) {
		const rows = applicable(on ? "hold" : "release");
		if (!rows.length || view.busy) return;
		const names = rows.map(function (r) { return r.name; });
		view.busy = true;
		frappe.call({
			method: "kefiya.utils.client.set_transfer_hold",
			args: { transfer_names: JSON.stringify(names), on_hold: on ? 1 : 0 },
		}).then(function () {
			view.busy = false;
			frappe.show_alert({
				message: on
					? __("Held back: {0}", [names.length])
					: __("Released again: {0}", [names.length]),
				indicator: "green",
			}, 4);
			load();
		}).catch(function (r) {
			view.busy = false;
			reportFailure(__("Not changed"), r);
			load();
		});
	}

	// Deleting is one call per document -- there is no batch endpoint for it,
	// and inventing one would mean writing a second delete path past the
	// framework's permission checks. They run in sequence so a refusal names
	// the order it belongs to.
	function remove() {
		const rows = applicable("delete");
		if (!rows.length || view.busy) return;

		frappe.confirm(
			__("Delete {0} drafts? They are gone afterwards.", [rows.length]),
			function () {
				view.busy = true;
				const gone = [];
				const failed = [];
				let chain = Promise.resolve();
				rows.forEach(function (r) {
					chain = chain.then(function () {
						return frappe.call({
							method: "frappe.client.delete",
							args: { doctype: "Kefiya Transfer", name: r.name },
						}).then(function () {
							gone.push(r.name);
							delete view.selected[r.name];
						}).catch(function (e) {
							failed.push({ name: r.name, reason: errText(e) });
						});
					});
				});
				chain.then(function () {
					view.busy = false;
					reportBatch(gone, failed,
						__("Deleted: {0}", [gone.length]),
						__("Not deleted"));
					load();
				});
			});
	}

	// Orders kept here for a later day, selected for sending: asked once
	// whether they go today. On a yes their date becomes today (pay_now), the
	// page reloads, and the ordinary send runs with its own confirmation,
	// limit, funds and TAN. Nothing changes before the answer.
	function bringLaterForward(later) {
		const list = later.map(function (r) {
			return "<li>" + esc(r.name) + " · " + esc(kefiya.outbox_recipient(r))
				+ " · " + money(r.total_amount) + " · " + __("due {0}",
					[esc(dmy(r.execution_date))]) + "</li>";
		}).join("");
		frappe.confirm(
			__("Send these orders today instead of on their date?")
				+ "<ul style='margin-top:8px'>" + list + "</ul>"
				+ "<div class='text-muted small'>" + __("Their execution date"
				+ " becomes today. You confirm the send in the next step.")
				+ "</div>",
			function () {
				frappe.call({
					method: "kefiya.utils.client.pay_now",
					args: { transfer_names: JSON.stringify(
						later.map(function (r) { return r.name; })) },
					freeze: true,
				}).then(function (r) {
					const res = (r && r.message) || {};
					if (res.status !== "ok") {
						reportFailure(__("Not changed"), { message: res.message });
						return;
					}
					// Reloaded first, so the rows are sendable now; the
					// selection is kept by name.
					load().then(function () { send(); });
				});
			});
	}

	// A part of a split that is due today, sent straight from the box that
	// reported the split: selected alone and sent the ordinary way -- the same
	// confirmation, approval and TAN as pressing Send on it in the list.
	function sendNow(name) {
		return load().then(function () {
			if (!rowOf(name)) return;
			view.selected = {};
			view.selected[name] = true;
			render();
			send();
		});
	}

	function send() {
		const rows = applicable("send");
		if (view.busy) return;
		const later = applicable("send_now");
		if (later.length) {
			bringLaterForward(later);
			return;
		}
		if (!rows.length) {
			// Said, not swallowed. An order held at the payee check was
			// selected, Send was pressed, and nothing happened at all -- over
			// and over, with the reason sitting in the row.
			const held = selection().filter(function (r) { return r.blocked; });
			if (held.length) {
				frappe.msgprint({
					title: __("Not sent"), indicator: "orange",
					message: held.map(function (r) {
						return "<div><b>" + esc(r.name) + "</b>: "
							+ esc(r.blocked) + "</div>";
					}).join(""),
				});
			}
			return;
		}

		// One collective order leaves from exactly ONE account -- that is
		// what makes it one order. Sent one after another, each order pays
		// from its own account, so a selection across accounts is only
		// refused for the collective way, and only there.
		const groups = groupByAccount(rows);

		const skipped = selection().length - rows.length;
		let sum = 0;
		rows.forEach(function (r) { sum += Number(r.total_amount || 0); });

		// One block per account, each with its own ordering party. A single
		// block over a mixed selection would name one account and debit
		// several.
		let message = "<div>"
			+ (groups.length > 1
				? __("{0} orders over {1} go to the bank from {2} accounts.",
					[rows.length, money(sum), groups.length])
				: __("{0} orders over {1} go from {2} to the bank.",
					[rows.length, money(sum), esc(rows[0].bank_account || "")]))
			+ "</div>"
			+ groups.map(function (group) {
				return kefiya.outbox_confirm_html(group.rows, group.payer);
			}).join("");
		if (skipped > 0) {
			message += "<div class='text-muted small' style='margin-top:8px'>"
				+ __("{0} selected orders are not being sent — they are held"
					+ " back, already sent, or not due yet.", [skipped])
				+ "</div>";
		}
		// Sending approves. Said out loud, because approving locks amounts and
		// recipients and that is not something to discover afterwards.
		const toApprove = applicable("approve_to_send");
		if (toApprove.length) {
			message += "<div class='text-muted small' style='margin-top:8px'>"
				+ __("{0} of them are still drafts and are approved as they"
					+ " are sent. Approving locks their amounts and"
					+ " recipients.", [toApprove.length])
				+ "</div>";
		}
		message += "<div class='text-muted small' style='margin-top:8px'>"
			+ __("The bank will usually ask for a release (TAN or a"
				+ " confirmation in its app). Nothing is debited until then.")
			+ "</div>";

		if (rows.length === 1) {
			frappe.confirm(message, function () {
				// One call, and the approval happens inside it -- AFTER the
				// server has accepted the batch. Approving here first, as
				// this page did, meant a batch refused for mixing execution
				// dates left its drafts locked for nothing, undoable only by
				// cancelling and re-entering them. The endpoint knows every
				// refusal; the browser knows none.
				handToBank([rows[0].name], rows[0].kefiya_login,
					toApprove.length);
			});
			return;
		}
		askHowToSend(rows, message, toApprove, groups.length === 1);
	}

	//: The selection by paying account, in the order the rows came in. The
	//: payer carries the IBAN, which is what somebody comparing this against
	//: their online banking reads; the row names only the account.
	function groupByAccount(rows) {
		const groups = [];
		const seen = {};
		rows.forEach(function (r) {
			if (seen[r.kefiya_login] === undefined) {
				seen[r.kefiya_login] = groups.length;
				groups.push({
					login: r.kefiya_login,
					payer: view.payers.find(function (p) {
						return p.login === r.kefiya_login;
					}) || null,
					rows: [],
				});
			}
			groups[seen[r.kefiya_login]].rows.push(r);
		});
		return groups;
	}


	// The orders the next TAN belongs to. Set before anything goes to the
	// bank, kept through the payee check, cleared once the TAN is answered.
	function expectTan(login, names) {
		view.tanFor = { login: login, names: (names || []).slice() };
	}

	function handToBank(names, login, approving) {
		expectTan(login, names);
		view.busy = true;
		frappe.call({
			method: "kefiya.utils.client.send_transfer_outbox",
			args: { transfer_names: JSON.stringify(names),
				user_scope: login, confirmed: 1,
				approve_drafts: approving ? 1 : 0 },
			freeze: true,
			freeze_message: approving
				? __("Approving and sending …") : __("Sending to the bank …"),
		}).then(function (r) {
			view.busy = false;
			const m = (r && r.message) || {};
			// An order the approval turned away is named, whatever else
			// happened. A batch that reports only its successes is how half a
			// selection goes missing without anybody noticing.
			if ((m.refused || []).length) {
				reportBatch([], m.refused,
					__("Approved: {0}", [(m.approved || []).length]),
					__("Not approved"));
			}
			reportSendResult(m, (m.sent || []).length || names.length, login,
				m.sent || names);
		}).catch(function (r) {
			view.busy = false;
			reportFailure(__("Not sent"), r);
			load();
		});
	}

	// What a send came back with, said once. The release after a parked payee
	// check comes back the same three ways, and this was written out twice --
	// so the next status the server learns to return would have had two places
	// to be handled, and would have been handled in one.
	// What a send answered, in one word. Every caller asks this and none
	// reads the statuses itself, so a status the server learns to return is
	// handled in one place or in none -- never in one of two.
	function sendOutcome(m) {
		if (!m || m.status === "error") return "error";
		if (m.status === "kept_here") return "kept";
		if (m.status === "vop_mismatch") return "payee";
		if (m.status === "tan_required") {
			return (m.decoupled && kefiya.await_release) ? "release" : "tan";
		}
		return "done";
	}

	function reportSendResult(m, count, login, names) {
		const outcome = sendOutcome(m);
		if (outcome === "error" && m.over_funds && kefiya.funds_way_out) {
			// Not covered: offered a dated transfer or a split on the spot,
			// rather than a refusal to work out the next step from.
			kefiya.funds_way_out(m, {
				resend: function () {
					handToBank(m.names || names, login, 1);
				},
				changed: load,
				sendNow: sendNow,
			});
		} else if (outcome === "error" && m.not_due_yet) {
			// Kept here for a later day: offered to pay it today, then sent
			// through the same confirmed path as any send.
			frappe.confirm(esc(m.message || "") + "<br><br><b>"
				+ __("Pay it today instead?") + "</b>", function () {
				frappe.call({
					method: "kefiya.utils.client.pay_now",
					args: { transfer_names: JSON.stringify(m.names || names) },
					freeze: true,
				}).then(function (r) {
					const res = (r && r.message) || {};
					if (res.status !== "ok") {
						reportFailure(__("Not changed"), { message: res.message });
						return;
					}
					handToBank(m.names || names, login, 0);
				});
			});
		} else if (outcome === "kept") {
			// Over today's limit as a dated transfer: kept here and sent on
			// its day instead. Not an error -- and not "handed to the bank".
			frappe.msgprint({ title: __("Kept here until its date"),
				indicator: "orange", message: esc(m.message || "") });
		} else if (outcome === "error" && m.over_limit && m.can_split
				&& kefiya.limit_way_out) {
			// Over the bank's limit: the refusal comes with a table of parts
			// to edit and place, rather than a sum to work out by hand.
			kefiya.limit_way_out(m, { changed: load, sendNow: sendNow });
		} else if (outcome === "error") {
			frappe.msgprint({ title: __("Not sent"), indicator: "red",
				message: esc(m.message || "") });
		} else if (outcome === "payee") {
			expectTan(login, names);
			// Nothing was handed to the bank. This branch did not exist, so a
			// parked payee check fell into the success case below and was
			// reported in green -- for an order that never left.
			kefiya.vop_prompt({
				login: login, scope: login, answer: m.vop_result,
				// With the names. Dropping them here left the release box
				// with nothing to hand send_transfer_tan, so an order the
				// bank took after a payee release was marked nowhere.
				onResult: function (r2) {
					r2 = r2 || {};
					reportSendResult(r2, count, login,
						(r2.transfer_names || []).length
							? r2.transfer_names : names);
				}
			});
			return;
		} else if (outcome === "release" || outcome === "tan") {
			frappe.show_alert({ message: m.still_waiting && m.message
				? m.message : __("The bank asks for a release."),
				indicator: "orange" }, m.still_waiting ? 15 : 8);
			// A decoupled release is given in the banking app, and nobody
			// asked the bank afterwards whether it had been: the order stayed
			// "Due" with no error at all. So this page asks, in later
			// requests, until the bank says yes or the wait runs out.
			if (outcome === "release") {
				awaitRelease(login, names || [], count);
				return;
			}
		} else {
			view.selected = {};
			frappe.show_alert({
				message: __("Handed to the bank: {0} orders", [count]),
				indicator: "green" }, 8);
		}
		load();
	}

	// The release after a parked decoupled challenge, and what it came to.
	// "submitted" here means the server has already marked the orders sent.
	function awaitRelease(login, names, count) {
		kefiya.await_release({
			login: login, names: names, scope: login,
			done: function (status, message) {
				if (status === "submitted") {
					view.selected = {};
					frappe.show_alert({
						message: __("Released in the banking app. Handed to"
							+ " the bank: {0} orders", [count]),
						indicator: "green" }, 8);
				} else if (status === "error") {
					frappe.msgprint({ title: __("Release failed"),
						indicator: "red", message: esc(message || "") });
				} else {
					frappe.msgprint({ title: __("Still waiting for the release"),
						indicator: "orange",
						message: __("The bank has not reported the release."
							+ " If you confirmed it in the app, check your"
							+ " online banking before sending again; the"
							+ " order is still marked as not sent here.") });
				}
				load();
			}
		});
	}

	// Several orders can go two ways, and they are two different payments.
	// A collective order is ONE order at the bank carrying every payment,
	// authorised once; sent one after another, each is its own order and the
	// bank asks for each. This page picked the first silently, and the user
	// found out from the bank.
	//
	// No preselection: the choice is the point of asking.
	//: The two ways, as the settings name them and as the dialog offers them.
	//: One list, so a default stored on the instance cannot mean something
	//: the dialog does not offer.
	const TOGETHER = "As one collective order";
	const SEND_WAYS = [
		{ stored: "One after another",
			label: __("One after another — a release for each") },
		{ stored: TOGETHER,
			label: __("As one collective order — a single release") },
	];

	function askHowToSend(rows, message, toApprove, oneAccount) {
		// Across accounts only one way exists, and it is offered as the only
		// one rather than refusing the selection: a collective order is one
		// order from one account, but sending them one after another pays
		// each from its own.
		const ways = oneAccount
			? SEND_WAYS
			: SEND_WAYS.filter(function (way) {
				return way.stored !== TOGETHER;
			});
		const preset = ways.find(function (way) {
			return way.stored === view.sendDefault;
		}) || ways[0];
		const dialog = new frappe.ui.Dialog({
			title: __("Send {0} orders", [rows.length]),
			fields: [
				{ fieldtype: "HTML", options: message },
				{
					fieldtype: "Select", fieldname: "how", reqd: 1,
					label: __("How should these go to the bank?"),
					options: ways.map(function (way) { return way.label; }),
					// Pre-filled from Kefiya Settings, never decided from
					// there: the question is asked either way.
					default: preset.label,
					description: oneAccount
						? __("A collective order reaches the bank as a single"
							+ " order over the total, and one release covers"
							+ " all of it.")
						: __("Orders from several accounts are selected. They"
							+ " can only go one after another — a collective"
							+ " order leaves from exactly one account.")
				}
			],
			primary_action_label: __("Send"),
			primary_action: function (values) {
				const chosen = ways.find(function (way) {
					return way.label === values.how;
				});
				if (!chosen) return;
				dialog.hide();
				if (chosen.stored === TOGETHER) {
					handToBank(rows.map(function (r) { return r.name; }),
						rows[0].kefiya_login, toApprove.length);
				} else {
					sendOneByOne(rows, toApprove);
				}
			}
		});
		dialog.show();
	}

	// One order, one release, then the next.
	//
	// A typed TAN is answered in its own box. The loop waits for that box's
	// answer (view.afterTan) and carries on only when the bank took the TAN
	// -- it used to stop there and say so in a message behind the box, so
	// the rest of the selection sat waiting with nothing on the screen
	// (16.12.2026). A TAN that is refused, or a box nobody answers within
	// TAN_WAIT_MS, stops the loop and says how far it got, with the rest
	// still selected. Guessing that the TAN went through would mark orders
	// sent that never left.
	//: How long a sequence waits for a typed TAN before it stops.
	const TAN_WAIT_MS = 5 * 60 * 1000;

	function sendOneByOne(orders, toApprove) {
		// Each order carries its own paying account: across accounts this is
		// the only way, and every send has to reach the bank the order
		// actually pays from.
		const names = orders.map(function (r) { return r.name; });
		// Which of them are still drafts. Each is approved on its own turn,
		// immediately before its own send -- not all of them upfront. An
		// order that never goes out because the run stopped earlier must not
		// be left approved, and approving locks amounts and recipients.
		const isDraft = {};
		(toApprove || []).forEach(function (r) { isDraft[r.name] = 1; });
		view.busy = true;

		function finish(sent, name, why) {
			view.busy = false;
			if (why) {
				frappe.msgprint({
					title: __("Stopped at {0}", [name]), indicator: "orange",
					message: "<div>" + __("Sent so far: {0} of {1}.",
						[sent, names.length]) + "</div>"
						+ "<div style='margin-top:8px'>" + esc(why) + "</div>",
				});
			} else {
				view.selected = {};
				frappe.show_alert({
					message: __("Sent one after another: {0}", [sent]),
					indicator: "green" }, 8);
			}
			load();
		}

		// Asked through sendOutcome like every other caller, so a status
		// the server learns to return is never handled here and not there.
		function after(index, sent, m) {
			const name = names[index];
			switch (sendOutcome(m)) {
			case "done":
				step(index + 1, sent + 1);
				return;
			case "payee":
				expectTan(orders[index].kefiya_login, [name]);
				kefiya.vop_prompt({
					login: orders[index].kefiya_login,
					scope: orders[index].kefiya_login,
					answer: m.vop_result,
					onResult: function (r2) { after(index, sent, r2 || {}); },
				});
				return;
			case "release":
				kefiya.await_release({
					login: orders[index].kefiya_login, names: [name],
					scope: orders[index].kefiya_login,
					done: function (status, message) {
						if (status === "submitted") { step(index + 1, sent + 1); }
						else {
							finish(sent, name, message
								|| __("The bank has not reported the release."));
						}
					},
				});
				return;
			case "tan": {
				let settled = false;
				const give_up = setTimeout(function () {
					if (settled) return;
					settled = true;
					view.afterTan = null;
					finish(sent, name, __("No TAN was entered for this order. The remaining orders stay selected — press Send again to carry on."));
				}, TAN_WAIT_MS);
				view.afterTan = function (ok) {
					if (settled) return;
					settled = true;
					clearTimeout(give_up);
					if (ok) {
						step(index + 1, sent + 1);
					} else {
						finish(sent, name, __("The bank did not accept the TAN for this order. The remaining orders stay selected."));
					}
				};
				if (index + 1 < names.length) {
					frappe.show_alert({
						message: __("Enter the TAN for {0}. The other {1} orders follow by themselves.",
							[name, names.length - index - 1]),
						indicator: "blue" }, 10);
				}
				return;
			}
			default:
				finish(sent, name, m.message || __("Unknown error"));
			}
		}

		function step(index, sent) {
			if (index >= names.length) { finish(sent, null, null); return; }
			const name = names[index];
			const ready = isDraft[name]
				? frappe.call({
					method: "kefiya.utils.client.approve_transfers",
					args: { transfer_names: JSON.stringify([name]) },
					freeze: true, freeze_message: __("Approving …"),
				}).then(function (r) {
					const m = (r && r.message) || {};
					const refused = (m.refused || [])[0];
					if (refused) {
						finish(sent, name, refused.reason
							|| __("Not approved"));
						return false;
					}
					return true;
				})
				: Promise.resolve(true);

			ready.then(function (go) {
				if (!go) return;
				expectTan(orders[index].kefiya_login, [name]);
				return frappe.call({
					method: "kefiya.utils.client.submit_kefiya_transfer",
					args: { transfer_name: name,
						user_scope: orders[index].kefiya_login,
						confirmed: 1 },
					freeze: true,
					freeze_message: __("Sending {0} of {1} …",
						[index + 1, names.length]),
				}).then(function (r) {
					after(index, sent, (r && r.message) || {});
				});
			}).catch(function (r) {
				finish(sent, name, errText(r));
			});
		}

		step(0, 0);
	}

	// One message for a batch, and it names what did not work. A batch that
	// reports only its successes is how half a selection goes missing without
	// anybody noticing.
	function reportBatch(done, failed, okText, failTitle) {
		if (!failed.length) {
			frappe.show_alert({ message: okText, indicator: "green" }, 5);
			return;
		}
		const lines = failed.map(function (f) {
			return "<tr><td>" + esc(f.name) + "</td><td>"
				+ esc(f.reason || "") + "</td></tr>";
		}).join("");
		frappe.msgprint({
			title: failTitle, indicator: "orange",
			message: "<div>" + okText + "</div>"
				+ "<table style='width:100%;border-collapse:collapse;"
				+ "margin-top:8px'>" + lines + "</table>",
		});
	}

	// The bank asks for its release over the live connection. Without this the
	// send would sit there silently. The prompt itself is the shared one -- it
	// names the bank and the account, which a second copy here did not.
	//
	// Bound once per page load, but reading kefiya._outbox rather than this
	// closure: the page is rebuilt on every visit, and a handler holding the
	// first view would answer for a list nobody is looking at any more.
	// frappe.realtime.off() is not an option -- it would take the account
	// fetch's prompt with it.
	function bindTan() {
		if (kefiya._outbox_tan_bound) return;
		kefiya._outbox_tan_bound = true;
		try {
			frappe.realtime.on("fints_tan_interaction_required",
				function (data) {
					const live = kefiya._outbox;
					if (!live || !kefiya.tan_prompt) return;
					// Asked by the orders this page sent -- not only while a
					// request of its own is running. The TAN after a payee
					// check comes out of the release box's request, after
					// the send has returned, and "busy" had been false for
					// a while by then: the box never opened and the order
					// sat waiting for a TAN nobody was asked for.
					// Measured on 30.10.2026 at a comdirect account.
					const want = live.tanFor;
					if (want && (!data.fints_login
							|| data.fints_login === want.login)) {
						kefiya.tan_prompt(data, function (ok) {
							live.tanFor = null;
							// A sequence waiting for this TAN carries on (or
							// stops) itself, and reloads when it is done.
							const carryOn = live.afterTan;
							live.afterTan = null;
							if (carryOn) { carryOn(!!ok); return; }
							live.load();
						}, { transfer: want });
						return;
					}
					if (live.busy) kefiya.tan_prompt(data, live.load);
				});
		} catch (ignored) {}
	}

	view.load = load;
	view.render = render;
	kefiya._outbox = view;
	bindTan();
	load();
	return view;
};
