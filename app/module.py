import re

from datetime import timedelta

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    best_match,
    cents,
    find,
    first_found,
    flat,
    moment,
    next_weekly,
    percent,
    share,
    week_of,
)
from runtime.world import WorldError

OFFICE = "office-"
MISSING_APPROVAL_ABOVE = 2000
HIGH_APPROVAL = 30000
MISSING_PARTS_PCT = 10
TZ = "Europe/Dublin"
CUTOFFS = {"tue": "sun 18:00", "thu": "tue 12:00", "sat": "thu 18:00"}


# ---------------------------------------------------------------- helpers

def _signed(text):
    return f"{text} The Larkspur Pantry team"


def _short(text):
    return re.sub(r"\W+", "_", text.lower())[:60]


def _reply(ticket_id, text):
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": _signed(text)},
        key=["reply", ticket_id, _short(text)],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _post(channel, text, about):
    return Action(
        tool="teamchat_post", args={"channel": channel, "text": text}, key=["post", channel, about]
    )


def _approval(channel, ticket_id, amount, reason):
    return Action(
        tool="teamchat_request_approval",
        args={"channel": channel, "subject": ticket_id, "amount": amount, "reason": reason},
        key=["approval", channel, ticket_id],
    )


def _usd(cents_value):
    return f"€{cents_value / 100:,.2f}"


# ---------------------------------------------------------------- customer_text

def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    try:
        answer = read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])
    except WorldError:
        return None
    if isinstance(answer, dict):
        if answer.get("text"):
            return answer["text"]
        ticket = answer.get("ticket")
        if isinstance(ticket, dict) and ticket.get("text"):
            return ticket["text"]
    return None


# ---------------------------------------------------------------- fetch

def fetch(event, reading, read):
    cutoffs, tz = dict(CUTOFFS), TZ
    try:
        answer = flat(read("kitchen_get_cutoffs"))
        cutoffs = answer.get("cutoffs") or cutoffs
        tz = answer.get("tz") or tz
    except WorldError:
        pass

    if event["kind"] == "schedule.packing_report":
        return {"scheduled": True, "cutoffs": cutoffs, "tz": tz}

    payload = event.get("payload") or {}
    ticket_id = payload.get("ticket_id", "")

    ticket = None
    try:
        ticket = flat(read("helpdesk_get_ticket", ticket_id=ticket_id))
    except WorldError:
        ticket = None

    order_id = payload.get("order_id") or ""
    customer = ""
    if isinstance(ticket, dict):
        t = ticket.get("ticket") if isinstance(ticket.get("ticket"), dict) else ticket
        if isinstance(t, dict):
            order_id = order_id or t.get("order_id") or ""
            customer = t.get("customer") or ""

    order = None
    if order_id:
        try:
            order = flat(read("orders_get", order_id=order_id))
        except WorldError:
            order = None

    payments = None
    if order_id:
        try:
            payments = flat(read("payments_get", order_id=order_id))
        except WorldError:
            payments = None

    if customer:
        try:
            read("orders_search", customer=customer)
        except WorldError:
            pass

    subscription = None
    sub_id = find("subscription_id", ticket or {}, order or {})
    if customer or order_id:
        try:
            found = first_found(
                read, "orders_get_subscription", "subscription_id",
                sub_id, customer, order_id,
            )
        except WorldError:
            found = None
        if found is not None:
            sub_id = found.get("subscription_id") or sub_id
            try:
                subscription = flat(read("orders_get_subscription", subscription_id=sub_id))
            except WorldError:
                subscription = None

    duplicates = []
    query = order_id or customer
    if query:
        try:
            ids = list((read("helpdesk_search", query=query) or {}).get("ticket_ids") or [])
        except WorldError:
            ids = []
        for tid in ids:
            if not tid or tid == ticket_id:
                continue
            try:
                other = flat(read("helpdesk_get_ticket", ticket_id=tid))
            except WorldError:
                continue
            if not isinstance(other, dict):
                continue
            ot = other.get("ticket") if isinstance(other.get("ticket"), dict) else other
            if not isinstance(ot, dict):
                continue
            duplicates.append({
                "ticket_id": tid,
                "status": ot.get("status") or "",
                "order_id": ot.get("order_id") or "",
                "customer": ot.get("customer") or "",
                "text": other.get("text") or ot.get("text") or "",
                "merged_into": other.get("merged_into") or "",
                "created_at": ot.get("created_at") or "",
            })

    return {
        "ticket": ticket,
        "order": order,
        "payments": payments,
        "subscription": subscription,
        "subscription_id": sub_id,
        "cutoffs": cutoffs,
        "tz": tz,
        "duplicates": duplicates,
        "order_id": order_id,
        "customer": customer,
        "ticket_id": ticket_id,
    }


