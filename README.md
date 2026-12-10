# Business logic testing: the bugs that live in the spreadsheet, not the code

"Your cart model has no server-side authority." That is the finding. Not "I bought this for one cent" -- the one cent is just the proof. Business logic vulnerabilities are the class where scanners are structurally useless and the attacker needs to understand your product better than your developers do. There is no injection string, no encoding trick, no payload list -- there is a pricing model, a redemption rule, a workflow step, and the question of what happens when two rules interact or when one rule arrives out of order. My thesis from years of these engagements: business logic bugs are specification bugs, not code bugs -- the system does exactly what someone asked it to do, and what someone asked it to do loses money. That is also why they are the most durable class on the list: you cannot patch what was never written down, and the fix is always an owner making a product decision, not a developer applying one.

## One field at a time

The classic family is client-trusted pricing: quantities, SKUs, discounts, or currency values accepted from the client at checkout. The test method is invariant, and it fits in a terminal. Capture the checkout request, modify exactly one field at a time, and watch the server's arithmetic:

```
# one-field-at-a-time trust mapping on the checkout request
curl -s https://target/api/cart -H "Content-Type: application/json" \
     -d '{"items":[{"sku":"SKU4812","qty":1,"price":149.00}]}'   # baseline
# then: qty -1, price 0.0000001, currency swap, extra "discount" field
curl -s https://target/api/cart -H "Content-Type: application/json" \
     -d '{"items":[{"sku":"SKU4812","qty":-1,"price":149.00}]}'
```

The server's *response* to each modification is the documentation of what it trusts. The concrete patterns that pay: negative quantities on line items that refund against a real purchase (`{"qty": -1, "sku": "item"}` returning a cart total below zero), decimal precision abuse where a price field accepts `0.0000001` or a value whose rounding the server trusts the client to have done, currency-code substitution where the server converts but the client chooses which currency a nominal price applies in, and mass assignment on the order object itself (`"price": 1` alongside the `sku`, where the server applies whatever it receives). Every field the server accepts from the client at the checkout line is a field an attacker will eventually set, and every feature built on that model inherits the bug.

## Coupon races and the double-spend family

Where money moves, concurrency pays. Coupon stacking races are the canonical case: submit N concurrent requests applying a single-use coupon, and if the check-then-apply is not atomic, M of the N requests see "not yet redeemed" and all succeed -- the credit is applied M times against one redemption. The same state-machine race applies to gift-card double-spend, wallet withdrawals, referral bonuses, faucet claims, and any flow that reads a balance, decides, then writes. The tooling is blunt and the technique is precise: HTTP/2 single-packet attack (all requests in one TCP flight, zero inter-packet delay) or last-byte-synchronization on HTTP/1.1, with each request differing only in a fresh idempotency token so the server cannot deduplicate. Turbo Intruder encodes the exact method:

```
# Turbo Intruder: 30 requests, synchronized on the final byte
def queue(target, gate):
    engine.queue(target.req, gate)
# hold each request at the last byte, then release all at once
gate = 'race1'
engine.openGate(gate)
```

The bug is not in the coupon code. It is in the gap between the read of the state and the write of the state, and every check-then-act in the codebase has that gap until someone proves otherwise. Idempotency keys are the real fix, and they are a design decision an engineer cannot make alone -- which is the specification-bug pattern again.

## Workflow abuse and the steps nobody ordered

Every multi-step flow has an intended order, and the server that enforces the UI's order enforces nothing: jump from step 2 to step 4 directly, replay step 3 after step 5, or run two flows in parallel where the state of one satisfies the check of the other. The concrete families: payment-step bypass (confirm the order while the payment callback is still pending, and the order ships on the callback's *failure* handling), state-machine shortcuts on onboarding (KYC pending, but the already-verified sub-feature grants the permission), refund-after-dispatch, and the referer/UI-trust class where the server assumes the client's previous step. The method is state-graph enumeration: walk every transition the UI performs, then attempt every transition the UI does not. The most productive single question in my methodology is "what does the server believe about the order of these two requests, and what happens if I reverse them" -- it finds the bug class in minutes, and it is how I found a telecom top-up flow where the voucher-redeem step ran against the *old* balance state, allowing a redeem-then-rollback pattern worth real airtime.

## Financial impact proof: the difference between a report and a theory

Business logic findings live or die on demonstrated impact, because "a user could theoretically get a discount" is triaged into the ground every time. The proof standard I hold: show the money in the system the client gave you -- a completed order at a manipulated price in a designated test account, a gift card redeemed twice with both transaction IDs, a refund larger than the original purchase with the ledger entries. Record the exact request sequence, not a description of it, so the fix can be verified by replay. Compute the loss model honestly: a race that works one time in thirty attempts on a $50 coupon is a different finding than the same race on an unlimited-value voucher, and the client deserves the arithmetic, not just the exploit. This is also where the report's tone matters most: the developers built a product that works, the money moved because the rules interact badly, and the writeup should read like an operations review, not a vulnerability scan.

## Idempotency and the atomicity question

Every check-then-act flow in the codebase has the race window until someone proves otherwise, and the honest engineering answer to the whole family is one pattern: idempotency keys. The client supplies a unique token per intended mutation; the server records it with the outcome and rejects replays; concurrent identical mutations serialize on the key. The test that matters for the report is not just "the race works" but "the server has no serialization mechanism at all" -- look for the absence of unique constraints on redemption records, the absence of `SELECT ... FOR UPDATE`-equivalent locking on balances, and the absence of an idempotency header the API documentation claims exists. When the documentation says idempotency is supported and the race still lands, the finding is sharper, not softer: the control was designed, documented, and never enforced, which is a governance finding riding on a technical one.

## What defenders get wrong, and what remains observable

Defenders try to fix logic bugs with input validation, and it never works -- the input is valid; the *sequence* is not. The durable controls are server-side authority over every value that affects money, idempotency keys on every mutating transaction, server-side state machines that reject out-of-order transitions rather than trusting the flow, velocity limits per account per action, and -- the underrated one -- reconciliation jobs that compare ledger state against expectation and alert on drift, because a daily reconciliation catches what the request path missed. What remains observable when the attack succeeds is the transaction record itself:

| Signal | Telemetry | Meaning | Noise |
|---|---|---|---|
| Burst of identical mutations | app log, request fingerprinting | race condition in progress | low |
| Coupon/gift-card reuse across accounts | redemption ledger, same token | double-spend live | none |
| Negative or 1-cent totals in orders | order log, value-delta query | price tampering | none |
| Out-of-order step transitions | workflow state log | state-machine abuse | low |
| Refund > original, void after dispatch | ledger reconciliation | refund abuse | very low |
| Balance drift vs expected | reconciliation job | anything in this class | medium |

And the specification gap, seen once and never forgotten: on an e-commerce engagement I reported a coupon race, and the client's honest reply was "we never specified single-use as an atomic property" -- the ticket was closed as working-as-designed and reopened as a product decision two months later. The exploit took forty minutes. The fix took a specification meeting. I got this wrong early in my career too -- I wrote these findings as technical bugs for years, and they kept getting triaged away, until I understood the writeup was a product conversation, not a patch request.

Business logic bugs are specification bugs -- the system does exactly what someone asked it to do, and the attacker is simply the first person to read the spec as an attacker would.

---

**Hasan Adibara** -- Pentest Team Lead (MTN Irancell), Red Team Operations, Web & Network Penetration Testing. PTES / OWASP / MITRE ATT&CK.
