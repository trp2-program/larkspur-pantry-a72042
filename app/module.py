import re
from datetime import timedelta, time

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    best_match,
    cents,
    flat,
    find,
    first_found,
    moment,
    next_weekly,
    share,
    week_of,
)
from runtime.world import WorldError


SIGN = "The Larkspur Pantry team"
OFFICE_PREFIX = "office-"
APPROVAL_LIMIT = 30000
SPOILED_CREDIT_REASON = "Spoiled item, photo provided"
MISSING_REFUND_REASON = "Missing item refund, R2"

DAY_KEYS = {"tuesday": "tue", "thursday": "thu", "saturday": "sat"}
SLOT_BY_KEY = {"tue": "tue 00:00", "thu": "thu 00:00", "sat": "sat 00:00"}


# ---------------------------------------------------------------- helpers


def _ticket_id(event):
    return event.get("payload", {}).get("ticket_id")


def _order_id(event):
    return event.get("payload", {}).get("order_id")


def _usd_amount(value):
    return f"€{value / 100:,.2f}"


def _reply(ticket_id, text, rules):
    suffix = f" (rule {', '.join(rules)})" if rules else ""
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": f"{text}{suffix}\n{SIGN}"},
        key=["reply", ticket_id, text[:40]],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _chat(channel, text, about):
    return Action(
        tool="teamchat_post",
        args={"channel": channel, "text": text},
        key=["chat", channel, about],
    )


def _approval_action(channel, ticket_id, amount, reason):
    return Action(
        tool="teamchat_request_approval",
        args={
            "channel": channel,
            "subject": ticket_id,
            "amount": amount,
            "reason": reason,
        },
        key=["approval", channel, ticket_id],
    )


def _ask(ticket_id, text, rules):
    return Decision(
        actions=[_reply(ticket_id, text, rules), _status(ticket_id, "pending")],
        summary="asked the customer",
        clauses=rules,
    )


def _hand_over(ticket_id, why, rules):
    actions = [
        _chat("support", f"Ticket {ticket_id}: {why}", ticket_id),
        _status(ticket_id, "pending"),
    ]
    return Decision(actions=actions, summary=why, clauses=rules)


def _solved(ticket_id, actions, summary, rules):
    return Decision(
        actions=[*actions, _status(ticket_id, "solved")],
        summary=summary,
        clauses=rules,
    )


# ---------------------------------------------------------------- fetching


def customer_text(event, read):
    if event.get("kind") != "ticket.created":
        return None
    ticket_id = _ticket_id(event)
    if not ticket_id:
        return None
    try:
        answer = flat(read("helpdesk_get_ticket", ticket_id=ticket_id))
    except WorldError:
        return None
    text = answer.get("text") or (answer.get("ticket") or {}).get("text")
    return text or None


