# Larkspur Pantry Box Desk — Procedure

## Stage 0 — Scheduled work (no ticket, no reading)

**Step 0.1 — Weekly packing report**
- Trigger: `event["kind"] == "schedule.packing_report"` (R9)
- Facts read: `event["virtual_now"]` (the day), `kitchen_get_cutoffs()` → cutoffs + `tz`
- Condition: this is a scheduled event, not a customer message; no reading exists
- Calls: `kitchen_file_packing_report(week, summary)` where `week` = the ISO week ending at the scheduled moment covering last week, and `summary` lists skips, pauses and swaps per delivery day (Tuesday, Thursday, Saturday — R1)
- Receives: kitchen (the report file)
- Final status: none (no ticket exists)
- Rules: R9, R1

---

## Stage 1 — Intake: merge, or gather the facts needed to decide

**Step 1.1 — Identify the ticket and its box**
- Facts read: `helpdesk_get_ticket(ticket_id)` → `ticket.id`, `ticket.customer`, `ticket.order_id`, `ticket.status`, `ticket.created_at`, `text`, `merged_into`
- Condition: always, first
- Call: none
- Rules: R8 (input), plus client rule "find the item with reading.items, never the raw message"

**Step 1.2 — Merge a second complaint about the same box (R8)**
- Facts read: `helpdesk_search(query = order_id)` for the ticket's `order_id` (and, if `order_id` is `""`, `helpdesk_search(query = ticket.customer)`); then `helpdesk_get_ticket` on each returned id → `ticket.text`, `status`, `merged_into`
- Condition: there exists an earlier open/pending/solved ticket for the same box (same `order_id`) whose reading carries a complaint about that box, and this ticket is a second complaint about that same box
- Calls: `helpdesk_merge(ticket_id = this ticket, into_ticket_id = earlier ticket)`; then act only on the earlier ticket (the first)
- Receives: customer (one reply from the first ticket only); team chat not used
- Final status of the duplicate: `closed` (set by the merge). The first ticket proceeds through the rest of these steps.
- Rules: R8

**Step 1.3 — Collect the facts the rules need**
- Facts read: `helpdesk_get_ticket` → `reading.intent`, `reading.claims.spoiled`, `reading.claims.photo_provided`, `reading.details.get("address")`, `reading.details.get("meal")`, `reading.details.get("until_week")`, `reading.details.get("week")`, `reading.items`
- Also read: `orders_get(order_id)` → `order.customer`, `order.lines[] {item, kind, price, qty, allergens}`, `order.address`; `orders_search(customer = ticket.customer)` → `order_ids`; `first_found(read, "orders_get_subscription", "subscription_id", find("subscription_id", ticket, order), ticket.customer, order_id)` → if found, every later subscription call takes `found["subscription_id"]`; then `orders_get_subscription(subscription_id)` → `subscription.delivery_day`, `subscription.allergens`, `subscription.meals`, `subscription.status`, `subscription.address`
- Condition: always
- Rule for missing facts: if a rule needs a value the reading does not hold (`week` for a skip, `until_week` for a pause, `address` for a change_address, `meal` for a swap, and the photo flag is absent for a spoiled claim), reply asking for it, set status `pending`, and stop. No other calls in that pass.
- Reads from the reading only, never the raw message
- Rules: client rules on missing facts; R2–R7 supply the later steps

**Step 1.4 — Send to a person only where a client rule lists it**
- Facts read: the same facts as 1.3
- Condition (the only two grounds):
  1. a fact a rule needs is missing → already handled at 1.3 (reply + `pending`);
  2. an approval gate fires (R4 or R5) — this posts to a channel and waits, per Step 3.3/3.5, rather than being handed to a person on intent alone
- `reading.intent` is never by itself a reason to hand over. A message that names something bought and reports a problem, or asks whether it can go back, is a case for these rules whatever the intent says.
- Final status when waiting on an approval: `pending`
- Rules: R4, R5; client handover rule

---

## Stage 2 — Exceptions that beat the general rules

**Step 2.1 — Office order approval gate (R5) — checked before any refund or any change**
- Facts read: `ticket.customer`
- Condition: `ticket.customer` starts with `"office-"`
- Amount: none (this is a gate, not an amount)
- Calls: `teamchat_request_approval(channel = "office-orders", subject = ticket_id, amount = 0, reason = "R5 office order refund/change on <order_id>")`
- Receives: `#office-orders`
- Then: wait for the decision; no refund, no swap, no skip, no pause, no cancel, no address change is executed before approval. Once approved, continue to Step 2.2 and onward; status `pending` while waiting, otherwise continue.
- Rules: R5