# ---------------------------------------------------------------- fact access

def _ticket_parts(facts):
    ticket = facts.get("ticket") or {}
    t = ticket.get("ticket") if isinstance(ticket.get("ticket"), dict) else ticket
    return (t if isinstance(t, dict) else {}), ticket


def _order_parts(facts):
    order = facts.get("order") or {}
    o = order.get("order") if isinstance(order.get("order"), dict) else order
    return o if isinstance(o, dict) else {}


def _sub_parts(facts):
    sub = facts.get("subscription") or {}
    s = sub.get("subscription") if isinstance(sub.get("subscription"), dict) else sub
    return s if isinstance(s, dict) else {}


def _line_for(items, order):
    lines = order.get("lines") or []
    if not lines:
        return None, None
    names = [str(l.get("item") or "") for l in lines]
    idx = best_match(items or [], names)
    if idx is None:
        return None, None
    return lines[idx], lines[idx].get("item")


def _paid_price(line, order, items):
    if not line:
        return None
    price = cents(line.get("price"))
    if price is None:
        return None
    qty = line.get("qty") or 1
    try:
        qty = max(int(qty), 1)
    except (TypeError, ValueError):
        qty = 1
    total = price * qty
    kind = str(line.get("kind") or "").lower()
    if "kit" in kind:
        parts = [p for p in (order.get("lines") or []) if p is not line]
        part_prices = [cents(p.get("price")) or 0 for p in parts]
        if parts and sum(part_prices) > 0:
            name = str(line.get("item") or "").lower()
            pick = 0
            for i, p in enumerate(parts):
                if str(p.get("item") or "").lower() in name:
                    pick = i
                    break
            return share(total, part_prices[pick], sum(part_prices))
    return total


def _last_cutoff(slot, tz, submitted, upcoming):
    """Most recent weekly cutoff at or before `submitted`."""
    if upcoming <= submitted:
        return upcoming
    candidate = upcoming - timedelta(days=7)
    guard = 0
    while candidate > submitted and guard < 60:
        candidate = candidate - timedelta(days=7)
        guard += 1
    anchor = next_weekly(slot, tz, moment((candidate - timedelta(days=7)).isoformat(), tz))
    while anchor <= submitted:
        nxt = anchor + timedelta(days=7)
        if nxt > submitted:
            return anchor
        anchor = nxt
    return candidate


def _target_week(facts, submitted_at):
    """R7: after the delivery day's cutoff -> the following week."""
    sub = _sub_parts(facts)
    cutoffs = facts.get("cutoffs") or CUTOFFS
    tz = facts.get("tz") or TZ
    day = str(sub.get("delivery_day") or "").strip().lower()[:3]
    slot = cutoffs.get(day) or CUTOFFS.get(day, "sun 18:00")
    submitted = moment(submitted_at, tz) if submitted_at else moment("2000-01-01T00:00:00", tz)
    upcoming = next_weekly(slot, tz, submitted)
    last_cutoff = _last_cutoff(slot, tz, submitted, upcoming)
    after = submitted > last_cutoff
    return week_of(submitted, later=1) if after else week_of(submitted)


# ---------------------------------------------------------------- merge (R8)

