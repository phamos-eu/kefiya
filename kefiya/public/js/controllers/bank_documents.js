// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// The documents the bank handed over for an account -- statements, postbox
// documents -- as a list with a preview beside it.
//
//   kefiya.bank_documents.render($wrapper, bank_account)   // inline
//   kefiya.bank_documents.open(bank_account, document?)    // dialog
//   kefiya.bank_documents.preview(document_name)           // one document
//
// Inline on the Bank Account form (public/js/bank_account.js). The dialog is
// for any page that lists accounts and wants to show their documents without
// leaving it. Opening a document notes the first opening (mark_read), which
// is what "new" means wherever documents are counted.

frappe.provide("kefiya.bank_documents");

(function () {
	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));

	function period_text(d) {
		if (d.period_from && d.period_to) {
			return frappe.datetime.str_to_user(d.period_from) + " – "
				+ frappe.datetime.str_to_user(d.period_to);
		}
		if (d.document_date) return frappe.datetime.str_to_user(d.document_date);
		return frappe.datetime.str_to_user((d.fetched_on || "").slice(0, 10));
	}

	function load(bank_account, limit) {
		return frappe.call({
			method: "kefiya.utils.bank_documents.documents_for_account",
			args: { bank_account: bank_account, limit: limit || 200 },
		}).then((r) => (r && r.message) || []);
	}

	function mark_read(doc) {
		if (doc.read_on) return;
		doc.read_on = frappe.datetime.now_datetime();
		frappe.call({
			method: "kefiya.utils.bank_documents.mark_read",
			args: { name: doc.name },
		});
	}

	function viewer_html(doc) {
		if (!doc || !doc.file) {
			return `<div class="text-muted" style="padding:24px">${__("No file")}</div>`;
		}
		const url = encodeURI(doc.file);
		if ((doc.file_format || "").toUpperCase() === "PDF") {
			return `<iframe src="${url}" style="width:100%;height:100%;min-height:560px;border:0"></iframe>`;
		}
		return `<div style="padding:24px"><a href="${url}" target="_blank" rel="noopener">${__("Open file")}</a></div>`;
	}

	// The list on the left, the preview on the right.
	function build($wrapper, rows, selected) {
		if (!rows.length) {
			$wrapper.html(`<div class="text-muted" style="padding:8px 0">${__(
				"No documents from the bank for this account yet.")}</div>`);
			return;
		}
		const items = rows.map((d, i) => {
			const unread = d.read_on ? "" : `<span class="indicator-pill blue" style="margin-left:6px">${__("new")}</span>`;
			return `<a href="#" class="list-group-item list-group-item-action kefiya-bd-row" data-idx="${i}"
				style="display:block;padding:6px 10px;border-bottom:1px solid var(--border-color)">
				<div style="font-weight:500">${esc(d.title || d.name)}${unread}</div>
				<div class="text-muted small">${esc(period_text(d))} · ${esc(__(d.document_kind))} · ${esc(d.file_format || "")}</div>
			</a>`;
		}).join("");
		$wrapper.html(`
			<div class="kefiya-bd" style="display:flex;gap:12px;align-items:stretch;min-height:560px">
				<div class="kefiya-bd-list" style="flex:0 0 300px;max-height:640px;overflow:auto;border:1px solid var(--border-color);border-radius:6px">${items}</div>
				<div class="kefiya-bd-view" style="flex:1;border:1px solid var(--border-color);border-radius:6px;min-height:560px"></div>
			</div>`);
		const $view = $wrapper.find(".kefiya-bd-view");
		const show = (i) => {
			const d = rows[i];
			$wrapper.find(".kefiya-bd-row").css("background", "");
			$wrapper.find(`.kefiya-bd-row[data-idx="${i}"]`).css("background", "var(--fg-hover-color)");
			$view.html(viewer_html(d));
			mark_read(d);
			$wrapper.find(`.kefiya-bd-row[data-idx="${i}"] .indicator-pill`).remove();
		};
		$wrapper.find(".kefiya-bd-row").on("click", function (e) {
			e.preventDefault();
			show(parseInt($(this).attr("data-idx"), 10));
		});
		let start = 0;
		if (selected) {
			const found = rows.findIndex((d) => d.name === selected);
			if (found >= 0) start = found;
		}
		show(start);
	}

	kefiya.bank_documents.render = function ($wrapper, bank_account, selected) {
		$wrapper.html(`<div class="text-muted">${__("Loading …")}</div>`);
		return load(bank_account).then((rows) => build($wrapper, rows, selected));
	};

	kefiya.bank_documents.open = function (bank_account, selected) {
		const d = new frappe.ui.Dialog({
			title: __("Documents from the bank") + ": " + bank_account,
			size: "extra-large",
			fields: [{ fieldtype: "HTML", fieldname: "docs" }],
		});
		d.show();
		return kefiya.bank_documents.render(d.fields_dict.docs.$wrapper, bank_account, selected);
	};

	kefiya.bank_documents.preview = function (name) {
		return frappe.db.get_value("Kefiya Bank Document", name, "bank_account")
			.then((r) => {
				const ba = r && r.message && r.message.bank_account;
				if (ba) kefiya.bank_documents.open(ba, name);
			});
	};
})();
