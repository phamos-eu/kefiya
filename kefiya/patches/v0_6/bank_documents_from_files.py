# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Statements filed as bare attachments get their Kefiya Bank Document.

One record per account, year and number; its file is the oldest copy,
re-attached. The further copies the old download left behind stay where they
are -- see bank_documents.delete_duplicate_statement_files. Idempotent.
"""

from kefiya.utils import bank_documents


def execute():
    bank_documents.take_over_statement_files(dry_run=False)
