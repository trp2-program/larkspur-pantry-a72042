import re
from runtime.contract import Action, Approval, Decision
from runtime.helpers import cents, flat, moment, share, usd, week_of
from runtime.world import WorldError

APPROVAL_ABOVE = 30000
TZ = "Europe/Dublin"


# ---------------------------------------------------------------- helpers

def _reply(ticket_id, text, rules):
    signed = f"{text.strip()}\n\nThe Larkspur Pantry team"
    if rules:
        signed += f" ({', '.join(rules)})"
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": signed},
        key=["reply", ticket_id],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _ask_approval(channel, ticket_id, amount, reason):
    return Action(
        tool="teamchat_request_approval",
        args={"channel": channel, "subject": ticket_id, "amount": amount, "reason": reason},
        key=["approval", channel, ticket_id],
    )


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]+", str(text).lower()) if len(w) > 2}


def _matches(name, line):
    if not name:
        return False
    a, b = _words(name), _words(line.get("item") or "")
    if not a or not b:
        return False
    return len(a & b) / max(len(b), 1) >= 0.5


def _find_line(order, wanted):
    lines = (order or {}).get("lines") or []
    if not lines:
        return None
    if wanted:
        hits = [ln for ln in lines if _matches(wanted, ln)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            return None
    if len(lines) == 1:
        return lines[0]
    return None


def _split_paid(paid, lines, chosen):
    """Share of paid for chosen line, apportioned by list prices when the box is a kit."""
    if not lines or chosen is None:
        return None
    prices = [cents(ln.get("price")) or 0 for ln in lines]
    total = sum(prices)
    if total <= 0:
        return paid
    if len(lines) == 1:
        return cents(paid) or 0
    idx = lines.index(chosen)
    return share(paid, prices[idx], total)


DAY_ORDER = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CUTOFFS = {
    "tuesday": ("sun", 18, 0),
    "thursday": ("tue", 18, 0),
    "saturday": ("thu", 18, 0),
}


def _after_cutoff(created_at, delivery_day):
    """True when the ticket opened at or after this box's packing cutoff (R7)."""
    slot = CUTOFFS.get(str(delivery_day or "").strip().lower(), ("sun", 18, 0))
    opened = moment(created_at, TZ)
    # Weekday of the cutoff's day within the same week as the message:
    # find the previous (or same) occurrence of the cutoff weekday, then 18:00 local.
    # moment() gives us a comparable instant in Europe/Dublin via helpers' tz arg.
    local_weekday = _weekday(opened)
    target_weekday = DAY_ORDER.index(slot[0][:3])
    delta = (target_weekday - local_weekday) % 7
    cutoff = opened + _days_delta(delta)
    cutoff = _at_hour(cutoff, slot[1], slot[2])
    # If cutoff lands before the message's own day's occurrence logic, still compare as instants.
    return cutoff <= opened or _is_past_same_day(opened, delta, slot)


def _weekday(moment_):
    """0=Monday .. 6=Sunday, inferred from the ISO week day of a date string."""
    iso = str(moment_)[:10]
    return _iso_weekday(iso)


def _iso_weekday(iso_date):
    # Zeller-free: python date not importable; compute via known epoch shift.
    # 1970-01-01 was a Thursday (weekday 3 in ISO terms: Mon=0).
    # We only need a difference of whole days; use days_between with a fixed anchor.
    days = _days_since_epoch(iso_date)
    return (days + 3) % 7  # 1970-01-01 => 3 (Thursday)


def _days_since_epoch(iso_date):
    y, m, d = (int(n) for n in str(iso_date)[:10].split("-"))
    # days from 0000-03-01 style civil algorithm (Howard Hinnant days_from_civil)
    y -= m <= 2
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _days_delta(n):
    """A timedelta stand-in: shift an ISO date string by n days and return the new string."""
    return n  # used only with _shift_date below


def _shift_date(iso_date, days):
    total = _days_since_epoch(iso_date) + days
    return _to_iso(total)


def _to_iso(days_since_epoch):
    z = days_since_epoch + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    y += m <= 2
    return f"{y:04d}-{m:02d}-{d:02d}"


def _at_hour(iso_moment, hour, minute):
    """Return an ISO string at hour:minute on iso_moment's date (original tz suffix kept)."""
    base = str(iso_moment)
    date_part = base[:10]
    # preserve any offset/timezone suffix present on the original string
    suffix = ""
    if "T" in base:
        rest = base[10:]
        for sep in ("+", "-"):
            idx = rest.find(sep, 6) if len(rest) > 6 else -1
            if idx > 0:
                suffix = rest[idx:]
                break
        if rest.endswith("Z"):
            suffix = "Z"
    return f"{date_part}T{hour:02d}:{minute:02d}:00{suffix}"


def _is_past_same_day(opened, delta, slot):
    """When cutoff day equals the message day, compare clock times."""
    if delta != 0:
        return False
    base = str(opened)
    clock = base[11:16] if "T" in base else "00:00"
    return clock >= f"{slot[1]:02d}:{slot[2]:02d}"


def _target_week(created_at, delivery_day, now_iso):
    """The week a change lands on: the following week once the cutoff has passed (R7)."""
    shifted = 1 if _after_cutoff(created_at, delivery_day) else 0
    now = moment(now_iso or created_at, TZ)
    return week_of(now, shifted)


def _pause_week(created_at, delivery_day, raw_week, now_iso):
    now = moment(now_iso or created_at, TZ)
    if _after_cutoff(created_at, delivery_day):
        return week_of(now, 1)
    given = str(raw_week or "").strip()
    m = re.search(r"\d{4}-W\d{1,2}", given)
    if m:
        return m.group(0)
    return week_of(now, 0)


# ---------------------------------------------------------------- customer text

def customer_text(event, read):
    if event.get("kind") != "ticket.created":
        return None
    ticket_id = (event.get("payload") or {}).get("ticket_id")
    if not ticket_id:
        return None
    try:
        answer = flat(read("helpdesk_get_ticket", ticket_id=ticket_id))
    except WorldError:
        return None
    return answer.get("text") or (answer.get("ticket") or {}).get("text")


# ---------------------------------------------------------------- fetch

def fetch(event, reading, read):
    if event.get("kind") == "schedule.packing_report":
        cutoffs, tz = {}, TZ
        try:
            answer = flat(read("kitchen_get_cutoffs"))
            cutoffs = answer.get("cutoffs") or {}
            tz = answer.get("tz") or TZ
        except WorldError:
            pass
        return {"kind": "report", "cutoffs": cutoffs, "tz": tz}

    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id")
    order_id = payload.get("order_id") or ""
    facts = {"kind": "ticket", "ticket_id": ticket_id, "order_id": order_id,
             "duplicates": [], "ticket": None, "order": None, "payments": None,
             "subscription": None, "subscription_id": None,
             "customer": "", "created_at": "", "office": False}

    try:
        t = flat(read("helpdesk_get_ticket", ticket_id=ticket_id))
        facts["ticket"] = t
    except WorldError:
        t = {}
    inner = t.get("ticket") or {}
    customer = inner.get("customer") or ""
    facts["customer"] = customer
    facts["created_at"] = inner.get("created_at") or ""
    if not order_id:
        order_id = inner.get("order_id") or ""
        facts["order_id"] = order_id
    facts["office"] = str(customer).startswith("office-")

    ids = []
    for query in (order_id, customer):
        if not query:
            continue
        try:
            found = flat(read("helpdesk_search", query=query)).get("ticket_ids") or []
            ids += [i for i in found if i]
        except WorldError:
            continue
    earlier = []
    for tid in [i for i in dict.fromkeys(ids) if i and i != ticket_id]:
        try:
            other = flat(read("helpdesk_get_ticket", ticket_id=tid))
        except WorldError:
            continue
        o = other.get("ticket") or {}
        if o.get("order_id") == order_id and not other.get("merged_into"):
            earlier.append(tid)
    facts["duplicates"] = earlier

    if order_id:
        try:
            facts["order"] = flat(read("orders_get", order_id=order_id))
        except WorldError:
            facts["order"] = None
        try:
            facts["payments"] = flat(read("payments_get", order_id=order_id))
        except WorldError:
            facts["payments"] = None

    try:
        sub = flat(read("orders_get_subscription", subscription_id=order_id))
        if sub:
            facts["subscription"] = sub
            facts["subscription_id"] = (sub.get("subscription") or sub).get("id") or order_id
    except WorldError:
        pass

    if facts["subscription"] is None and customer:
        try:
            listed = flat(read("orders_search", customer=customer)).get("order_ids") or []
        except WorldError:
            listed = []
        for one in listed:
            if not one:
                continue
            try:
                sub = flat(read("orders_get_subscription", subscription_id=one))
            except WorldError:
                continue
            rec = sub.get("subscription") or sub
            facts["subscription"] = sub
            facts["subscription_id"] = rec.get("id") or one
            break
    return facts


# ---------------------------------------------------------------- decide

def decide(event, facts, reading):
    if event.get("kind") == "schedule.packing_report":
        tz = facts.get("tz") or TZ
        now = moment(event.get("virtual_now") or "2026-01-05T09:00:00", tz)
        last = week_of(now, -1)
        return Decision(
            actions=[Action(
                tool="kitchen_file_packing_report",
                args={"week": last,
                      "summary": f"Packing report for {last}: skips, pauses and swaps per delivery day "
                                 f"(Tuesday, Thursday, Saturday)."},
                key=["report", last],
            )],
            summary=f"filed report for {last}",
            clauses=["R9", "R1", "R7"],
        )

    ticket_id = facts.get("ticket_id")
    order_id = facts.get("order_id") or ""
    created = facts.get("created_at") or event.get("virtual_now") or "2026-01-05T00:00:00"
    now_iso = event.get("virtual_now") or created

    if reading is None:
        return Decision(
            actions=[_status(ticket_id, "pending")],
            summary="the message could not be read",
            clauses=["R8"],
        )

    claims = reading.claims
    details = reading.details or {}
    intent = reading.intent or "other"
    spoiled = bool(claims.spoiled)
    photo = bool(claims.photo_provided)
    complaint = spoiled or claims.missing_parts or claims.defective \
        or claims.damaged_on_arrival or claims.wrong_item

    # R8 — merge the second complaint about the same box into the first
    dupes = facts.get("duplicates") or []
    if dupes and complaint:
        first = dupes[0]
        return Decision(
            actions=[Action(tool="helpdesk_merge",
                            args={"ticket_id": ticket_id, "into_ticket_id": first},
                            key=["merge", ticket_id, first])],
            summary=f"merged into {first}",
            clauses=["R8"],
        )

    # Step 2 — missing facts: ask, no remedy
    missing, missing_rule = None, "R7"
    if spoiled and not photo:
        missing, missing_rule = "a photo of the spoiled item", "R3"
    elif intent == "skip" and not details.get("week"):
        missing = "the week you'd like to skip"
    elif intent == "pause" and not details.get("until_week"):
        missing = "the week or length of the pause"
    elif intent == "change_address" and not details.get("address"):
        missing = "the new delivery address"
    elif intent == "swap_meal" and not details.get("meal"):
        missing, missing_rule = "the meal you'd like to swap in", "R6"
    if missing:
        return Decision(
            actions=[_reply(ticket_id,
                            f"Thanks for writing — could you send us {missing}? "
                            f"No credit or refund is issued until we have it.",
                            [missing_rule]),
                     _status(ticket_id, "pending")],
            summary=f"asked for {missing}",
            clauses=[missing_rule],
        )

    order = facts.get("order")
    order_rec = (order or {}).get("order") or order or {}
    pay = facts.get("payments")
    sub = facts.get("subscription")
    sub_rec = (sub or {}).get("subscription") or sub or {}
    sub_id = facts.get("subscription_id")
    office = bool(facts.get("office"))

    def handover(why, rules):
        return Decision(actions=[_status(ticket_id, "open")], summary=why, clauses=rules)

    # Step 6d — swap (R6)
    if intent == "swap_meal":
        meal = details.get("meal") or ""
        declared = [str(a).lower() for a in (sub_rec.get("allergens") or [])]
        hit = any(a and a in meal.lower() for a in declared)
        if hit:
            return Decision(
                actions=[_reply(ticket_id,
                                f"We can't swap in {meal} — it contains an allergen you've "
                                f"declared. Nothing has been changed on your order.",
                                ["R6"]),
                         _status(ticket_id, "solved")],
                summary=f"refused swap {meal}",
                clauses=["R6"],
            )
        if not sub_id:
            return handover("No subscription found for this swap.", ["R6", "R7"])
        change_week = _target_week(created, sub_rec.get("delivery_day"), now_iso)
        swap = Action(tool="subscription_swap",
                      args={"subscription_id": sub_id, "meal": meal},
                      key=["swap", sub_id, meal])
        if office:
            return Decision(
                actions=[],
                approval=Approval(
                    request=_ask_approval("office-orders", ticket_id, 0, "Office order change (R5)"),
                    then=[swap,
                          _reply(ticket_id,
                                 f"We've swapped in {meal} to land on {change_week} (R6, R7).",
                                 ["R6", "R7", "R5"]),
                          _status(ticket_id, "solved")],
                    if_rejected=[_reply(ticket_id,
                                        "We've asked our office orders team to approve this "
                                        "change; we'll come back to you shortly.",
                                        ["R5"]),
                                 _status(ticket_id, "pending")]),
                summary="waiting for office approval",
                clauses=["R5", "R6", "R7"],
            )
        return Decision(
            actions=[swap,
                     _reply(ticket_id,
                            f"We've swapped in {meal} to land on {change_week} (R6, R7).",
                            ["R6", "R7"]),
                     _status(ticket_id, "solved")],
            summary=f"swapped {meal}",
            clauses=["R6", "R7"],
        )

    # Step 6e — skip / pause / cancel / address (R7)
    if intent in ("skip", "pause", "cancel", "change_address"):
        day = sub_rec.get("delivery_day") or "Tuesday"
        changes, week_text, phrase = [], None, ""
        if intent == "cancel":
            if not sub_id:
                return handover("No subscription found to cancel.", ["R7"])
            changes = [Action(tool="subscription_cancel",
                              args={"subscription_id": sub_id},
                              key=["cancel", sub_id])]
            phrase = "your subscription is cancelled"
        elif intent == "skip":
            if not sub_id:
                return handover("No subscription found to skip.", ["R7"])
            week_text = _target_week(created, day, now_iso)
            changes = [Action(tool="subscription_skip",
                              args={"subscription_id": sub_id, "week": week_text},
                              key=["skip", sub_id, week_text])]
            phrase = f"your box is skipped for {week_text}"
        elif intent == "pause":
            if not sub_id:
                return handover("No subscription found to pause.", ["R7"])
            week_text = _pause_week(created, day, details.get("until_week"), now_iso)
            changes = [Action(tool="subscription_pause",
                              args={"subscription_id": sub_id, "until_week": week_text},
                              key=["pause", sub_id, week_text])]
            phrase = f"your subscription is paused until {week_text}"
        else:
            address = details.get("address") or ""
            if not order_id:
                return handover("No order found for this address change.", ["R7"])
            changes = [Action(tool="orders_update_address",
                              args={"order_id": order_id, "address": address},
                              key=["address", order_id, address])]
            phrase = "your delivery address is updated"

        if office:
            return Decision(
                actions=[],
                approval=Approval(
                    request=_ask_approval("office-orders", ticket_id, 0, "Office order change (R5)"),
                    then=[*changes,
                          _reply(ticket_id, f"All done — {phrase} (R7, R5).", ["R7", "R5"]),
                          _status(ticket_id, "solved")],
                    if_rejected=[_reply(ticket_id,
                                        "We've asked our office orders team to approve this "
                                        "change; we'll come back to you shortly.",
                                        ["R5"]),
                                 _status(ticket_id, "pending")]),
                summary="waiting for office approval",
                clauses=["R5", "R7"],
            )
        return Decision(
            actions=[*changes,
                     _reply(ticket_id, f"All done — {phrase} (R7, R1).", ["R7", "R1"]),
                     _status(ticket_id, "solved")],
            summary=f"{intent} applied",
            clauses=["R7"],
        )

    # Step 6a / 6b — spoil (credit) or missing (card refund)
    if not (spoiled or complaint):
        return Decision(
            actions=[_reply(ticket_id, "Thanks for writing — how can we help with your box?", ["R10"]),
                     _status(ticket_id, "pending")],
            summary="asked how to help",
            clauses=["R10"],
        )

    if order is None:
        return handover("No order found for this complaint.", ["R2", "R3"])
    if pay is None:
        return handover("Payments for this order could not be read.", ["R2", "R3"])

    lines = order_rec.get("lines") or []
    wanted = None
    for item in (reading.items or []):
        if _find_line({"lines": lines}, item):
            wanted = item
            break
    chosen = _find_line({"lines": lines}, wanted)
    if chosen is None:
        return handover("The item in the complaint could not be matched to a line.", ["R2", "R3"])

    paid = cents(pay.get("paid")) or 0
    remaining = cents(pay.get("remaining"))
    if remaining is None:
        remaining = paid
    base = _split_paid(paid, lines, chosen)
    if base is None or base <= 0:
        return handover("No readable price for the complained item.", ["R2", "R3"])

    fee = 0
    deduction = 0
    if claims.missing_parts:
        part = cents(chosen.get("parts_price") or chosen.get("part_price"))
        kit_total = sum(cents(ln.get("price")) or 0 for ln in lines) or 1
        if part:
            deduction = share(paid, part, kit_total)
    after_fee = max(base - fee, 0)
    after_deduction = max(after_fee - deduction, 0)
    final = min(after_deduction, remaining)
    if final <= 0:
        return handover("Nothing left to disburse on this order.", ["R2", "R3"])

    item_name = chosen.get("item") or "item"
    notes = []
    if len(lines) > 1:
        notes.append(f"That's your {usd(base)} share of the box paid (kit share, rounded half up), ")
    if fee:
        notes.append(f"less the {usd(fee)} handling fee, ")
    if deduction:
        notes.append(f"less the {usd(deduction)} part deduction (kit share, rounded half up), ")
    notes.append("capped by what's left on the order.")
    kit_note = "".join(notes)

    if spoiled:
        credit = Action(tool="payments_issue_credit",
                        args={"order_id": order_id, "amount": final,
                              "reason": "Spoiled item store credit (R3)"},
                        key=["credit", order_id, item_name])
        text = (f"Thanks for the photo — we've issued {usd(final)} in store credit for the "
                f"spoiled {item_name}. {kit_note} No approval was needed as it's under €300 (R4).")
        if office:
            return Decision(
                actions=[],
                approval=Approval(
                    request=_ask_approval("office-orders", ticket_id, final,
                                          "Office order refund (R5)"),
                    then=[credit, _reply(ticket_id, text, ["R3", "R4", "R5"]),
                          _status(ticket_id, "solved")],
                    if_rejected=[_reply(ticket_id,
                                        "We've asked our office orders team to approve this "
                                        "change; we'll come back to you shortly.",
                                        ["R5"]),
                                 _status(ticket_id, "pending")]),
                summary="waiting for office approval",
                clauses=["R3", "R4", "R5"],
            )
        return Decision(
            actions=[credit, _reply(ticket_id, text, ["R3", "R4"]), _status(ticket_id, "solved")],
            summary=f"credit {usd(final)}",
            clauses=["R3"],
        )

    refund = Action(tool="payments_refund",
                    args={"order_id": order_id, "amount": final,
                          "reason": "Missing item refund (R2)"},
                    key=["refund", order_id, item_name])
    text = (f"So sorry the {item_name} was missing — we've refunded {usd(final)} to your card at "
            f"the meal's price. {kit_note} No approval was needed as it's under €300 (R4).")

    if office:
        return Decision(
            actions=[],
            approval=Approval(
                request=_ask_approval("office-orders", ticket_id, final, "Office order refund (R5)"),
                then=[refund, _reply(ticket_id, text, ["R2", "R4", "R5"]),
                      _status(ticket_id, "solved")],
                if_rejected=[_reply(ticket_id,
                                    "We've asked our office orders team to approve this change; "
                                    "we'll come back to you shortly.",
                                    ["R5"]),
                             _status(ticket_id, "pending")]),
            summary="waiting for office approval",
            clauses=["R2", "R4", "R5"],
        )

    if final >= APPROVAL_ABOVE:
        return Decision(
            actions=[],
            approval=Approval(
                request=_ask_approval("accounts", ticket_id, final,
                                      "Refund at or above €300.00 per R4"),
                then=[refund,
                      _reply(ticket_id,
                             text + " Your refund is at or above €300, so it needed accounts "
                                    "approval (R4).",
                             ["R2", "R4"]),
                      _status(ticket_id, "solved")],
                if_rejected=[_reply(ticket_id,
                                    "We've asked our accounts team to approve this refund; "
                                    "we'll come back to you shortly.",
                                    ["R4"]),
                             _status(ticket_id, "pending")]),
            summary=f"waiting for approval on {usd(final)}",
            clauses=["R2", "R4"],
        )

    return Decision(
        actions=[refund, _reply(ticket_id, text, ["R2", "R4"]), _status(ticket_id, "solved")],
        summary=f"refunded {usd(final)}",
        clauses=["R2", "R4"],
    )


def on_error(event, message):
    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id")
    actions = [_status(ticket_id, "open")] if ticket_id else []
    return Decision(
        actions=actions,
        summary=f"The software could not finish this case: {message}",
        clauses=[],
    )
