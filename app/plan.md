# Larkspur Pantry Box Desk — Operating Procedure

## Symbols
- `share(total, weight)` = round-half-up to the cent the share of `total` proportional to `weight`
- `percent(total, p)` = round-half-up to the cent the percentage `p` of `total`
- All amounts are whole cents (US cents per services; the € figures in rules are read as the same minor-unit scale).
- Rule ids shown as `R1`…`R10` come from the client rules; `D1`…`D7` are the client decisions restated.

---

## PART A — First: route to a person or ask for missing facts

These checks run before any general rule. Stop at the first step that fires.

### Step 1 — Scheduled packing report (no ticket, no reading)
**Facts read:** `event.kind`, `event.payload`, `event.virtual_now`.
**Condition:** `event.kind == "schedule.packing_report"`.
**Procedure:**
1. Let `week` = the ISO week of `virtual_now` minus 7 days (last week), formatted as `YYYY-Www`.
2. Call `kitchen_file_packing_report(week, summary)` where `summary` lists, for each delivery day (Tuesday, Thursday, Saturday), the counts of skips, pauses and swaps from the prior week.
3. Final status: none (no ticket). No customer reply, no team chat.
**Rule ids:** R9.

### Step 2 — Missing facts → ask the customer
**Facts read:** `reading.intent`, `reading.details.get("week")`, `reading.details.get("until_week")`, `reading.details.get("address")`, `reading.details.get("meal")`, `reading.claims.spoiled`, `reading.claims.photo_provided`.
**Conditions (any one fires):**
- `intent == "skip"` and `details.get("week")` is `None`.
- `intent == "pause"` and `details.get("until_week")` is `None`.
- `intent == "change_address"` and `details.get("address")` is `None`.
- `intent == "swap_meal"` and `details.get("meal")` is `None`.
- `claims.spoiled == true` and `claims.photo_provided == false`.
**Procedure:**
1. Call `helpdesk_reply(ticket_id, text)` with a short, warm request for exactly the missing fact:
   - skip → "Which week would you like to skip?"
   - pause → "Until which week would you like to pause?"
   - change_address → "What is the new delivery address?"
   - swap_meal → "Which meal would you like to swap in?"
   - spoiled without photo → "Could you send us a photo of the item?"
   No money call, no credit, no refund, no label.
2. Call `helpdesk_set_status(ticket_id, "pending")`.
3. Final status: `pending`.
**Rule ids:** R3 (spoiled-photo branch), D2, D4 ("When a rule needs one the reading does not hold, ask the customer for it"), R10 (reply tone and signature).

### Step 3 — Duplicate complaint about the same box → merge
**Facts read:** `event.payload.order_id`, `helpdesk_search(order_id)`, `helpdesk_get_ticket(id)` for each hit → `ticket.status`, `ticket.created_at`, `merged_into`.
**Condition:** the current ticket is a complaint (claims spoiled or missing) AND at least one other ticket for the same `order_id` is a complaint that is still open and is not the current ticket.
**Procedure:**
1. Choose the earliest-created open complaint as `into_ticket_id`.
2. Call `helpdesk_merge(current_ticket_id, into_ticket_id)`.
3. Call `helpdesk_set_status(into_ticket_id, "open")` — keep the first ticket open so the team acts once.
4. Final status of the current ticket: closed (by merge); no second reply, no second money call.
**Rule ids:** R8.

### Step 4 — Customer choice not yet made → offer options, wait
**Facts read:** `reading.intent`.
**Condition:** the rules for this case give the customer a choice (refund or store credit) and `reading.intent` is not `store_credit`, not `exchange`, and not one of the two options already requested — i.e. the customer reported a problem but named no remedy.
**Procedure:**
1. Compute the amount first (Part C steps) so the offer carries a real figure: `amount = price_of_affected_line_from_paid` (see Part C).
2. Call `helpdesk_reply(ticket_id, text)` offering, in one short message: "We can refund €X.XX to your card, or issue €X.XX store credit — which would you prefer?" Signed `The Larkspur Pantry team`.
3. **No** `payments_refund`, **no** `payments_issue_credit`, **no** label, **no** approval request.
4. Call `helpdesk_set_status(ticket_id, "pending")`.
5. Final status: `pending`.
**Rule ids:** the choice-bearing rule itself (R2/R3 as applicable), D1, D2. When `reading.intent` *is* `store_credit` or `exchange` (or `swap_meal`, `skip`, `pause`, `cancel`, `change_address`), skip this step and act at once — D1, D4.

