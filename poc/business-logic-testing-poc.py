#!/usr/bin/env python3
# business-logic-testing-poc.py -- LAB-ONLY demonstration of business logic
# vulnerabilities against an in-memory store. No network, no external target.
#
# Scope:      safe. Every "order" is a dict in this process. Nothing leaves it.
# What it proves:
#   1. Client-trusted pricing: the server applies a price/qty field it should
#      compute itself (negative quantity, tampered unit price, mass-assigned
#      discount).
#   2. Check-then-act coupon race: N concurrent redeems of a single-use coupon
#      without atomicity apply it M times. Then the same race against an
#      idempotency-keyed version lands exactly once.
#   3. Workflow step skip: an order confirms while its payment step is pending.
# Expected output: per-probe LEDGER lines and a final SUMMARY block like:
#   SUMMARY: 4 pricing findings, race 6/6 applied, idempotent race 1/6,
#            workflow bypass 1/1
# Run: python business-logic-testing-poc.py

import threading
import time
import uuid

LOCK = threading.Lock()

# ---------------------------------------------------------------- fixture ---
# A client-submitted checkout line, exactly as a browser would send it.
def line(sku, qty, price, **extra):
    item = {"sku": sku, "qty": qty, "price": price}
    item.update(extra)          # mass-assignment surface: anything the client adds
    return item

class Store:
    """Vulnerable store: trusts client-supplied price/qty/discount fields."""

    CATALOG = {"SKU4812": 149.00, "SKU0007": 9.99}

    def __init__(self):
        self.orders = []
        self.coupon_used = False
        self.idempotency = {}   # key -> applied count (fixed store, used later)

    # --- the trust boundary under test ------------------------------------
    def checkout(self, items, coupon=None, pay_now=True):
        total = 0.0
        findings = []
        for it in items:
            # BUG: uses the client's price instead of the catalog.
            unit = it.get("price", self.CATALOG.get(it["sku"], 0.0))
            # BUG: no lower bound on quantity -> negative lines refund money.
            total += unit * it["qty"]
            if unit != self.CATALOG.get(it["sku"]):
                findings.append("client-price:%s" % it["sku"])
            if it["qty"] < 1:
                findings.append("negative-qty:%s" % it["sku"])
            if "discount" in it:                       # mass-assigned field
                total -= float(it["discount"])
                findings.append("mass-assign-discount")
        if coupon == "SAVE20":
            # BUG: check-then-act with a real-world latency gap between the
            # read and the write (here modeled with sleep) -- no lock, no
            # idempotency key. In production this gap is a DB round-trip.
            if not self.coupon_used:
                time.sleep(0.01)      # the race window
                total -= 20.00
                self.coupon_used = True
        if not pay_now:
            findings.append("confirmed-without-payment")
        order = {"id": uuid.uuid4().hex[:8], "total": round(total, 2),
                 "paid": pay_now}
        self.orders.append(order)
        return order, findings

# ------------------------------------------------------- idempotent store ---
class FixedStore(Store):
    """Same arithmetic, but redemptions serialize on an idempotency key."""

    def redeem_coupon(self, idem_key):
        with LOCK:
            if self.idempotency.get(idem_key):
                return False
            self.idempotency[idem_key] = 1
            return True

    def checkout_fixed(self, items, coupon=None, idem_key=None):
        total = sum(self.CATALOG[i["sku"]] * i["qty"] for i in items)
        applied = False
        if coupon == "SAVE20" and idem_key:
            applied = self.redeem_coupon(idem_key)
            if applied:
                total -= 20.00
        order = {"id": uuid.uuid4().hex[:8], "total": round(total, 2)}
        self.orders.append(order)
        return order, applied

# ------------------------------------------------------------------ probes --
def probe_pricing(store):
    print("[1] client-trusted pricing probes (baseline = 1x SKU4812 = 149.00)")
    cases = [
        ("baseline", [line("SKU4812", 1, 149.00)]),
        ("qty=-1",   [line("SKU4812", -1, 149.00)]),
        ("price=0.01", [line("SKU4812", 1, 0.01)]),
        ("mass-assign discount=100", [line("SKU4812", 1, 149.00, discount=100)]),
        ("combo: price 0.01 x qty -1", [line("SKU4812", -1, 0.01)]),
    ]
    hits = 0
    for name, items in cases:
        order, findings = store.checkout(items)
        mark = "FINDING" if findings else "clean"
        if findings:
            hits += 1
        print("    %-28s -> total %10.2f  %s %s" %
              (name, order["total"], mark, ",".join(findings) or ""))
    return hits

def probe_race(vuln, fixed, n=6):
    print("[2] single-use coupon race: %d concurrent redeems" % n)
    barrier = threading.Barrier(n)
    applied = []
    def race_vuln(i):
        barrier.wait()
        o, _ = vuln.checkout([line("SKU0007", 1, 9.99)], coupon="SAVE20")
        if o["total"] < 9.99:
            applied.append(o["id"])
    threads = [threading.Thread(target=race_vuln, args=(i,)) for i in range(n)]
    for t in threads: t.start()
    for t in threads: t.join()
    print("    vulnerable store : %d/%d requests applied the discount" %
          (len(applied), n))
    barrier2 = threading.Barrier(n)
    applied_f = []
    def race_fixed(i):
        barrier2.wait()
        o, ok = fixed.checkout_fixed([line("SKU0007", 1, 9.99)],
                                     coupon="SAVE20", idem_key="shared-key")
        if ok:
            applied_f.append(o["id"])
    threads = [threading.Thread(target=race_fixed, args=(i,)) for i in range(n)]
    for t in threads: t.start()
    for t in threads: t.join()
    print("    idempotency store: %d/%d requests applied the discount" %
          (len(applied_f), n))
    return len(applied), len(applied_f)

def probe_workflow(store):
    print("[3] workflow step skip: confirm order with payment pending")
    order, findings = store.checkout([line("SKU4812", 1, 149.00)], pay_now=False)
    ok = "confirmed-without-payment" in findings
    print("    order %s confirmed, paid=%s -> %s" %
          (order["id"], order["paid"], "FINDING" if ok else "clean"))
    return 1 if ok else 0

# -------------------------------------------------------------------- main --
def main():
    print("=== business-logic-testing-poc -- in-memory store, lab-only ===\n")
    vuln = Store()
    pricing_hits = probe_pricing(vuln)
    print()
    fixed = FixedStore()
    vuln_hits, fixed_hits = probe_race(vuln, fixed)
    print()
    wf_hits = probe_workflow(vuln)
    print("\n--- SUMMARY ---")
    print("SUMMARY: %d pricing findings, race %d/6 applied, idempotent race %d/6,"
          " workflow bypass %d/1"
          % (pricing_hits, vuln_hits, fixed_hits, wf_hits))
    print("Interpretation: every finding above is a specification gap, not an")
    print("injection. The fix is server-side authority + idempotency keys.")

if __name__ == "__main__":
    main()
