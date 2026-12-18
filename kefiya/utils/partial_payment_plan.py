# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""What a part of a split payment says in its purpose.

The recipient matches a payment to an invoice by its purpose, and a part that
arrives looking like the whole payment is booked as one. Every split names its
parts here (order_split.place).

The planner that once lived here -- backwards from the due date, banking days
only -- went with "Pay in parts" on 18.12.2026: the split table
(limit_way_out) plans every part with the day it is handed to the bank and the
day it is executed, which covers both of its modes.
"""


def part_purpose(purpose, index, count, limit=140):
    """The purpose of part ``index`` of ``count``, within the SEPA limit.

    A single part keeps the purpose as it is. Otherwise the suffix comes off
    the purpose, not the other way round: "(Teil 2/3)" is what tells the
    recipient why the money arrives in pieces.
    """
    purpose = purpose or ""
    if count <= 1:
        return purpose[:limit]
    suffix = " (Teil {0}/{1})".format(index, count)
    return purpose[:max(limit - len(suffix), 0)] + suffix