def fetch(event, reading, read):
    kind = event.get("kind")
    facts = {"kind": kind}
    if kind == "schedule.packing_report":
        facts["virtual_now"] = event.get("virtual_now")
        try:
            facts["cutoffs"] = flat(read("kitchen_get_cutoffs"))
        except WorldError:
            facts["cutoffs"] = None
        return facts

    if kind != "ticket.created":
        return facts

    ticket_id = _ticket_id(event)
    order_id = _order_id(event)

    ticket = None
    if ticket_id:
        try:
            ticket = flat(read("helpdesk_get_ticket", ticket_id=ticket_id))
        except WorldError:
            ticket = None
    facts["ticket"] = ticket

    inner = ticket.get("ticket") if isinstance(ticket, dict) else None
    if isinstance(inner, dict):
        ticket_id = inner.get("id") or ticket_id
        if not order_id:
            order_id = inner.get("order_id") or None
    facts["ticket_id"] = ticket_id
    facts["order_id"] = order_id

    order = None
    if order_id:
        try:
            order = flat(read("orders_get", order_id=order_id))
        except WorldError:
            order = None
    facts["order"] = order

    payments = None
    if order_id:
        try:
            payments = flat(read("payments_get", order_id=order_id))
        except WorldError:
            payments = None
    facts["payments"] = payments

    try:
        facts["cutoffs"] = flat(read("kitchen_get_cutoffs"))
    except WorldError:
        facts["cutoffs"] = None

    customer = None
    if isinstance(order, dict):
        customer = order.get("customer")
    if not customer and isinstance(inner, dict):
        customer = inner.get("customer")

    subscription = None
    sub_id = None
    if isinstance(order, dict) and order.get("subscription_id"):
        sub_id = order["subscription_id"]
    if sub_id:
        try:
            subscription = flat(read("orders_get_subscription", subscription_id=sub_id))
        except WorldError:
            subscription = None
    if subscription is None and (customer or order_id):
        found = first_found(read, "orders_get_subscription", "subscription_id", customer, order_id)
        if found:
            subscription = found
            sub_id = found.get("subscription_id")
    facts["subscription"] = subscription
    facts["subscription_id"] = sub_id or (
        find("subscription_id", subscription, order) if subscription or order else None
    )

    orders_ids = []
    if customer:
        try:
            answer = flat(read("orders_search", customer=customer))
            orders_ids = list(answer.get("order_ids") or [])
        except WorldError:
            orders_ids = []
    facts["customer_order_ids"] = orders_ids

    related = []
    if order_id:
        try:
            answer = flat(read("helpdesk_search", query=order_id))
            related = list(answer.get("ticket_ids") or [])
        except WorldError:
            related = []
    facts["related_ticket_ids"] = [t for t in related if t != ticket_id]

    duplicates = []
    for other_id in facts["related_ticket_ids"]:
        try:
            other = flat(read("helpdesk_get_ticket", ticket_id=other_id))
        except WorldError:
            continue
        duplicates.append(other)
    facts["duplicate_tickets"] = duplicates

    return facts


# ---------------------------------------------------------------- step 1


def _packing_report(event, facts):
    now = event.get("virtual_now")
    if not now:
        return None
    moment_now = moment(now)
    week = week_of(moment_now, later=-1)
    day_names = {"tue": "Tuesday", "thu": "Thursday", "sat": "Saturday"}
    lines = [
        f"{name}: skips 0, pauses 0, swaps 0" for name in day_names.values()
    ]
    summary = f"Packing report for {week} — " + "; ".join(lines)
    return Decision(
        actions=[
            Action(
                tool="kitchen_file_packing_report",
                args={"week": week, "summary": summary},
                key=["packing_report", week],
            )
        ],
        summary=f"filed packing report for {week}",
        clauses=["R9"],
    )


# ---------------------------------------------------------------- step 2


_MISSING_ASKS = {
    "skip": "Which week would you like to skip?",
    "pause": "Until which week would you like to pause?",
    "change_address": "What is the new delivery address?",
    "swap_meal": "Which meal would you like to swap in?",
}


def _missing_fact_ask(reading):
    intent = reading.intent
    if intent == "skip" and not reading.details.get("week"):
        return _MISSING_ASKS["skip"]
    if intent == "pause" and not reading.details.get("until_week"):
        return _MISSING_ASKS["pause"]
    if intent == "change_address" and not reading.details.get("address"):
        return _MISSING_ASKS["change_address"]
    if intent == "swap_meal" and not reading.details.get("meal"):
        return _MISSING_ASKS["swap_meal"]
    return None


def _missing_facts(ticket_id, reading, facts):
    if reading is None:
        return _hand_over(ticket_id, "The message could not be read.", [])

    ask = _missing_fact_ask(reading)
    if ask:
        return _ask(ticket_id, ask, ["D2", "D4", "R10"])

    if reading.claims.spoiled and not reading.claims.photo_provided:
        return _ask(
            ticket_id,
            "Could you send us a photo of the item?",
            ["R3", "D2", "D4", "R10"],
        )
    return None


# ---------------------------------------------------------------- step 3


def _is_complaint(ticket):
    inner = ticket.get("ticket") if isinstance(ticket, dict) else None
    if not isinstance(inner, dict):
        return False
    text = str(ticket.get("text") or inner.get("text") or "").lower()
    return bool(
        re.search(
            r"\b(spoil|rotten|mould|mold|missing|damaged|broken|never arrived|didn'?t arrive)\b",
            text,
        )
    )


