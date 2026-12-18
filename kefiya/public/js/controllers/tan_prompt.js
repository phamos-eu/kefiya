// Copyright (c) 2026, Phamos GmbH and contributors
// For license information, please see license.txt
//
// The box that asks for a TAN, or says the release happens in the banking app.
//
//   kefiya.tan_prompt(data, done, opts)
//                                     data is the fints_tan_interaction_required
//                                     payload; done(ok, message) fires once the
//                                     answer is in, message being the server's;
//                                     opts.transfer = {login, names} answers a
//                                     transfer's TAN for exactly those orders;
//                                     opts.before_answer() runs as the answer
//                                     goes out; opts.confirm_here: nothing
//                                     closes the decoupled box by itself, the
//                                     user confirms it here
//   kefiya.focus_tan_field(dialog)    the focus rule on its own, for a caller
//                                     that builds its own box
//
// Its own file because every box that asks for a TAN is this one -- the
// collective fetch, the outgoing payments, the forms (fints_interactive.js)
// and the Kefiya page (kefiya_hub/fints_session.js) -- and it has no share in
// what any of them is doing otherwise. It sat in bank_refresh.js for historical reasons
// while already being exported from it, which is the definition of the wrong
// home.
//
// Two copies of this drifted apart once already: the second one named neither
// the bank nor the account, which is the whole reason the context lines exist.

frappe.provide("kefiya");

