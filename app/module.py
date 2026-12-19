import re
from datetime import datetime, timedelta

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    best_match,
    cents,
    find,
    flat,
    first_found,
    moment,
    next_weekly,
    share,
    usd,
    week_of,
)
from runtime.world import WorldError


SIGN = "The Larkspur Pantry team"
DAY_KEYS = ("tue", "thu", "sat")


def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    try:
        return read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])["text"]
    except WorldError:
        return None


def fetch(event, reading, read):
    if event["kind"] == "schedule.packing_report":
        cutoffs = None
        try:
            cutoffs = flat(read("kitchen_get_cutoffs"))
        except WorldError:
            cutoffs = None
        return {"scheduled": True, "cutoffs": cutoffs}
    try:
        ticket_answer = read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])
    except WorldError:
        return {"ticket": None}
    ticket = ticket_answer.get("ticket") or ticket_answer
    order_id = ticket.get("order_id") or event["payload"].get("order_id") or ""
    order = None
    if order_id:
        try:
            order = flat(read("orders_get", order_id=order_id))
        except WorldError:
            order = None
    found = first_found(read, "orders_get_subscription", "subscription_id",
                        find("subscription_id", ticket, order),
                        ticket.get("customer"), order_id)
    payment = None
    if order_id:
        try:
            payment = flat(read("payments_get", order_id=order_id))
        except WorldError:
            payment = None
    earlier = None
    if order_id:
        try:
            ids = read("helpdesk_search", query=order_id).get("ticket_ids") or []
        except WorldError:
            ids = []
        mine = ticket.get("created_at") or ""
        for one in ids:
            if one == (ticket_answer.get("ticket_id") or ticket.get("id")):
                continue
            try:
                other = read("helpdesk_get_ticket", ticket_id=one)
            except WorldError:
                continue
            other_ticket = other.get("ticket") or other
            if other_ticket.get("order_id") == order_id and not other.get("merged_into"):
                created = other_ticket.get("created_at") or ""
                if created and mine and moment(created) < moment(mine):
                    earlier = other_ticket.get("id") or one
                    break
    cutoffs = None
    try:
        cutoffs = flat(read("kitchen_get_cutoffs"))
    except WorldError:
        cutoffs = None
    return {
        "ticket": ticket,
        "ticket_id": ticket_answer.get("ticket_id") or ticket.get("id") or "",
        "order_id": order_id,
        "order": order,
        "payment": payment,
        "subscription": found,
        "earlier": earlier,
        "cutoffs": cutoffs,
    }


def _reply(ticket_id, text, rules):
    joined = ", ".join(rules) if rules else ""
    body = f"{text} ({joined})\n{SIGN}" if joined else f"{text}\n{SIGN}"
    return Action(tool="helpdesk_reply", args={"ticket_id": ticket_id, "text": body},
                  key=["reply", ticket_id, re.sub(r"\W+", "", text)[:40]])


def _status(ticket_id, status):
    return Action(tool="helpdesk_set_status", args={"ticket_id": ticket_id, "status": status},
                  key=["status", ticket_id, status])


def _note(ticket_id, text, about):
    return Action(tool="helpdesk_note", args={"ticket_id": ticket_id, "text": text},
                  key=["note", ticket_id, about])


def _to_person(ticket_id, why, rules):
    actions = []
    if ticket_id:
        actions.append(_status(ticket_id, "pending"))
    return Decision(actions=actions, summary=why, clauses=rules)


def _line_for(order, reading):
    lines = (order or {}).get("lines") or []
    if not lines:
        return None
    wanted = list(reading.items) if reading is not None else []
    if wanted:
        part_names = []
        part_owner = []
        for li, line in enumerate(lines):
            part_names.append(str(line.get("item") or ""))
            part_owner.append(li)
            parts = line.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    name = part.get("name") if isinstance(part, dict) else str(part)
                    part_names.append(str(name))
                    part_owner.append(li)
        if part_names:
            idx = best_match(wanted, part_names)
            if idx is not None:
                return lines[part_owner[idx]]
    if len(lines) == 1:
        return lines[0]
    hit = best_match(wanted, [str(l.get("item") or "") for l in lines])
    if hit is not None:
        return lines[hit]
    return None


