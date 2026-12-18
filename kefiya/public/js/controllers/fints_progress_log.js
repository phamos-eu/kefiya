// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt

/**
 * A single, persistent progress window for FinTS operations.
 *
 * The previous behaviour called frappe.show_progress() per message and
 * frappe.hide_progress() on every completed step. Fetching several accounts --
 * or several data types for one account via "fetch all" -- therefore flashed
 * one window after another and left no trace of what had happened.
 *
 * This keeps one window open for the whole run and appends every message as a
 * timestamped line, the way a classic banking client shows its session log.
 * The window stays open when the run finishes so the log stays readable; the
 * user closes it.
 */
frappe.provide("kefiya.progress");

// Bundled AND included into some doctype scripts. A second load must not
// replace the object: it holds the open window and its log, and the TAN box
// may be asking in it right now.
if (!kefiya.progress.prompt) kefiya.progress = {
	dialog: null,
	$log: null,
	$bar: null,
	$status: null,
	finished: false,

	// The log lives here, not in the DOM. The window can be closed mid-run,
	// and the session log has to survive that and be restored when the
	// window comes back.
	entries: [],
	percent: 0,

	/** Open the window if needed and return it. */
	ensure: function (title) {
		if (this.dialog && this.dialog.$wrapper && this.dialog.display) {
			return this.dialog;
		}

		// Bound to THIS window, not to this.dialog. A new window can take
		// this.dialog's place while the old one is still fading out, and the
		// old one's onhide then emptied the reference to the new one: its
		// "Close" called hide() on nothing and only the x still worked
		// (18.12.2026).
		const dialog = new frappe.ui.Dialog({
			title: title || __("Bank transfer session"),
			size: "large",
			primary_action_label: __("Close"),
			primary_action: () => dialog.hide(),
		});
		this.dialog = dialog;

		this.dialog.$body.html(`
			<div class="kefiya-progress">
				<div class="progress" style="height: 10px; margin-bottom: 8px;">
					<div class="progress-bar kefiya-progress-bar"
						role="progressbar" style="width: 0%;"></div>
				</div>
				<div class="text-muted kefiya-progress-status"
					style="margin-bottom: 8px;">${__("Starting...")}</div>
				<div class="kefiya-progress-log"
					style="max-height: 340px; overflow-y: auto;
					       font-family: var(--font-stack-monospace, monospace);
					       font-size: 11px; line-height: 1.7;
					       background: var(--control-bg, #f4f5f6);
					       border-radius: 6px; padding: 8px 10px;"></div>
				<div class="kefiya-progress-prompt"
					style="display: none; margin-top: 12px; padding-top: 10px;
					       border-top: 1px solid var(--border-color, #d1d8dd);"></div>
			</div>
		`);

		this.$bar = this.dialog.$body.find(".kefiya-progress-bar");
		this.$status = this.dialog.$body.find(".kefiya-progress-status");
		this.$log = this.dialog.$body.find(".kefiya-progress-log");
		this.$prompt = this.dialog.$body.find(".kefiya-progress-prompt");
		this.install_capture();

		dialog.onhide = () => {
			// Only if it is still the current window: an older one closing
			// late must not take the newer one's question and reference.
			if (this.dialog !== dialog) {
				return;
			}
			// Closing the window ends the question in it as well -- the same
			// as closing a separate box used to: a release wait stops asking.
			this.clear_prompt();
			this.dialog = null;
			this.$prompt = null;
		};

		this.render();
		this.dialog.show();
		return this.dialog;
	},

	/** Paint the retained entries into a freshly opened window. */
	render: function () {
		if (!this.$log) {
			return;
		}
		this.$log.empty();
		this.entries.forEach((entry) => {
			const $line = $("<div>").text(`${entry.stamp}  ${entry.message}`);
			if (entry.isError) {
				$line.css("color", "var(--text-danger, #c0392b)");
			}
			this.$log.append($line);
		});
		this.$bar.css("width", this.percent + "%");
		this.$log.scrollTop(this.$log[0].scrollHeight);
		const last = this.entries[this.entries.length - 1];
		this.$status.text(
			this.finished ? __("Finished.") : (last ? last.message : __("Starting..."))
		);
	},

	/** Start a new session log (call before kicking off a fresh run). */
	reset: function () {
		this.entries = [];
		this.percent = 0;
		this.finished = false;
		// An open window shows the new, empty log too -- not the last run's.
		if (this.is_open()) {
			this.render();
		}
	},

	push: function (message, isError) {
		// Skip consecutive duplicates: the backend reports the same step for
		// each account, which would otherwise bury the real events.
		const last = this.entries[this.entries.length - 1];
		if (last && last.message === message && !isError) {
			return false;
		}
		this.entries.push({
			stamp: frappe.datetime.now_time(),
			message: message,
			isError: !!isError,
		});
		return true;
	},

	/**
	 * Append one line and move the bar.
	 *
	 * @param {string} message  text to append
	 * @param {number} progress 0-100
	 * @param {string} [title]  window title, e.g. the login being fetched
	 */
	update: function (message, progress, title) {
		this.percent = Math.max(0, Math.min(100, parseInt(progress, 10) || 0));
		const appended = message ? this.push(message, false) : false;
		if (this.percent >= 100) {
			this.finished = true;
		}

		this.ensure(title);
		if (title && this.dialog.set_title) {
			this.dialog.set_title(title);
		}

		this.$bar.css("width", this.percent + "%");
		if (appended) {
			const entry = this.entries[this.entries.length - 1];
			this.$log.append($("<div>").text(`${entry.stamp}  ${entry.message}`));
			this.$log.scrollTop(this.$log[0].scrollHeight);
		}
		if (message) {
			this.$status.text(message);
		}
		if (this.finished) {
			this.$status.text(__("Finished."));
		}
	},

	/** Record a failure without closing the window -- the log is the point. */
	error: function (message, title) {
		this.push(message, true);
		this.ensure(title);
		const entry = this.entries[this.entries.length - 1];
		this.$log.append(
			$("<div>")
				.css("color", "var(--text-danger, #c0392b)")
				.text(`${entry.stamp}  ${entry.message}`)
		);
		this.$log.scrollTop(this.$log[0].scrollHeight);
		this.$status.text(message);
	},

	/**
	 * Hide the window without discarding the log. The next update() restores
	 * it, entries intact.
	 */
	hide: function () {
		if (this.dialog) {
			this.dialog.hide();
		}
	},

	/** Is the session window on screen? */
	is_open: function () {
		return !!(this.dialog && this.dialog.$wrapper && this.dialog.display);
	},

	/** A plain line in the log, opening the window if needed. */
	note: function (message, isError, title) {
		if (!message) {
			return;
		}
		if (isError) {
			this.error(message, title);
			return;
		}
		this.ensure(title);
		if (this.push(message, false)) {
			const entry = this.entries[this.entries.length - 1];
			this.$log.append($("<div>").text(`${entry.stamp}  ${entry.message}`));
			this.$log.scrollTop(this.$log[0].scrollHeight);
		}
	},

	/**
	 * Ask something inside the session window, below the log.
	 *
	 * One window for the whole bank session (decision 02.12.2026): progress,
	 * every message underneath, and the question -- TAN, release in the app,
	 * which account -- at the bottom of the same window. Before, the TAN box,
	 * the error box and the progress window stacked on top of each other.
	 *
	 * Returns a box with the parts of a frappe.ui.Dialog the callers use:
	 * get_field, get_value(s), fields_dict, get_primary_btn, hide, show and a
	 * $wrapper that fires "shown.bs.modal" once on screen and
	 * "hidden.bs.modal" once the question is gone -- answered, replaced by a
	 * newer one, or the window closed.
	 *
	 * @param {Array}    fields   Frappe field definitions
	 * @param {Function} onSubmit (values, box); unless opts.keep_open the
	 *                            question is cleared before it runs, as
	 *                            frappe.prompt hides before its callback
	 * @param {string}   title    window title
	 * @param {Object}   opts     primary_label, keep_open, sole_exit: the
	 *                            question's button is the only way out --
	 *                            the window's own "Close" and its x are
	 *                            hidden while it is open, and the button
	 *                            closes the window after answering
	 */
	prompt: function (fields, onSubmit, title, opts) {
		opts = opts || {};
		this.ensure(title);
		if (title && this.dialog.set_title) {
			this.dialog.set_title(title);
		}
		// A newer question replaces the open one; there is only one bottom.
		this.clear_prompt();
		if (title) {
			this.note(title, false);
		}

		const self = this;
		const $box = $('<div class="kefiya-progress-question">').appendTo(this.$prompt);
		const $fields = $("<div>").appendTo($box);
		const group = new frappe.ui.FieldGroup({ fields: fields, body: $fields[0] });
		group.make();
		const $btn = $('<button type="button" class="btn btn-primary btn-sm">')
			.text(opts.primary_label || __("Submit"));
		$("<div>").css("margin-top", "8px").append($btn).appendTo($box);
		this.$prompt.show();
		// One way out, not three. A release wait showed "Stop waiting",
		// "Close" and the x side by side (18.12.2026): all three ended the
		// wait, and nothing said so.
		this.set_exits(!opts.sole_exit);

		const box = {
			$wrapper: $box,
			fields_dict: group.fields_dict,
			get_field: (name) => group.get_field(name),
			get_value: (name) => group.get_value(name),
			get_values: (ignore_errors) => group.get_values(ignore_errors),
			get_primary_btn: () => $btn,
			show: () => self.ensure(title),
			hide: () => {
				if (self.active_box === box) {
					self.clear_prompt();
				}
			},
		};

		$btn.on("click", () => {
			const values = group.get_values();
			if (!values) {
				return; // a required field is empty; Frappe marks it
			}
			if (!opts.keep_open) {
				box.hide();
			}
			onSubmit(values, box);
			if (opts.sole_exit) {
				self.hide();
			}
		});
		// Enter in the TAN field answers, as it did in the separate box.
		$box.on("keydown", "input", (e) => {
			if (e.key === "Enter") {
				e.preventDefault();
				$btn.trigger("click");
			}
		});

		this.active_box = box;
		setTimeout(() => $box.trigger("shown.bs.modal"), 0);
		return box;
	},

	/** Show or hide the window's own ways out ("Close" and the x). */
	set_exits: function (shown) {
		if (!this.dialog || !this.dialog.$wrapper) {
			return;
		}
		const $close = this.dialog.$wrapper.find(
			".modal-header .btn-modal-close, .modal-header [data-dismiss='modal']");
		const $primary = this.dialog.get_primary_btn
			? this.dialog.get_primary_btn() : $();
		$close.toggle(!!shown);
		$primary.toggle(!!shown);
	},

	/** Take the open question away; the log stays. */
	clear_prompt: function () {
		const box = this.active_box;
		this.active_box = null;
		this.set_exits(true);
		if (box) {
			box.$wrapper.trigger("hidden.bs.modal");
			box.$wrapper.remove();
		}
		if (this.$prompt && !this.$prompt.children().length) {
			this.$prompt.hide();
		}
	},

	/**
	 * While the session window is open, messages go into it instead of into
	 * a window of their own: frappe.msgprint (the server's errors arrive that
	 * way too) and frappe.show_alert become lines in the log. Closed, both
	 * behave as before. Messages with buttons of their own stay what they
	 * are -- they ask something.
	 */
	install_capture: function () {
		if (kefiya.progress_capture_installed) {
			return;
		}
		kefiya.progress_capture_installed = true;
		// Looked up on every call, never captured: the object is the one
		// that holds the window right now.
		const self = { is_open: () => kefiya.progress.is_open(),
			note: (m, e) => kefiya.progress.note(m, e) };
		const plain = (html) => $("<div>").html(html == null ? "" : String(html)).text().trim();

		const library_msgprint = frappe.msgprint;
		frappe.msgprint = function (msg, title) {
			const asks = msg && typeof msg === "object"
				&& (msg.primary_action || msg.secondary_action);
			if (!self.is_open() || asks) {
				return library_msgprint.apply(this, arguments);
			}
			const data = msg && typeof msg === "object" ? msg : { message: msg, title: title };
			let text = data.message;
			if (Array.isArray(text)) {
				text = text.join("\n");
			}
			const head = plain(data.title || title);
			const body = plain(text);
			const line = head && body && head !== body ? `${head}: ${body}` : (body || head);
			const isError = data.indicator === "red" || data.indicator === "orange"
				|| /^(error|fehler)/i.test(head);
			self.note(line, isError);
			// What callers may touch on the box they would have got.
			return {
				hide: () => {}, show: () => {}, set_title: () => {},
				set_message: () => {}, $wrapper: $(), $body: $(),
			};
		};

		const library_show_alert = frappe.show_alert;
		frappe.show_alert = function (message) {
			if (!self.is_open()) {
				return library_show_alert.apply(this, arguments);
			}
			const data = message && typeof message === "object" ? message : { message: message };
			self.note(plain(data.message), data.indicator === "red");
		};
	},
};
