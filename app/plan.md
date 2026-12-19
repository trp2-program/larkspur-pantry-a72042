# Larkspur Pantry — Box Desk Procedure

## Step 0 — Not a customer ticket: weekly packing report (R9)

1. **Trigger**: `event["kind"] == "schedule.packing_report"`. No ticket, no reading.
2. **Facts read**: `event["virtual_now"]` (the current day), `kitchen_get_cutoffs()` → cutoffs `{tue, thu, sat}`, `tz`.
3. **Condition**: always true on this event (it fires only Monday 09:00 Irish time per R9).
4. **Compute** last week's week string from `virtual_now` in `tz` (Europe/Dublin).
5. **Call**: `kitchen_file_packing_report(week=<last_week>, summary="Packing report for <last_week>: skips, pauses and swaps per delivery day (Tuesday, Thursday, Saturday).")`.
6. **Final status**: no ticket status; report filed. Reply signing (R10) does not apply.
7. **Rule ids**: R9, R1 (delivery days Tue/Thu/Sat), R7.

---

## Step 1 — Duplicate complaint merge (R8)

1. **Trigger**: incoming `event["kind"] == "ticket.created"` with `ticket_id`, `order_id`.
2. **Facts read**: `helpdesk_get_ticket(ticket_id)` → `ticket.customer`, `ticket.order_id`, `ticket.text`, `ticket.created_at`; `helpdesk_search(order_id)` → existing ticket ids for the same order; also `helpdesk_search(customer_id)` if `order_id` is empty.
3. **Condition**: a second complaint exists about the **same box** (same `order_id`): there is an earlier open ticket with the same `order_id` and the reading carries a claim (`reading.claims.spoiled` true) or a missing/spoiled complaint, and this is the second such ticket for that order.
4. **Call**: `helpdesk_merge(ticket_id=<new>, into_ticket_id=<first_ticket>)`.
5. **Recipient**: no customer reply for the merged duplicate; no money call on the duplicate. Continue processing only on the **first** ticket.
6. **Final status**: duplicate → `closed` (via merge); first ticket continues through Steps 2+.
7. **Rule ids**: R8.

---

## Step 2 — Missing facts: ask the customer, no remedy (R3, generic)

1. **Trigger**: the case reached the rules (named item + problem, or "can it go back"), but a fact the rules need is absent.
2. **Facts read**: `reading.claims.spoiled`, `reading.claims.photo_provided`, `reading.details.get("week")`, `reading.details.get("until_week")`, `reading.details.get("address")`, `reading.details.get("meal")`, `reading.intent`.
3. **Condition** (any one true):
   - `reading.claims.spoiled == true` **and** `reading.claims.photo_provided == false` → no photo.
   - `reading.intent == "skip"` **and** `reading.details.get("week") is None`.
   - `reading.intent == "pause"` **and** `reading.details.get("until_week") is None`.
   - `reading.intent == "change_address"` **and** `reading.details.get("address") is None`.
   - `reading.intent == "swap_meal"` **and** `reading.details.get("meal") is None`.
4. **Calls**: `helpdesk_reply(ticket_id, "Thanks for writing — could you send [the missing fact]? No credit or refund is issued until we have it.")`; `helpdesk_set_status(ticket_id, "pending")`.
5. **Recipient**: the ticket's customer (`ticket.customer`), through `helpdesk_reply` only.
6. **No money call, no label.** Nothing is disbursed or credited.
7. **Final status**: `pending`.
8. **Rule ids**: R3 (spoiled without photo → request photo, issue no money); R7, R6 (facts needed for week/meal); general missing-facts clause.

> `reading.intent` is a hint only — it is never by itself a reason to hand a case to a person. A message that names something bought and reports a problem, or asks whether it can go back, still goes through these rules.

---

## Step 3 — Person handover (only if a client rule lists it, or facts missing)