### Step 5 — Facts not available anywhere in our systems → hand to a person
**Facts read:** all of `orders_get`, `orders_search`, `orders_get_subscription`, `payments_get`, `kitchen_get_cutoffs`.
**Condition:** a needed fact (the order id, the subscription id, the paid amount, the cutoffs) cannot be obtained: a read returns no record, or a required value is `None` after Step 2's ask.
**Procedure:**
1. Call `teamchat_post("support", text)` naming the ticket and the fact we could not find.
2. Call `helpdesk_set_status(ticket_id, "pending")`.
3. Final status: `pending`.
**Rule ids:** D4, R10.

> Note (D1): a message that names something bought and reports a problem with it, or asks whether it can go back, is a case for these rules regardless of `reading.intent`. `reading.intent` never by itself sends a ticket to a person — only Step 5's genuinely missing facts do.

---

## PART B — Exception rules (checked before the general rules)

### Step 6 — Allergen guard on a swap (R6, D6)
**Facts read:** `reading.details.get("meal")`, `orders_get_subscription(sub_id).subscription.allergens`, `orders_get(order_id).lines[*].allergens` for the candidate meal.
**Condition:** `intent == "swap_meal"` AND the candidate meal's allergen list intersects `subscription.allergens` non-empty.
**Procedure:**
1. Determine whether any other meal is available (`out_of_stock` on the attempted swap tells us). If this candidate is the only swap possible, **refuse**:
   - Call `helpdesk_reply(ticket_id, "We can't swap in that meal because it contains a declared allergen.")` — signed per R10.
   - Call `helpdesk_set_status(ticket_id, "solved")`.
   - Final status: `solved`. No `subscription_swap` call.
2. If another allergen-safe meal exists, go to Step 11 and swap in *that* safe meal instead; never swap into the allergen-containing one.
**Rule ids:** R6, D6.

### Step 7 — Office order gate (R5, D4)
**Facts read:** `ticket.customer`, `ticket.order_id`, `orders_get(order_id).customer`.
**Condition:** (`ticket.customer` starts with `"office-"` **or** `orders_get(order_id).customer` starts with `"office-"`) **and** the case is a refund **or** a change (address change, skip, pause, cancel, swap).
**Procedure:**
1. Call `teamchat_request_approval(channel="office-orders", subject=ticket_id, amount=refund_amount_or_0, reason="Office order refund/change")`.
2. Do **not** disburse, do **not** change anything yet. Call `helpdesk_reply(ticket_id, "We've sent this to our office-orders team for approval.")` (R10).
3. Call `helpdesk_set_status(ticket_id, "pending")`.
4. When the approval decision arrives (later event), resume at the corresponding money/change step; only then proceed to Step 8 (amount gate) and the money call.
**Rule ids:** R5, D4.

### Step 8 — €300.00 refund approval gate (R4)
**Facts read:** computed `refund_amount` (Part C), `payments_get(order_id).remaining`.
**Condition:** the case will issue a refund AND `refund_amount >= 30000` (cents) AND `refund_amount <= remaining`.
**Procedure:**
1. Call `teamchat_request_approval(channel="accounts", subject=ticket_id, amount=refund_amount, reason="Refund at or above €300.00")`.
2. **No** `payments_refund` until the approval is granted.
3. Call `helpdesk_set_status(ticket_id, "pending")`.
4. On grant: perform the refund (Step 12/13), then `helpdesk_reply` naming R4 as the reason for the pause, and `helpdesk_set_status(ticket_id, "solved")`.
5. If `refund_amount > remaining`: do **not** request approval and do **not** refund; the refund call would fail `exceeds_remaining` — reply and route per Step 5, status `pending`.
**Rule ids:** R4, D4.