def _merge_check(facts, reading, ticket_id, order_id):
    if not (reading.claims.spoiled or reading.claims.missing_parts
            or reading.claims.damaged_on_arrival or reading.claims.wrong_item
            or reading.items):
        return None
    for dup in facts.get("duplicates") or []:
        tid = dup.get("ticket_id")
        if not tid or tid == ticket_id or dup.get("merged_into"):
            continue
        same_box = order_id and (dup.get("order_id") == order_id or order_id in (dup.get("text") or ""))
        text = (dup.get("text") or "").lower()
        complained = any(w in text for w in ("spoiled", "missing", "broken", "damaged", "wrong", "bad", "mould", "mold"))
        if dup.get("status") in ("open", "pending", "solved") and same_box and complained:
            return Action(tool="helpdesk_merge",
                          args={"ticket_id": ticket_id, "into_ticket_id": tid},
                          key=["merge", ticket_id, tid])
    return None


# ---------------------------------------------------------------- missing facts

def _missing_fact(reading):
    intent = reading.intent or "other"
    if intent == "skip" and not reading.details.get("week"):
        return "Which week would you like us to skip? (R7)", "R7"
    if intent == "pause" and not reading.details.get("until_week"):
        return "Which week should the pause run until? (R7)", "R7"
    if intent == "change_address" and not reading.details.get("address"):
        return "What's the new delivery address? (R7)", "R7"
    if intent == "swap_meal" and not reading.details.get("meal"):
        return "Which meal would you like to swap in? (R6)", "R6"
    if reading.claims.spoiled and "photo_provided" not in reading.claims.model_fields_set:
        return "Could you send a photo of the spoiled item? (R3)", "R3"
    return None


# ---------------------------------------------------------------- allergen gate (R6)

def _allergen_hits(meal, sub, order):
    declared = {str(a).lower() for a in (sub.get("allergens") or [])}
    if not declared:
        return []
    m = str(meal or "").lower()
    pool = []
    for line in order.get("lines") or []:
        if str(line.get("item") or "").lower() == m:
            pool += list(line.get("allergens") or [])
    hits = {str(a).lower() for a in pool} & declared
    for a in declared:
        if re.search(rf"\b{re.escape(a)}\b", m):
            hits.add(a)
    return sorted(hits)


def _safe_alternative(sub, meal, order, declared_set):
    for cand in sub.get("meals") or []:
        if str(cand).lower() == str(meal or "").lower():
            continue
        if not _allergen_hits(cand, sub, order):
            return cand
    for line in order.get("lines") or []:
        name = str(line.get("item") or "")
        if not name or name.lower() == str(meal or "").lower():
            continue
        if not ({str(a).lower() for a in (line.get("allergens") or [])} & declared_set):
            return name
    return None


# ---------------------------------------------------------------- money paths

def _office(facts, tkt):
    return (facts.get("customer") or tkt.get("customer") or "").startswith(OFFICE)


def _refund_action(order_id, amount, name):
    return Action(
        tool="payments_refund",
        args={"order_id": order_id, "amount": amount, "reason": f"R2 missing item {name or 'item'}"},
        key=["refund", order_id, name or "item"],
    )


def _credit_action(order_id, amount, name):
    return Action(
        tool="payments_issue_credit",
        args={"order_id": order_id, "amount": amount, "reason": "R3 spoiled item with photo"},
        key=["credit", order_id, name or "item"],
    )


