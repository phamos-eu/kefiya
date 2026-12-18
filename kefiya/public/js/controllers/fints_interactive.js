// Copyright (c) 2019, jHetzer and contributors
// For license information, please see license.txt

frappe.provide("kefiya.interactive");

kefiya.interactive = {
	updateQueue: Promise.resolve(),
	progressState: {},

	enqueueUpdate: function(fn, delay) {
		this.updateQueue = this.updateQueue
			.then(() => {
				// call the function
				return Promise.resolve(fn());
			})
			.then(() => {
				if (!delay) {
					return;
				}

				// delay the next update only when explicitly requested
				return new Promise((resolve) => setTimeout(resolve, delay));
			});

		return this.updateQueue;
	},

	/**
	 * Button of the "TAN Required" dialog (fints_controller_legacy):
	 * switch TAN authentication on for the Kefiya Login and try again.
	 */
	use_tan_and_try_again: async function(kefiya_login) {
		frappe.hide_msgprint();
		// The form on screen, if any: frappe.views.formview keeps one per doctype
		const [view, doctype] = frappe.get_route();
		const frm = view === "Form" ? frappe.views.formview[doctype]?.frm : null;

		if (frm && frm.doctype === "Kefiya Login" && frm.docname === kefiya_login) {
			// set_value + save keeps other unsaved edits on the form
			await frm.set_value("enable_tan_authentication", 1);
			await frm.save();
			frm.events.call_get_login_accounts(frm);
			return;
		}

		await frappe.db.set_value("Kefiya Login", kefiya_login, "enable_tan_authentication", 1);
		if (frm && frm.doctype === "Kefiya Import") {
			frm.events.call_import_transaction(frm);
		} else {
			frappe.show_alert({
				message: __("TAN authentication is on for {0}. Please try again.", [kefiya_login]),
				indicator: "green",
			});
		}
	},

	/**
	 * After the bank accepted the TAN, carry on with what the user started,
	 * so they don't have to click it again: on Kefiya Login, offer the
	 * accounts that were loaded with the TAN. (The server's own "reload"
	 * comes by socket and usually arrives after the request has ended, when
	 * it is ignored.)
	 */
	continue_after_tan: function(frm, result) {
		if (frm.doctype === "Kefiya Login" && result.accounts) {
			frm.events.choose_account(frm, result.accounts);
		} else if (frm.doctype === "Kefiya Import") {
			// the import stopped for the TAN; now the bank lets it through
			frm.events.call_import_transaction(frm);
		} else if (frm.doctype !== "Kefiya Login") {
			frappe.show_alert({
				message: __("TAN confirmed. Start the import again."),
				indicator: "green",
			}, 10);
		}
	},

	/**
	 * Which FinTS request of a document this tab follows. One state per
	 * docname, and one place that reads it (accepts_progress):
	 *
	 *   no entry   untracked: the form never called start_progress -- most of
	 *              kefiya's FinTS buttons don't. Every progress message is
	 *              shown, as it always was; going silent would hide a fetch.
	 *   running    this tab started the request (start_progress) and shows
	 *              its progress, never going backwards.
	 *   done       the request ended or stopped for the user. Late socket
	 *              messages are ignored, so they don't reopen the progress on
	 *              top of a message or prompt. Progress and TAN events go to
	 *              every tab of the user; only the starting tab follows them.
	 */
	start_progress: function(frm) {
		this.progressState[frm.doc.name] = { phase: "running", progress: 0 };
	},

	/** A request this tab follows has ended or needs the user. */
	stop_following: function(frm) {
		const state = this.progressState[frm.doc.name];
		if (state) {
			state.phase = "done";
		}
	},

	/** Whether to show this progress message, recording it if so. */
	accepts_progress: function(frm, progress) {
		const state = this.progressState[frm.doc.name];
		if (!state) {
			return true;
		}
		if (state.phase === "done" || progress < state.progress) {
			return false;
		}
		state.progress = progress;
		if (progress >= 100) {
			state.phase = "done";
		}
		return true;
	},

	/**
	 * Close the progress dialog once the request has ended or needs the user.
	 * Progress events arrive by socket and can come later; they are ignored
	 * then, so they don't open the dialog again on top of a message or prompt.
	 */
	finish_progress: function(frm) {
		this.progressState[frm.doc.name] = { phase: "done", progress: 100 };
		return this.enqueueUpdate(() => {
			const dialog = frappe.cur_progress;
			frappe.hide_progress();
			// Bootstrap ignores hide() while the dialog still fades in, which
			// left it on screen on top of the next dialog. Hide it once shown.
			if (dialog) {
				dialog.$wrapper.one("shown.bs.modal", () => dialog.$wrapper.modal("hide"));
			}
		});
	},

	/**
	 * Listen to a socket event for the form that is open, replacing the
	 * listener an earlier form left behind -- and only that one.
	 *
	 * frappe.realtime.off(event) without a handler takes EVERY listener of the
	 * event off. Opening a transfer's form therefore removed the TAN box of
	 * the outgoing-payments page, which binds its listener once per page load:
	 * back on that page, the bank asked for a photoTAN and no box opened. The
	 * page said "Die Bank verlangt eine Freigabe" and nothing else
	 * (comdirect, 18.12.2026).
	 */
	listen: function(event, handler) {
		const own = this.formHandlers || (this.formHandlers = {});
		if (own[event]) {
			frappe.realtime.off(event, own[event]);
		}
		own[event] = handler;
		frappe.realtime.on(event, handler);
	},

	/**
	 * The TAN box for a transfer's form, once per challenge.
	 *
	 * Opened from the answer to the send (msg.prompt, fints_transfer_flow.js)
	 * and from the live connection, whichever comes first. It hung on the
	 * live connection alone, and on 18.12.2026 at a comdirect account that
	 * connection delivered nothing: the photoTAN was parked and nobody was
	 * asked. A transfer's box answers for the order, not for the login.
	 */
	transfer_tan: function(frm, data) {
		if (!data || frm.kefiya_tan_open) {
			return;
		}
		frm.kefiya_tan_open = true;
		kefiya.tan_prompt(data, () => {
			frm.kefiya_tan_open = false;
			frm.reload_doc();
		}, {
			transfer: {
				login: data.fints_login || frm.doc.kefiya_login,
				names: [frm.doc.name],
			},
		});
	},

	progressbar: function(frm) {
		kefiya.interactive.listen("fints_progressbar", function(data) {
			if(data.docname === frm.doc.name) {
				if (!kefiya.interactive.accepts_progress(frm, data.progress)) {
					return;
				}

				kefiya.interactive.enqueueUpdate(() => {
					// One persistent window collecting every message, instead
					// of show_progress/hide_progress flashing a separate one
					// per step and per account.
					kefiya.progress.update(
						data.message, data.progress, data.docname
					);

					if(data.reload && data.reload === true) {
						// reload with short delay, to have progress update come active before
						kefiya.interactive.enqueueUpdate(() => {
							frm.reload_doc()
						}, 500);
					}
				}, 0);
			}
		});

		/**
		 * Handle TAN interaction requirements for several steps:
		 * 1. TAN Mode selection
		 * 1.2. TAN Medium selection (if available)
		 * 2. Later User Interaction after Push TAN fulfillment or TAN entered
		 */
		kefiya.interactive.listen("fints_tan_interaction_required", async function(data) {
			// Not gated on the tab's progress state, unlike the progress above. The TAN box
			// is the only way to release what is waiting at the bank, and on
			// most forms nothing called start_progress -- the transfer form's
			// send among them. The event can also arrive after the request
			// that published it has ended. A box that does not open there
			// leaves an order unreleasable; a second box in another tab only
			// asks the same question twice.
			if(data.docname !== frm.doc.name) {
				return;
			}

			// "Freigabe erforderlich" named no bank and no account. During a
			// collective run one access after the other stops for a release
			// and the box looked identical every time, so the user had to
			// guess which banking app to open. The payload now carries the
			// access it belongs to.
			const title = data.account_label
				? __("Verification required") + " – " + data.account_label
				: __("Verification required");

			// A request this tab follows has stopped for the user.
			kefiya.interactive.stop_following(frm);

			await kefiya.interactive.enqueueUpdate(() => {
				// The TAN prompt asks inside the session window, below the
				// log (02.12.2026) -- the window stays, nothing stacks.
				kefiya.progress.update(title, 0);
			});

			// A transfer's box answers for the order, not for the login.
			// resolve_tan_interaction, which the login's answer below goes
			// to, releases the parked order at the bank and marks nothing:
			// the transfer stayed "Approved" with its money gone, and once the
			// send lock ran out (10 minutes) "Send now" would have paid it a
			// second time. With the transfer, tan_prompt answers through
			// send_transfer_tan, which reads what the bank said and marks the
			// order sent only when it was released.
			if (frm.doctype === "Kefiya Transfer") {
				kefiya.interactive.transfer_tan(frm, data);
				return;
			}

			// The one TAN box (tan_prompt.js): mode and medium, the bank's
			// challenge, the account it is for, TAN or app confirmation. It
			// used to be built here a second time, field by field, and the two
			// drifted -- this one named no account and showed no challenge.
			kefiya.tan_prompt(data, (ok, message) => {
				// after finish_progress, so the next request's progress
				// isn't cut off
				kefiya.interactive.finish_progress(frm).then(() => {
					if (ok && message && message.status === "submitted") {
						kefiya.interactive.continue_after_tan(frm, message);
					}
				});
			}, {
				// Nothing reports a release to a form; the box is how the
				// user says it is given.
				confirm_here: true,
				before_answer: () => kefiya.interactive.start_progress(frm),
			});
		});
	},
}