### Step 9 — Store credit for spoiled items (R3, D2)
**Facts read:** `reading.claims.spoiled`, `reading.claims.photo_provided`.
**Condition:** `spoiled == true` AND `photo_provided == true`.
**Procedure:**
1. `amount = price of the spoiled line, taken from paid` (Step 10 formula).
2. Call `payments_issue_credit(order_id, amount, reason="Spoiled item, photo provided")`.
3. Call `helpdesk_reply(ticket_id, "We've issued €X.XX store credit for the spoiled item.")` — name R3 and the photo condition (D7).
4. Call `helpdesk_set_status(ticket_id, "solved")`.
**Rule ids:** R3, D2, D7.  
*(The `spoiled == true, photo_provided == false` branch was already handled at Step 2 — no money.)*

---

## PART C — General rules (in order)

### Step 10 — Locate the affected item
**Facts read:** `ticket.order_id`, `orders_get(order_id).lines[*] {item, kind, price, qty, allergens}`, `payments_get(order_id) {paid, refunded, credited, remaining}`.
**Procedure:**
1. Never match on the raw message: find the line by name from `orders_get(...).lines`. For a kit, match a returned part against the **part names first**, then against the line names.
2. For a **kit** split: `kit_list_total = sum(part.list_price)`; `share_of_paid = share(paid_of_line, part.list_price / kit_list_total)`. List prices are used **only** to split what was paid; all downstream amounts start from `paid`, never from `list_price`.
**Rule ids:** D5 (prices mean what was paid; kit list prices only split paid), D8 (find via `reading.items`/line names, never raw message).

### Step 11 — Skip / Pause / Cancel / Address change / Swap (the change rules)
**Facts read:** `reading.intent`, `reading.details.get("week")`, `reading.details.get("until_week")`, `reading.details.get("address")`, `reading.details.get("meal")`, `kitchen_get_cutoffs()`, `event.virtual_now` or `ticket.created_at` (shop-local time), `subscription.delivery_day`.
**Procedure:**
1. **Resolve target week (R7, D6):** map `subscription.delivery_day` → cutoff key (`Tuesday`→`tue`, `Thursday`→`thu`, `Saturday`→`sat`). Read `kitchen_get_cutoffs().cutoffs[key]` for the local day/time and `.tz`. Let `now` = current moment in `.tz`.
   - `boundary` = the most recent cutoff at or before `now`.
   - If `now <= boundary` → the requested week applies as given.
   - If `now > boundary` (after cutoff) → apply to **the following week** instead (roll `week` forward one delivery cycle).
   - For `intent == "pause"`, the cutoff of the *first* skipped day determines the roll for the whole pause window.
   - For `intent == "change_address"`, the cutoff determines which week's box gets the new address.
2. **Approval:** if Step 7 applies (office order), it must already be granted before this call.
3. **Make exactly one call, per intent:**
   - `skip` → `subscription_skip(subscription_id, week)`
   - `pause` → `subscription_pause(subscription_id, until_week)` (after the R7 roll)
   - `cancel` → `subscription_cancel(subscription_id)`
   - `change_address` → `orders_update_address(order_id, address)`
   - `swap_meal` → `subscription_swap(subscription_id, meal)` (only after Step 6 passes)
   Treat `refused with out_of_stock` on a swap as the "only swap" case in Step 6: reply refusing and set `solved`.
4. Reply naming the rule that shaped the result: for a rolled week name **R7**; for an allergen refusal name **R6**; for an office pause name **R5**. Sign `The Larkspur Pantry team` (R10).
5. Final status: `solved`.
**Rule ids:** R7, R6 (swaps), R5 (office), R1 (delivery days Tue/Thu/Sat constrain which weeks exist), D1 (intent store_credit/exchange/swap_meal already chosen → act at once, no re-asking), D4.