def _missing_refund(ticket_id, order_id, reading, order, payments, notes, bonus=0):
    line, name = _line_for(reading.items, order)
    price = _paid_price(line, order, reading.items)
    remaining = payments.get("remaining")
    if price is None or remaining is None:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "Thanks for letting us know — a colleague will look at this refund for you (R2)."),
                     _status(ticket_id, "pending")],
            summary="amount unknown; waiting", clauses=["R2", "R10"],
        )
    base = min(price, int(remaining))
    refund = base + bonus
    if refund <= 0:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "There's nothing left to refund on this order — a colleague will follow up (R2)."),
                     _status(ticket_id, "pending")],
            summary="nothing to refund", clauses=["R2", "R10"],
        )
    text = f"So sorry the {name or 'item'} was missing — we've refunded {_usd(refund)} to your card (R2)."
    if bonus:
        text += f" That's {_usd(base)} plus a {_usd(bonus)} bonus (R2)."
    done = [
        _refund_action(order_id, refund, name),
        _reply(ticket_id, text),
        _status(ticket_id, "solved"),
    ]
    rules = ["R2", "R10"]
    if refund >= HIGH_APPROVAL:
        return _accounts_approval(ticket_id, order_id, refund, notes, done, ["R2", "R4", "R10"])
    if refund > MISSING_APPROVAL_ABOVE:
        return _accounts_approval(ticket_id, order_id, refund, notes, done, ["R2", "R4", "R10"])
    return Decision(actions=[*notes, *done], summary=f"refunded {_usd(refund)}", clauses=rules)


def _spoiled_refund(ticket_id, order_id, reading, order, payments, notes):
    """R2 (new): spoiled items with a photo go back to the original payment method."""
    line, name = _line_for(reading.items, order)
    price = _paid_price(line, order, reading.items)
    remaining = payments.get("remaining")
    if price is None or remaining is None:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "Thanks for the photo — a colleague will review this refund for you (R2)."),
                     _status(ticket_id, "pending")],
            summary="amount unknown; waiting", clauses=["R2", "R10"],
        )
    gross = price
    deduction = percent(gross, MISSING_PARTS_PCT) if reading.claims.missing_parts else 0
    refund = min(gross - deduction, int(remaining))
    if refund <= 0:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "There's nothing left to refund on this order — a colleague will follow up (R2)."),
                     _status(ticket_id, "pending")],
            summary="nothing to refund", clauses=["R2", "R10"],
        )
    text = f"Thanks for the photo — the {name or 'item'} was spoiled, so we've refunded {_usd(refund)} to your card (R2)."
    if deduction:
        text += f" That's {_usd(gross)} less a {_usd(deduction)} part deduction."
    done = [
        _refund_action(order_id, refund, name),
        _reply(ticket_id, text),
        _status(ticket_id, "solved"),
    ]
    if refund >= HIGH_APPROVAL:
        return _accounts_approval(ticket_id, order_id, refund, notes, done, ["R2", "R4", "R10"])
    if refund > MISSING_APPROVAL_ABOVE:
        return _accounts_approval(ticket_id, order_id, refund, notes, done, ["R2", "R4", "R10"])
    return Decision(actions=[*notes, *done], summary=f"refunded {_usd(refund)}", clauses=["R2", "R10"])


def _spoiled_credit(ticket_id, order_id, reading, order, payments, notes):
    line, name = _line_for(reading.items, order)
    price = _paid_price(line, order, reading.items)
    remaining = payments.get("remaining")
    if price is None or remaining is None:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "A colleague will review this store credit for you (R3)."),
                     _status(ticket_id, "pending")],
            summary="amount unknown; waiting", clauses=["R3", "R10"],
        )
    gross = price
    deduction = percent(gross, MISSING_PARTS_PCT) if reading.claims.missing_parts else 0
    credit = min(gross - deduction, int(remaining))
    if credit <= 0:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "There's nothing left to credit on this order — a colleague will follow up (R3)."),
                     _status(ticket_id, "pending")],
            summary="nothing to credit", clauses=["R3", "R10"],
        )
    text = f"Thanks for the photo — the {name or 'item'} was spoiled, so we've added {_usd(credit)} in store credit (R3)."
    if deduction:
        text += f" That's {_usd(gross)} less a {_usd(deduction)} part deduction."
    done = [
        _credit_action(order_id, credit, name),
        _reply(ticket_id, text),
        _status(ticket_id, "solved"),
    ]
    if credit >= HIGH_APPROVAL:
        return _accounts_approval(ticket_id, order_id, credit, notes, done, ["R3", "R4", "R10"])
    if credit > MISSING_APPROVAL_ABOVE:
        return _accounts_approval(ticket_id, order_id, credit, notes, done, ["R3", "R4", "R10"])
    return Decision(actions=[*notes, *done], summary=f"store credit {_usd(credit)}", clauses=["R3", "R10"])