1. **Facts read**: `helpdesk_get_ticket(ticket_id)`, `policy_list()` / `policy_read(page_id)` if a policy page is needed, `reading.*`.
2. **Condition**: **no client rule (R1–R10) lists this case for a person, and no facts are missing** → do **not** hand over. Otherwise (a listed case, or a required fact the reading does not hold and the customer cannot supply) post to the team chat:
   - `teamchat_post("support", text=...)` if a support channel is named by a rule — **R4 names `#accounts`, R5 names `#office-orders`; no other channel is named, so no other channel may be posted to.**
3. **Final status**: `open` (held for a person) or continue to Step 4.
4. **Rule ids**: R4, R5 (named channels only); general handover clause.

---

## Step 4 — Exception A: office order approval (R5) — beats all general rules

1. **Facts read**: `ticket.customer` (from `helpdesk_get_ticket`), `reading.intent`, `reading.claims.*`, `reading.details.*`, `orders_get(order_id)` → `order.customer`, `order.lines[]` (`item`, `price`, `allergens`), `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`, `orders_get_subscription(subscription_id)` → `allergens`, `meals`, `delivery_day`.
2. **Condition**: `ticket.customer.startswith("office-")` **and** the action is **any refund or any change** (skip, pause, cancel, address change, swap — a "change" per R5; a spoil/missing remedy that pays money is a refund).
3. **Order of operations**: this approval comes **before** any other approval (R4) and before any money call.
4. **Call**: `teamchat_request_approval(channel="office-orders", subject=<ticket_id>, amount=<cents>, reason="Office order refund/change per R5")`. Wait for the delivered decision.
   - **If not approved**: no refund, no credit, no subscription change. `helpdesk_reply(..., "We've asked our office orders team to approve this change; we'll come back to you shortly.")`; `helpdesk_set_status(ticket_id, "pending")`. **Final status `pending`.**
   - **If approved**: continue to Step 5 with the approval already in hand.
5. **Rule ids**: R5.

---

## Step 5 — Exception B: approval threshold on refunds (R4)

1. **Facts read**: the refund amount computed in Steps 6–7 (fees, deductions, bonuses already applied — the amount to disburse), `ticket.customer`.
2. **Condition**: `refund_amount_cents >= 30000` (€300.00 = 30000 cents).
3. **Call**: `teamchat_request_approval(channel="accounts", subject=<ticket_id>, amount=<refund_amount_cents>, reason="Refund at or above €300.00 per R4")`. Wait for the decision **before** `payments_refund`.
   - **Not approved**: no funds disbursed. Reply, status `pending`.
   - **Approved**: proceed to disburse.
4. **Rule ids**: R4.

> Approval scope: a bonus/fee/limit given for one situation applies only in that situation — a late-return bonus never touches a return inside the normal window.

---

## Step 6 — Pick the remedy from the facts (general rules)

For each claim, in this order:

### 6a. Spoiled item (R3)
- **Facts**: `reading.claims.spoiled`, `reading.claims.photo_provided`, `orders_get(order_id).lines[]` → the spoiled line's `item` and `price` (cents), `payments_get(order_id)`.
- **Condition `photo_provided == true`** → store credit for the meal price.
  - `amount_cents = percent(paid_for_that_line, 100)` — i.e. **100% of what was paid for that line**, `paid` never `list_price`. Deductions applied per 6c/6d below; fees count for store credit just as for a refund.
  - Call: `payments_issue_credit(order_id, amount_cents, reason="Spoiled item store credit (R3)")`.
- **Condition `photo_provided == false`** → Step 2 (request photo, no money).
- **Final status**: `solved` after the credit; `pending` after the photo request.
- **Rule ids**: R3.

