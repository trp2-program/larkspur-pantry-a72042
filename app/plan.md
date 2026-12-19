ID Order

1. Merge duplicate complaints (R8)
   - Reads: `helpdesk_search(query=order_id)` → ticket ids; `helpdesk_get_ticket(ticket_id=…)` for each id (fields `ticket.order_id`, `ticket.created_at`, `ticket.customer`).
   - Condition: an earlier open ticket exists with the same `ticket.order_id` as this ticket and this ticket's `ticket.customer` also complained (reading claims a problem with the same box), and this ticket is not already merged (`merged_into == ""`).
   - Calls: `helpdesk_merge(ticket_id=this ticket, into_ticket_id=earlier ticket)`; then `helpdesk_set_status(ticket_id=this ticket, status="closed")`.
   - Recipient: the earlier ticket stays with the customer; the duplicate is closed with no further reply.
   - Final status: duplicate `closed`; work continues on the first ticket only.
   - Rule ids: R8.

2. Missing facts → ask the customer (no money, no labels)
   - Reads: `helpdesk_get_ticket` (fields `ticket.ticket_id`, `ticket.customer`, `ticket.order_id`); `reading.intent`, `reading.claims.spoiled`, `reading.claims.photo_provided`, `reading.details.get("week")`, `reading.details.get("until_week")`, `reading.details.get("address")`, `reading.details.get("meal")`; `orders_get(order_id)` for `lines` when a named item is needed.
   - Conditions (checked in order, each an ask):
     a. intent `skip` and `reading.details.get("week") is None` → ask for the week to skip.
     b. intent `pause` and `reading.details.get("until_week") is None` → ask until which week / for how long.
     c. intent `change_address` and `reading.details.get("address") is None` → ask for the new address.
     d. intent `swap_meal` and `reading.details.get("meal") is None` → ask which meal to swap in.
     e. `reading.claims.spoiled == True` and `reading.claims.photo_provided == False` → reply requesting a photo of the spoiled item, issue no money, no credit, no label.
   - Calls on ask: `helpdesk_reply(ticket_id, text=<short warm question, signed 'The Larkspur Pantry team'>)`; `helpdesk_set_status(ticket_id, status="pending")`.
   - Recipient: the ticket's customer (the writer).
   - Final status: `pending` until the customer supplies the fact; then re-enter at step 1 with the new reading.
   - Rule ids: R3 (for e), R10 (reply wording); steps 2a–2d are missing-fact handling.

3. Choice not yet made → offer options with the amount and wait (no money call, no label)
   - Reads: `reading.intent`, `reading.claims.spoiled`, `reading.claims.photo_provided`, `orders_get(order_id)` → `lines[].item`, `lines[].price`; `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`.
   - Condition: `reading.intent` is not `store_credit` and not `exchange` and not `replacement`, and the rules would allow a customer choice between credit and another remedy for this case.
   - Amount formula (only if a refund path applies): `refund_amount = item_price_paid` (from `orders_get` line price, whole cents), less nothing at this stage; fees/deductions/bonus/caps do not apply here.
   - Calls: `helpdesk_reply(ticket_id, text="Would you like store credit of €X.XX or …? Tell us and we'll do it at once." signed 'The Larkspur Pantry team')`; `helpdesk_set_status(ticket_id, status="pending")`.
   - Recipient: the ticket's customer.
   - Final status: `pending`; no `payments_*` call, no label.
   - Rule ids: R10; the choice rule as stated in the brief.

4. Reading intent is already a choice → act at once
   - Reads: `reading.intent`; subscription via `first_found(read, "orders_get_subscription", "subscription_id", find("subscription_id", ticket, order), <ticket.customer>, <order_id>)`; `orders_get(order_id)` for `lines[].allergens` and `lines[].item`; `orders_get_subscription` → `allergens`, `meals`.
   - Conditions and calls:
     a. intent `skip` with a `week` → `subscription_skip(subscription_id=found id, week=reading.details.get("week"))`.
     b. intent `pause` with an `until_week` → `subscription_pause(subscription_id, until_week=reading.details.get("until_week"))`.
     c. intent `cancel` → `subscription_cancel(subscription_id)`.
     d. intent `swap_meal` with a `meal`:
        - Read `orders_get_subscription` → subscription `allergens`; read `orders_get(order_id)` → target line's `allergens`.
        - Condition: the chosen meal's allergens intersect the declared allergens on the subscription. Call: `helpdesk_reply(ticket_id, "We can't swap in <meal> because it contains an allergen you've declared. …" signed 'The Larkspur Pantry team')`; `helpdesk_set_status(ticket_id, status="solved")`. Final status `solved`, refused. Rule R6.
        - Else: `subscription_swap(subscription_id, meal=reading.details.get("meal"))`.
     e. intent `change_address` with an `address` → see step 7 for cutoff and approvals; if it applies to this week, `orders_update_address(order_id, address=reading.details.get("address"))`.
   - Recipient: the ticket's customer gets a short confirming reply; the kitchen sees the change through the subscription/order.
   - Final status: `solved` after the call and reply.
   - Rule ids: R6, R7, R10.