**Step 2.2 — Allergen gate on a swap (R6) — checked before the swap call**
- Facts read: `subscription.allergens` (declared allergens), `reading.details.get("meal")`, `subscription.meals`, `order.lines[] {item, allergens}`
- Condition: the requested swap-in meal contains any declared allergen (`reading.details.get("meal")` allergens ∩ `subscription.allergens` ≠ ∅)
  - If there is any alternative swap that does not contain a declared allergen, choose that one and continue to Step 3.4 with it.
  - If the **only** swap contains a declared allergen (i.e. no allergen-free alternative): refuse it — do not call `subscription_swap`
- Calls on refusal: `helpdesk_reply(ticket_id, text)` naming the refusal and the allergen reason; `helpdesk_set_status(ticket_id, "solved")`
- Receives: the customer (the writer, `ticket.customer`)
- Final status: `solved` (refused, no swap)
- Rules: R6

**Step 2.3 — Packing cutoff (R7) — target week for any change**
- Facts read: `kitchen_get_cutoffs()` → `{"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}`, `tz = "Europe/Dublin"`; `subscription.delivery_day`; `ticket.created_at` (shop-local time) or `event["virtual_now"]`
- Condition: compare the submission moment, converted to Europe/Dublin, against the cutoff of the subscription's delivery day:
  - Tuesday boxes → Sunday 18:00 (Dublin); Thursday boxes → Tuesday 18:00; Saturday boxes → Thursday 18:00 (R1)
  - If submission is **after** that cutoff: target = the following week
  - If at or before the cutoff: target = the current week
- Formula: `target_week = week_of(submission) + 1 week` when `submitted_at_dublin > cutoff(delivery_day)`, else `week_of(submission)`
- Calls: none yet; `target_week` is passed to `subscription_skip` / `subscription_pause` / `subscription_swap`
- Receives: kitchen (it packs to `target_week`)
- Rules: R7, R1, R3→ (none), R2

---

## Stage 3 — General rules, in order

