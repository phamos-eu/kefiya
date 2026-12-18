# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""What the bank actually said about an order.

Its own module, without frappe in it, for the reason the dialog predicates and
the duplicate rule have theirs: this decides whether a payment is reported as
sent, and a rule that can only be exercised against a live bank is a rule
nobody exercises.

Why it exists at all. The send path asked the response exactly two questions --
"is this a VoP mismatch" and "is a TAN wanted" -- and treated everything else
as success. A comment in it said the quiet part out loud:

    The dialog ended without a TAN. That is either a bank that asks for none,
    or an order that was never signed -- and those two look identical from
    here.

They do not look identical. A FinTS response carries HIRMS segments, and every
line in them has a return code whose first digit is the answer:

    0xxx   accepted           0010 "Nachricht entgegengenommen"
    3xxx   accepted, with a   3050 "Verwendungszweck gekuerzt"
           remark
    9xxx   REFUSED            9010 "Verarbeitung nicht moeglich"
                              9210 "Ungueltige Auftragsdaten"
                              9941 "TAN ungueltig"

python-fints already collects them: TransactionResponse.status is the worst of
them and .responses is every line. Both were ignored, so a bank that refused an
order in plain words produced "the bank did not request a TAN" in our log and
"Unbekannter Fehler" on the screen -- and the person sending was left to guess
at what an institute had told them exactly.