### 6b. Missing item (R2)
- **Facts**: `orders_get(order_id).lines[]` → the missing line's `item`, `price`; `reading.claims.*` (a claim of "missing" in the reading counts on its own even if no parts are listed).
- **Condition**: the customer reports an item missing.
- **Amount**: `refund_cents = percent(paid_for_that_line, 100)` — the **meal's price as paid**, split from `paid` using the kit's parts' `list_price` shares only to apportion what was paid. Rounded **half up** to the cent via `share`/`percent`.
- **Deductions** (if the reading claims missing parts): `refund_cents = refund_cents - deduction_cents` where each deduction is `share(paid_for_that_line, missing_part_list_price, kit_total_list_price)`, rounded half up.
- **Refund method**: card (`payments_refund`) — **always** for missing items, never store credit.
- Shipping/fee paid back **only together with a refund of the item**, never beside a replacement or exchange.
- **Call**: `payments_refund(order_id, refund_cents, reason="Missing item refund (R2)")` → then Step 5 if `refund_cents >= 30000` or Step 4 if office order.
- **Final status**: `solved`.
- **Rule ids**: R2, R4, R5 (as applicable).

### 6c. Faulty / damaged-on-arrival / wrong item
- Same remedy **in the same order as defective**: replacement first if a rule puts it first (carry it out, do not offer), `else_actions` hold the next remedy; a promised **label is made whichever remedy is used**.
- **Final status**: `solved`.

### 6d. Meal swap (R6)
- **Facts**: `reading.details.get("meal")`, `reading.intent == "swap_meal"`, `orders_get_subscription(subscription_id)` → `allergens` (declared), `meals`.
- **Condition**: the swap-in meal's allergens intersect the customer's declared allergens → **refuse**, `helpdesk_reply(ticket_id, "We can't swap in that meal because it contains an allergen you've declared. Sorry about that.")`, status `solved`.
  - **If that meal is the only swap available and it contains the allergen** → refuse and notify the customer (same reply).
- **If allowed**: `reading.intent == "swap_meal"` means the customer already chose → act at once, do not ask again: `subscription_swap(subscription_id, meal=<meal>)`. Also apply Step 7 (cutoff week) — the swap lands on the target week.
- **If the customer has not chosen** between options a rule offers ("credit or an exchange"): offer both **with the amount** via `helpdesk_reply`, status `pending`, and **wait** — no money call, no label — until they choose.
- **Final status**: `solved` (refused or swapped) or `pending` (awaiting choice).
- **Rule ids**: R6, R7.

### 6e. Skip / Pause / Cancel / Change address (R7 cutoff)
- **Facts**: `reading.intent`, `reading.details.get("week")`, `reading.details.get("until_week")`, `reading.details.get("address")`, `kitchen_get_cutoffs()`, `event`/`ticket.created_at` in `Europe/Dublin`, `orders_get(order_id)` for the address change.
- **Condition on cutoff (R7)**: compare ticket `created_at` (converted to `Europe/Dublin`) against the cutoff of the subscription's `delivery_day`:
  - Tuesday box → closes **Sunday 18:00**; Thursday box → **Tuesday 18:00**; Saturday box → **Thursday 18:00**.
  - **After cutoff** → the change applies to the **following week** instead of the current week (shift `week`/`until_week` forward one delivery week).
  - **At or before cutoff** → current week.
- **Calls** (the intent names the action, so act at once — no re-asking):
  - skip → `subscription_skip(subscription_id, week=<target_week>)`
  - pause → `subscription_pause(subscription_id, until_week=<target_week>)`
  - cancel → `subscription_cancel(subscription_id)`
  - change_address → `orders_update_address(order_id, address=<address>)`
- Each is subject to Step 4 (office approval) first when `ticket.customer` starts with `office-`.
- **Final status**: `solved`.
- **Rule ids**: R7, R5 (office only), R1 (delivery days Tue/Thu/Sat).

---

## Step 7 — Amount formulas (cents), in order: fees → deductions → bonuses → caps

All shares/percentages use `share` and `percent`, **rounding half up to the cent** (never down). Everything starts from **`paid`**, never `list_price`.