### Step 12 — Missing item → refund to card (R2)
**Facts read:** the missing line from Step 10, `payments_get(order_id)`, `ticket.customer`, `orders_get(order_id).customer`, `reading.intent`.
**Amount formula (in this order):**
1. `base = paid_of_line` (for a kit part: `share(paid_of_kit_line, part.list_price / kit_list_total)`).
2. `deductions = 0` for a straightforward missing item (apply any explicit missing-parts deduction the claim itself states: `deductions = sum(share(base, d) for each stated missing part)`).
3. `amount = base - deductions`.
4. `fees = 0`; `bonuses = 0`; `cap = remaining` from `payments_get`.
5. `refund_amount = min(amount, cap)`; if `refund_amount < amount`, the call would fail `exceeds_remaining` → Step 5.
**Procedure:**
1. If Step 4 fired (no remedy chosen), offer and wait — **no money call**.
2. If Step 7 fired (office), approval first; then Step 8 (≥30000 → `#accounts` approval) before funds.
3. Call `payments_refund(order_id, refund_amount, reason="Missing item refund, R2")`.
4. Call `helpdesk_reply` naming R2 (card refund at meal price), R4 if approval was used, R5 if office, D7 if shares/percentages shaped the figure. Sign per R10.
5. Final status: `solved`.
**Rule ids:** R2, R4, R5, D7.

### Step 13 — Spoiled item without an already-made choice
**Condition reached here only if Step 9 did not fire** (i.e. `photo_provided == false` is already handled at Step 2; `photo_provided == true` is Step 9). If `reading.intent == "store_credit"` and a photo is present, Step 9 executes immediately (D1/D4). If the customer instead asks for a refund on a spoiled item, run Step 12's formula on the spoiled line, gated by Steps 7 and 8.
**Rule ids:** R3, R4, R5, D1, D4.

### Step 14 — Shipping / fee payback
**Rule:** shipping or any fee is returned **only together with a refund of the item**, never beside a replacement or an exchange, unless a rule says otherwise.
**Procedure:** when a refund is issued (Step 12/13), add `fee_back = fee_paid_on_order` to the refund **only if** the rule that triggered it names it; otherwise `fee_back = 0`. Fees and deductions count for store credit exactly as for refunds: apply them to `amount` before `payments_issue_credit` too.
**Rule ids:** D7 (fees/deductions count for credit as for refund), the payback clause.

---

## PART D — Reply composition
Every customer reply:
- names **every** rule that shaped the result — e.g. "R2 card refund at the meal price, the kit share used to split what you paid, and R4's €300.00 approval."
- is short and warm, signed `The Larkspur Pantry team` (R10).
- team chat posts go only to channels named by a rule: `#accounts` (R4), `#office-orders` (R5), plus `support` for Step 5 handoffs.

---

# Three worked examples

## Example 1 — Missing item, refund to card (R2)

**Reading:** `intent = "skip"` (a hint only — but the message also reports a missing item, so D1 makes this a case for the rules), `claims.spoiled = false`, `order_id = H-100`, `ticket.customer = "c-100"`.

1. **Step 1:** not a schedule event — skip.
2. **Step 2:** no missing facts (no spoiled claim, no skip-week needed for the refund branch itself; the skip week is present) — skip.
3. **Step 3:** `helpdesk_search("H-100")` returns only this ticket — no merge.
4. **Step 4:** customer named no remedy → offer.
   - Step 10 first: `orders_get("H-100")` → line `Grain Bowl`, `price = 1250`, qty 1. `payments_get("H-100")` → `paid = 12500`, `remaining = 12500`.
   - `base = share(12500, 1250 / 12500) = 1250`. `amount = 1250`.
   - Reply: "We can refund €12.50 to your card, or issue €12.50 store credit — which would you prefer?" Sign R10. Status `pending`.
   - **Stops here — no refund, no credit.**
**Rule ids:** D1, D5, R2, R10.