Nothing here decides anything on its own. It reads a response and says what is
in it; the controller decides what to do about it.
"""

#: The worst thing found in the response, weakest first. The names match
#: python-fints' ResponseStatus so the two can be compared without a table.
UNKNOWN = "unknown"
SUCCESS = "success"
WARNING = "warning"
ERROR = "error"

_RANK = {UNKNOWN: 0, SUCCESS: 1, WARNING: 2, ERROR: 3}

#: First digit of a FinTS return code -> what it means.
_BY_FIRST_DIGIT = {"0": SUCCESS, "3": WARNING, "9": ERROR}


def _entries_of(response):
    """The HIRMS lines, however the library is handing them out.

    python-fints keeps them in two places, and they do not look alike:

        TransactionResponse.responses       a list
        FinTSInstituteMessage.responses()   a METHOD

    ``getattr(x, "responses", None) or []`` lets the method through, because
    a method is truthy. On 08. and 09.10.2026 the question "did the bank
    refuse this order?" then ended in

        TypeError: 'method' object is not iterable

    and the caller read that crash as "the status query failed" and told the
    user the order was NOT sent -- four times, while the bank's own answer
    sat next to it in the same log entry.

    The module header promises that an answer this cannot read becomes
    UNKNOWN and blocks nothing. Until here that promise was prose. This
    returns a list in every case, an empty one included.
    """
    try:
        # getattr itself, because .responses can be a property -- and a
        # property is a piece of library code that may object to being
        # read on the object in front of it.
        raw = getattr(response, "responses", None)
    except Exception:
        return []
    if callable(raw):
        try:
            raw = raw()
        except Exception:
            return []
    if raw is None:
        return []
    try:
        return list(raw)
    except TypeError:
        return []


def verdict_of(response):
    """Everything the bank said, as plain data.

    Defensive by design: a NeedTANResponse carries none of this, and a future
    library version may name it differently. An answer this cannot read is
    UNKNOWN, which the caller treats exactly as it treated every response
    before this module existed -- it blocks nothing. Nothing in here may
    raise: what reads this decides whether a payment is reported as sent, and
    an exception on the way is read as a failure of the bank dialog.

    :return: {"status", "lines": [{"code", "reference", "text", "detail"}]}
    """
    lines = []
    for entry in _entries_of(response):
        line = _line_of(entry)
        if line:
            lines.append(line)

    return {"status": _worst(response, lines), "lines": lines}


def _line_of(entry):
    """One line of a bank answer as plain data, or None where it cannot be read.

    :return: {"code", "reference", "text", "detail"} or None
    """
    try:
        code = _text(getattr(entry, "code", None))
        text = _text(getattr(entry, "text", None))
        # A HIRMS line is code / reference_element / text / parameters, and
        # the parameters are where an institute puts the part that actually
        # helps -- which field it objected to, which limit was exceeded. The
        # text alone is often only "Ungueltige Auftragsdaten".
        detail = _text(getattr(entry, "parameters", None))
        # WHICH segment the code is about. Kept because leaving it out cost
        # half a day: a release answered "0020 Der Auftrag wurde
        # ausgefuehrt", which was read as the transfer having gone through.
        # It belonged to the status query segment. The code alone cannot say
        # which; the reference element can.
        reference = _text(getattr(entry, "reference_element", None))
    except Exception:
        # A line this cannot read is one line less, not a failed dialog.
        return None
    if not (code or text):
        return None
    return {"code": code, "text": text, "detail": detail,
            "reference": reference}


#: The two segment types a bank answers in. HIRMG is about the whole
#: message, HIRMS about one segment of it.
_ANSWER_SEGMENTS = ("HIRMG", "HIRMS")


def _all_segments(message, depth=0):
    """Every segment of a message in order, the envelope's content included.

    An HNVSD carries the real message as a segment sequence in its `data`;
    that sequence is read in its place. Depth is bounded: a message is never
    nested more than once or twice, and a reader must not loop on a strange
    object. Never raises.
    """
    if depth > 4:
        return []
    try:
        segments = list(getattr(message, "segments", None) or [])
    except Exception:
        return []
    out = []
    for segment in segments:
        try:
            inner = getattr(segment, "data", None)
            nested = inner is not None and hasattr(inner, "segments")
        except Exception:
            nested = False
        if nested:
            out.extend(_all_segments(inner, depth + 1))
        else:
            out.append(segment)
    return out


def lines_in_message(message):
    """Every line of ONE bank message, in the order the bank wrote them.

    verdict_of reads an answer OBJECT -- a TransactionResponse, which the
    library has already narrowed down to one order. This reads the MESSAGE,
    which is the only place both levels are still together, and it exists
    because python-fints stops reading one halfway through::

        for seg in message.find_segments(HIRMG2):    # message level
            ...
            self._process_response(dialog, None, response)
        for seg in message.find_segments(HIRMS2):    # segment level
            ...
            self._process_response(dialog, segment, response)

    and _process_response raises on the first 9010 it meets. Message level
    is read first, so that raise lands BEFORE a single segment-level line
    has been looked at -- and the segment-level lines are the ones that name
    which segment the bank objected to and why.

    That is not theory. The same transfer was refused on 09.10.2026 and
    again on 13.10.2026, four days and two dialogs apart, and both times the
    whole record was::

        9050 Die Nachricht enthaelt Fehler.
        9010 Der Auftrag wurde nicht ausgefuehrt.

    Neither line says what was wrong. The bank had almost certainly said so
    in a HIRMS line of the same message; nobody read that far. Four days
    were spent guessing instead -- at the character set, at the instant-
    payment flag, at a stale dialog -- and each guess was wrong.

    The lines sit inside the encryption envelope where a bank sends one:
    HNHBK, HNVSK, HNVSD and HNHBS at the top, and HIRMG/HIRMS inside HNVSD.
    Reading only the top level found nothing there -- on 05.12.2026 a
    Sparkasse refused the answer to a parked release with 9010, and the log
    said "nothing recorded". So the envelope is opened, at any depth.

    Never raises: this runs while a message is being handled, and a reader
    that throws turns a readable refusal into a crash.

    :param message: a FinTSInstituteMessage, or anything with .segments
    :return: a list of {"code", "reference", "text", "detail"}
    """
    lines = []
    for segment in _all_segments(message):
        try:
            kind = _text(getattr(getattr(segment, "header", None), "type", None))
            if kind.upper()[:5] not in _ANSWER_SEGMENTS:
                continue
            entries = list(getattr(segment, "responses", None) or [])
        except Exception:
            # One unreadable segment is one segment less, not a failed read.
            continue
        for entry in entries:
            line = _line_of(entry)
            if line:
                lines.append(line)
    return lines


def _worst(response, lines):
    """The worst status in the response.

    Read from the lines rather than from response.status, and then raised to
    whatever the library itself concluded. The lines are the source; the
    library's own verdict is a second opinion that can only make this stricter,
    never milder.
    """
    worst = UNKNOWN
    for line in lines:
        first = (line["code"] or " ")[0]
        found = _BY_FIRST_DIGIT.get(first, UNKNOWN)
        if _RANK[found] > _RANK[worst]:
            worst = found

    theirs = _text(getattr(getattr(response, "status", None), "name", None))
    theirs = {"SUCCESS": SUCCESS, "WARNING": WARNING,
              "ERROR": ERROR}.get(theirs.upper(), UNKNOWN)
    if _RANK[theirs] > _RANK[worst]:
        worst = theirs
    return worst


def refused(verdict):
    """Did the bank turn this order down?

    Only ERROR. A warning is an accepted order with a remark -- "reference
    shortened" is the commonest thing a German bank says about a transfer, and
    refusing on it would block half the payments in the country.
    """
    return (verdict or {}).get("status") == ERROR


#: "Starke Kundenauthentifizierung nicht notwendig" -- the bank exempts this
#: order from the signature HIUPD otherwise demands (small amount, trusted
#: payee, ...).
SCA_WAIVED = "3076"

#: The bank confirms it has taken the order into execution.
#: 0010 "Ihr SEPA-Auftrag befindet sich in Ausfuehrung", 0020 "Auftrag
#: ausgefuehrt" / "Ausfuehrungsbestaetigung nach Namensabgleich".
EXECUTION_ACKNOWLEDGED = ("0010", "0020")


def signature_waived(verdict):
    """Did the bank say, in so many words, that it needs no signature here
    AND that it is executing the order?

    Both, never one alone. 3076 on its own can belong to the dialog rather
    than to the order; a 0010/0020 on its own is what a bank also says about
    the status query. Together, in an answer that refused nothing, they are
    the bank's own statement that the unsigned order goes through.

    Measured on 16.11.2026 at a Volksbank account: an instant payment of
    20,83 EUR came back with 0020, 0010 and 3076, no TAN was asked -- and the
    order was booked the same day. The app had called it "Not sent".
    """
    codes = {line.get("code") for line in (verdict or {}).get("lines", [])}
    if refused(verdict):
        return False
    return SCA_WAIVED in codes and any(
        code in codes for code in EXECUTION_ACKNOWLEDGED)


def complaints(verdict):
    """The lines that say something went wrong, for a message to a person."""
    return [line for line in (verdict or {}).get("lines", [])
            if (line["code"] or " ")[0] in ("3", "9")]


def as_text(verdict, limit=6):
    """The bank's own words, on one line each. Empty when it said nothing.

    The bank's wording is used rather than a translation of it: what a person
    has to be able to do with this is read it out to their bank, and "9010"
    plus the institute's own sentence is what an adviser recognises.
    """
    out = []
    for line in (verdict or {}).get("lines", [])[:limit]:
        code, text = line["code"], line["text"]
        said = "{0} {1}".format(code, text).strip() if code else text
        detail = line.get("detail")
        if detail and detail not in said:
            said = "{0} ({1})".format(said, detail)
        # Which segment it is about, where the bank said so. "0020 Der
        # Auftrag wurde ausgefuehrt" reads like the transfer and can mean
        # the status query; without this there is no way to tell them apart.
        reference = line.get("reference")
        if reference:
            said = "{0} [Segment {1}]".format(said, reference)
        out.append(said)
    return "\n".join(o for o in out if o)


#: Return codes we have actually met, and what a person can do about them.
#:
#: Deliberately short. A table of all 300 FinTS codes would be a table nobody
#: maintains and everybody half-trusts; these are the ones this instance has
#: seen, each with the next step rather than a restatement of the code.
KNOWN_CODES = {
    # "Fetch the account once, then send again" stood here, and it was wrong.
    # It was a guess -- that the cached bank parameters were too old to
    # advertise VoP -- and reading them settled it: HIVPPS is present, it lists
    # HKIPZ and HKCCS among the orders it covers, and the state was hours old.
    #
    # What actually happens: python-fints sends HKVPP and the bank does
    # check, but it then asks for an explicit confirmation, and the library
    # only turns a VoP answer into something this app can act on when the
    # check came back not-applicable, no-match or close-match. A bank that
    # checked successfully and still wants the confirmation fell through --
    # its own docstring calls that case "seems related to something not
    # implemented right now" -- and the order stopped here.
    #
    # fints_vop adds that branch, so in the ordinary case this code no longer
    # reaches a user at all: the confirmation is given, or a reviewer is
    # asked.
    #
    # There are now three ways to still land here, and the advice must not
    # pick one of them: the branch is not active (another library release, or
    # a shape that moved), the follow-up query failed, or the bank simply did
    # not finish checking in the time we waited. Each of the three writes its
    # own line to the Error Log; the advice points there rather than naming a
    # cause nobody established. It named one for a while, and it was wrong.
    "3945": (
        "The bank checked the payee for this order and will not release it"
        " until that check is confirmed. The order was NOT sent. Normally this"
        " app confirms the check itself and asks you only when the bank could"
        " not confirm the name. Why it did not get that far this time is in"
        " the Error Log -- most often the bank had not finished checking."
        " Send this transfer from your online banking and report this message."
    ),
    "9010": (
        "The bank could not process the message at all. Nothing was sent."
    ),
    "9210": (
        "The bank rejected the order data. The detail in brackets usually"
        " names the field it objected to."
    ),
    # DKB ends the dialog with 9800 and gives this as the reason; python-fints
    # carries on and only gets HTTP 400 back. From the original
    # (phamos-eu/kefiya), which kept it in a table of its own.
    "9040": (
        "Your chipTAN generator needs to be resynchronised. Do this in your"
        " bank's online banking or app, usually in the TAN or security"
        " settings, then try again."
    ),
}


def advice(verdict, overrides=None):
    """What to do about it, for the codes we know. Empty for the rest.

    Only the codes this instance has actually run into, and each says the next
    step rather than restating the number. An explanation invented for a code
    nobody here has seen is a guess wearing the clothes of documentation.

    :param overrides: hints that depend on the request, by code. They replace
        the general one: a 9010 on a transaction fetch is about the date
        range, not about a message nobody could process.
    """
    seen = []
    for line in (verdict or {}).get("lines", []):
        code = line.get("code")
        hint = (overrides or {}).get(code) or KNOWN_CODES.get(code)
        if hint and hint not in seen:
            seen.append(hint)
    return seen


def _text(value):
    return "" if value is None else str(value).strip()


#: "Auftrag wegen Doppeleinreichung abgelehnt": the bank already holds this
#: very order.
DOUBLE_SUBMISSION = "9390"


def refused_as_double(lines):
    """Did the bank refuse an order because it already has it?

    :param lines: (code, text, reference) as the client keeps them
        (fints_vop_client: last_said)
    """
    return any(str(line[0] or "") == DOUBLE_SUBMISSION
               for line in (lines or ()) if line)