**Step 3.1 — Missing item → refund to card (R2)**
- Facts read: `reading.items` matched against `order.lines[] {item, price, qty}` (match part names first, then line names, when the return is one part of a kit); `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`; `order.lines[].price` (paid price, never `list_price`)
- Condition: the claim is a missing item (from `reading.claims` / `reading.items`), and the reading is not solely a spoiled claim
- Amount (formula, in cents, in order):
  1. `meal_price_cents = price of the matched line as paid` (kit: split the paid amount across parts by the parts' list prices, using `share()` half-up to the cent)
  2. `refund_cents = meal_price_cents`
  3. No fee or deduction applies to a missing-item refund
  4. Cap: `refund_cents = min(refund_cents, payments_get.remaining)`
- Gate check, in order, before calling refund:
  - R5: if `ticket.customer` starts with `"office-"` → Step 2.1 first
  - R4: if `refund_cents >= 30000` → Step 3.3 first
- Calls after approval: `payments_refund(order_id, amount = refund_cents, reason = "R2 missing item <item>")`
- Then: `helpdesk_reply(ticket_id, text)` naming R2 (and R4/R5 if they shaped it), signed "The Larkspur Pantry team"; `helpdesk_set_status(ticket_id, "solved")`
- Receives: customer (card refund to the order's payment method); `#accounts` only if R4 fired; `#office-orders` only if R5 fired
- Final status: `solved`
- Rules: R2, R4 (gate), R5 (gate), R10 (signature)

**Step 3.2 — Spoiled item → photo gate, then store credit (R3)**
- Facts read: `reading.claims.spoiled`, `reading.claims.photo_provided`, `reading.items` matched against `order.lines[]` (apply the missing-parts deduction even if the service lists no parts, when the claim says parts are missing); `payments_get(order_id)`
- Condition: `reading.claims.spoiled == true`
  - **3.2a — no photo:** if `reading.claims.photo_provided == false` (or the flag is absent): call `helpdesk_reply(ticket_id, text)` asking for a photo, issue **no** money, `helpdesk_set_status(ticket_id, "pending")`. Stop. Rules: R3.
  - **3.2b — photo provided:** proceed to the amount below. Calls after the R5/R4 gates:
    - `payments_issue_credit(order_id, amount = credit_cents, reason = "R3 spoiled item with photo")`
- Amount (formula, in cents, order: fees → deductions → bonuses → caps):
  1. `gross_cents = price of the matched line as paid` (kit split by `share()`, half-up)
  2. `deduction_cents = percent(gross_cents, missing_parts_pct)` when the claim states parts are missing (0 when none)
  3. `credit_cents = gross_cents - deduction_cents`
  4. Cap: `credit_cents = min(credit_cents, payments_get.remaining)`
  - No late-return bonus is applied: this is inside the normal window; a late-return bonus touches only returns outside it.
  - Fees and deductions count for store credit exactly as for a refund.
- Gates, in order: R5 (office- customer) before any issue; R4 applies to money refunds of `>= 30000` — for store credit the R4 threshold governs only when the amount is disbursed as a refund; where the credit itself is the remedy, still name R4 if it shaped the decision. Apply R4 as written for refunds (`refund_cents >= 30000` → `teamchat_request_approval(channel = "accounts", ...)`).
- Then: `helpdesk_reply(...)` naming R3 (and the photo), signed; `helpdesk_set_status(ticket_id, "solved")`
- Receives: customer; `#accounts` if R4 fired; `#office-orders` if R5 fired
- Final status: `solved` (3.2b) or `pending` (3.2a)
- Rules: R3, R4, R5, R10

**Step 3.3 — Refund approval at or above €300.00 (R4)**
- Facts read: `refund_cents` computed at Step 3.1 (or a refund amount computed for any other refund reason)
- Condition: `refund_cents >= 30000` (€300.00)
- Calls: `teamchat_request_approval(channel = "accounts", subject = ticket_id, amount = refund_cents, reason = "R4 refund >= 30000 on <order_id>")`; later `teamchat_get_approval(approval_id)` only to look up the decision
- Receives: `#accounts`
- Then: no `payments_refund` until the approval status is approved. Status `pending` while waiting.
- Final status: `solved` after funds are disbursed post-approval
- Rules: R4

**Step 3.4 — Meal swap (general path, allergen-cleared)**
- Facts read: `reading.details.get("meal")`, `subscription.meals`, `subscription.allergens`, `order.lines[] {item, allergens}`; `kitchen_get_cutoffs()` for the target week (Step 2.3)
- Condition: intent `swap_meal` (or a swap chosen in a choice offer), `reading.details.get("meal")` present, allergen gate passed (Step 2.2)
- Formula: `target_week` per Step 2.3; no money moves
- Calls: `subscription_swap(subscription_id, meal = reading.details.get("meal"))`
- Then: `helpdesk_reply(...)` naming R6 and R7 (and R5 if it fired), signed; `helpdesk_set_status(ticket_id, "solved")`
- Receives: kitchen (the swap lands in `target_week`); `#office-orders` if R5 fired
- Final status: `solved`
- Rules: R6, R7, R1, R5 (gate), R10

**Step 3.5 — Skip / pause / cancel / change address (general path)**
- Facts read: `reading.intent`; `reading.details.get("week")` (skip), `reading.details.get("until_week")` (pause), `reading.details.get("address")` (change_address); `subscription_id` per fetch; `kitchen_get_cutoffs()`; `ticket.customer`
- Condition: intent is `skip`, `pause`, `cancel` or `change_address`, and the needed detail is present (otherwise Step 1.3 asked for it)
- Formula: `target_week` per Step 2.3 for skip and pause (`until_week`/`week` must resolve to a week; if after cutoff, apply to the following week). Cancel and address change are immediate and not week-bound.
- Gates: R5 first if `ticket.customer` starts with `"office-"` (any change on an office order)
- Calls:
  - skip → `subscription_skip(subscription_id, week = target_week)`
  - pause → `subscription_pause(subscription_id, until_week = target_week_or_given_week)`
  - cancel → `subscription_cancel(subscription_id)`
  - change_address → `orders_update_address(order_id, address = reading.details.get("address"))`
- Then: `helpdesk_reply(...)` naming R7 (target week), R1 (delivery day), R5 if it fired, signed "The Larkspur Pantry team"; `helpdesk_set_status(ticket_id, "solved")`
- Receives: kitchen (pack to `target_week`, or stop packing after cancel); `#office-orders` if R5 fired
- Final status: `solved`
- Rules: R7, R1, R5, R10

**Step 3.6 — Customer choice with no selection made**
- Facts read: `reading.intent`, `reading.details`
- Condition: a rule gives the customer a choice (e.g. "credit or an exchange") and the reading holds neither option — `reading.intent` is not `store_credit`, `exchange` or `replacement`
- Calls: `helpdesk_reply(ticket_id, text)` offering each option **with the amount computed at Step 3.1/3.2** (the same formula: paid price, kit split by `share()`, deductions, cap); **no** `payments_refund`, **no** `payments_issue_credit`, **no** `helpdesk_set_label`-style action; `helpdesk_set_status(ticket_id, "pending")`
- Receives: customer only; no team chat, no money call
- Then: wait. When a later message shows `reading.intent` of `store_credit`, `exchange` or `replacement` and the rules allow it, execute that option immediately at Step 3.1/3.2 without asking again.
- Final status: `pending` until the customer chooses; then `solved`
- Rules: client choice rule; R2, R3, R10

**Step 3.7 — A label the rules promise**
- Facts read: whichever remedy ran (Step 3.1–3.5)
- Condition: the client's rules name a return label for a remedy
- Calls: make the label whichever remedy is used — replacement, exchange or refund alike
- Receives: the customer (label details), kitchen/accounts as applicable
- Note: shipping or a fee is paid back **only** together with a refund of the item, never beside a replacement or an exchange, unless a rule says so.
- Rules: client label rule; R2 (refund path)

**Step 3.8 — Damaged or wrong item**
- Facts read: `reading.claims` for "arrived damaged" or "wrong item", `reading.items`, `order.lines[]`
- Condition: an item arrived damaged or is the wrong one
- Calls: treat it as at least as faulty as a defective one — the same remedy in the same order: replacement first if the rules put it first (execute it, do not offer it; its `else_actions` hold the next remedy), then the next remedy. Any label promised is still made.
- Receives: kitchen (replacement), customer (reply), `#accounts`/`#office-orders` if the path ends in a refund and R4/R5 fire
- Final status: `solved`
- Rules: client damaged/wrong-item rule; R4, R5 gates on any refund

**Step 3.9 — Reply and signature (R10)**
- Facts read: every rule that shaped the result
- Condition: any customer reply
- Content: short, warm, names every rule that shaped the result — the fee, the kit share, the approval limit, the cutoff, the allergen refusal, the photo request — and is signed `The Larkspur Pantry team`
- Calls: `helpdesk_reply(ticket_id, text)`; then `helpdesk_set_status`
- Receives: `ticket.customer` (the writer)
- Rules: R10; plus each rule named

**Step 3.10 — Team chat only where a rule names the channel**
- Facts read: R4, R5, R9
- Condition: post only to `accounts` (R4), `office-orders` (R5), or the packing report (R9). No other channel is named by a rule, so no other channel is used.
- Calls: `teamchat_post(channel, text)` or `teamchat_request_approval(channel, subject, amount, reason)`
- Receives: `#accounts`, `#office-orders` — nowhere else
- Rules: R4, R5, R9

---

## Worked examples

### Example 1 — Missing item, refund under the approval limit

Facts: `reading.intent` = none of skip/pause/cancel/change_address/swap; `reading.items` = ["Thai Green Curry"] (missing); `reading.claims.spoiled` = false; `ticket.customer` = "c-77"; `ticket.order_id` = "H-77"; subscription `delivery_day` = "Tuesday"; `created_at` = "2026-05-04T10:00:00+01:00" (Monday, Dublin).
- `orders_get("H-77")` → line `Thai Green Curry`, `price = "9.50"`, `qty = 1`
- `payments_get("H-77")` → `paid = 950`, `refunded = 0`, `credited = 0`, `remaining = 950`

Step 1.2: `helpdesk_search("H-77")` returns no earlier complaint → no merge.
Step 1.3: all facts present (`reading.items` has the item) → no ask.
Step 1.4: `ticket.customer` = "c-77" does not start with `office-` → no handover.
Step 2.1: not office → skip.
Step 2.2: not a swap → skip.
Step 2.3: not a change → not applied (no week needed for a refund).
Step 3.1: `meal_price_cents = 950`; `refund_cents = 950`; no fee/deduction; cap `min(950, 950) = 950`.
- R5: no. R4: `950 < 30000` → no approval.
- Call `payments_refund("H-77", 950, "R2 missing item Thai Green Curry")` → succeeds.
- Call `helpdesk_reply("T-77", "So sorry the Thai Green Curry was missing — we've refunded €9.50 to your card. The Larkspur Pantry team")` (names R2, R10).
- Call `helpdesk_set_status("T-77", "solved")`.
Final status: `solved`. Rules: R2, R10. No team-chat post.

### Example 2 — Spoiled item with a fee-like deduction, photo provided

Facts: `reading.intent` = none; `reading.claims.spoiled` = true; `reading.claims.photo_provided` = true; `reading.items` = ["Mushroom Risotto"] with the claim stating the lid (a part) is missing; `ticket.customer` = "c-88"; `ticket.order_id` = "H-88"; not office-.
- `orders_get("H-88")` → line `Mushroom Risotto`, `price = "12.00"`; the service lists no parts, but the claim says a part is missing, so the deduction applies.
- `payments_get("H-88")` → `paid = 1200`, `refunded = 0`, `credited = 0`, `remaining = 1200`

Step 1.2: no earlier complaint → no merge.
Step 1.3: photo flag present → no ask.
Step 1.4: not office → no handover.
Step 2.1: skip. Step 2.2: skip. Step 2.3: no week needed.
Step 3.2b: `gross_cents = percent` split not needed (single line) → `gross_cents = 1200`; `deduction_cents = percent(1200, missing_parts_pct)` — with the missing-part deduction of 10%: `percent(1200, 10) = 120` (half-up); `credit_cents = 1200 - 120 = 1080`; cap `min(1080, 1200) = 1080`. No late-return bonus (inside the normal window).
- R5: `ticket.customer` = "c-88", no. R4: this is store credit, not a disbursement refund; if the path had been a refund `>= 30000` we would post to `accounts` first.
- Call `payments_issue_credit("H-88", 1080, "R3 spoiled item with photo")`.
- Call `helpdesk_reply("T-88", "Thanks for the photo — the Mushroom Risotto was spoiled, so we've added €10.80 in store credit (a €1.20 part deduction). The Larkspur Pantry team")` (names R3, the deduction, R10).
- Call `helpdesk_set_status("T-88", "solved")`.
Final status: `solved`. Rules: R3, R10. No channel post.

### Example 3 — Spoiled item, no photo, and an office-order address change

Facts: `ticket.customer` = "office-42"; `ticket.order_id` = "H-42"; `reading.claims.spoiled` = true; `reading.claims.photo_provided` = false; `reading.intent` = `change_address`; `reading.details.get("address")` = "5 Capel Street, Dublin 1"; subscription `delivery_day` = "Thursday"; `created_at` = "2026-05-06T19:30:00+01:00" (Wednesday, Dublin).
- `orders_get("H-42")` → `address` old; line `Lentil Shepherd's Pie`, `price = "8.00"`
- `kitchen_get_cutoffs()` → `thu = "tue 18:00"`, `tz = "Europe/Dublin"`

Step 1.2: no earlier complaint → no merge.
Step 1.3: photo flag present (false) and address present → no ask for those.
Step 1.4: `ticket.customer` starts with `office-` → the approval gate at Step 2.1 governs the change; status `pending` while waiting.
Step 2.1 (R5): `teamchat_request_approval(channel = "office-orders", subject = "T-42", amount = 0, reason = "R5 office order address change on H-42")`. Received by `#office-orders`. No change executes before the decision.
Step 2.2: no swap → skip.
Step 2.3 (R7): submission Wednesday 19:30 Dublin is **after** the Thursday cutoff (Tuesday 18:00), so `target_week = week_of(submission) + 1` — the change applies to the following week.
Step 3.2a (R3): photo not provided → `helpdesk_reply("T-42", "Could you send a photo of the spoiled item? We can't issue credit without one. The Larkspur Pantry team")`; **no** money call; `helpdesk_set_status("T-42", "pending")`. Rules: R3.
On approval delivery: `orders_update_address("H-42", "5 Capel Street, Dublin 1")` → kitchen applies it from the following week (R7); reply naming R5, R7, R3, R10; `helpdesk_set_status("T-42", "solved")`.
Final status: `pending` (awaiting photo and/or `#office-orders` decision) → `solved` once both clear. Rules: R3, R5, R7, R1, R10. Channel used: `office-orders` only (R5 names it).