5. Spoiled item with a photo → store credit at the meal's price
   - Reads: `reading.claims.spoiled == True`, `reading.claims.photo_provided == True`; `orders_get(order_id)` → `lines` (find the item by `reading.items`, matching part names first, then line names); line `price`; `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`; `ticket.customer` vs `order.customer`.
   - Amount: `credit_amount = line_price_paid` (whole cents, from `orders_get` line price; percentages and shares start from `paid`, never `list_price`), `credit_amount = min(credit_amount, remaining)` so the call cannot exceed the line's remaining (`exceeds_remaining`).
   - Condition (office first): `ticket.customer.startswith("office-")` → `teamchat_request_approval(channel="office-orders", subject=ticket_id, amount=credit_amount, reason="spoiled item store credit")` and stop; final status `pending`, no money call until the decision arrives. Rule R5.
   - Else if `credit_amount >= 30000` → `teamchat_request_approval(channel="accounts", subject=ticket_id, amount=credit_amount, reason="refund/credit >= €300.00")`, stop; final status `pending`. Rule R4.
   - Else call `payments_issue_credit(order_id, amount=credit_amount, reason="spoiled item")`.
   - Recipient of the credit: it is booked against the order; the reply goes to the ticket's customer (the writer), never to the order's buyer when they differ.
   - Reply: `helpdesk_reply(ticket_id, text="Sorry about that — we've added €X.XX store credit for the spoiled <item>." signed 'The Larkspur Pantry team')`, naming the rules that shaped it (R3, R5/R4 if they applied).
   - Final status: `solved`.
   - Rule ids: R3, R4, R5, R10.

6. Missing item → refund to the card at the meal's price
   - Reads: the claim of a missing item in the reading; `orders_get(order_id)` → lines (match by `reading.items`, part names first then line names), line `price`; `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`; `ticket.customer`, `order.customer`.
   - Amount: `refund_amount = line_price_paid`; then `refund_amount = min(refund_amount, remaining)` (guard against `exceeds_remaining`). No fee or deduction is applied beside a refund of the item's own price; a kit's paid amount is split by `share` over the parts' list prices, rounded half up to the cent with `share`, and the returned part's share is what is refunded.
   - Order of checks:
     1. `ticket.customer.startswith("office-")` → `teamchat_request_approval(channel="office-orders", subject=ticket_id, amount=refund_amount, reason="missing item refund")`; stop, status `pending`. Rule R5.
     2. `refund_amount >= 30000` → `teamchat_request_approval(channel="accounts", subject=ticket_id, amount=refund_amount, reason="refund >= €300.00")`; stop, status `pending`. Rule R4.
     3. Otherwise `payments_refund(order_id, amount=refund_amount, reason="missing item")`.
   - Shipping/fee is paid back only together with this refund of the item, never beside a replacement or exchange.
   - Reply: short, warm, signed, naming the rules (R2, plus R4/R5 if they applied).
   - Final status: `solved`.
   - Rule ids: R2, R4, R5, R10.

