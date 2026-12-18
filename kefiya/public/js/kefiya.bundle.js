// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// Everything this app wants loaded on every desk page.
//
// It is a bundle and not a plain file path for one reason: esbuild gives the
// built file a content hash and records it in assets.json, and hooks.py names
// the bundle rather than the built name. Assets under /assets are served with
// a long cache, so a plain path would leave browsers on the version they
// happened to fetch first -- the fix would be deployed and nobody would have
// it until they cleared their cache.
//
// Adding something here means it loads for every user on every page. That is
// a cost; the bar is that it must be needed by more than one page.

// An IBAN in groups of four, wherever one is shown to a person.
import "./controllers/iban_display";
// What the bank allows on an account. Both transfer forms ask it now, so
// it belongs to every page rather than to one doctype.
import "./controllers/account_capabilities";
// What our own payment history says about a recipient. Asked at entry,
// because the person who sends the order is not the one who saw the
// invoice.
import "./controllers/payee_check";
// What a failed frappe.call actually said. Shared by the fetch and the TAN
// box, which were one file until the box moved out.
import "./controllers/call_error";
// The one session window (progress, log, and the question below it). The
// TAN box asks inside it since 02.12.2026, so it must be there wherever the
// box is -- the Kefiya page and the outgoing payments included, which never
// loaded it.
import "./controllers/fints_progress_log";
// The TAN box. Three callers -- the collective fetch, the outgoing payments
// and the Kefiya Login form -- and no share in what any of them does
// otherwise, so it is not a part of any one of them.
import "./controllers/tan_prompt";
// The box that shows what the bank said about a payee and releases the
// order. Two callers -- the transfer form and the outgoing payments --
// and the second one had no way to reach it while it lived in a file that
// is included into doctype JS rather than bundled.
import "./controllers/vop_prompt";
// One account's fetch result as log lines. A pure function of the server's
// summary, kept apart from the run that produces it.
import "./controllers/fetch_log";
import "./controllers/bank_refresh";
// Opened from the outgoing-payments page, and from anywhere else that wants
// to show one transfer without navigating away from what the reader is doing.
import "./controllers/transfer_details";
// Entering and correcting one transfer, with the execution options the
// document has always carried.
import "./controllers/transfer_form";
// The outgoing-payments list. It used to be a stored script on one site; the
// page there is now a bootstrap that calls kefiya.payment_outbox().
// Das Aussehen dieser Liste, getrennt von ihrem Verhalten.
import "./controllers/outbox_style";
// The standing orders, shown below the outgoing payments.
import "./controllers/standing_orders_panel";
// The way out of "the account does not cover this": a dated transfer, or
// the amount split into parts. Offered by the outgoing payments and the form.
import "./controllers/funds_way_out";
import "./controllers/limit_way_out";
import "./controllers/split_offer";
import "./controllers/transfer_again";
// What a row of the outgoing list says, and the filters above it.
import "./controllers/outbox_row";
import "./controllers/outbox_filters";
import "./controllers/payment_outbox";
// Correcting the forecast by hand. The form, the list and any page that shows
// the forecast use the same three dialogs.
import "./controllers/forecast_actions";
// Shared by the Kefiya Login, Kefiya Schedule and Kefiya Import forms and the
// Bank Account Wizard page; the forms no longer include them themselves.
import "./controllers/fints_interactive";
import "./controllers/iban_tools";
// The documents the bank handed over for an account, as list and preview.
// The Bank Account form shows them inline; any page that lists accounts can
// open them in a dialog (kefiya.bank_documents.open).
import "./controllers/bank_documents";