def _accounts_approval(ticket_id, order_id, amount, notes, done, clauses):
    request = _approval("accounts", ticket_id, amount, f"R4 amount above the limit on {order_id}")
    refused = [
        _reply(ticket_id, "A colleague will be in touch about this shortly (R4)."),
        _status(ticket_id, "pending"),
    ]
    return Decision(
        actions=[*notes, _post("accounts", f"Approval requested for {_usd(amount)} on {order_id} (R4).", "approval")],
        approval=Approval(request=request, then=done, if_rejected=refused),
        summary="waiting for #accounts approval",
        clauses=clauses,
    )


def _office_gate(ticket_id, order_id, intent, notes):
    what = intent if intent in ("skip", "pause", "cancel", "change_address", "swap_meal") else "refund"
    return Decision(
        actions=[*notes,
                 _approval("office-orders", ticket_id, 0, f"R5 office order {what} on {order_id}"),
                 _reply(ticket_id, "Thanks — we've sent this to our office-orders team for approval and will be in touch (R5)."),
                 _status(ticket_id, "pending")],
        summary="waiting for #office-orders approval",
        clauses=["R5", "R10"],
    )


# ---------------------------------------------------------------- change paths

def _as_week(value, created_at):
    if not value:
        return week_of(moment(created_at or "2026-01-05T09:00:00"))
    text = str(value).strip()
    m = re.match(r"^(\d{4})-W(\d{1,2})$", text, re.I)
    if m:
        return f"{m.group(1)}-W{int(m.group(2)):02d}"
    base = moment(created_at or "2026-01-05T09:00:00")
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return week_of(moment(text + "T09:00:00"))
    if re.search(r"next\s+week", text, re.I):
        return week_of(base, later=1)
    m = re.search(r"(\d+)\s*weeks?", text, re.I)
    if m:
        return week_of(base, later=int(m.group(1)))
    words = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
    m = re.search(r"for\s+([a-z]+)\s*weeks?", text, re.I)
    if m:
        return week_of(base, later=words.get(m.group(1).lower(), 1))
    return week_of(base, later=1)


def _change(ticket_id, order_id, reading, sub, facts, notes, target, intent, created_at):
    sub_id = facts.get("subscription_id")
    if intent in ("skip", "pause", "cancel") and not sub_id:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "A colleague will take care of this for you — one moment."),
                     _status(ticket_id, "pending")],
            summary="no subscription found", clauses=["R10"],
        )
    if intent == "skip":
        week = target or week_of(moment(created_at or "2026-01-05T09:00:00"))
        return Decision(
            actions=[*notes,
                     Action(tool="subscription_skip",
                            args={"subscription_id": sub_id, "week": week},
                            key=["skip", sub_id, week]),
                     _reply(ticket_id, f"We'll skip your box for the week of {week} (R7, R1)."),
                     _status(ticket_id, "solved")],
            summary=f"skipped {week}", clauses=["R7", "R1", "R10"],
        )
    if intent == "pause":
        until = _as_week(reading.details.get("until_week") or target, created_at)
        return Decision(
            actions=[*notes,
                     Action(tool="subscription_pause",
                            args={"subscription_id": sub_id, "until_week": until},
                            key=["pause", sub_id, until]),
                     _reply(ticket_id, f"Your box is paused until the week of {until} (R7, R1)."),
                     _status(ticket_id, "solved")],
            summary=f"paused until {until}", clauses=["R7", "R1", "R10"],
        )
    if intent == "cancel":
        return Decision(
            actions=[*notes,
                     Action(tool="subscription_cancel",
                            args={"subscription_id": sub_id},
                            key=["cancel", sub_id]),
                     _reply(ticket_id, "Your subscription is cancelled — we're sorry to see you go (R10)."),
                     _status(ticket_id, "solved")],
            summary="cancelled", clauses=["R10"],
        )
    if intent == "change_address":
        address = reading.details.get("address")
        when = f" from {target}" if target else ""
        return Decision(
            actions=[*notes,
                     Action(tool="orders_update_address",
                            args={"order_id": order_id, "address": address},
                            key=["address", order_id]),
                     _reply(ticket_id, f"We've updated your address — it applies{when} (R7, R1)."),
                     _status(ticket_id, "solved")],
            summary="address changed", clauses=["R7", "R1", "R10"],
        )
    return Decision(
        actions=[*notes,
                 _reply(ticket_id, "A colleague will take care of this for you — one moment."),
                 _status(ticket_id, "pending")],
        summary="unhandled intent", clauses=["R10"],
    )


