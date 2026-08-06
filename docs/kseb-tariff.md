# KSEB Domestic Tariff — Reference for the Veyviz Tariff Engine

**Status:** research reference, Phase 3 input for `hub/veyviz_agent/tariff.py`
**Compiled:** 2026-08-06
**Scope:** KSEB Ltd. LT‑1A domestic tariff, Kerala. Structure, rates, cliff arithmetic, bi‑monthly semantics, ToD, solar.

---

## 0. Read this before you hardcode anything

**The structure in this document is well corroborated. Several of the rupee figures are not.**

During research, every direct fetch of a primary source was blocked by this environment's egress
policy — `erckerala.org`, `kseb.in`, `old.kseb.in`, and every news domain returned HTTP 403, as did
`example.com`, confirming the fetch channel is closed rather than the hosts being down. All figures
below therefore come from **web-search summaries of secondary sources** (tariff-calculator sites and
news reports) rather than from the gazetted KSERC schedule itself. That is a materially weaker
evidence base than this document's role deserves.

Confidence is graded inline. The grading is the most important content here:

| Grade | Meaning | Action for Phase 3 |
|---|---|---|
| **A — structural** | Multiple independent sources agree; it is the shape of the tariff, not a number | Implement directly |
| **B — corroborated number** | One internally-consistent set of figures, repeated across sources | Implement, but behind a versioned constants table with a `verified: false` flag |
| **C — sources conflict** | Sources give irreconcilable values | **Do not hardcode.** Make it a config input; surface as "unknown" in the UI |

The single most dangerous failure mode for this product is a confidently wrong rupee figure in a
bill projection. Section 11 lists the specific items that must be re-verified against the gazetted
schedule before any projection is shown to a paying customer.

### Verification checklist (do this when network access allows)

Fetch, in priority order:

1. KSERC *Schedule of Tariff and Terms and Conditions for Retail Supply*, the annexure to the order
   dated 05.12.2024 — https://dev.erckerala.org/api/storage/orders/vnp1XnN5z47r0dCh18rj3s2e1q2utii3T8AtwUMm.pdf