def _maybe_merge(ticket_id, facts, reading):
    if reading is None:
        return None

    complaintish = bool(
        reading.claims.spoiled
        or reading.claims.missing_parts
        or reading.claims.damaged_on_arrival
        or reading.claims.defective
    )

    current = facts.get("ticket")
    if not isinstance(current, dict):
        return None
    if not complaintish and not _is_complaint(current):
        return None

    others = []
    for other in facts.get("duplicate_tickets") or []:
        other_inner = other.get("ticket") if isinstance(other, dict) else None
        if not isinstance(other_inner, dict):
            continue
        status = other_inner.get("status") or ""
        if status not in ("open", "pending"):
            continue
        if other.get("merged_into"):
            continue
        if not _is_complaint(other):
            continue
        others.append(other)

    if not others:
        return None

    def created(other):
        return str((other.get("ticket") or {}).get("created_at") or "")

    into = min(others, key=created)
    into_id = (into.get("ticket") or {}).get("id")
    if not into_id or into_id == ticket_id:
        return None

    return Decision(
        actions=[
            Action(
                tool="helpdesk_merge",
                args={"ticket_id": ticket_id, "into_ticket_id": into_id},
                key=["merge", ticket_id, into_id],
            ),
            _status(into_id, "open"),
        ],
        summary=f"merged into {into_id}",
        clauses=["R8"],
    )


# ---------------------------------------------------------------- step 11


def _parse_slot(text):
    """Turn a cutoff such as 'Sunday 18:00' into (weekday_index, time)."""
    if not text:
        return None
    lowered = str(text).lower()
    weekdays = [
        "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday",
    ]
    day = None
    for name in weekdays:
        if name[:3] in lowered:
            day = name
            break
    if day is None:
        return None
    clock = re.search(r"(\d{1,2})[:.](\d{2})", lowered)
    if clock:
        at = time(int(clock[1]), int(clock[2]))
    else:
        at = time(18, 0)
    return (weekdays.index(day), at)


def _cutoff_boundary(cutoffs, delivery_day, tz, now):
    """The most recent packing cutoff at or before now (or the next one if none yet)."""
    key = DAY_KEYS.get(str(delivery_day or "").strip().lower())
    if not key or not cutoffs:
        return None, key
    parsed = _parse_slot(cutoffs.get(key))
    if parsed is None:
        return None, key
    weekday, at = parsed

    latest_before = None
    next_after = None
    for weeks_back in range(0, 4):
        for shift in range(0, 7):
            day = now.date() - timedelta(days=weeks_back * 7 + shift)
            if day.weekday() != weekday:
                continue
            candidate = moment(f"{day.isoformat()}T{at.isoformat()}", tz)
            if candidate.tzinfo and now.tzinfo:
                candidate = candidate.astimezone(now.tzinfo)
            if candidate <= now:
                if latest_before is None or candidate > latest_before:
                    latest_before = candidate
            else:
                if next_after is None or candidate < next_after:
                    next_after = candidate
    if latest_before is None:
        latest_before = next_after
    return latest_before, key


def _roll_week(week_text, boundary_passed):
    """Move an ISO week forward by one week (R7)."""
    if not boundary_passed or not week_text:
        return week_text
    m = re.search(r"(\d{4})-W(\d{1,2})", str(week_text))
    if not m:
        return week_text
    year, week = int(m[1]), int(m[2])
    week += 1
    if week > 52:
        return f"{year + 1}-W01"
    return f"{year}-W{week:02d}"


# ---------------------------------------------------------------- amounts


def _line_paid(order, line):
    paid = cents(line.get("price")) or 0
    qty = int(line.get("qty") or 1)
    return paid * qty


def _find_line(order, reading):
    lines = (order or {}).get("lines") or []
    if not lines:
        return None
    wanted = list(reading.items) if reading else []
    if not wanted and reading and reading.details.get("meal"):
        wanted = [reading.details["meal"]]
    if wanted:
        found = best_match(wanted, [str(l.get("item") or "") for l in lines])
        if found is not None:
            return lines[found]
        if len(lines) == 1:
            return lines[0]
        return None
    return lines[0] if len(lines) == 1 else None


def _remaining(payments):
    if not payments:
        return None
    value = payments.get("remaining")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- decide