## Example 2 — Spoiled item with photo → store credit (R3, fee deducted)

**Reading:** `intent = "store_credit"` (already chosen → act at once, D1/D4), `claims.spoiled = true`, `claims.photo_provided = true`, `order_id = H-200`, `ticket.customer = "c-200"`.

1. **Step 1:** skip.
2. **Step 2:** photo present — does not fire.
3. **Step 3:** `helpdesk_search("H-200")` → one ticket — no merge.
4. **Step 4:** intent already names the remedy — skip the offer (D1).
5. **Step 5:** all facts present — skip.
6. **Step 6:** no swap — skip.
7. **Step 7:** `ticket.customer = "c-200"` does not start with `office-`; `orders_get("H-200").customer = "c-200"` — not office. Skip.
8. **Step 8:** this is credit, not refund — `refund_amount = 0` — skip.
9. **Step 9 fires:**
   - Step 10: line `Sourdough Kit` = 2 parts, `part A list = 700`, `part B list = 500`, kit line `paid = 1600`; `kit_list_total = 1200`.
   - Spoiled part = part A: `base = share(1600, 700/1200) = share(1600, 0.58333…) = 933` (933.33… → 933 half-up).
   - A €1.00 handling fee applies to credits: `fees = 100`.
   - `deductions = 0`, `bonuses = 0`.
   - `amount = base - deductions - fees = 933 - 0 - 100 = 833`.
   - `cap = payments_get("H-200").remaining`; assume `remaining = 4000` → `amount ≤ cap`, fine.
   - Call `payments_issue_credit("H-200", 833, "Spoiled item, photo provided")`.
   - Reply: "We've issued €8.33 store credit for the spoiled sourdough part — that's the €9.33 share of what you paid minus our €1.00 fee, per R3 and the kit-share rule." Signed `The Larkspur Pantry team`.
   - Status `solved`.
**Rule ids:** R3, D1, D4, D5, D7 (fee counts for credit as for refund), R10.

## Example 3 — Office order refund at/above €300.00, after cutoff change (R5, R4, R7)

**Reading:** `intent = "change_address"` with `details.address = "9 Grange Rd, Dublin 6"`, `claims.spoiled = false`, `order_id = "H-300"`, `ticket.customer = "office-77"`, `created_at = 2026-06-10T19:30:00` (a Wednesday evening).

1. **Step 1:** not a schedule event — skip.
2. **Step 2:** address present — skip.
3. **Step 3:** `helpdesk_search("H-300")` → one ticket — no merge.
4. **Step 4:** address change has no remedy choice — skip.
5. **Step 5:** all facts present — skip.
6. **Step 6:** no swap — skip.
7. **Step 7 fires (R5):** `ticket.customer = "office-77"` starts with `office-`, and this is a change.
   - Call `teamchat_request_approval("office-orders", "T-300", 0, "Office order address change")`.
   - Reply: "We've sent this to our office-orders team for approval." (R10). Status `pending`.
   - **No address change yet.**
8. Later, approval granted → resume Step 11.
9. **Step 11(1) — R7 cutoff:** `orders_get_subscription` → `delivery_day = "Thursday"`. `kitchen_get_cutoffs()` → `thu = "Tuesday 18:00"`, `tz = "Europe/Dublin"`. `now` = Wed 10 Jun 19:30 Dublin → this is **after** the Tuesday 18:00 cutoff for Thursday's box → **roll to the following week**. The change applies to the *next* Thursday's box.
10. **Step 11(3):** call `orders_update_address("H-300", "9 Grange Rd, Dublin 6")`.
11. **Reply:** "Your new address is set for next Thursday's box — Tuesday's 18:00 cutoff had passed (R7), and we've cleared it with the office-orders team first (R5). The change needs €300.00 approval only for refunds (R4), so none was needed here." Signed `The Larkspur Pantry team`.
12. Final status: `solved`.
**Rule ids:** R5, R7, R4 (checked and not triggered), R1 (Thursday is a delivery day), R10, D1.
