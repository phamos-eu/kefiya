# -*- coding: utf-8 -*-
# Copyright (c) 2019, jHetzer and contributors
# For license information, please see license.txt
from __future__ import unicode_literals

from frappe import __version__ as _frappe_version

from . import __version__ as app_version  # noqa: F401

app_name = "kefiya"
app_title = "Kefiya"
app_publisher = "Phamos GmbH"
app_description = "FinTS Connector for ERPNext (Germany)"
app_icon = "fa fa-university"
app_logo_url = "/assets/kefiya/images/kefiya-logo.svg"
# /app/... works on v15 and redirects to /desk/... on v16
app_home = "/app/kefiya-hub"

add_to_apps_screen = [
	{
		"name": app_name,
		"logo": app_logo_url,
		"title": app_title,
		"route": app_home,
		"has_permission": "kefiya.utils.permissions.check_app_permission",
	}
]
app_color = "#3498db"
app_email = "support@phamos.eu"
app_license = "AGPL-3.0-only"

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/kefiya/css/kefiya.css"

# The collective bank fetch belongs to any page that shows accounts, not to
# one of them, and a Workspace page loads no doctype scripts. So it is loaded
# once for the whole desk. Every caller checks that kefiya.bank_refresh is
# there before using it.
#
# Named as a bundle, not as a path: esbuild hashes the built file and records
# it in assets.json, so a deploy actually reaches the browser. A plain
# /assets/... path is served with a long cache and would not.
app_include_js = "kefiya.bundle.js"

# include js, css files in header of web template
# web_include_css = "/assets/kefiya/css/kefiya.css"
# web_include_js = "/assets/kefiya/js/kefiya.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "kefiya/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Payment Request": "public/js/payment_request.js",
    "Bank Transaction": "public/js/bank_transaction.js",
    "Purchase Invoice": "public/js/purchase_invoice.js",
    "Bank Account": "public/js/bank_account.js",
}
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
#    "Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Fixtures
# --------

fixtures = [
    {"dt": "Custom Field", "filters": [["module", "=", "Kefiya"]]},
]

# Installation
# ------------
after_migrate = "kefiya.setup.install.after_migrate"
after_install = [
    "kefiya.setup.install.after_migrate",
    "kefiya.utils.install.after_install"
]
before_uninstall = "kefiya.setup.install.before_uninstall"
before_install = "kefiya.utils.install.before_install"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "kefiya.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
#     "Event": "frappe.desk.doctype.event.event.get_permission_query_conditions", # noqa: E501
# }
#
# has_permission = {
#     "Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Kefiya's classes for Journal Entry and Bank Transaction. Frappe 16 adds them
# to the standard classes (extend_doctype_class), so other apps can extend the
# same doctypes. Frappe 15 knows no extend_doctype_class, only the override.

_doctype_classes = {
    "Journal Entry": "kefiya.overrides.journal_entry.journal_entry.CustomJournalEntry",
    "Bank Transaction": "kefiya.overrides.bank_transaction.bank_transaction.CustomBankTransaction",
}
if int(_frappe_version.split(".")[0]) >= 16:
    extend_doctype_class = _doctype_classes
else:
    override_doctype_class = _doctype_classes  # nosemgrep

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
#     "*": {
#         "on_update": "method",
#         "on_cancel": "method",
#         "on_trash": "method"
#         }
# }
doc_events = {
    "Bank Account": {
        "validate": "kefiya.utils.bank_account_controller.validate_unique_iban"  # noqa: E501
    },
    "Bank Transaction": {
        "after_insert": "kefiya.utils.planned_payment.match_on_bank_transaction"  # noqa: E501
    }
}


# Scheduled Tasks
# ---------------

# scheduler_events = {
#     "all": [
#         "kefiya.tasks.all"
#     ],
#     "daily": [
#         "kefiya.tasks.daily"
#     ],
#     "hourly": [
#         "kefiya.tasks.hourly"
#     ],
#     "weekly": [
#         "kefiya.tasks.weekly"
#     ]
#     "monthly": [
#         "kefiya.tasks.monthly"
#     ]
# }

scheduler_events = {
    "cron": {
        "*/20 * * * *": [
            "kefiya.kefiya.doctype.kefiya_schedule.kefiya_schedule.scheduled_import_fints_payments"  # noqa: E501
        ],
        # Bookings and balance a few minutes after a transfer went out,
        # once the series of sends on that access is over. One HGETALL
        # when nothing is noted.
        "* * * * *": [
            "kefiya.utils.followup_fetch.run_due",
        ],
    },
    # One payment, one line in the forecast. Other apps write their lines at
    # their own times; the ladder catches up with them every hour, and runs
    # after every bank fetch anyway.
    "hourly": [
        # Open purchase orders first, so the ladder sees them in the same
        # hour.
        "kefiya.utils.order_forecast.refresh_purchase_order_lines",
        "kefiya.utils.planned_payment.apply_stage_ladder",
    ],
    "daily": [
        "kefiya.utils.planned_payment.expire_stale_planned_payments",
        # Transfers whose due date we keep ourselves. They are presented, not
        # sent: a credit transfer needs a TAN, and a pushTAN nobody answers
        # would leave a challenge hanging instead of paying anybody.
        "kefiya.utils.client.present_due_transfers",
        # Statement documents for accounts that speak no FinTS. Does nothing
        # at all while the document service is switched off, which is its
        # state until someone configures one.
        "kefiya.utils.document_service.fetch_statements_scheduled",
        # PayPal has no FinTS: its movements come from PayPal's API, for
        # every enabled Kefiya PayPal Account. Nothing while there is none.
        "kefiya.utils.paypal.fetch_all_accounts",
        # Standing orders kept here: their transfers go into the outgoing
        # payments on their date, approved. Never sent from here.
        "kefiya.utils.standing_order_execute.place_due_transfers",
    ]
}

# Testing
# -------

# before_tests = "kefiya.install.before_tests"

# Overriding Methods
# ------------------------------
#
override_whitelisted_methods = {
    "erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.create_journal_entry_bts": "kefiya.overrides.bank_reconciliation_tool.bank_reconciliation_tool.custom_create_journal_entry_bts",
    "erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.create_payment_entry_bts": "kefiya.overrides.bank_reconciliation_tool.bank_reconciliation_tool.custom_create_payment_entry_bts",
    "frappe.core.doctype.user.user.update_password": "kefiya.overrides.user.update_password"
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
#     "Task": "kefiya.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]


# User Data Protection
# --------------------

# user_data_fields = [
#     {
#         "doctype": "{doctype_1}",
#         "filter_by": "{filter_by}",
#         "redact_fields": ["{field_1}", "{field_2}"],
#         "partial": 1,
#     },
#     {
#         "doctype": "{doctype_2}",
#         "filter_by": "{filter_by}",
#         "partial": 1,
#     },
#     {
#         "doctype": "{doctype_3}",
#         "strict": False,
#     },
#     {
#         "doctype": "{doctype_4}"
#     }
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
#     "kefiya.auth.validate"
# ]