7. Address change → cutoff first, then office approval, then write
   - Reads: `kitchen_get_cutoffs()` → `cutoffs` and `tz`; `event`/`ticket.created_at` (shop local time); `reading.details.get("address")`; `ticket.customer`; `orders_get(order_id)` → `tz`, `delivered_at`.
   - Condition: compare the ticket's `created_at` with the cutoff for the subscription's delivery day (`orders_get_subscription` → `delivery_day` mapped through `cutoffs`: Tuesday→`sun 18:00`, Thursday→`tue 18:00`, Saturday→`sat 18:00` in `Europe/Dublin`). If `created_at` is after that cutoff, the change applies to the following week; otherwise to the current week. State the target week in the reply.
   - Then: `ticket.customer.startswith("office-")` → `teamchat_request_approval(channel="office-orders", subject=ticket_id, amount=0, reason="address change")`, status `pending`, stop (R5). Else `orders_update_address(order_id, address=reading.details.get("address"))`, reply naming R7 (and R5 if it applied), status `solved`.
   - Rule ids: R7, R5, R10.

8. General: weekly kitchen report (scheduled event, no ticket, no reading)
   - Reads: `event["virtual_now"]` → the Monday date; `kitchen_get_cutoffs()` for `tz` (`Europe/Dublin`); the week = previous week.
   - Condition: `event["kind"] == "schedule.packing_report"` and it is Monday 09:00 Irish time.
   - Call: `kitchen_file_packing_report(week=<previous week>, summary="skips, pauses and swaps per delivery day for last week")`.
   - Recipient: the kitchen; no customer reply, no status.
   - Final status: none (not a ticket).
   - Rule ids: R9.

9. General: reply wording for every customer-facing outcome
   - Reads: nothing new; uses the outcome of the step that produced it.
   - Condition: any `helpdesk_reply` call.
   - Call: text is short and warm and ends with the signature `The Larkspur Pantry team`, and names every rule that shaped the result (fee, kit share, approval limit, cutoff, allergen refusal, photo request) as applicable.
   - Rule ids: R10, plus whichever rules shaped the outcome.

10. General: delivery days (applies when choosing a week/day)
   - Reads: `orders_get_subscription` → `delivery_day`.
   - Condition: `delivery_day` must be one of Tuesday, Thursday, Saturday; otherwise reply asking which of the three days they want, status `pending`.
   - Rule ids: R1.

Worked examples

Example 1 — spoiled item with a photo, office customer
- Reading: `intent` is a complaint naming a spoiled item; `claims.spoiled = true`; `claims.photo_provided = true`; `ticket.customer = "office-17"`, `order_id = "H-410"`.
- Step 1: `helpdesk_search("H-410")` finds only this ticket → no merge.
- Step 2: all needed facts present → no ask.
- Step 3: intent is not a choice → skip.
- Step 5: `orders_get("H-410")` → line "Sourdough Kit", `price = 1200` cents; `payments_get("H-410")` → `remaining = 5000`. `credit_amount = 1200`, `min(1200, 5000) = 1200`. `ticket.customer` starts with `office-` → `teamchat_request_approval(channel="office-orders", subject="T-411", amount=1200, reason="spoiled item store credit")`, status `pending`, no money call yet (R5, R3).
- Later decision arrives: `payments_issue_credit(order_id="H-410", amount=1200, reason="spoiled item")`; `helpdesk_reply` naming R3 and R5; status `solved`.
- Rule ids: R3, R5, R10.

Example 2 — missing item refund over €300.00
- Reading: `intent` reports a problem; missing item claimed; `ticket.customer = "c-77"`, `order_id = "H-88"`.
- Step 1: no earlier ticket for `H-88` → no merge.
- Step 6: `orders_get("H-88")` → line "Family Roast Box" `price = 42000`; `payments_get("H-88")` → `paid = 42000`, `refunded = 0`, `credited = 0`, `remaining = 42000`. `refund_amount = 42000`, `min(42000, 42000) = 42000`. Not office. `42000 >= 30000` → `teamchat_request_approval(channel="accounts", subject="T-88", amount=42000, reason="refund >= €300.00")`, status `pending` (R4, R2).
- After approval: `payments_refund(order_id="H-88", amount=42000, reason="missing item")`; reply naming R2 and R4, signed; status `solved`.

Example 3 — spoiled item without a photo (no money)
- Reading: `claims.spoiled = true`, `claims.photo_provided = false`; `intent` is a complaint.
- Step 1: no merge needed.
- Step 2e: `helpdesk_reply(ticket_id, text="So sorry — could you send a photo of the spoiled item? We'll sort it as soon as we have it. The Larkspur Pantry team")`; `helpdesk_set_status(status="pending")`. No credit, no refund, no label (R3, R10).
- Final status: `pending`.