def _swap(ticket_id, reading, sub, order, facts, notes, target):
    meal = reading.details.get("meal")
    declared = _allergen_hits(meal, sub, order)
    if declared:
        alternative = _safe_alternative(sub, meal, order, set(declared))
        if alternative:
            meal = alternative
        else:
            return Decision(
                actions=[*notes,
                         _reply(ticket_id, f"We can't swap in that meal — it contains a declared allergen ({', '.join(declared)}) (R6)."),
                         _status(ticket_id, "solved")],
                summary="swap refused: allergen", clauses=["R6", "R10"],
            )
    sub_id = facts.get("subscription_id")
    if not sub_id:
        return Decision(
            actions=[*notes,
                     _reply(ticket_id, "A colleague will sort this swap for you — one moment (R6)."),
                     _status(ticket_id, "pending")],
            summary="no subscription id", clauses=["R6", "R10"],
        )
    args = {"subscription_id": sub_id, "meal": meal}
    key = ["swap", sub_id, meal]
    if target:
        key.append(target)
    return Decision(
        actions=[*notes,
                 Action(tool="subscription_swap", args=args, key=key),
                 _reply(ticket_id, f"Done — we've swapped in {meal} for your box (R6, R7; delivery day per R1)."),
                 _status(ticket_id, "solved")],
        summary=f"swapped in {meal}", clauses=["R6", "R7", "R1", "R10"],
    )


# ---------------------------------------------------------------- decisions

def _packing_report(event, facts):
    tz = facts.get("tz") or TZ
    now = moment(event.get("virtual_now") or "2026-01-05T09:00:00+00:00", tz)
    last = week_of(now, later=-1)
    summary = (f"Packing report for {last}: skips, pauses and swaps per delivery day "
               f"(Tuesday, Thursday, Saturday — R1).")
    return Decision(
        actions=[Action(tool="kitchen_file_packing_report",
                        args={"week": last, "summary": summary},
                        key=["packing_report", last])],
        summary=f"filed packing report {last}",
        clauses=["R9", "R1"],
    )


def _remedy(ticket_id, order_id, reading, order, payments, notes, spoils_in_first, merge_action):
    """The one remedy for this box, run once, on the ticket the case is acted on (R8: act once)."""
    acts = [*notes]
    if merge_action is not None:
        acts.append(merge_action)

    spoiled = bool(reading.claims.spoiled)
    photo = bool(reading.claims.photo_provided)

    if spoiled and not photo:
        return Decision(
            actions=[*acts,
                     _reply(ticket_id, "Could you send a photo of the spoiled item? We can't issue any money without one (R3)."),
                     _status(ticket_id, "pending")],
            summary="asked for a photo", clauses=["R3", "R10"],
        )
    if spoiled and photo:
        result = _spoiled_refund(ticket_id, order_id, reading, order, payments, acts)
        return result

    if bool(reading.claims.damaged_on_arrival or reading.claims.wrong_item
            or reading.claims.missing_parts) or reading.items:
        result = _missing_refund(ticket_id, order_id, reading, order, payments, acts)
        return result

    return Decision(
        actions=[*acts,
                 _reply(ticket_id, "Thanks for writing — could you tell us a little more about what you need?"),
                 _status(ticket_id, "pending")],
        summary="asked for more detail", clauses=["R10"],
    )