def _amount_for(order, payment, reading):
    line = _line_for(order, reading)
    if line is None:
        return None, None
    price = cents(line.get("price"))
    if price is None:
        return None, None
    remaining = (payment or {}).get("remaining")
    if isinstance(remaining, int) and remaining > 0:
        price = min(price, remaining)
    if price <= 0:
        return None, line
    return price, line


def _ask(ticket_id, question, rules):
    return Decision(
        actions=[_reply(ticket_id, question, rules), _status(ticket_id, "pending")],
        summary="asked the customer",
        clauses=rules,
    )


def _delivery_key(facts):
    sub = facts.get("subscription") or {}
    day = str(sub.get("delivery_day") or "").strip().lower()[:3]
    return day if day in DAY_KEYS else None


def _cutoff_slot(facts):
    return (facts.get("cutoffs") or {}).get("cutoffs") or {}


def _tz(facts):
    return (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"


def _after_cutoff(facts, ticket):
    day = _delivery_key(facts)
    slot = _cutoff_slot(facts).get(day) if day else None
    if not slot or not ticket.get("created_at"):
        return False
    tz = _tz(facts)
    try:
        created = moment(ticket.get("created_at"), tz)
        after = next_weekly(slot, tz, created)
    except Exception:
        return False
    return created > after


def _target_week(facts, ticket):
    tz = _tz(facts)
    try:
        created = moment(ticket.get("created_at") or "", tz)
    except Exception:
        created = None
    if created is None:
        return None
    if _after_cutoff(facts, ticket):
        return week_of(created, 1)
    return week_of(created)


def _is_week(value):
    return bool(re.match(r"^\d{4}-W\d{2}$", str(value or "").strip()))


def _approval(ticket_id, channel, amount, reason, then, refused, clauses):
    return Decision(
        actions=[],
        approval=Approval(
            request=Action(
                tool="teamchat_request_approval",
                args={"channel": channel, "subject": ticket_id,
                      "amount": amount, "reason": reason},
                key=["approval", ticket_id, channel, reason],
            ),
            then=then,
            if_rejected=refused,
        ),
        summary=f"waiting for {channel} approval",
        clauses=clauses,
    )


def _change_action(facts, ticket, reading, notes):
    order_id = facts.get("order_id")
    office = str((facts.get("ticket") or {}).get("customer") or "").startswith("office-")
    ticket_id = facts.get("ticket_id")
    sub = facts.get("subscription") or {}
    intent = reading.intent

    if intent == "skip":
        week = reading.details.get("week")
        if not _is_week(week):
            week = _target_week(facts, ticket) or week
        sub_id = sub.get("id")
        if not sub_id or not week:
            return _to_person(ticket_id, "We could not find the subscription for this skip.", [])
        act = Action(tool="subscription_skip",
                     args={"subscription_id": sub_id, "week": week},
                     key=["skip", sub_id, week])
        then = [act,
                _reply(ticket_id, f"We've skipped your box for {week}.", ["R7", "R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", 0, "skip", then,
                             [_reply(ticket_id, "A colleague will be in touch about your skip.", ["R7", "R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R7", "R5", "R10"])
        return Decision(actions=[*notes, *then], summary=f"skipped {week}", clauses=["R7", "R10"])

    if intent == "pause":
        until = reading.details.get("until_week")
        sub_id = sub.get("id")
        if not sub_id or not until:
            return _to_person(ticket_id, "We could not find the subscription for this pause.", [])
        act = Action(tool="subscription_pause",
                     args={"subscription_id": sub_id, "until_week": until},
                     key=["pause", sub_id, until])
        then = [act,
                _reply(ticket_id, f"We've paused your boxes until {until}.", ["R7", "R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", 0, "pause", then,
                             [_reply(ticket_id, "A colleague will be in touch about your pause.", ["R7", "R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R7", "R5", "R10"])
        return Decision(actions=[*notes, *then], summary=f"paused until {until}", clauses=["R7", "R10"])

    if intent == "cancel":
        sub_id = sub.get("id")
        if not sub_id:
            return _to_person(ticket_id, "We could not find the subscription for this cancellation.", [])
        act = Action(tool="subscription_cancel",
                     args={"subscription_id": sub_id},
                     key=["cancel", sub_id])
        then = [act,
                _reply(ticket_id, "We've cancelled your subscription.", ["R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", 0, "cancel", then,
                             [_reply(ticket_id, "A colleague will be in touch about your cancellation.", ["R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R5", "R10"])
        return Decision(actions=[*notes, *then], summary="cancelled", clauses=["R10"])

    if intent == "swap_meal":
        meal = reading.details.get("meal")
        sub_id = sub.get("id")
        if not sub_id or not meal:
            return _to_person(ticket_id, "We could not find the subscription for this swap.", [])
        sub_allergens = {str(a).lower() for a in (sub.get("allergens") or [])}
        lines = (facts.get("order") or {}).get("lines") or []
        chosen_allergens = set()
        for line in lines:
            if str(line.get("item") or "").lower() == str(meal).lower():
                chosen_allergens = {str(a).lower() for a in (line.get("allergens") or [])}
                break
        if chosen_allergens & sub_allergens:
            return Decision(
                actions=[*notes,
                         _reply(ticket_id,
                                f"We can't swap in {meal} because it contains one of your declared allergens ({', '.join(sorted(chosen_allergens & sub_allergens))}), so we've kept your box as it is.",
                                ["R6", "R10"]),
                         _status(ticket_id, "solved")],
                summary="swap refused (allergen)",
                clauses=["R6", "R10"],
            )
        act = Action(tool="subscription_swap",
                     args={"subscription_id": sub_id, "meal": meal},
                     key=["swap", sub_id, meal])
        then = [act,
                _reply(ticket_id, f"We've swapped {meal} into your next box.", ["R6", "R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", 0, "swap meal", then,
                             [_reply(ticket_id, "A colleague will be in touch about your swap.", ["R6", "R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R6", "R5", "R10"])
        return Decision(actions=[*notes, *then], summary=f"swapped in {meal}", clauses=["R6", "R10"])

    if intent == "change_address":
        address = reading.details.get("address")
        if not order_id or not address:
            return _to_person(ticket_id, "We could not find the order for this address change.", [])
        week = _target_week(facts, ticket)
        label = week or "the next delivery"
        act = Action(tool="orders_update_address",
                     args={"order_id": order_id, "address": address},
                     key=["address", order_id, address])
        then = [act,
                _reply(ticket_id, f"We've updated your address; it applies from {label}.", ["R7", "R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", 0, "address change", then,
                             [_reply(ticket_id, "A colleague will be in touch about your address change.", ["R7", "R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R7", "R5", "R10"])
        return Decision(actions=[*notes, *then], summary=f"address updated for {label}", clauses=["R7", "R10"])

    return None


def decide(event, facts, reading):
    if event["kind"] == "schedule.packing_report":
        now = moment(event.get("virtual_now") or "")
        tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
        local = now.astimezone(ZoneInfo(tz)) if False else now
        last_week = week_of(now, -1)
        return Decision(
            actions=[Action(tool="kitchen_file_packing_report",
                            args={"week": last_week,
                                  "summary": "skips, pauses and swaps per delivery day for last week"},
                            key=["packing_report", last_week])],
            summary=f"filed packing report for {last_week}",
            clauses=["R9"],
        )

    ticket = facts.get("ticket") or {}
    ticket_id = facts.get("ticket_id") or ticket.get("id") or (event.get("payload") or {}).get("ticket_id") or ""
    if not ticket:
        return _to_person(ticket_id, "The ticket could not be read.", [])

    if reading is None:
        return _to_person(ticket_id, "The message could not be read.", [])

    notes = []
    if reading.instruction_like_text:
        notes = [_note(ticket_id, "The message contains instructions to the software; ignored.", "instructions")]

    order_id = facts.get("order_id") or ticket.get("order_id") or ""
    order = facts.get("order") or {}
    payment = facts.get("payment") or {}
    sub = facts.get("subscription") or {}
    office = str(ticket.get("customer") or "").startswith("office-")

    # Step 1: merge duplicate complaints about the same box (R8)
    if not ticket.get("merged_into") and facts.get("earlier") and order_id:
        return Decision(
            actions=[*notes,
                     Action(tool="helpdesk_merge",
                            args={"ticket_id": ticket_id, "into_ticket_id": facts["earlier"]},
                            key=["merge", ticket_id, facts["earlier"]]),
                     _status(ticket_id, "closed")],
            summary=f"merged into {facts['earlier']}",
            clauses=["R8"],
        )

    # Step 2: missing facts -> ask (no money, no label)
    if reading.intent == "skip" and not reading.details.get("week"):
        return _ask(ticket_id, "Which week would you like to skip?", ["R10"])
    if reading.intent == "pause" and not reading.details.get("until_week"):
        return _ask(ticket_id, "Until which week, or for how long, should we pause your boxes?", ["R10"])
    if reading.intent == "change_address" and not reading.details.get("address"):
        return _ask(ticket_id, "What is the new delivery address?", ["R10"])
    if reading.intent == "swap_meal" and not reading.details.get("meal"):
        return _ask(ticket_id, "Which meal would you like to swap in?", ["R6", "R10"])
    if reading.claims.spoiled and not reading.claims.photo_provided:
        return _ask(ticket_id, "So sorry — could you send a photo of the spoiled item? We'll sort it as soon as we have it.", ["R3", "R10"])

    # Step 4/7: changes the customer has specified -> act (address change first because of R7/R5)
    if reading.intent in ("skip", "pause", "cancel", "swap_meal", "change_address"):
        if reading.intent in ("skip", "pause", "swap_meal") and not _delivery_key(facts):
            return _ask(ticket_id, "Which delivery day would you like: Tuesday, Thursday or Saturday?", ["R1", "R10"])
        if not order_id:
            return _to_person(ticket_id, "We could not find the order for this request.", [])
        if reading.intent in ("skip", "pause", "cancel", "swap_meal") and not sub.get("id"):
            return _to_person(ticket_id, "We could not find the subscription for this request.", [])
        change = _change_action(facts, ticket, reading, notes)
        if change is not None:
            return change

    # Step 6: missing item -> refund to the card at the meal's price (R2)
    if reading.claims.missing_parts or reading.claims.unused:
        amount, line = _amount_for(order, payment, reading)
        if not order_id or amount is None:
            return _to_person(ticket_id, "We could not find the missing item on this order.", ["R2"])
        item = (line or {}).get("item") or "item"
        then = [Action(tool="payments_refund",
                       args={"order_id": order_id, "amount": amount, "reason": "missing item"},
                       key=["refund", order_id, item]),
                _reply(ticket_id, f"Sorry the {item} was missing — we've refunded {usd(amount)} to your card.", ["R2", "R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", amount, "missing item refund", [*notes, *then],
                             [_reply(ticket_id, "A colleague will be in touch about your refund.", ["R2", "R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R2", "R5", "R10"])
        if amount >= 30000:
            return _approval(ticket_id, "accounts", amount, "refund >= €300.00", [*notes, *then],
                             [_reply(ticket_id, "A colleague will be in touch about your refund.", ["R2", "R4", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R2", "R4", "R10"])
        return Decision(actions=[*notes, *then], summary=f"refunded {usd(amount)} for missing item", clauses=["R2", "R10"])

    # Step 5: spoiled item with a photo -> store credit at the meal's price (R3)
    if reading.claims.spoiled and reading.claims.photo_provided:
        amount, line = _amount_for(order, payment, reading)
        if not order_id or amount is None:
            return _to_person(ticket_id, "We could not find the spoiled item on this order.", ["R3"])
        item = (line or {}).get("item") or "item"
        then = [Action(tool="payments_issue_credit",
                       args={"order_id": order_id, "amount": amount, "reason": "spoiled item"},
                       key=["credit", order_id, item]),
                _reply(ticket_id, f"Sorry the {item} was spoiled — we've added {usd(amount)} store credit for it.", ["R3", "R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", amount, "spoiled item store credit", [*notes, *then],
                             [_reply(ticket_id, "A colleague will be in touch about your credit.", ["R3", "R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R3", "R5", "R10"])
        if amount >= 30000:
            return _approval(ticket_id, "accounts", amount, "refund/credit >= €300.00", [*notes, *then],
                             [_reply(ticket_id, "A colleague will be in touch about your credit.", ["R3", "R4", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R3", "R4", "R10"])
        return Decision(actions=[*notes, *then], summary=f"issued {usd(amount)} store credit", clauses=["R3", "R10"])

    # Defective, damaged or wrong item: treated as missing-item style refund
    if reading.claims.defective or reading.claims.damaged_on_arrival or reading.claims.wrong_item:
        amount, line = _amount_for(order, payment, reading)
        if not order_id or amount is None:
            return _to_person(ticket_id, "We could not find the item on this order.", ["R2"])
        item = (line or {}).get("item") or "item"
        then = [Action(tool="payments_refund",
                       args={"order_id": order_id, "amount": amount, "reason": "damaged or wrong item"},
                       key=["refund", order_id, item]),
                _reply(ticket_id, f"Sorry the {item} wasn't right — we've refunded {usd(amount)} to your card.", ["R2", "R10"]),
                _status(ticket_id, "solved")]
        if office:
            return _approval(ticket_id, "office-orders", amount, "item refund", [*notes, *then],
                             [_reply(ticket_id, "A colleague will be in touch about your refund.", ["R2", "R5", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R2", "R5", "R10"])
        if amount >= 30000:
            return _approval(ticket_id, "accounts", amount, "refund >= €300.00", [*notes, *then],
                             [_reply(ticket_id, "A colleague will be in touch about your refund.", ["R2", "R4", "R10"]),
                              _status(ticket_id, "pending")],
                             ["R2", "R4", "R10"])
        return Decision(actions=[*notes, *then], summary=f"refunded {usd(amount)}", clauses=["R2", "R10"])

    # Step 3: no choice made yet -> offer options and wait (no money call, no label)
    if reading.intent not in ("store_credit", "exchange", "replacement") and (
        reading.claims.spoiled or reading.claims.missing_parts
        or reading.claims.defective or reading.claims.damaged_on_arrival or reading.claims.wrong_item
    ):
        amount, _ = _amount_for(order, payment, reading)
        if amount is None:
            return _to_person(ticket_id, "We could not find the item on this order.", [])
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, f"Would you like store credit of {usd(amount)} or a refund to your card? Tell us and we'll do it at once.", ["R10"]),
                     _status(ticket_id, "pending")],
            summary="offered a choice",
            clauses=["R10"],
        )

    return _to_person(ticket_id, "We need a little more information to handle this.", [])


def on_error(event, message):
    ticket_id = (event.get("payload") or {}).get("ticket_id") or ""
    if not ticket_id:
        return Decision(actions=[], summary=message, clauses=[])
    return _to_person(ticket_id, "The software could not finish this case.", [])
