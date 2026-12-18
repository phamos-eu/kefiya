# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Is this payment already in another order? A hint, not a refusal.

Asked for on 18.12.2026: the list of outgoing payments says, on the order
itself, why it may not be one to send -- a double payment among the reasons.

Two orders are taken for the same payment when one of their payments has the
same recipient IBAN, the same amount to the cent and the same purpose. The
purpose belongs to it on purpose: the parts of a split payment go to the same
IBAN, often with equal amounts, and differ only in "(Teil 1/3)". A payment
compared without it would flag every split as a double.

What it is compared with: every other order still here, and orders handed to
the bank within the last DAYS_BACK days. A standing order's payments are
left out on both sides -- paying the same rent every month is what it is for.

Nothing is blocked on this. Whether it really is the same invoice is for the
person to say; the order then goes, or is deleted, by them.

No frappe import: the rule is tested on its own.
"""

import re

#: How far back a sent order still makes a new one look like its double.
DAYS_BACK = 21

_SPACE = re.compile(r"\s+")


def payment_key(iban, amount, purpose):
    """What makes two payments the same payment, or None if it says nothing."""
    iban = (iban or "").replace(" ", "").replace("-", "").upper()
    try:
        cents = int(round(float(amount or 0) * 100))
    except (TypeError, ValueError):
        return None
    if not iban or cents <= 0:
        return None
    purpose = _SPACE.sub(" ", (purpose or "")).strip().lower()
    return (iban, cents, purpose)


def doubles(orders):
    """For each order, the other orders that carry one of its payments.

    :param orders: [{"name", "standing_order", "items": [{"recipient_iban",
        "amount", "purpose"}]}]
    :return: {name: [other names, in the order given]}
    """
    holders = {}
    for order in orders or []:
        if order.get("standing_order"):
            continue
        for item in order.get("items") or []:
            key = payment_key(item.get("recipient_iban"), item.get("amount"),
                              item.get("purpose"))
            if key is None:
                continue
            names = holders.setdefault(key, [])
            if order["name"] not in names:
                names.append(order["name"])
    out = {}
    for names in holders.values():
        if len(names) < 2:
            continue
        for name in names:
            others = out.setdefault(name, [])
            for other in names:
                if other != name and other not in others:
                    others.append(other)
    return out
