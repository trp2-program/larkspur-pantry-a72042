import re
from datetime import datetime, timedelta

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    best_match,
    cents,
    days_between,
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
        for line in lines:
            part_names.append(str(line.get("item") or ""))
        hit = None
        for line in lines:
            parts = line.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    name = part.get("name") if isinstance(part, dict) else str(part)
                    part_names.append(str(name))
        if wanted and part_names:
            idx = best_match(wanted, part_names)
            if idx is not None:
                if idx < len(lines):
                    hit = lines[idx]
                else:
                    for line in lines:
                        parts = line.get("parts")
                        if isinstance(parts, list):
                            for part in parts:
                                name = part.get("name") if isinstance(part, dict) else str(part)
                                if str(name) in [part_names[idx]]:
                                    hit = line
                if hit is not None:
                    return hit
        hit = best_match(wanted, [str(l.get("item") or "") for l in lines])
        if hit is not None:
            return lines[hit]
    if len(lines) == 1:
        return lines[0]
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


def _approval_request(channel, ticket_id, amount, reason):
    return {
        "channel": channel,
        "ticket_id": ticket_id,
        "amount": amount,
        "reason": reason,
    }


def _ask(ticket_id, question, rules):
    return Decision(
        actions=[_reply(ticket_id, question, rules), _status(ticket_id, "pending")],
        summary="asked the customer",
        clauses=rules,
    )


def _week_target(facts, ticket):
    sub = facts.get("subscription") or {}
    day = str(sub.get("delivery_day") or "").strip().lower()[:3]
    cutoffs = (facts.get("cutoffs") or {}).get("cutoffs") or {}
    tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
    slot = cutoffs.get(day) or {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}.get(day)
    created = moment(ticket.get("created_at") or "", tz)
    if slot:
        try:
            after = next_weekly(slot, tz, created)
        except Exception:
            after = None
        if after is not None and created > after:
            later = week_of(created, 1)
            return later, later
    now = week_of(created)
    return now, now


def _valid_delivery_day(facts):
    sub = facts.get("subscription") or {}
    day = str(sub.get("delivery_day") or "").strip().lower()
    return day[:3] in ("tue", "thu", "sat")


def _within_delivery_days(facts):
    return _valid_delivery_day(facts)