1. **Base (per line)**: `base_cents = percent(paid_total, line_list_price / kit_total_list_price)` when the order is a kit (kit list prices are only used to split what was paid); otherwise `base_cents = line_paid`.
2. **Fee** (a fee belonging to this situation only): `after_fee_cents = base_cents - fee_cents`.
3. **Deduction** (missing parts, claimed in the reading even if no parts are listed): `after_deduction_cents = after_fee_cents - deduction_cents`, where `deduction_cents = share(paid_total, missing_part_list_price, kit_total_list_price)` half-up.
4. **Bonus** (only the bonus for this same situation, e.g. late-return bonus only outside the normal window): `after_bonus_cents = after_deduction_cents + bonus_cents`.
5. **Cap / remaining**: `final_cents = min(after_bonus_cents, payments_get(order_id).remaining)`. A refund over the line's remaining fails `exceeds_remaining`.
6. **Threshold check** (R4): if `final_cents >= 30000` → `#accounts` approval before disbursement. Office order → `#office-orders` approval first (R5).
7. **Fees and deductions count for store credit exactly as for a refund.** Shipping/fee is returned only alongside an item refund, never beside a replacement or exchange unless a rule says so.

---

## Step 8 — Reply and close (R10)

- `helpdesk_reply(ticket_id, text)` — short, warm, ends with **"The Larkspur Pantry team"**.
- The reply **names every rule that shaped the result**: the fee, the kit share, the approval limit, the allergen refusal, the cutoff week, the photo requirement, the merge.
- `helpdesk_set_status(ticket_id, "solved")` when done, `"pending"` when waiting on the customer or an approval.
- **No `teamchat_post` to any channel other than `accounts` (R4) or `office-orders` (R5)** — no other channel is named by a rule.

---

# Worked examples

## Example 1 — Missing item, €2.50 refund (R2)

**Reading**: `intent` = hint (complaint), `claims.spoiled` = false, `claims.photo_provided` = false, `details.get("meal")` = None, ticket customer `c-101`, order `H-101`.

1. **Step 0**: not a schedule event — skip.
2. **Step 1**: `helpdesk_search("H-101")` returns only this ticket → no duplicate → continue.
3. **Step 2**: not spoiled, and no skip/pause/address/swap detail is needed for a missing-item refund → no missing facts → continue.
4. **Step 3**: `ticket.customer` = `c-101` (not `office-`), R1–R10 list no person-handover for a plain missing item → no handover.
5. **Step 4**: `c-101` does not start with `office-` → skip R5.
6. **Step 6b**: `orders_get("H-101")` → lines `[{"item":"Sourdough Loaf","price":"250","qty":1,...}]`; `payments_get("H-101")` → `paid=1200, remaining=1200`.
   - `base_cents = percent(paid_total, line_list_price/kit_total_list_price)` → single line, `= 250`.
   - No fee, no deduction, no bonus: `after_fee = 250`, `after_deduction = 250`, `after_bonus = 250`.
   - Cap: `final = min(250, remaining 1200) = 250`.
   - `250 < 30000` → **no R4 approval**.
7. **Step 5**: threshold not met — skip.
8. **Call**: `payments_refund("H-101", 250, reason="Missing item refund (R2)")` → card.
9. **Step 8**: `helpdesk_reply("H-101's ticket", "So sorry the loaf was missing — we've refunded €2.50 to your card at the meal's price (R2). No approval was needed as it's under €300 (R4). The Larkspur Pantry team")`; `helpdesk_set_status(ticket, "solved")`.
10. **Final status**: `solved`. **Rules**: R2, R4 (checked, not met).

---

## Example 2 — Spoiled with photo → store credit with a fee (R3 + fee formula)

**Reading**: `intent` = hint, `claims.spoiled` = true, `claims.photo_provided` = true, `details.get("meal")` = None, customer `c-202`, order `H-202`.