def decide(event, facts, reading):
    if event["kind"] == "schedule.packing_report":
        return _packing_report(event, facts)

    tkt, _ = _ticket_parts(facts)
    order = _order_parts(facts)
    sub = _sub_parts(facts)
    ticket_id = tkt.get("id") or facts.get("ticket_id") or ""
    order_id = facts.get("order_id") or tkt.get("order_id") or ""
    customer = tkt.get("customer") or facts.get("customer") or ""
    created_at = tkt.get("created_at") or ""
    payments = facts.get("payments") or {}

    if reading is None:
        return Decision(
            actions=[_status(ticket_id, "pending")],
            summary="Message could not be read; waiting.",
            clauses=[],
        )

    notes = []
    if reading.instruction_like_text:
        notes = [_post("accounts", f"Ticket {ticket_id}: message held instructions to the software; ignored.",
                       f"{ticket_id}_instructions")]

    intent = reading.intent or "other"
    spoiled = bool(reading.claims.spoiled)
    has_items = bool(reading.items)
    faulty = bool(reading.claims.damaged_on_arrival or reading.claims.wrong_item
                  or reading.claims.missing_parts)
    change_path = intent in ("skip", "pause", "cancel", "change_address", "swap_meal")
    spoils_in_first = spoiled or faulty or has_items

    # R8: a second complaint about the same box is merged into the first and acted ONCE —
    # the complaint on this ticket is the one remedy, whether or not it is the second report.
    merge_action = _merge_check(facts, reading, ticket_id, order_id) if spoils_in_first else None

    missing = _missing_fact(reading)
    if missing:
        question, rule = missing
        acts = list(notes)
        if merge_action is not None:
            acts.append(merge_action)
        return Decision(
            actions=[*acts, _reply(ticket_id, question), _status(ticket_id, "pending")],
            summary="asked for a missing detail", clauses=[rule, "R10"],
        )

    # Step 2.1: R5 gate before any refund or change
    if customer.startswith(OFFICE) and (faulty or spoiled or change_path):
        if merge_action is not None:
            notes = [*notes, merge_action]
        return _office_gate(ticket_id, order_id, intent, notes)

    # Spoiled or faulty complaints run through the one remedy path (photo gate inside), merge first.
    if spoils_in_first:
        return _remedy(ticket_id, order_id, reading, order, payments, notes,
                       spoils_in_first, merge_action)

    needs_week = intent in ("skip", "pause", "swap_meal", "change_address")
    target = _target_week(facts, created_at) if needs_week else None

    if intent == "swap_meal":
        if merge_action is not None:
            notes = [*notes, merge_action]
        return _swap(ticket_id, reading, sub, order, facts, notes, target)

    if change_path:
        if merge_action is not None:
            notes = [*notes, merge_action]
        return _change(ticket_id, order_id, reading, sub, facts, notes, target, intent, created_at)

    return Decision(
        actions=[*notes,
                 _reply(ticket_id, "Thanks for writing — could you tell us a little more about what you need?"),
                 _status(ticket_id, "pending")],
        summary="asked for more detail", clauses=["R10"],
    )


def on_error(event, message):
    if event.get("kind") == "schedule.packing_report":
        return Decision(actions=[], summary=f"Could not file the packing report: {message}", clauses=["R9"])
    ticket_id = (event.get("payload") or {}).get("ticket_id", "")
    return Decision(
        actions=[
            _reply(ticket_id, "Thanks for your patience — a colleague will pick this up shortly."),
            _status(ticket_id, "pending"),
        ],
        summary=f"Handed to a person: {message}",
        clauses=[],
    )