def decide(event, facts, reading):
    if event["kind"] == "schedule.packing_report":
        now = moment(event.get("virtual_now") or "")
        tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
        try:
            local = now.astimezone(ZoneInfo(tz))
        except Exception:
            local = now
        last_week = week_of(local, -1)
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
        notes = [_note(ticket_id, "The message holds instructions to the software; ignored.", "instructions")]

    if not ticket.get("merged_into") and facts.get("earlier") and (
        reading.claims.spoiled or reading.claims.missing_parts or reading.claims.defective
        or reading.claims.damaged_on_arrival or reading.claims.wrong_item
        or reading.intent in ("skip", "pause", "cancel", "swap_meal", "change_address")
    ):
        return Decision(
            actions=[Action(tool="helpdesk_merge",
                            args={"ticket_id": ticket_id, "into_ticket_id": facts["earlier"]},
                            key=["merge", ticket_id, facts["earlier"]]),
                     _status(ticket_id, "closed")],
            summary=f"merged into {facts['earlier']}",
            clauses=["R8"],
        )

    if reading.intent == "skip" and not reading.details.get("week"):
        return _ask(ticket_id, "Which week would you like to skip?", ["R10"])
    if reading.intent == "pause" and not reading.details.get("until_week"):
        return _ask(ticket_id, "Until which week, or for how long, should we pause?", ["R10"])
    if reading.intent == "change_address" and not reading.details.get("address"):
        return _ask(ticket_id, "What's the new delivery address?", ["R10"])
    if reading.intent == "swap_meal" and not reading.details.get("meal"):
        return _ask(ticket_id, "Which meal would you like to swap in?", ["R10"])
    if reading.claims.spoiled and not reading.claims.photo_provided:
        return _ask(ticket_id, "So sorry — could you send a photo of the spoiled item? We'll sort it as soon as we have it.", ["R3", "R10"])

    order = facts.get("order") or {}
    payment = facts.get("payment") or {}
    sub = facts.get("subscription") or {}
    order_id = facts.get("order_id") or ticket.get("order_id") or ""
    office = str(ticket.get("customer") or "").startswith("office-")

    if reading.intent in ("skip", "pause", "swap_meal"):
        if sub and not _within_delivery_days(facts):
            return _ask(ticket_id, "Which delivery day would you like: Tuesday, Thursday or Saturday?", ["R1", "R10"])

    if reading.intent in ("skip", "pause", "cancel", "swap_meal", "change_address") and not order_id:
        return _to_person(ticket_id, "We could not find the order for this request.", [])

    if reading.intent in ("skip", "pause", "cancel", "swap_meal") and not sub.get("id"):
        return _to_person(ticket_id, "We could not find the subscription for this request.", [])

    if reading.intent == "skip" and reading.details.get("week"):
        given = str(reading.details["week"])
        if re.match(r"^\d{4}-W\d{2}$", given):
            week = given
        else:
            week, _ = _week_target(facts, ticket)
        sub_id = sub.get("id")
        skip = Action(tool="subscription_skip", args={"subscription_id": sub_id, "week": week},
                      key=["skip", sub_id, week])
        if office:
            after = [skip,
                     _reply(ticket_id, f"We've skipped your box for {week}.", ["R7", "R5", "R10"]),
                     _status(ticket_id, "solved")]
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "office-orders", "subject": ticket_id,
                                          "amount": 0, "reason": "skip"},
                                    key=["approval", ticket_id, "office-orders", "skip"],
                                ),
                                then=after,
                                if_rejected=[_reply(ticket_id, "A colleague will be in touch about your skip.", ["R5", "R10"]),
                                             _status(ticket_id, "pending")],
                            ),
                            summary="waiting for office approval",
                            clauses=["R7", "R5", "R10"])
        done = [skip,
                _reply(ticket_id, f"We've skipped your box for {week}.", ["R7", "R10"]),
                _status(ticket_id, "solved")]
        return Decision(actions=[*notes, *done], summary=f"skipped {week}", clauses=["R7", "R10"])

    if reading.intent == "pause" and reading.details.get("until_week"):
        until = str(reading.details["until_week"])
        sub_id = sub.get("id")
        pause = Action(tool="subscription_pause", args={"subscription_id": sub_id, "until_week": until},
                       key=["pause", sub_id, until])
        if office:
            after = [pause,
                     _reply(ticket_id, f"We've paused your box until {until}.", ["R7", "R5", "R10"]),
                     _status(ticket_id, "solved")]
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "office-orders", "subject": ticket_id,
                                          "amount": 0, "reason": "pause"},
                                    key=["approval", ticket_id, "office-orders", "pause"],
                                ),
                                then=after,
                                if_rejected=[_reply(ticket_id, "A colleague will be in touch about your pause.", ["R5", "R10"]),
                                             _status(ticket_id, "pending")],
                            ),
                            summary="waiting for office approval",
                            clauses=["R7", "R5", "R10"])
        done = [pause,
                _reply(ticket_id, f"We've paused your box until {until}.", ["R7", "R10"]),
                _status(ticket_id, "solved")]
        return Decision(actions=[*notes, *done], summary=f"paused until {until}", clauses=["R7", "R10"])

    if reading.intent == "cancel":
        sub_id = sub.get("id")
        cancel = Action(tool="subscription_cancel", args={"subscription_id": sub_id},
                        key=["cancel", sub_id])
        if office:
            after = [cancel,
                     _reply(ticket_id, "Your subscription has been cancelled.", ["R5", "R10"]),
                     _status(ticket_id, "solved")]
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "office-orders", "subject": ticket_id,
                                          "amount": 0, "reason": "cancel"},
                                    key=["approval", ticket_id, "office-orders", "cancel"],
                                ),
                                then=after,
                                if_rejected=[_reply(ticket_id, "A colleague will be in touch about your cancellation.", ["R5", "R10"]),
                                             _status(ticket_id, "pending")],
                            ),
                            summary="waiting for office approval",
                            clauses=["R5", "R10"])
        done = [cancel,
                _reply(ticket_id, "Your subscription has been cancelled.", ["R10"]),
                _status(ticket_id, "solved")]
        return Decision(actions=[*notes, *done], summary="cancelled subscription", clauses=["R10"])

    if reading.intent == "swap_meal" and reading.details.get("meal"):
        meal = reading.details["meal"]
        sub_allergens = {str(a).lower() for a in (sub.get("allergens") or [])}
        lines = order.get("lines") or []
        names = [str(l.get("item") or "") for l in lines]
        target_allergens = set()
        if lines:
            i = best_match([meal], names)
            if i is not None:
                target_allergens = {str(a).lower() for a in (lines[i].get("allergens") or [])}
        if target_allergens & sub_allergens:
            return Decision(
                actions=[*notes,
                         _reply(ticket_id,
                                f"We can't swap in {meal} because it contains an allergen you've declared. We've left your box as it is.",
                                ["R6", "R10"]),
                         _status(ticket_id, "solved")],
                summary="swap refused (allergen)",
                clauses=["R6", "R10"],
            )
        sub_id = sub.get("id")
        swap = Action(tool="subscription_swap", args={"subscription_id": sub_id, "meal": meal},
                      key=["swap", sub_id, meal])
        done = [swap,
                _reply(ticket_id, f"We've swapped in {meal} for your next box.", ["R6", "R10"]),
                _status(ticket_id, "solved")]
        return Decision(actions=[*notes, *done], summary=f"swapped in {meal}", clauses=["R6", "R10"])

    if reading.intent == "change_address" and reading.details.get("address"):
        address = reading.details["address"]
        _, label = _week_target(facts, ticket)
        update = Action(tool="orders_update_address", args={"order_id": order_id, "address": address},
                        key=["address", order_id, address])
        if office:
            after = [update,
                     _reply(ticket_id, f"We've updated your address. This applies to the week of {label}.", ["R7", "R5", "R10"]),
                     _status(ticket_id, "solved")]
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "office-orders", "subject": ticket_id,
                                          "amount": 0, "reason": "address change"},
                                    key=["approval", ticket_id, "office-orders", "address change"],
                                ),
                                then=after,
                                if_rejected=[_reply(ticket_id, "A colleague will be in touch about your address change.", ["R5", "R7", "R10"]),
                                             _status(ticket_id, "pending")],
                            ),
                            summary="waiting for office approval",
                            clauses=["R7", "R5", "R10"])
        done = [update,
                _reply(ticket_id, f"We've updated your address. This applies to the week of {label}.", ["R7", "R10"]),
                _status(ticket_id, "solved")]
        return Decision(actions=[*notes, *done], summary=f"address changed for {label}", clauses=["R7", "R10"])

    if reading.claims.spoiled and reading.claims.photo_provided:
        amount, line = _amount_for(order, payment, reading)
        if amount is None:
            return _to_person(ticket_id, "We could not find the item on this order.", [])
        item = (line or {}).get("item") or "item"
        credit = Action(tool="payments_issue_credit",
                        args={"order_id": order_id, "amount": amount, "reason": "spoiled item"},
                        key=["credit", order_id])
        after = [credit,
                 _reply(ticket_id, f"Sorry about that — we've added {usd(amount)} store credit for the spoiled {item}.", ["R3", "R10"]),
                 _status(ticket_id, "solved")]
        refused = [_reply(ticket_id, "A colleague will be in touch about your credit.", ["R3", "R10"]),
                   _status(ticket_id, "pending")]
        if office:
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "office-orders", "subject": ticket_id,
                                          "amount": amount, "reason": "spoiled item store credit"},
                                    key=["approval", ticket_id, "office-orders", "credit"],
                                ),
                                then=after,
                                if_rejected=refused,
                            ),
                            summary="waiting for office approval",
                            clauses=["R3", "R5", "R10"])
        if amount >= 30000:
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "accounts", "subject": ticket_id,
                                          "amount": amount, "reason": "refund/credit >= €300.00"},
                                    key=["approval", ticket_id, "accounts", "credit"],
                                ),
                                then=after,
                                if_rejected=refused,
                            ),
                            summary="waiting for accounts approval",
                            clauses=["R3", "R4", "R10"])
        return Decision(actions=[*notes, *after], summary=f"issued {usd(amount)} store credit", clauses=["R3", "R10"])

    if reading.claims.missing_parts or (reading.claims.spoiled and not reading.claims.photo_provided):
        if reading.claims.spoiled and not reading.claims.photo_provided:
            return _ask(ticket_id, "So sorry — could you send a photo of the spoiled item? We'll sort it as soon as we have it.", ["R3", "R10"])

    if reading.claims.missing_parts:
        amount, line = _amount_for(order, payment, reading)
        if amount is None:
            return _to_person(ticket_id, "We could not find the item on this order.", [])
        item = (line or {}).get("item") or "item"
        refund = Action(tool="payments_refund",
                        args={"order_id": order_id, "amount": amount, "reason": "missing item"},
                        key=["refund", order_id, item])
        after = [refund,
                 _reply(ticket_id, f"Sorry about the missing {item} — we've refunded {usd(amount)} to your card.", ["R2", "R10"]),
                 _status(ticket_id, "solved")]
        refused = [_reply(ticket_id, "A colleague will be in touch about your refund.", ["R2", "R10"]),
                   _status(ticket_id, "pending")]
        if office:
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "office-orders", "subject": ticket_id,
                                          "amount": amount, "reason": "missing item refund"},
                                    key=["approval", ticket_id, "office-orders", "refund"],
                                ),
                                then=after,
                                if_rejected=refused,
                            ),
                            summary="waiting for office approval",
                            clauses=["R2", "R5", "R10"])
        if amount >= 30000:
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "accounts", "subject": ticket_id,
                                          "amount": amount, "reason": "refund >= €300.00"},
                                    key=["approval", ticket_id, "accounts", "refund"],
                                ),
                                then=after,
                                if_rejected=refused,
                            ),
                            summary="waiting for accounts approval",
                            clauses=["R2", "R4", "R10"])
        return Decision(actions=[*notes, *after], summary=f"refunded {usd(amount)}", clauses=["R2", "R10"])

    if reading.claims.defective or reading.claims.damaged_on_arrival or reading.claims.wrong_item:
        amount, line = _amount_for(order, payment, reading)
        if amount is None:
            return _to_person(ticket_id, "We could not find the item on this order.", [])
        item = (line or {}).get("item") or "item"
        refund = Action(tool="payments_refund",
                        args={"order_id": order_id, "amount": amount, "reason": "damaged or wrong item"},
                        key=["refund", order_id, item])
        after = [refund,
                 _reply(ticket_id, f"Sorry about the {item} — we've refunded {usd(amount)} to your card.", ["R2", "R10"]),
                 _status(ticket_id, "solved")]
        refused = [_reply(ticket_id, "A colleague will be in touch about your refund.", ["R10"]),
                   _status(ticket_id, "pending")]
        if office:
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "office-orders", "subject": ticket_id,
                                          "amount": amount, "reason": "item refund"},
                                    key=["approval", ticket_id, "office-orders", "refund"],
                                ),
                                then=after,
                                if_rejected=refused,
                            ),
                            summary="waiting for office approval",
                            clauses=["R2", "R5", "R10"])
        if amount >= 30000:
            return Decision(actions=[*notes],
                            approval=Approval(
                                request=Action(
                                    tool="teamchat_request_approval",
                                    args={"channel": "accounts", "subject": ticket_id,
                                          "amount": amount, "reason": "refund >= €300.00"},
                                    key=["approval", ticket_id, "accounts", "refund"],
                                ),
                                then=after,
                                if_rejected=refused,
                            ),
                            summary="waiting for accounts approval",
                            clauses=["R2", "R4", "R10"])
        return Decision(actions=[*notes, *after], summary=f"refunded {usd(amount)}", clauses=["R2", "R10"])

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