1. **Step 0**: skip. **Step 1**: `helpdesk_search("H-202")` → one ticket → no merge.
2. **Step 2**: `photo_provided == true` → photo present, no missing fact → continue.
3. **Step 3**: not `office-`, no rule lists a person for a photo'd spoil → no handover.
4. **Step 4**: customer `c-202` not `office-` → skip R5.
5. **Step 6a**: `orders_get("H-202")` → lines `[{"item":"Tomato Bisque","price":"400","qty":1}, {"item":"Garlic Bread","price":"150","qty":1}]`, kit `list_price` totals 550; `payments_get("H-202")` → `paid=500, remaining=500, credited=0`.
   - Bisque share of paid: `base = percent(500, 400/550) = share(500,400,550)` = `500 × 400 / 550 = 363.636…` → **half up = 364**.
   - Fee (handling fee for this spoil situation, fee belongs to this situation only): `fee = 99` → `after_fee = 364 - 99 = 265`.
   - Deduction (reading claims a missing lid part): `deduction = share(500, 50, 550) = 500×50/550 = 45.45… → 45` → `after_deduction = 265 - 45 = 220`.
   - Bonus: none for an in-window spoil → `after_bonus = 220`.
   - Cap: `final = min(220, remaining 500) = 220`.
   - `220 < 30000` → no R4 approval. Store credit counts fees and deductions just as a refund would.
6. **Call**: `payments_issue_credit("H-202", 220, reason="Spoiled item store credit (R3)")` — **not** `payments_refund`; a fee/credit is never disbursed as cash here.
7. **Step 8**: `helpdesk_reply("H-202's ticket", "Thanks for the photo — we've issued €2.20 in store credit for the spoiled bisque (R3). That's your €3.64 share of the box paid, less the €0.99 handling fee and the €0.45 part deduction (kit share, rounded half up), capped by what's left on the order (R4 not triggered, under €300). The Larkspur Pantry team")`; status `solved`.
8. **Final status**: `solved`. **Rules**: R3, R4 (checked), fee/kit-share/deduction/cap formula.

---

## Example 3 — Office order, swap with allergen refusal (R5 + R6)

**Reading**: `intent` = `swap_meal`, `claims.spoiled` = false, `details.get("meal")` = "Peanut Noodle Bowl", customer `office-77`, order `H-303`.

1. **Step 0**: skip. **Step 1**: `helpdesk_search("H-303")` → single ticket → no merge.
2. **Step 2**: `meal` is present → no missing fact → continue.
3. **Step 3**: no rule lists a person for a refused swap; facts are complete → no handover.
4. **Step 6d (rule that beats the general change path)**: `orders_get_subscription(sub)` → `allergens = ["peanuts"]`; swap-in meal "Peanut Noodle Bowl" contains peanuts → **intersection non-empty → refuse**. This refusal is a notification, not a refund or a change, so R5's approval gate does not apply to it (nothing is refunded or changed).
   - If this were the **only** swap available → still refuse and notify (R6).
5. **Call**: `helpdesk_reply("H-303's ticket", "We can't swap in the Peanut Noodle Bowl — it contains peanuts, an allergen you've declared (R6). Nothing has been changed on your order, so no office approval was needed (R5). The Larkspur Pantry team")`; `helpdesk_set_status("H-303's ticket", "solved")`.
6. **Final status**: `solved`. **Rules**: R6 (refusal), R5 (checked — no refund or change occurred), R10 (signature).

> If instead the swap had been **allowed** (meal free of declared allergens) on this same `office-` order, Step 4 would run first: `teamchat_request_approval(channel="office-orders", subject="H-303's ticket", amount=0, reason="Office order change (R5)")`, wait for the decision, and only then `subscription_swap(sub, "Peanut Noodle Bowl")` on the week determined by the R7 cutoff (Tuesday box closes Sunday 18:00; after that, the following week).