2. KSERC Order in **OP No. 18/2023, dated 5 December 2024** —
   https://dev.erckerala.org/api/storage/orders/DHbrNDrCvxmdGffDdSjHklbBvcbgp7RRxXEdQPSl.pdf
   (KSEB mirror: https://kseb.in/uploads/Subsubmenu/Latest%20Tariff%20Orders0912202411:17:56.pdf)
3. KSEB *Tariff Revision Circular 2025‑2027* — the licensee's own implementation circular, which is
   what billing actually runs on —
   https://kseb.in/uploads/Downloadtemsuppy/Tariff%20Revision%20Circular%202025-2027-17429697391004759589.pdf
4. KSERC tariff orders index — https://www.erckerala.org/details?id=3

---

## 1. Which order is in force

**Grade A.**

- Order: **KSERC OP No. 18/2023**, order number cited by secondary sources as **427/D(T)/2023**,
  **dated 5 December 2024**.
- The order covers the control period **FY 2024‑25 to FY 2026‑27** and sets tariffs in **two steps**:
  - **Step 1 — effective 05.12.2024** (approx. +16 paise/unit average realisation)
  - **Step 2 — effective 01.04.2025** (approx. +12 paise/unit average realisation)
- KSEB had also sought a third increase (~9 paise/unit) for FY 2026‑27. **The Commission rejected
  it.** The 01.04.2025 rates therefore stand unchanged **through 31.03.2027**.
- **As of today (2026‑08‑06), the rates effective 01.04.2025 are the current rates.** No further
  domestic revision was found for FY 2026‑27.

Sources: https://www.deccanherald.com/india/kerala/electricity-charges-in-kerala-increased-by-16-paise-per-unit-another-12-paise-hike-next-fy-3306951 ·
https://www.onmanorama.com/news/kerala/2024/12/06/kerala-electriicty-rate-go-up-revised-tariff-rate.html ·
https://www.onmanorama.com/news/kerala/2025/06/05/kseb-tariff-hike-april.html ·
https://teamleaseregtech.com/updates/article/37761/kerc-issued-electricity-tariff-and-terms-for-retail-supply/

> **Note on a common citation error.** Several calculator sites write "Order 427/D(T)/2023,
> effective 01.04.2025–31.03.2027". The order is of 2023 vintage in its docket number but was
> *decided* on 05.12.2024; the 01.04.2025 date is the second step *inside* that order, not a
> separate order. Cite it as "KSERC OP No. 18/2023, order dated 05.12.2024, second-step rates
> effective 01.04.2025".

---

## 2. Telescopic structure, up to 250 units/month

**Grade A for the structure. Grade B for the rates.**

Up to and including 250 units in a month, LT‑1A is **telescopic**: each slab's rate applies only to
the units falling inside that slab, exactly like a progressive income tax.

### Current rates — effective 01.04.2025 (Grade B)

| Slab | Units in slab | Rate ₹/unit | Charge for a full slab | Cumulative at slab top |
|---|---|---|---|---|
| 1 | 0–50 | 3.35 | 167.50 | 167.50 |
| 2 | 51–100 | 4.25 | 212.50 | 380.00 |
| 3 | 101–150 | 5.35 | 267.50 | 647.50 |
| 4 | 151–200 | 7.20 | 360.00 | 1,007.50 |
| 5 | 201–250 | 8.50 | 425.00 | 1,432.50 |

### Previous step — effective 05.12.2024 to 31.03.2025 (Grade B, historical)

| Slab | Units | Rate ₹/unit |
|---|---|---|
| 1 | 0–50 | 3.25 |
| 2 | 51–100 | 4.05 |
| 3 | 101–150 | 5.10 |
| 4 | 151–200 | 6.95 |
| 5 | 201–250 | 8.20 |

Sources: https://ksebbillcalculator.pages.dev/ · https://billunits.in/state-calculators/kseb-bill-calculator/ ·
https://desiutility.com/electricity/tariffs/kseb · https://tnebcalculator.com/blog/kseb-electricity-tariff-slabs ·
https://electricitybillcalculator.in/kseb-bill-calculator/

**⚠ Known conflict.** Some sources present the 05.12.2024 set (3.25 / 4.05 / 5.10 / 6.95 / 8.20) as
*current*, and at least one gives 51–100 as ₹4.10 rather than ₹4.05. The two sets are almost
certainly the two steps of the same order, with the higher set current — this is consistent with the
order's two-step design and with the ~10–30 paise per-slab increments. **Treat the assignment of set
to date as Grade B, and re-verify.** If the engine picks the wrong set it will be wrong by roughly
₹30–40 on a 250-unit bill (~2.5%) — tolerable as an error, but not as a claim.

### Special low-consumption cases (out of scope for the target segment, but the engine should not crash on them)

- **LT‑1B / BPL:** BPL households with connected load at or below 1000 W and consumption at or below
  40 units/month get a subsidised rate reported as **₹1.50/unit**. BPL consumers were **exempted**
  from both steps of this revision. (Grade C on the exact load and unit thresholds — sources give
  1000 W and 2000 W, and 40 units and 100 units.)
- **Non-BPL 0–40 unit consumers** with low connected load are reported at around **₹2.90–3.25/unit**.
  Grade C.

Sources: https://www.deccanherald.com/amp/story/india%2Fkerala%2Fpower-tariff-hiked-by-20-paise-per-unit-in-kerala-bpl-consumers-exempted-2754443 ·
https://desiutility.com/electricity/tariffs/kseb

---

## 3. Non-telescopic structure, above 250 units/month — the cliff

**Grade A for the mechanism. Grade B for the rates.**

### What "non-telescopic" means arithmetically

This is the whole reason the warning screen exists, so state it without ambiguity:

> Once monthly consumption exceeds 250 units, the telescopic slab table is **discarded entirely**.
> A single rate is selected from the total consumption, and **that one rate is applied to every unit
> consumed — including the first 50** — not merely to the units above 250.

Formally, where `U` is units consumed in the month:

```
U <= 250   →   energy_charge = Σ over telescopic slabs of (units_in_slab × slab_rate)
U >  250   →   energy_charge = U × rate_of_band_containing(U)          # ALL units, one rate
```

There is **no** `250 × telescopic + (U − 250) × higher_rate` term anywhere. That formulation is the
natural intuition and it is wrong. Getting this wrong understates the cliff by roughly a factor of
five and would make the product's central claim false.

### Non-telescopic bands (Grade B)

The band is chosen by **total** monthly consumption. Note the source tables express these as
"0–300", "0–350" etc. precisely to signal that the rate covers the whole consumption, not the
increment.

| Band (total monthly units) | Applies to | Rate ₹/unit |
|---|---|---|
| 251–300 | all units | 6.75 |
| 301–350 | all units | 7.60 |
| 351–400 | all units | 7.95 |
| 401–500 | all units | 8.25 |
| above 500 | all units | 9.20 |

Sources: https://ksebbillcalculator.pages.dev/ · https://billunits.in/state-calculators/kseb-bill-calculator/ ·
https://electricitybillcalculator.in/kerala-electricity-bill-calculator/ ·
https://www.techulator.com/resources/14164-KSEB-electricity-tariff-and-slab-in-Kerala.aspx

**⚠ Conflicts on these rates.** One source gives the 251–300 band as **₹6.40/unit** (almost
certainly the pre-05.12.2024 figure). It is also **unconfirmed whether the non-telescopic bands took
the 01.04.2025 second-step increase at all** — every source that dates them says "01.04.2025", but
none shows a before/after pair the way they do for the telescopic slabs. Grade B, leaning
uncertain. Range to quote if pressed: **251–300 band is ₹6.40–₹6.75/unit.**

### There are five cliffs, not one

This matters for product design and is under-appreciated in the source material. Every band boundary
is a discontinuity, because the new rate reaches back over all prior units.

| Boundary | Charge just below | Charge just above | **Jump for +1 unit** |
|---|---|---|---|
| 250 → 251 | 1,432.50 | 251 × 6.75 = 1,694.25 | **₹261.75** |
| 300 → 301 | 300 × 6.75 = 2,025.00 | 301 × 7.60 = 2,287.60 | **₹262.60** |
| 350 → 351 | 350 × 7.60 = 2,660.00 | 351 × 7.95 = 2,790.45 | **₹130.45** |
| 400 → 401 | 400 × 7.95 = 3,180.00 | 401 × 8.25 = 3,308.25 | **₹128.25** |
| 500 → 501 | 500 × 8.25 = 4,125.00 | 501 × 9.20 = 4,609.20 | **₹484.20** |

*(energy charge only, before duty)*

The **500-unit boundary is the most expensive single unit in the entire domestic tariff** — ₹484 of
energy charge, ₹533 with duty. The gauge should not treat 250 as the only cliff; a consumer sitting
at 295 or 495 units is in at least as much danger. Recommend the engine expose *the next boundary
above current projection*, whichever it is, rather than a hardcoded 250.

### A claim in the sources that does not survive checking

Several calculator sites state that crossing 250 units "instantly increases your bill by ₹500–₹800".
**That is not reproducible at the 250/251 boundary** — the correct figure there is ₹262 of energy
charge, ₹288 with duty. The ₹500–800 range appears to come from comparing *typical* consumption
levels either side of the cliff (e.g. 240 units telescopic = ₹1,347.50 vs 280 units non-telescopic =
₹1,890.00, a difference of ₹542.50), not from the marginal unit. **Do not put ₹500–800 in the UI as
the cost of crossing.** Use the computed boundary delta.

---

## 4. Fixed charges

**Grade C. Sources are irreconcilable. Do not hardcode.**

The structure is agreed: the fixed charge is a **monthly** amount that **steps up with the
consumption slab**, and is **higher for three-phase than single-phase** connections. The values are
not agreed. What was found:

| Source claim | Single phase | Three phase |
|---|---|---|
| "₹50–160/month rising by consumption slab" | ₹50–160/mo | — |
| "₹40/month (₹80 bi-monthly)" / "₹110/month (₹220 bi-monthly)" | ₹40/mo | ₹110/mo |
| "up to 100 units: ₹65/month" / "same slab three phase ₹140/month" | ₹65/mo | ₹140/mo |
| "₹40 to ₹180 bi-monthly depending on slab" | ₹20–90/mo equiv. | — |
| "₹20/month (up to 40 A), ₹25/month (above 40 A)" | ₹20–25/mo | — |

That last row is a different tariff generation or a different category entirely and should be
disregarded; it is included to show how noisy the secondary material is.

Sources: https://billunits.in/state-calculators/kseb-bill-calculator/ ·
https://tnebcalculator.com/blog/kseb-electricity-tariff-slabs · https://electricbilltool.com/kseb-bill-calculator/ ·
https://ksebbillcalculator.in/

**Implementation guidance.** Model fixed charge as a slab-indexed lookup with the same boundaries as
the energy slabs, sourced from config, defaulting to `None`. When `None`, the projection must show
the energy-charge delta only and label it as such ("energy charge only — fixed charge not included").
The fixed charge does step at the slab boundary and so *does* contribute to the cliff, but it is a
second-order term (tens of rupees) against a ₹262 energy-charge jump. Omitting it with disclosure is
defensible; guessing it is not.

**Three-phase relevance to the target segment.** Larger NRI-owned properties are disproportionately
three-phase (higher connected load, often with a borewell pump, lift, or 3‑phase AC). Three-phase
fixed charges appear to run roughly **2–2.5× single-phase**. The energy slab structure itself is
**identical** for single and three phase — only the fixed charge and meter rent differ.

---

## 5. Monthly vs bi-monthly billing

**Grade A for the mechanism.**

KSEB bills a large share of domestic consumers **bi-monthly** (once per ~60-day cycle). This changes
what "250 units" means and is the most common source of error in third-party bill calculators.

### The rule

For a bi-monthly bill the slab boundaries are **doubled**, which is equivalent to computing on the
**monthly-equivalent** consumption (`total ÷ 2`) and doubling the resulting charge:

- Telescopic limit becomes **500 units per bi-monthly cycle**, not 250.
- Slab boundaries become 0–100, 101–200, 201–300, 301–400, 401–500.
- The non-telescopic band is selected by the **monthly-equivalent** figure (`total ÷ 2`) — i.e.
  bi-monthly bands are 501–600, 601–700, 701–800, 801–1000, above 1000.
- Fixed charge is levied **per month** and therefore appears **doubled** on a bi-monthly bill.

**Useful invariant** (verified arithmetically in §7 below, and worth an assertion in the test suite):

```
energy_charge_bimonthly(U) == 2 × energy_charge_monthly(U / 2)
```

Doubling the slab widths and doubling the monthly charge give identical results. The engine can
implement either; scaling the boundaries by a `periods` factor avoids fractional-unit rounding and
is closer to how the bill is actually printed.

Sources: https://billunits.in/state-calculators/kseb-bill-calculator/ ·
https://electricitybillcalculator.in/kerala-electricity-bill-calculator/ ·
https://ksebbillcalculator.pages.dev/

### What this implies for the projection algorithm

1. **The gauge's cliff is a property of the consumer's billing cycle, not a constant.** Rendering a
   fixed "250" to a bi-monthly consumer is wrong by a factor of two. Either display 500 with a
   bi-monthly cycle label, or normalise everything to monthly-equivalent and say so.
2. **The rupee stakes double.** A bi-monthly consumer's cliff costs ~₹523 of energy charge for the
   marginal unit (2 × ₹261.75), not ~₹262. The warning is *more* valuable to them, not less.
3. **Projection horizon is ~60 days, so early-cycle projections are very noisy.** A day-7
   extrapolation of a 60-day cycle multiplies sampling error by ~8.5. Recommend the engine attach a
   confidence interval to the projection and suppress the warning until the interval's lower bound
   crosses the threshold, otherwise the app will cry wolf every cycle.
4. **Seasonality inside a 60-day window is large in Kerala.** A cycle spanning the pre-monsoon peak
   (Mar–May, heavy AC and fan load) into the monsoon will have a strongly declining daily profile;
   naive linear extrapolation from the first three weeks will over-project. Prefer a
   day-of-week-aware, recency-weighted rate over a flat cycle mean.
5. **Cycle length is not exactly 61 days** and reading dates drift. The engine must key off the
   actual previous-reading date, not a calendar assumption.
6. **Unverified: pro-rating for non-standard cycle lengths.** KSEB's schedule is understood to
   pro-rate slab limits when a billing period departs materially from the standard, but this was not
   confirmed. If it does pro-rate, a 68-day cycle gets a proportionately higher unit limit and the
   engine's threshold must move with it. **Flag for verification.**

---

## 6. Other line items on the bill

| Line item | Basis | Scales with consumption? | Grade |
|---|---|---|---|
| **Energy charge** | Slab table above | Yes — and discontinuously | A / B |
| **Fixed charge** | Per month, by slab and phase | Steps with slab; not continuous | C on values |
| **Electricity duty** | **10%** of energy charge, under the Kerala Electricity Duty Act, 1963 | Yes, proportionally | B |
| **Meter rent** | Flat per month; ~**₹6** single-phase, ~**₹15** three-phase | No | B |
| **Fuel surcharge (FCA / FPPCA)** | Paise per unit, approved by KSERC quarter by quarter | Yes, linearly | C on value |
| **Monthly minimum** | Floor on the bill for very low consumers | n/a | C |
| **GST** | **Not applicable to electricity supply** (exempt). May apply to some ancillary services | — | B |

Notes:

- **Electricity duty** is levied at **10% of the price of energy** on LT consumers other than public
  lighting, per the Kerala Electricity Duty Act, 1963. **⚠ Conflict:** some secondary sources
  describe the base as "energy + fixed + fuel surcharge" and one quotes 15%. The statutory language
  found ("10% of the price of energy indicated in the invoice") points to **energy charge only at
  10%**, which is what the worked examples below use. If the base turns out to include fixed charge
  and FCA the cliff delta grows slightly — the direction of the error is conservative for the
  warning, but verify before publishing rupee figures.
  Source: https://kseb.in/articledetail/eyJpdiI6IjBnZUVrWS9FeTg1c0JFZCtMMUZoTWc9PSIsInZhbHVlIjoiNVprT1hHQktHZWthMkhoNzBYeGVFUT09IiwibWFjIjoiNTZmOGJkNGVjYmU5NjhhNzg1MWFiMTk1YzYzOTYxMzVhODVlYTg3NTVjNjhiNmZlNTQ3Yjg0ZWM2ZTA0NjJlMCIsInRhZyI6IiJ9
- **Fuel surcharge** is a per-unit adder revised periodically by KSERC; it has historically ranged
  from a few paise to ~20 paise/unit and has sometimes been zero. **No current value could be
  confirmed.** Because it is per-unit, it scales the cliff slightly but does not change its shape.
  Model it as a configurable `Decimal` defaulting to zero, and label projections "excluding fuel
  surcharge" when unset.
- The tariff order's standard language is that *"meter rent, fuel surcharge ordered by the KSERC from
  time to time, and any other charges and levies as approved by the KSERC from time to time shall be
  levied in addition to the revised electricity charges."* Treat the engine's charge list as
  open-ended rather than closed.

---

## 7. Worked example 1 — monthly consumer, 249 vs 251 units

**This is the product's entire value proposition on this screen.** Single-phase, monthly billing,
rates effective 01.04.2025, duty at 10% of energy charge, fixed charge excluded (see §4).

### 249 units — telescopic

```
slab 1   0–50      50 units × 3.35  =    167.50
slab 2   51–100    50 units × 4.25  =    212.50
slab 3   101–150   50 units × 5.35  =    267.50
slab 4   151–200   50 units × 7.20  =    360.00
slab 5   201–249   49 units × 8.50  =    416.50
                                       ─────────
energy charge                          1,424.00
electricity duty @10%                    142.40
                                       ─────────
total (ex fixed charge, meter rent)    1,566.40
```

Effective average rate: 1,424.00 ÷ 249 = **₹5.72/unit**

### 251 units — non-telescopic, 251–300 band, ₹6.75/unit on ALL units

```
energy charge   251 units × 6.75    =  1,694.25      ← note: ALL 251 units, incl. the first 50
electricity duty @10%                    169.43
                                       ─────────
total (ex fixed charge, meter rent)    1,863.68
```

Effective average rate: 1,694.25 ÷ 251 = **₹6.75/unit** (by construction)

### The comparison

| | 249 units | 251 units | Difference |
|---|---|---|---|
| Energy charge | ₹1,424.00 | ₹1,694.25 | **+₹270.25** |
| Electricity duty (10%) | ₹142.40 | ₹169.43 | +₹27.03 |
| **Total** | **₹1,566.40** | **₹1,863.68** | **+₹297.28** |
| Effective ₹/unit | 5.72 | 6.75 | +1.03 |

**The headline number for the gauge: 2 extra units cost ₹297.28 — an effective marginal rate of
₹148.64 per unit, about 26× the average rate the consumer has been paying.**

Framed for the user: *"You are 2 units from a ₹297 step-up. Those 2 units cost ₹149 each."*

Contrast with the wrong (incremental) model, to show why this matters. Billing only the excess unit
at the higher rate — `telescopic(250) + 1 × 6.75` — gives an energy charge of ₹1,439.25, a delta of
just **₹15.25** against the 249-unit bill instead of the correct **₹270.25**. That understates the
cliff by **17.7×** (identically 17.7× with duty applied to both: ₹16.78 vs ₹297.28). If `tariff.py`
ever produces ~₹15 here, the non-telescopic branch is broken.

---

## 8. Worked example 2 — bi-monthly consumer, 498 vs 502 units

Same tariff, same assumptions, **bi-monthly cycle** so the telescopic limit is 500 units and slab
widths are doubled.

### 498 units bi-monthly — telescopic (monthly equivalent 249)

```
slab 1   0–100     100 units × 3.35  =    335.00
slab 2   101–200   100 units × 4.25  =    425.00
slab 3   201–300   100 units × 5.35  =    535.00
slab 4   301–400   100 units × 7.20  =    720.00
slab 5   401–498    98 units × 8.50  =    833.00
                                        ─────────
energy charge                           2,848.00
electricity duty @10%                     284.80
                                        ─────────
total (ex fixed charge, meter rent)     3,132.80
```

Cross-check of the invariant from §5: `2 × 1,424.00 = 2,848.00` ✓

### 502 units bi-monthly — non-telescopic (monthly equivalent 251 → 251–300 band → ₹6.75)

```
energy charge   502 units × 6.75     =  3,388.50
electricity duty @10%                     338.85
                                        ─────────
total (ex fixed charge, meter rent)     3,727.35
```

Cross-check: `2 × 1,694.25 = 3,388.50` ✓

### The comparison

| | 498 units | 502 units | Difference |
|---|---|---|---|
| Energy charge | ₹2,848.00 | ₹3,388.50 | **+₹540.50** |
| Electricity duty (10%) | ₹284.80 | ₹338.85 | +₹54.05 |
| **Total** | **₹3,132.80** | **₹3,727.35** | **+₹594.55** |

**4 extra units cost ₹594.55 — again ₹148.64 per marginal unit.** The per-unit penalty is identical
to the monthly case (as it must be, given the invariant), but the **absolute stake is double**, and
the consumer has a 60-day window in which to notice. This is the strongest case for the product.

Note also that the fixed charge on this bill is doubled (two months' worth), which is why a
bi-monthly bill looks alarming even before any cliff is crossed — worth a UI note so users don't
misattribute a normal doubled fixed charge to the slab warning.

---

## 9. Time-of-Day tariff

**Grade A that it exists and applies to domestic. Grade C on the current percentages and the
current eligibility threshold.**

### Legacy ToD (in force, long-standing)

- Established by **KSERC order dated 30.04.2013**, implemented via KSEB Board Order (CM) No. 1218/2013
  dated 03.06.2013, **effective 01.05.2013**.
- Applies to domestic consumers consuming **more than 500 units/month**.
- Three time zones, expressed as multipliers on the normal energy rate:

| Zone | Window | Multiplier |
|---|---|---|
| T1 — normal | 06:00–18:00 | 100% |
| T2 — peak | 18:00–22:00 | **120%** |
| T3 — off-peak | 22:00–06:00 | **90%** |

### Extension under the 05.12.2024 order

- The Dec 2024 order **extends ToD billing to domestic consumers above 250 units/month**, reported to
  affect **~7.87–7.90 lakh** consumers.
- One report describes the shift as triggered by sustaining **500+ units/month for six consecutive
  months**; another describes the threshold as 250 units/month. These are probably two different
  provisions (the trigger for compulsory migration vs. the eligibility band) but this was not
  resolved.
- **⚠ Conflicting percentages.** News coverage of the Dec 2024 order reports **+25% for peak
  (18:00–22:00)** and a **10% rebate for daytime (06:00–18:00)** — which contradicts the legacy
  120% / 100% / 90% structure. Both figures are in circulation. **Quote the range: peak surcharge is
  20–25%, off-peak/daytime rebate is 10%.**
- Separately, the order includes a **solar-linked daytime incentive: domestic consumers using up to
  250 units/month get a 10% reduction on daytime consumption**, reported to benefit ~5 lakh
  consumers. This interacts directly with the solar segment (§10).

### Mandatory or optional, and rollout status

- For consumers in the qualifying band **who have a ToD-capable or smart meter, it is applied — not
  opt-in**. ToD meters were already installed at ~5 lakh domestic premises consuming >250 units/month
  while those consumers continued to receive ordinary telescopic bills; the order closes that gap.
- Rollout is therefore **gated on metering**, and proceeds with the smart-meter programme. KSERC has
  approved smart prepaid billing for LT government consumers and directed KSEBL to file a separate
  petition for Phase II. **No confirmation was found that domestic ToD is fully live statewide as of
  mid-2026.** Treat ToD as a per-consumer capability to be detected, not assumed.

Sources: https://www.onmanorama.com/news/kerala/2024/12/11/kerala-electricity-rates-peak-hour-charges-increase.html ·
https://thesouthfirst.com/kerala/keralas-tod-tariff-promises-behavioral-shift-in-energy-use-but-may-singe-over-7-lakh-consumers/ ·
https://solarquarter.com/2024/12/11/keralas-revised-electricity-tariff-promotes-solar-energy-and-supports-vulnerable-groups/ ·
https://www.mercomindia.com/kerala-approves-smart-prepaid-billing-for-government-consumers

### Implication for the engine

ToD does **not** replace the slab structure — it re-prices units within it. The slab/cliff logic and
the ToD logic compose. Keep them as separate stages: determine slab and rate from total units, then
apply the ToD multiplier per unit by timestamp. A consumer on ToD who is also near the cliff faces
both effects at once, and the app should show the slab warning first — it is the larger number.

---

## 10. Solar and net metering

**Relevant because NRI property owners with rooftop solar are a target segment.**
**Grade A on mechanism, Grade C on settlement values, and one open question that materially affects
the gauge.**

### How it works

- Kerala uses **net metering**: a bidirectional meter records import and export, and the consumer is
  billed on **net import = import − export**.
- Surplus export **banks as credit** and carries forward across billing cycles.
- **⚠ Settlement conflict.** Sources give two different annual settlement regimes: (a) settlement
  year 1 October–30 September with unused credit paid at APPC, quoted as **₹3.5–4.5/unit**; and
  (b) settlement on **31 March at ₹3.15/unit**, credited to the account or against arrears. These may
  reflect different policy vintages. **Do not state a settlement rate in the product without
  verification.**

### The thing that changes the slab arithmetic

**KSERC has upheld that fixed charges for domestic rooftop-solar prosumers are levied on TOTAL
consumption, not on net import** — where total consumption includes grid import, **self-generation
consumed on the premises**, and banked energy. The Commission found no illegality in KSEBL's
practice and introduced an **alternative option to pay fixed charges based on connected load**
instead.

Source: https://www.mercomindia.com/kerala-upholds-levy-of-fixed-charges-on-domestic-rooftop-solar-prosumers

Effectively: `total_consumption = solar_generation + import − export`, and the **fixed charge** slab
is chosen from that figure, not from net import.

### 🚩 Open question that must be resolved before shipping the gauge to solar customers

**Does the 250-unit telescopic/non-telescopic determination follow NET IMPORT or TOTAL CONSUMPTION?**

The evidence found says the **energy charge** is computed on net import, while the **fixed charge**
is computed on total consumption. If that asymmetry is real, the gauge should track net import. But
the two are settled by different logic in the same bill, and a prosumer can easily sit at 240 units
net import while consuming 400 units total — the two answers put them on opposite sides of the
cliff. **This was not confirmed and is the highest-value open question in this document for the solar
segment.** Until it is resolved, the engine should compute both and the app should not show a
confident single projection to a net-metered consumer.

### Engineering consequence — what the hub must measure

This is a hardware/telemetry requirement, not just a tariff one:

- The billed quantity is **net import at the KSEB meter**. A CT clamp measuring **household load**
  will read solar self-consumption as consumption, and will **over-count relative to the bill** for
  any solar home — potentially by a very large margin.
- Therefore the tariff engine's input for a solar property must come from a **net/bidirectional
  measurement at the service entrance** (signed power, import and export accumulated separately), or
  from the inverter's export figure combined with a load measurement.
- Sensor topology should be an explicit field on the consumer profile
  (`has_solar`, `measures_net_import`), and the projection should refuse to run — rather than run
  wrong — when a solar property is only instrumented for gross load.

### Direction of the solar effect

Solar generally **pushes consumers away from the cliff** (export offsets import), and the 10%
daytime rebate for sub-250-unit consumers (§9) reinforces that. But generation is strongly seasonal
in Kerala — high in Dec–Mar, heavily suppressed during the June–September monsoon — so a solar home
that comfortably clears the cliff in February can cross it in July with unchanged habits. **Solar
consumers need the warning more in the monsoon, and a projection model trained on dry-season data
will badly under-project monsoon import.** This is a genuine product feature, not just a caveat.

---

## 11. Must-verify list before any rupee figure reaches a customer

Ordered by damage if wrong:

1. **Non-telescopic band rates**, especially the 251–300 rate (₹6.40 vs ₹6.75) — directly sets the
   cliff delta, the headline number on the screen. *Range if unresolved: ₹6.40–6.75.*
2. **Which telescopic set is current** (3.35/4.25/5.35/7.20/8.50 vs 3.25/4.05/5.10/6.95/8.20).
3. **Whether the slab determination for net-metered prosumers uses net import or total consumption** (§10).
4. **Fixed charge table** by slab and phase — currently unusable (§4).
5. **Electricity duty base** — 10% of energy charge vs 10% of energy + fixed + FCA vs 15%.
6. **Slab pro-rating for non-standard billing-cycle lengths** (§5, item 6).
7. **Current fuel surcharge** in paise/unit.
8. **ToD percentages and current eligibility threshold** (§9).
9. Whether any **protective provision** caps the cliff (i.e. a rule that a consumer just above a
   boundary never pays more than one just below). **No such provision was found, and the cliff is
   widely reported as real** — but its absence was not positively confirmed from the schedule.

---

## 12. Data structure sketch for `hub/veyviz_agent/tariff.py`

Designed so that (a) every constant is versioned and dated, (b) unverified values are explicit rather
than silently assumed, and (c) the telescopic/non-telescopic distinction cannot be conflated.

```python
"""KSEB LT-1A domestic tariff engine. See docs/kseb-tariff.md."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum

D = Decimal


class Phase(Enum):
    SINGLE = 1
    THREE = 3


class CycleType(Enum):
    MONTHLY = 1
    BI_MONTHLY = 2          # value doubles as the slab-boundary scaling factor


@dataclass(frozen=True)
class TelescopicSlab:
    """Rate applies ONLY to units falling inside this slab."""
    upto_units: int          # inclusive upper bound, monthly-equivalent
    rate: Decimal            # Rs per unit


@dataclass(frozen=True)
class NonTelescopicBand:
    """Rate applies to EVERY unit consumed, not just the excess. See docs section 3."""
    upto_units: int | None   # inclusive upper bound; None = unbounded
    rate: Decimal            # Rs per unit, applied to total consumption


@dataclass(frozen=True)
class TariffOrder:
    order_ref: str                       # "KSERC OP No. 18/2023 dated 05.12.2024"
    source_url: str
    effective_from: date
    effective_to: date | None

    telescopic_limit: int                # 250 units/month — the cliff
    telescopic_slabs: tuple[TelescopicSlab, ...]
    non_telescopic_bands: tuple[NonTelescopicBand, ...]

    duty_rate: Decimal                   # 0.10 of energy charge
    meter_rent: dict[Phase, Decimal]     # flat Rs/month

    # Unverified -> None. Callers MUST handle None by disclosing the omission
    # rather than substituting a guess. See docs sections 4 and 6.
    fixed_charges: dict[Phase, tuple[tuple[int, Decimal], ...]] | None = None
    fuel_surcharge_per_unit: Decimal | None = None

    verified_against_gazette: bool = False


KSERC_2024_12_05__STEP2 = TariffOrder(
    order_ref="KSERC OP No. 18/2023, order dated 05.12.2024 (second-step rates)",
    source_url="https://www.erckerala.org/details?id=3",
    effective_from=date(2025, 4, 1),
    effective_to=date(2027, 3, 31),
    telescopic_limit=250,
    telescopic_slabs=(
        TelescopicSlab(50,  D("3.35")),
        TelescopicSlab(100, D("4.25")),
        TelescopicSlab(150, D("5.35")),
        TelescopicSlab(200, D("7.20")),
        TelescopicSlab(250, D("8.50")),
    ),
    non_telescopic_bands=(
        NonTelescopicBand(300,  D("6.75")),   # <-- lowest-confidence number here
        NonTelescopicBand(350,  D("7.60")),
        NonTelescopicBand(400,  D("7.95")),
        NonTelescopicBand(500,  D("8.25")),
        NonTelescopicBand(None, D("9.20")),
    ),
    duty_rate=D("0.10"),
    meter_rent={Phase.SINGLE: D("6"), Phase.THREE: D("15")},
    fixed_charges=None,                   # see docs section 4 — sources irreconcilable
    fuel_surcharge_per_unit=None,
    verified_against_gazette=False,
)


def energy_charge(units: int, order: TariffOrder, cycle: CycleType) -> Decimal:
    """Energy charge for `units` consumed over one billing cycle.

    Slab boundaries scale with cycle length: a bi-monthly consumer gets a
    500-unit telescopic limit. Scaling boundaries (rather than halving units)
    avoids fractional-unit rounding. See docs section 5.
    """
    n = cycle.value
    if units <= order.telescopic_limit * n:
        total, lower = D(0), 0
        for slab in order.telescopic_slabs:
            upper = slab.upto_units * n
            if units <= lower:
                break
            total += min(units, upper) - lower) * slab.rate  # noqa: E999 - see note
            lower = upper
        return total

    # Non-telescopic: ONE rate over ALL units. Never `units - limit`.
    for band in order.non_telescopic_bands:
        if band.upto_units is None or units <= band.upto_units * n:
            return units * band.rate
    raise AssertionError("unbounded band missing")


def next_boundary(units: int, order: TariffOrder, cycle: CycleType) -> int | None:
    """The next consumption level at which the bill steps discontinuously.

    NOT hardcoded to 250: the 300/350/400/500 band edges are cliffs too, and
    the 500 edge is the steepest in the tariff. See docs section 3.
    """
    n = cycle.value
    edges = [order.telescopic_limit * n]
    edges += [b.upto_units * n for b in order.non_telescopic_bands
              if b.upto_units is not None]
    return next((e for e in sorted(edges) if e > units), None)


def crossing_cost(units: int, order: TariffOrder, cycle: CycleType) -> Decimal | None:
    """Rupee cost of the next boundary crossing, energy charge + duty.

    This is the number on the gauge.
    """
    edge = next_boundary(units, order, cycle)
    if edge is None:
        return None
    before = energy_charge(edge, order, cycle)
    after = energy_charge(edge + 1, order, cycle)
    return (after - before) * (D(1) + order.duty_rate)
```

> The `min(units, upper) - lower) * slab.rate` line above has a deliberate paren typo carried from
> sketching — write it as `total += (min(units, upper) - lower) * slab.rate`. Left visible so the
> sketch is not pasted in unread.

### Test fixtures for `slab_crossing_warning`

**All values PROVISIONAL** — they follow from the Grade B rates and will move if §11 item 1 or 2
resolves differently. Assert on them, but keep them in one fixture module so a rate correction is a
one-file change.

```python
# monthly, single phase, rates eff. 01.04.2025, energy charge only
ENERGY_249_MONTHLY = D("1424.00")
ENERGY_251_MONTHLY = D("1694.25")
DELTA_249_251_WITH_DUTY = D("297.28")     # 1863.68 - 1566.40

# bi-monthly
ENERGY_498_BIMONTHLY = D("2848.00")
ENERGY_502_BIMONTHLY = D("3388.50")
DELTA_498_502_WITH_DUTY = D("594.55")     # 3727.35 - 3132.80

# boundary deltas, energy charge only (see docs section 3)
CLIFFS_MONTHLY = {250: D("261.75"), 300: D("262.60"), 350: D("130.45"),
                  400: D("128.25"), 500: D("484.20")}
```

Recommended regression assertions:

- `energy_charge(251) == 251 * 6.75` — proves the non-telescopic branch bills **all** units.
- `energy_charge(251) - energy_charge(250)` is **≈ ₹262, not ≈ ₹15** — catches the incremental-model bug.
- `energy_charge_bimonthly(U) == 2 * energy_charge_monthly(U // 2)` for even `U` — the §5 invariant.
- `energy_charge(250) == 1432.50` and `energy_charge(50) == 167.50` — anchors the telescopic table.
- `next_boundary(495, MONTHLY) == 500` — proves the gauge is not hardcoded to 250.

---

## 13. Source list

Primary (identified but **not retrievable** from this environment — all returned HTTP 403):

- KSERC tariff orders index — https://www.erckerala.org/details?id=3
- KSERC Schedule of Tariff and Terms and Conditions for Retail Supply — https://dev.erckerala.org/api/storage/orders/vnp1XnN5z47r0dCh18rj3s2e1q2utii3T8AtwUMm.pdf
- KSERC Order OP No. 18/2023, 05.12.2024 — https://dev.erckerala.org/api/storage/orders/DHbrNDrCvxmdGffDdSjHklbBvcbgp7RRxXEdQPSl.pdf
- KSEB Tariff Revision Circular 2025‑2027 — https://kseb.in/uploads/Downloadtemsuppy/Tariff%20Revision%20Circular%202025-2027-17429697391004759589.pdf
- KSEB Tariff Revision 2024‑25 Office Order — https://kseb.in/uploads/Downloadtemsuppy/Tariff%20Revision%20-2024-25%20-%20Office%20Order-17352094201031750124.pdf
- KSEB fuel surcharge page — https://kseb.in/articledetail/eyJpdiI6IjBnZUVrWS9FeTg1c0JFZCtMMUZoTWc9PSIsInZhbHVlIjoiNVprT1hHQktHZWthMkhoNzBYeGVFUT09IiwibWFjIjoiNTZmOGJkNGVjYmU5NjhhNzg1MWFiMTk1YzYzOTYxMzVhODVlYTg3NTVjNjhiNmZlNTQ3Yjg0ZWM2ZTA0NjJlMCIsInRhZyI6IiJ9

Secondary — news and analysis:

- Deccan Herald, 16 paise hike + 12 paise next FY — https://www.deccanherald.com/india/kerala/electricity-charges-in-kerala-increased-by-16-paise-per-unit-another-12-paise-hike-next-fy-3306951
- Onmanorama, Kerala hikes power tariff by 16 paise — https://www.onmanorama.com/news/kerala/2024/12/06/kerala-electriicty-rate-go-up-revised-tariff-rate.html
- Onmanorama, KSEB hikes tariff for second time in 4 months — https://www.onmanorama.com/news/kerala/2025/06/05/kseb-tariff-hike-april.html
- Onmanorama, ToD billing to affect 7.90 lakh consumers — https://www.onmanorama.com/news/kerala/2024/12/11/kerala-electricity-rates-peak-hour-charges-increase.html
- The South First, Kerala ToD tariff — https://thesouthfirst.com/kerala/keralas-tod-tariff-promises-behavioral-shift-in-energy-use-but-may-singe-over-7-lakh-consumers/
- SolarQuarter, revised tariff promotes solar — https://solarquarter.com/2024/12/11/keralas-revised-electricity-tariff-promotes-solar-energy-and-supports-vulnerable-groups/
- Mercom India, fixed charges on rooftop solar prosumers upheld — https://www.mercomindia.com/kerala-upholds-levy-of-fixed-charges-on-domestic-rooftop-solar-prosumers
- Mercom India, smart prepaid billing approved — https://www.mercomindia.com/kerala-approves-smart-prepaid-billing-for-government-consumers
- TeamLease RegTech, retail supply tariff summary — https://teamleaseregtech.com/updates/article/37761/kerc-issued-electricity-tariff-and-terms-for-retail-supply/
- Onmanorama, Nov 2023 revision (historical baseline) — https://www.onmanorama.com/news/kerala/2023/11/02/electricity-price-hike-in-kerala-bpl-consumers-excluded.html

Secondary — tariff calculators (used for rate tables; **individually unreliable, cited only where several agree**):

- https://ksebbillcalculator.pages.dev/
- https://billunits.in/state-calculators/kseb-bill-calculator/
- https://electricitybillcalculator.in/kseb-bill-calculator/
- https://electricitybillcalculator.in/kerala-electricity-bill-calculator/
- https://desiutility.com/electricity/tariffs/kseb
- https://tnebcalculator.com/blog/kseb-electricity-tariff-slabs
- https://electricbilltool.com/kseb-bill-calculator/
- https://www.techulator.com/resources/14164-KSEB-electricity-tariff-and-slab-in-Kerala.aspx
- https://www.ensembleelectric.com/post/a-simple-guide-to-understanding-kseb-electricity-tariff-revisions-from-2025-to-2027