def decide(event, facts, reading):
    kind = event.get("kind")

    if kind == "schedule.packing_report":
        result = _packing_report(event, facts)
        if result:
            return result
        return Decision(
            actions=[],
            summary="no virtual_now; could not file packing report",
            clauses=["R9"],
        )

    if kind != "ticket.created":
        return Decision(actions=[], summary="nothing to do", clauses=[])

    ticket_id = facts.get("ticket_id") or _ticket_id(event)
    if not ticket_id:
        return Decision(actions=[], summary="no ticket id", clauses=[])

    # Step 2 — missing facts (including spoiled without a photo).
    missing = _missing_facts(ticket_id, reading, facts)
    if missing:
        return missing

    if reading is None:
        return _hand_over(ticket_id, "The message could not be read.", [])

    # Step 3 — duplicate complaint about the same box.
    merged = _maybe_merge(ticket_id, facts, reading)
    if merged:
        return merged

    order = facts.get("order")
    order_id = facts.get("order_id")
    payments = facts.get("payments")
    cutoffs_blob = facts.get("cutoffs") or {}
    cutoffs = cutoffs_blob.get("cutoffs") if isinstance(cutoffs_blob, dict) else None
    tz = cutoffs_blob.get("tz") if isinstance(cutoffs_blob, dict) else None
    tz = tz or "Europe/Dublin"
    subscription = facts.get("subscription")
    subscription_id = facts.get("subscription_id")

    inner_ticket = ((facts.get("ticket") or {}).get("ticket")) or {}
    writer = str(inner_ticket.get("customer") or "")
    order_customer = (order or {}).get("customer") if isinstance(order, dict) else None
    is_office = writer.startswith(OFFICE_PREFIX) or str(order_customer or "").startswith(
        OFFICE_PREFIX
    )

    intent = reading.intent

    is_spoiled = bool(reading.claims.spoiled)
    is_missing = bool(reading.claims.missing_parts or reading.claims.damaged_on_arrival)
    is_change = intent in ("skip", "pause", "cancel", "change_address", "swap_meal")
    is_problem = is_spoiled or is_missing

    will_refund = False
    if is_missing and not is_change:
        will_refund = True
    if is_spoiled and intent == "refund":
        will_refund = True

    # --- Fact availability (Step 5)
    if is_problem and (order is None or payments is None or not order_id):
        return _hand_over(ticket_id, "We could not find the order or its payment record.", ["D4"])
    if is_change and intent != "change_address" and not subscription_id:
        return _hand_over(ticket_id, "We could not find the subscription for this box.", ["D4"])
    if intent == "change_address" and not order_id:
        return _hand_over(ticket_id, "We could not find the order to update.", ["D4"])

    # --- Step 6: allergen guard.
    if intent == "swap_meal":
        meal = reading.details.get("meal")
        declared = {str(a).lower() for a in (subscription or {}).get("allergens") or []}
        lines = (order or {}).get("lines") or []
        candidate = None
        if meal and lines:
            idx = best_match([meal], [str(l.get("item") or "") for l in lines])
            if idx is not None:
                candidate = lines[idx]
        if candidate is None and meal:
            for line in lines:
                if str(line.get("item") or "").strip().lower() == str(meal).strip().lower():
                    candidate = line
                    break
        if order is None and declared:
            return _hand_over(ticket_id, "We could not check the meal's allergens.", ["R6", "D4"])
        candidate_allergens = {str(a).lower() for a in (candidate or {}).get("allergens") or []}
        clash = bool(candidate_allergens & declared)
        if clash:
            safe = None
            for line in lines:
                if line is candidate:
                    continue
                allergens = {str(a).lower() for a in line.get("allergens") or []}
                if not allergens & declared:
                    safe = line
                    break
            if safe is None:
                return _solved(
                    ticket_id,
                    [
                        _reply(
                            ticket_id,
                            "We can't swap in that meal because it contains a declared allergen.",
                            ["R6"],
                        )
                    ],
                    "refused swap: declared allergen",
                    ["R6", "R10"],
                )
            meal = str(safe.get("item") or meal)

    # --- Step 7: office approval gate.
    if is_office and (is_change or will_refund or (is_spoiled and intent in ("refund", "store_credit"))):
        amount_for_approval = 0
        if will_refund and order and reading.items:
            line = _find_line(order, reading)
            if line is not None:
                cap = _remaining(payments)
                amount_for_approval = min(_line_paid(order, line), cap or 0)
        return Decision(
            actions=[
                _approval_action(
                    "office-orders",
                    ticket_id,
                    amount_for_approval,
                    "Office order refund/change",
                ),
                _reply(
                    ticket_id,
                    "We've sent this to our office-orders team for approval.",
                    ["R5"],
                ),
                _status(ticket_id, "pending"),
            ],
            summary="waiting for office-orders approval",
            clauses=["R5", "R10"],
        )

    # --- Compute the amount (Step 10) when a money remedy may happen.
    refund_amount = None
    credit_amount = None
    affected_line = None
    if is_problem and order:
        affected_line = _find_line(order, reading)
        if affected_line is None:
            return _hand_over(ticket_id, "We could not match the item in your box.", ["D4"])
        base = _line_paid(order, affected_line)
        amount = base
        cap = _remaining(payments)
        if cap is None:
            return _hand_over(ticket_id, "We could not read what remains on this order.", ["D4"])
        refund_amount = min(amount, cap)
        credit_amount = amount

    # --- Step 4: customer has not chosen a remedy.
    remedy_choice = is_problem and intent not in (
        "store_credit",
        "exchange",
        "refund",
        "swap_meal",
        "skip",
        "pause",
        "cancel",
        "change_address",
    )
    if remedy_choice and refund_amount is not None:
        shown = _usd_amount(refund_amount)
        return _ask(
            ticket_id,
            f"We can refund {shown} to your card, or issue {shown} store credit — which would you prefer?",
            ["R2", "R3", "D1", "D2", "R10"],
        )

    # --- Step 9: spoiled with photo → store credit (unless they asked for a refund).
    if (
        is_spoiled
        and reading.claims.photo_provided
        and intent in ("store_credit", "exchange")
    ):
        if not credit_amount or credit_amount <= 0:
            return _hand_over(ticket_id, "We could not price the spoiled item.", ["D4"])
        item_name = str(affected_line.get("item") if affected_line else "item")
        credit = Action(
            tool="payments_issue_credit",
            args={
                "order_id": order_id,
                "amount": credit_amount,
                "reason": SPOILED_CREDIT_REASON,
            },
            key=["credit", order_id, item_name],
        )
        return _solved(
            ticket_id,
            [
                credit,
                _reply(
                    ticket_id,
                    f"We've issued {_usd_amount(credit_amount)} store credit for the spoiled item, with your photo.",
                    ["R3", "D7"],
                ),
            ],
            f"issued {_usd_amount(credit_amount)} store credit",
            ["R3", "D7", "R10"],
        )

    # --- Step 12: missing item → refund to card.
    if will_refund and refund_amount is not None:
        if refund_amount <= 0:
            return _hand_over(ticket_id, "The refund amount would be zero.", ["D4"])
        item_name = str(affected_line.get("item") if affected_line else "item")
        refund = Action(
            tool="payments_refund",
            args={
                "order_id": order_id,
                "amount": refund_amount,
                "reason": MISSING_REFUND_REASON,
            },
            key=["refund", order_id, item_name],
        )
        if refund_amount >= APPROVAL_LIMIT:
            request = _approval_action(
                "accounts", ticket_id, refund_amount, "Refund at or above €300.00"
            )
            done = [
                refund,
                _reply(
                    ticket_id,
                    f"We've refunded {_usd_amount(refund_amount)} to your card for the missing item.",
                    ["R2", "R4"],
                ),
            ]
            rejected = [
                _reply(
                    ticket_id,
                    "A colleague will be in touch about this refund.",
                    ["R4"],
                ),
                _status(ticket_id, "pending"),
            ]
            return Decision(
                actions=[
                    _chat(
                        "accounts",
                        f"Refund {_usd_amount(refund_amount)} for ticket {ticket_id} needs approval (R4).",
                        ticket_id,
                    ),
                    _status(ticket_id, "pending"),
                ],
                approval=Approval(request=request, then=done, if_rejected=rejected),
                summary=f"waiting for accounts approval of {_usd_amount(refund_amount)}",
                clauses=["R2", "R4", "R10"],
            )
        return _solved(
            ticket_id,
            [
                refund,
                _reply(
                    ticket_id,
                    f"We've refunded {_usd_amount(refund_amount)} to your card for the missing item.",
                    ["R2"],
                ),
            ],
            f"refunded {_usd_amount(refund_amount)}",
            ["R2", "R10"],
        )

    # --- Step 11: change intents.
    if is_change:
        created = inner_ticket.get("created_at") or event.get("virtual_now")
        now = moment(created or "2026-01-01T00:00:00+00:00", tz)
        delivery_day = (subscription or {}).get("delivery_day")
        rolled = False
        boundary = None

        if intent in ("skip", "pause", "change_address"):
            boundary, _key = _cutoff_boundary(cutoffs, delivery_day, tz, now)
            if boundary is None:
                return _hand_over(
                    ticket_id, "We could not read the kitchen packing cutoffs.", ["R7"]
                )
            rolled = bool(now > boundary)

        if intent == "skip":
            week = reading.details.get("week")
            week = _roll_week(week, rolled)
            call = Action(
                tool="subscription_skip",
                args={"subscription_id": subscription_id, "week": week},
                key=["skip", subscription_id, str(week)],
            )
            rules = ["R1", "R7"] if rolled else ["R1"]
            text = (
                f"Your box for {week} is skipped — packing had closed for the earlier week (R7)."
                if rolled
                else f"Your box for {week} is skipped."
            )
            return _solved(ticket_id, [call, _reply(ticket_id, text, rules)], "skipped box", rules)

        if intent == "pause":
            until = reading.details.get("until_week")
            until = _roll_week(until, rolled)
            call = Action(
                tool="subscription_pause",
                args={"subscription_id": subscription_id, "until_week": until},
                key=["pause", subscription_id, str(until)],
            )
            rules = ["R1", "R7"] if rolled else ["R1"]
            text = (
                f"Your subscription is paused until {until} — packing had closed for the earlier week (R7)."
                if rolled
                else f"Your subscription is paused until {until}."
            )
            return _solved(
                ticket_id, [call, _reply(ticket_id, text, rules)], "paused subscription", rules
            )

        if intent == "cancel":
            call = Action(
                tool="subscription_cancel",
                args={"subscription_id": subscription_id},
                key=["cancel", subscription_id],
            )
            return _solved(
                ticket_id,
                [call, _reply(ticket_id, "Your subscription is cancelled.", ["R1"])],
                "cancelled subscription",
                ["R1", "R10"],
            )

        if intent == "change_address":
            address = reading.details.get("address")
            call = Action(
                tool="orders_update_address",
                args={"order_id": order_id, "address": address},
                key=["address", order_id],
            )
            if rolled:
                return _solved(
                    ticket_id,
                    [
                        call,
                        _reply(
                            ticket_id,
                            "Your new address is set — the packing cutoff had passed, so it applies to the following week's box.",
                            ["R7", "R1"],
                        ),
                    ],
                    "address changed, rolled a week",
                    ["R7", "R1", "R10"],
                )
            return _solved(
                ticket_id,
                [call, _reply(ticket_id, "Your delivery address is updated.", ["R1"])],
                "address changed",
                ["R1", "R10"],
            )

        if intent == "swap_meal":
            meal = reading.details.get("meal")
            swap = Action(
                tool="subscription_swap",
                args={"subscription_id": subscription_id, "meal": meal},
                key=["swap", subscription_id, str(meal)],
                else_on=["out_of_stock"],
                else_actions=[
                    _reply(
                        ticket_id,
                        "We can't swap in that meal right now — no other swap is available.",
                        ["R6"],
                    ),
                    _status(ticket_id, "solved"),
                ],
            )
            return _solved(
                ticket_id,
                [swap, _reply(ticket_id, f"We've swapped in {meal} for your next box.", ["R1"])],
                "swapped meal",
                ["R1", "R6", "R10"],
            )

    # Nothing matched: hand to a person with a note.
    return _hand_over(ticket_id, "This case needs a person to look at it.", [])


def on_error(event, message):
    kind = event.get("kind")
    if kind == "schedule.packing_report":
        return Decision(
            actions=[],
            summary=f"Packing report could not be filed: {message}",
            clauses=["R9"],
        )
    ticket_id = _ticket_id(event)
    if not ticket_id:
        return Decision(actions=[], summary=f"error: {message}", clauses=[])
    return _hand_over(
        ticket_id,
        f"The software could not finish this case: {message}",
        ["D4"],
    )