(function () {
    "use strict";

    // The boxes that are open right now, by the login they belong to. A
    // decoupled release is confirmed on a phone, so the answer arrives from
    // the server rather than from this box -- and a box asking for something
    // that has already been given is a box the user has to dismiss for no
    // reason.
    var openBoxes = {};

    // The logins whose decoupled release is being asked for right now, by
    // awaitRelease. Its later requests are what marks the orders sent; the
    // box must not answer the same parked challenge alongside them.
    var awaitingRelease = {};

    function bindReleaseArrived() {
        if (kefiya._tan_release_realtime) return;
        kefiya._tan_release_realtime = true;
        frappe.realtime.on("kefiya_release_arrived", function (d) {
            var box = d && openBoxes[d.docname];
            if (!box) return;
            delete openBoxes[d.docname];
            // hide(), not the primary action: the release already went
            // through on the server. Running the action would answer a
            // challenge that is no longer waiting.
            try { box.hide(); } catch (ignored) {}
            frappe.show_alert({
                message: __("Release received — carrying on."),
                indicator: "green"
            }, 5);
        });
    }

    function tanTitle(data) {
        return data.account_label
            ? __("Verification required") + " – " + data.account_label
            : __("Verification required");
    }

    function tanContextField(data) {
        if (!data.account_detail) return null;
        return {
            fieldtype: "HTML", fieldname: "kefiya_tan_context",
            options: '<div class="text-muted small" '
                + 'style="margin-bottom:8px">'
                + frappe.utils.escape_html(data.account_detail) + "</div>"
        };
    }

    // What the bank asks, where it does not ask in words. comdirect sends a
    // photoTAN -- a coloured mosaic the phone app reads before it shows the
    // digits -- and a Sparkasse sends chipTAN-QR the same way. Without the
    // picture the box asks for a TAN and shows nothing to scan.
    //
    // Sized in millimetres, not pixels: a photoTAN app reads the mosaic off
    // the screen, and on a high-resolution display a picture given in pixels
    // comes out too small to focus on. 40 mm is what the banks' own web
    // interfaces use.
    function tanChallengeField(data) {
        var c = data.challenge;
        if (!c || (!c.image && !c.text)) return null;

        // The server sends the image as {mime, data} (tan_challenge.py).
        // A ready data URI is accepted too, but only for a raster image type:
        // it ends up in src="", and nothing else belongs there.
        var src = null;
        if (c.image && c.image.data) {
            src = "data:" + (c.image.mime || "image/png") + ";base64,"
                + c.image.data;
        } else if (typeof c.image === "string"
                && /^data:image\/(png|jpeg|gif);base64,[A-Za-z0-9+\/=]+$/.test(c.image)) {
            src = c.image;
        }

        var html = '<div class="kefiya-tan-challenge" '
            + 'style="text-align:center;margin-bottom:10px">';
        if (src) {
            html += '<img alt="' + __("Bank challenge") + '" '
                + 'style="width:40mm;height:40mm;image-rendering:pixelated;'
                + 'border:1px solid var(--border-color);border-radius:4px;'
                + 'background:#fff;padding:4px" src="'
                + frappe.utils.escape_html(src) + '">';
            html += '<div class="text-muted small" style="margin-top:6px">'
                + __("Scan this with your banking app, then enter the TAN it"
                    + " shows.") + "</div>";
        }
        if (c.text) {
            html += '<div class="small" style="margin-top:6px;text-align:left">'
                + frappe.utils.escape_html(c.text) + "</div>";
        }
        return { fieldtype: "HTML", fieldname: "kefiya_tan_challenge",
                 options: html + "</div>" };
    }

    // done(ok) fires once the answer has been handed to the server: true when
    // it was accepted, false when it was refused. A caller that acts on the
    // release MUST look at the flag.
    // The answer to a transfer's TAN, given where the orders are known.
    // send_transfer_tan resumes the parked dialog, reads what the bank said
    // and marks the orders sent only when the bank released them.
    //
    // done(ok) fires once, true only for a release the bank accepted.
    function answerTransferTan(transfer, tan, done) {
        var decoupled = !tan;
        frappe.call({
            method: "kefiya.utils.client.send_transfer_tan",
            args: { kefiya_login: transfer.login, tan: tan || "",
                    user_scope: transfer.login,
                    transfer_names: JSON.stringify(transfer.names || []) },
            freeze: true,
            freeze_message: __("Sending the TAN to the bank …"),
            callback: function (r) {
                var m = (r && r.message) || {};
                if (m.status === "submitted") {
                    frappe.show_alert({
                        message: __("Handed to the bank: {0} orders",
                            [(m.sent || transfer.names || []).length]),
                        indicator: "green" }, 8);
                    if (done) done(true);
                } else if (m.status === "tan_required") {
                    frappe.show_alert({
                        message: decoupled
                            ? __("The bank has not reported the release yet."
                                + " The order is still marked as not sent.")
                            : __("The bank asks for another TAN."),
                        indicator: "orange" }, 8);
                    if (done) done(false);
                } else {
                    frappe.msgprint({ title: __("Not sent"), indicator: "red",
                        message: frappe.utils.escape_html(
                            m.message || __("Unknown error.")) });
                    if (done) done(false);
                }
            },
            error: function (r) {
                frappe.msgprint({ title: __("Not sent"), indicator: "red",
                    message: frappe.utils.escape_html(
                        kefiya.call_error ? kefiya.call_error(r) : "") });
                if (done) done(false);
            }
        });
    }

    // opts.transfer = {login, names}: the TAN belongs to these orders and is
    // answered through send_transfer_tan. Without it the box resolves the
    // login's interaction, as it does for a fetch.
    function tanPrompt(data, done, opts) {
        // One release box per access. While a decoupled release is awaited
        // the page asks the bank every few seconds, and every "not yet" came
        // back as a fresh request for the release -- on 26.11.2026 the same
        // transfer's box opened five times over itself. The box already open
        // is the answer to all of them.
        if (data && data.mfa_required && !data.tan_required && data.docname) {
            var open = openBoxes[data.docname];
            if (open && open.$wrapper && open.$wrapper.is(":visible")) {
                return open;
            }
        }
        var fields = [];
        if (data.possible_tan_modes) {
            fields.push({ fieldtype: "Select", fieldname: "tan_mode",
                label: __("TAN Mode"), options: data.possible_tan_modes,
                reqd: 1 });
            if (data.possible_tan_mediums) {
                fields[0].default = data.possible_tan_modes[0];
                fields[0].read_only = 1;
                fields.push({ fieldtype: "Select", fieldname: "tan_medium",
                    label: __("TAN Medium"),
                    options: data.possible_tan_mediums, reqd: 1 });
            }
        }
        if (data.tan_required || data.mfa_required) {
            if (data.possible_tan_modes && !fields[0].default) {
                fields[0].default = data.possible_tan_modes[0];
                fields[0].read_only = 1;
            }
            if (data.possible_tan_mediums) {
                fields[1].default = data.possible_tan_mediums[0];
                fields[1].read_only = 1;
            }
            fields.push({ fieldtype: "Check", fieldname: "mfa_confirmation",
                label: __("Confirm MFA"), default: 1, hidden: 1 });
            if (data.tan_required) {
                fields.push({ fieldtype: "Data", fieldname: "tan",
                    label: __("TAN"), reqd: 1 });
            } else if (data.mfa_required) {
                // Only the collective fetch and the outgoing payments learn
                // of a release by themselves and close the box. Everywhere
                // else the box IS the "I have confirmed" -- telling the user
                // to press nothing there would leave them waiting forever.
                fields.push({ fieldtype: "HTML", fieldname: "waiting",
                    label: __("Waiting for Interaction"),
                    options: opts && opts.confirm_here
                        ? __("Confirm the release in your banking app, then"
                            + " press Submit here.")
                        : __("Confirm the release in your banking app."
                            + " This page asks the bank by itself and shows"
                            + " the result here. If it does not, close this"
                            + " box and check the order in your online"
                            + " banking before sending it again.") });
            }
        }
        // Prepended only now: everything above addresses the fields by index
        // (fields[0] is the mode, fields[1] the medium), so an entry inserted
        // ahead of them earlier would silently make the mode read-only field
        // the wrong one.
        var context = tanContextField(data);
        if (context) fields.unshift(context);
        // Above the account line: the picture is the question, and the
        // question belongs at the top.
        var challenge = tanChallengeField(data);
        if (challenge) fields.unshift(challenge);

        var transfer = opts && opts.transfer;
        // In the one session window, below its log (02.12.2026): the box
        // used to be a window of its own and opened over the progress window
        // and over every error message -- several windows stacked. The box
        // returned has the parts of a dialog this file uses.
        var dialog = kefiya.progress.prompt(fields, function (values) {
            // A typed TAN for a transfer goes where the order is known. The
            // general resolve below neither checks what the bank answered nor
            // marks the order sent -- an order released this way stayed
            // "Approved" with its money gone, the state that invites a second
            // send.
            if (transfer && data.tan_required) {
                answerTransferTan(transfer, values.tan, done);
                return;
            }
            // The same for a release in the banking app. Pressing the button
            // here used to go to resolve_tan_interaction below: it collected
            // the release from the bank and marked nothing, and the page's
            // own polling (awaitRelease) then found nothing parked and said
            // "Release failed" -- for an order the bank had executed, still
            // marked as not sent, which is the state that invites a second
            // send. While that polling runs it does the asking; otherwise
            // the box asks once, through the path that marks the orders.
            if (transfer && data.mfa_required) {
                if (awaitingRelease[transfer.login]) {
                    frappe.show_alert({
                        message: __("Waiting for the bank to report the"
                            + " release. This page carries on by itself."),
                        indicator: "blue" }, 8);
                    return;
                }
                answerTransferTan(transfer, "", done);
                return;
            }
            if (opts && opts.before_answer) opts.before_answer();
            // The challenge stays here: the server does not need its own
            // picture back.
            var answer = Object.assign({}, data, values);
            delete answer.challenge;
            // Explicit feedback, because the run mutes the standard error box.
            frappe.call({
                method: "kefiya.utils.client.resolve_tan_interaction",
                // user_scope: the form that asked (a Kefiya Import, say),
                // so the progress and a further prompt reach it again.
                args: { fints_login: data.fints_login || data.docname,
                        values: answer,
                        user_scope: data.docname || data.fints_login },
                silent: true,
                // done(ok). The flag is the whole point: it used to fire the
                // same way whether the release went through or not, and the
                // caller took that as "released, carry on". A refused release
                // then started a fetch, the bank asked again, the box came
                // back, and the user confirmed their way around that circle
                // for as long as they were willing to.
                //
                // The message rides along: {status, accounts} -- a form that
                // loaded accounts with this TAN offers them right away.
                callback: function (r) { if (done) done(true, r && r.message); },
                error: function (r) {
                    frappe.show_alert({
                        message: __("TAN release failed.") + " "
                            + kefiya.call_error(r),
                        indicator: "red"
                    }, 10);
                    if (done) done(false);
                }
            });
        }, tanTitle(data), { primary_label: __("Submit") });

        // Into the TAN field, not into the dialog. The mode and the medium
        // above it are read-only -- the only thing to do here is type six
        // digits, and Frappe leaves the focus on the dialog itself, so it took
        // a click first. A TAN expires while you look for the cursor.
        //
        // On the decoupled procedure there IS no TAN field: the release
        // happens in the banking app and the dialog only says so. Focusing
        // whatever happens to be first would put the cursor somewhere the user
        // must not change, so nothing is focused at all.
        focusTanField(dialog);

        // No button where there is nothing to press. The release is given in
        // the banking app; this page asks the bank by itself. A "Send" here
        // resumed the parked dialog a second time -- on 25.11.2026 the bank
        // answered that with "9010 / 9800 Dialog abgebrochen", and what had
        // become of the order was no longer known. Closing the box (x) stays.
        if (data.mfa_required && !data.tan_required
                && !(opts && opts.confirm_here)) {
            try { dialog.get_primary_btn().addClass("hide"); } catch (ignoredB) {}
        }

        // Only the decoupled box waits on the server; the others are answered
        // in the box itself.
        if (data.mfa_required && data.docname) {
            bindReleaseArrived();
            openBoxes[data.docname] = dialog;
            dialog.$wrapper.on("hidden.bs.modal", function () {
                delete openBoxes[data.docname];
            });
        }
        return dialog;
    }

    // frappe.prompt resolves its dialog synchronously but shows it through a
    // Bootstrap transition, so the input is not focusable at the moment the
    // call returns. shown.bs.modal is the event that says it is; the timeout
    // is the fallback for a desk that renders the modal without the
    // transition, where the event has already fired.
    function focusTanField(dialog) {
        if (!dialog || !dialog.get_field) return;
        var put = function () {
            try {
                var f = dialog.get_field("tan");
                if (f && f.$input) f.$input.focus().select();
            } catch (ignored) {}
        };
        try { dialog.$wrapper.on("shown.bs.modal", put); } catch (ignoredA) {}
        setTimeout(put, 300);
    }

    kefiya.tan_prompt = tanPrompt;

    // Ask the bank, every few seconds, whether a decoupled release has been
    // given -- from the page that sent the order, in LATER requests.
    //
    // Why this exists: the transfer path parks the challenge and returns
    // "tan_required" at once. The box above then waited for
    // kefiya_release_arrived, an event only the statement fetch ever sends,
    // because only the fetch polled. On the transfer path nobody asked the
    // bank anything: the user confirmed in the app, the box sat there, the
    // order stayed "Due", and there was not even an error to report --
    // Auftrag A, 02.09.2026, 16:50.
    //
    // Each ask is send_transfer_tan with an empty TAN, which resumes the
    // parked dialog and sends a status query (TAN process 'S'). "tan_required"
    // back means "not yet"; "submitted" means released -- and the server
    // marks the orders sent before answering, which the resume path never
    // did either. Nothing here re-sends the order.
    //
    // done(status) fires once: "submitted", "error", or "timeout".
    function awaitRelease(opts) {
        var login = opts.login, names = opts.names || [];
        var scope = opts.scope || login;
        var every = opts.every || 3000;
        var ceiling = opts.ceiling || 180000;
        var started = Date.now(), stopped = false;
        awaitingRelease[login] = true;

        // The wait has to be SEEN. On 18.11.2026 the bank's app asked for the
        // release while the page showed nothing but an eight-second alert that
        // had already gone -- on a phone, nothing at all. The box that asks for
        // a release travels by realtime event and did not arrive there; this
        // one belongs to the wait itself, so it is there whenever the wait is.
        var waitBox = (openBoxes[scope] || openBoxes[login]) ? null
            : waitingBox(login, names, ceiling, function () {
                finish("timeout");
            });

        function finish(status, message) {
            if (stopped) return;
            stopped = true;
            delete awaitingRelease[login];
            if (waitBox) {
                try { waitBox.close(); } catch (ignored) {}
            }
            // And the box that asked for the release: it waited for an event
            // that may never come, and with the asking over it has nothing
            // left to wait for. It stood there after the wait had failed.
            [scope, login].forEach(function (key) {
                var box = openBoxes[key];
                if (box) {
                    try { box.hide(); } catch (ignoredC) {}
                    delete openBoxes[key];
                }
            });
            if (opts.done) opts.done(status, message);
        }
        function ask() {
            if (stopped) return;
            if (waitBox) waitBox.tick(Date.now() - started);
            if (Date.now() - started > ceiling) {
                finish("timeout");
                return;
            }
            frappe.call({
                method: "kefiya.utils.client.send_transfer_tan",
                args: { kefiya_login: login, tan: "", user_scope: scope,
                        transfer_names: JSON.stringify(names) },
                silent: true,
                callback: function (r) {
                    var m = (r && r.message) || {};
                    if (m.status === "submitted") finish("submitted");
                    else if (m.status === "error") finish("error", m.message);
                    else setTimeout(ask, every);
                },
                error: function (r) {
                    // The server briefly away (a deploy, a proxy): the bank
                    // still holds the release, so keep asking until the
                    // wait runs out rather than calling it failed.
                    if (kefiya.call_transient && kefiya.call_transient(r)) {
                        setTimeout(ask, every);
                        return;
                    }
                    finish("error", kefiya.call_error ? kefiya.call_error(r) : "");
                }
            });
        }
        setTimeout(ask, every);
        // And an end that does not depend on the bank answering. ask() checks
        // the ceiling only when a request comes back; one that never did left
        // the wait -- and the "Send" of the outgoing page, which waits for it
        // -- hanging for good, the button grey (26.11.2026).
        setTimeout(function () { finish("timeout"); }, ceiling + 30000);
        return { stop: function () {
            stopped = true;
            delete awaitingRelease[login];
        } };
    }
    kefiya.await_release = awaitRelease;

    // A box that stays while a release is awaited: what to do, for which
    // orders, and how long this page keeps asking. "Stop waiting" ends only
    // the asking -- a release given later still reaches the bank, and the
    // statement marks the order sent once it is booked.
    function waitingBox(login, names, ceiling, onStop) {
        var esc = frappe.utils.escape_html;
        var closing = false;
        // Opened for this wait? Then it goes with it. It stood there empty
        // ("Starting ...") once the wait had ended, the outcome told in a
        // box of its own on top (18.12.2026).
        var ownWindow = !kefiya.progress.is_open();
        // In the session window too, below the log: one window for the whole
        // bank session (02.12.2026).
        // One button, the only way out while the wait runs: it says what it
        // does, and the box says what becomes of the order. "Stop waiting",
        // "Close" and the x stood side by side before and did the same.
        var d = kefiya.progress.prompt(
            [{ fieldtype: "HTML", fieldname: "body" }],
            function () { onStop(); },
            __("Release in your banking app"),
            { primary_label: __("Stop waiting and close"), sole_exit: true });
        d.fields_dict.body.$wrapper.html(
            "<p>" + __("The bank is waiting for your release in its app.")
            + "</p><p class='text-muted small'>" + esc(login)
            + (names.length ? " · " + names.map(esc).join(", ") : "")
            + "</p><p class='small' data-left></p>"
            + "<p class='text-muted small'>" + __("If you stop waiting, a release you give in the app afterwards still counts: the bank carries out the order, and it is marked as sent when the account is fetched next. Do not send it again.")
            + "</p>");
        d.$wrapper.on("hidden.bs.modal", function () {
            if (!closing) onStop();
        });
        return {
            tick: function (elapsed) {
                var left = Math.max(0, Math.round((ceiling - elapsed) / 1000));
                d.$wrapper.find("[data-left]").text(
                    __("This page keeps asking for {0} more seconds.", [left]));
            },
            close: function () {
                closing = true;
                d.hide();
                if (ownWindow) kefiya.progress.hide();
            },
        };
    }

    // Exported on its own as well: the Kefiya Login form builds its own box
    // (it has the form's docname where this one has a login from a run) and
    // takes the focus rule from here rather than carrying a copy.
    kefiya.focus_tan_field = focusTanField;
})();
