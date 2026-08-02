"""Signal B, tested properly.

Null hypothesis: the shared releases are an ordinary sample of the row's own
catalogue, so they carry mb_release_group_id at the row's own background rate.
Signal B is evidence only where the shared set departs from that rate further
than chance allows.

  p = rgid rate over the row's catalogue EXCLUDING the shared releases
  k = number of shared releases,  x = how many carry an rgid
  P(x or fewer | Binomial(k, p))   -- one-sided, the "MB does not claim these"
                                      direction

A row that has no rgid anywhere has p=0, and then x=0 is certain under the
null: no evidence at all. That is the case the shipped reading gets wrong.
"""
from math import comb

from disamb import connect, groups, overlap

ALPHA = 0.05
conn = connect()
gs = groups(conn)


def binom_le(x, k, p):
    """P(X <= x) for X ~ Binomial(k, p)."""
    if p <= 0:
        return 1.0
    if p >= 1:
        return 1.0 if x >= k else 0.0
    return sum(comb(k, i) * p ** i * (1 - p) ** (k - i) for i in range(x + 1))


print(f"{'group':<22} {'row':>6} {'bg rate':>8} {'k':>3} {'x':>3} "
      f"{'P(<=x)':>8}  verdict")
sig = nosig = 0
directed = []
for g in gs:
    rs = sorted(g["rows"], key=lambda r: -(r.get("album_count") or 0))
    big, small = rs[0], rs[1]
    same, _d, _t, _A, _B = overlap(conn, big["id"], small["id"])
    if not same:
        continue
    res = {}
    for r, side in ((big, 0), (small, 1)):
        tot, rg = conn.execute(
            "SELECT COUNT(*), COUNT(mb_release_group_id) FROM albums"
            " WHERE artist_id=?", (r["id"],)).fetchone()
        sh = [e for v in same.values() for e in v[side]]
        k = len(sh)
        x = sum(1 for a in sh if a["mb_release_group_id"])
        # background = the rest of the catalogue
        bg_n, bg_rg = tot - k, rg - x
        p = bg_rg / bg_n if bg_n > 0 else 0.0
        res[r["id"]] = (p, k, x, binom_le(x, k, p), bg_n)

    # A row is "disowned by MB" when its shared releases lack rgids far more
    # often than the rest of its catalogue does.
    verdicts = {}
    for rid, (p, k, x, pv, bg_n) in res.items():
        if bg_n < 5:
            verdicts[rid] = "no background"
        elif pv < ALPHA:
            verdicts[rid] = "MB DISOWNS these"
        else:
            verdicts[rid] = "-"
    disowned = [rid for rid, v in verdicts.items() if v == "MB DISOWNS these"]
    if len(disowned) == 1:
        other = big["id"] if disowned[0] == small["id"] else small["id"]
        call = f"strip {disowned[0]} -> keep on {other}"
        sig += 1
        directed.append((g["name"], disowned[0], other, len(same)))
    elif not disowned:
        call = "no evidence"
        nosig += 1
    else:
        call = "both disowned (?)"
        nosig += 1

    for i, r in enumerate((big, small)):
        p, k, x, pv, bg_n = res[r["id"]]
        print(f"{(g['name'][:22] if i == 0 else ''):<22} {r['id']:>6} "
              f"{p:>7.0%} {k:>3} {x:>3} {pv:>8.3f}  "
              f"{call if i == 0 else verdicts[r['id']]}")

print(f"\n  groups with tracklist-confirmed overlap : {sig + nosig}")
print(f"  signal B gives a direction at p<{ALPHA}     : {sig}")
print(f"  no evidence once the row's own rgid rate is accounted for: {nosig}")
print("\n  (the shipped prototype reported a direction for 42 of 44 -- it read"
      "\n   'no rgid on the shared releases' without asking whether the row has"
      "\n   any rgids at all.)")
