"""Previous-sale pairing and profit estimates for the band drill-down (pure, no IO).

URA's transaction records carry **no unit number** — only the strata area and a
five-floor range. So "this unit's previous sale" can only be inferred: the most
recent earlier transaction in the same development with the same area and the
same floor range. Where several units share that layout and floor range, the
match is one of them, and `candidates` says how many it could have been — the
caller must show that rather than present an inferred match as a fact.

Each earlier sale is claimed by at most one later sale (sales are walked
oldest-first), so a unit's chain 2022 → 2024 → 2026 pairs as 2024←2022 and
2026←2024 instead of both later sales reaching back to the same one.

The previous sale must also fall inside URA's own window (~5 years): a resale
of a unit bought before it has no match, which is not the same as no profit.

Net profit is an **estimate** for a Singapore-citizen buyer on their first
property: buyer's stamp duty at the purchase, seller's stamp duty if sold inside
the holding period, agent commission on the sale and legal fees on both sides.
ABSD, mortgage interest, renovation, property tax and maintenance fees are not
deducted — none of them is knowable from the transaction record.
"""

from datetime import datetime

AGENT_COMMISSION_PCT = 2.0      # seller's agent, on the sale price, before GST
LEGAL_FEE = 3000                # conveyancing, per side (buy + sell)
MIN_ANNUALISE_MONTHS = 12       # contract dates are month-granular: ±1 month on a
                                # 3-month hold is ±33% of it, so shorter holds aren't annualised

PROFIT_NOTE = (
    "Previous sale is inferred: URA records have no unit number, so it is the latest "
    "earlier sale of the same size on the same floor range, within URA's ~5-year record. "
    "Net estimate deducts buyer's stamp duty, seller's stamp duty (if applicable), "
    f"{AGENT_COMMISSION_PCT:g}% + GST agent commission and S${LEGAL_FEE:,} legal fees each side; "
    "it assumes a Singapore citizen with no ABSD and excludes mortgage interest, "
    "renovation, property tax and maintenance. Holds under a year are not annualised."
)


# ── Stamp duties ──────────────────────────────────────────────────────────────

# (date the schedule took effect, [(band width, rate), ...]) — residential BSD.
_BSD_SCHEDULES = [
    (datetime(1900, 1, 1), [(180_000, .01), (180_000, .02), (None, .03)]),
    (datetime(2018, 2, 20), [(180_000, .01), (180_000, .02), (640_000, .03), (None, .04)]),
    (datetime(2023, 2, 15), [(180_000, .01), (180_000, .02), (640_000, .03),
                             (500_000, .04), (1_500_000, .05), (None, .06)]),
]

# (date the regime took effect, rates by year of holding) — residential SSD.
_SSD_REGIMES = [
    (datetime(1900, 1, 1), [.16, .12, .08, .04]),   # 14 Jan 2011 – 10 Mar 2017
    (datetime(2017, 3, 11), [.12, .08, .04]),
    (datetime(2025, 7, 4), [.16, .12, .08, .04]),
]


def _regime(table, when: datetime):
    current = table[0][1]
    for start, value in table:
        if when >= start:
            current = value
    return current


def buyer_stamp_duty(price: float, bought: datetime) -> float:
    """Residential BSD on `price` under the schedule in force on `bought`."""
    duty, rest = 0.0, price
    for width, rate in _regime(_BSD_SCHEDULES, bought):
        slab = rest if width is None else min(rest, width)
        duty += slab * rate
        rest -= slab
        if rest <= 0:
            break
    return round(duty)


def seller_stamp_duty(price: float, bought: datetime, months_held: int) -> float:
    """Residential SSD, keyed to the regime in force when the unit was *bought*.

    A hold of exactly 12 months counts as "within 1 year" — contract dates carry
    only the month, so the boundary case is genuinely unknown and the cautious
    reading is the one that charges the duty."""
    rates = _regime(_SSD_REGIMES, bought)
    year = max(0, (months_held - 1) // 12) if months_held > 0 else 0
    return round(price * rates[year]) if year < len(rates) else 0


def gst_rate(when: datetime) -> float:
    if when >= datetime(2024, 1, 1):
        return .09
    if when >= datetime(2023, 1, 1):
        return .08
    return .07


# ── Profit ────────────────────────────────────────────────────────────────────

def months_between(earlier: datetime, later: datetime) -> int:
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


def _annualised(ratio: float, months: int) -> float | None:
    if months < MIN_ANNUALISE_MONTHS or ratio <= 0:
        return None
    return round((ratio ** (12 / months) - 1) * 100, 1)


def profit_summary(buy_price: float, bought: datetime,
                   sell_price: float, sold: datetime) -> dict:
    """Gross and estimated net profit on one buy → sell, with annualised rates.

    Annualised figures are compound (CAGR). Net annualised is measured on the
    cash actually out of pocket: (sale − selling costs) ÷ (price + buying costs)."""
    months = months_between(bought, sold)
    bsd = buyer_stamp_duty(buy_price, bought)
    ssd = seller_stamp_duty(sell_price, bought, months)
    commission = round(sell_price * AGENT_COMMISSION_PCT / 100 * (1 + gst_rate(sold)))
    buy_cost = buy_price + bsd + LEGAL_FEE
    sell_net = sell_price - ssd - commission - LEGAL_FEE

    gross = sell_price - buy_price
    net = sell_net - buy_cost
    return {
        "holding_months": months,
        "gross": round(gross),
        "gross_pct": round(gross / buy_price * 100, 1),
        "gross_annual_pct": _annualised(sell_price / buy_price, months),
        "net": round(net),
        "net_pct": round(net / buy_cost * 100, 1),
        "net_annual_pct": _annualised(sell_net / buy_cost, months),
        "costs": {"bsd": bsd, "ssd": ssd, "commission": commission,
                  "legal": 2 * LEGAL_FEE},
    }


# ── Pairing ───────────────────────────────────────────────────────────────────

def _unit_key(t: dict):
    return (t.get("area_sqm"), t.get("floor_range"))


def attach_previous_sales(txns: list[dict]) -> list[dict]:
    """Add `prev` and `profit` to every transaction (None where there is none).

    `txns` are `ura._txn_entry` dicts for ONE development (any order); they are
    annotated in place and returned. New sales are never given a previous sale —
    by definition there is none — but they are what most resales pair back to.
    """
    order = sorted(
        (t for t in txns if t.get("contract_date_parsed")),
        key=lambda t: t["contract_date_parsed"],
    )
    unclaimed: dict = {}            # unit key → earlier sales not yet paired, oldest first
    for t in txns:
        t["prev"] = None
        t["profit"] = None

    i = 0
    while i < len(order):
        # A month's sales can't pair with each other (their order inside the
        # month is unknown), so pair the whole month before releasing it.
        month = order[i]["contract_date_parsed"]
        batch = []
        while i < len(order) and order[i]["contract_date_parsed"] == month:
            batch.append(order[i])
            i += 1
        for t in batch:
            if t.get("type_of_sale") == "New Sale":
                continue
            pool = unclaimed.get(_unit_key(t))
            if not pool:
                continue
            candidates = len(pool)
            p = pool.pop()          # the most recent earlier sale
            t["prev"] = {
                "price": p["price"],
                "psf": p["psf"],
                "contract_date_display": p["contract_date_display"],
                "type_of_sale": p["type_of_sale"],
                "candidates": candidates,
            }
            t["profit"] = profit_summary(p["price"], p["contract_date_parsed"],
                                         t["price"], t["contract_date_parsed"])
        for t in batch:
            unclaimed.setdefault(_unit_key(t), []).append(t)
    return txns
