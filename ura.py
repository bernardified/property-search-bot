import os
import difflib
import logging
import requests
from dotenv import load_dotenv
from datetime import datetime
from cache.cache_ura import (get_ura_data, get_project_index, get_projects_at,
                             get_pipeline, oldest_contract_date)
from utils import (SIZE_BANDS, get_band, sqm_to_sqft, parse_float, parse_mmyy_date,
                   format_mmyy_date, fit_price_trend)

logger = logging.getLogger(__name__)

load_dotenv()

URA_API_KEY = os.getenv("URA_API_KEY")

AMBIGUITY_THRESHOLD = 0.15   # if 2+ projects score within this of best, surface all for user to choose
MIN_AMBIGUITY_SCORE = 0.85   # only run ambiguity check when best match is already strong; below this, weak matches produce too many false positives

# Words stripped from the user's query before word-match scoring.
# These are generic property-type suffixes and articles that appear in hundreds of
# projects and carry no discriminative signal — keeping them would inflate the score
# of every project sharing the suffix (e.g. "highpark residences" scoring 0.70 for
# all 289 "*RESIDENCES" projects).
# NOT included: location words (PARK, GARDENS, HILL, VIEW, COURT, ESTATE) because
# they ARE the key identifier in names like "CHUAN PARK" or "HORIZON GARDENS".
SEARCH_STOPWORDS = frozenset({
    "RESIDENCES", "RESIDENCE",
    "APARTMENTS", "APARTMENT",
    "RESIDENTIAL",
    "CONDOMINIUM", "CONDOMINIUMS",
    "SUITES",
    "MANSIONS", "MANSION",
    "VILLAS", "VILLA",
    "LODGE",
    "THE",
})


# Shared utilities imported from utils.py


# API calls are handled by cache_ura.py — data is served from local cache


def get_project_info(project_name: str, pipeline_data: list) -> dict:
    """
    Look up a project in the pipeline data.
    Returns totalUnits and expectedTOPYear if found.
    Falls back to None if not found (completed project).
    """
    search = project_name.upper().strip()
    for item in pipeline_data:
        name = item.get("project", "").upper().strip()
        if search in name or name in search:
            return {
                "total_units": item.get("totalUnits"),
                "expected_top": item.get("expectedTOPYear"),
            }
    return {"total_units": None, "expected_top": None}





def score_name_match(search_name: str, project_name: str) -> float:
    """
    Score how well a project name matches a search term (0.0–1.0).

    Single source of truth for development-name matching — used by both the
    transaction search (_collect_matched_transactions) and the rental matcher
    (rental.find_rental_project) so a name resolves to the SAME development on
    both the sale and rental sides.

    Scoring tiers:
      1.0     — exact match (search == project name)
      0.95    — search is a substring of project (e.g. "MARINA BAY" in "MARINA BAY RESIDENCES")
      0.7–0.9 — project is a substring of search, length-weighted (user typed extra words)
      0.85    — all significant search words found in project name (stopwords excluded)
      0.6+    — partial word overlap
      <0.6    — fuzzy character similarity (difflib ratio)
    """
    pn = project_name.upper().strip()
    sn = search_name.upper().strip()

    # Exact match
    if sn == pn:
        return 1.0

    # Search term is contained within project name (e.g. "THE SAIL" in "THE SAIL @ MARINA BAY")
    if sn in pn:
        return 0.95

    # Project name is contained within search term
    # Lower score — user typed extra words that aren't in the project name
    # e.g. "FAR HORIZON GARDENS" contains "HORIZON GARDENS" — wrong match
    if pn in sn:
        # Reward closer length match — longer project name = better match
        length_ratio = len(pn) / len(sn)
        return 0.7 + (0.2 * length_ratio)  # 0.7–0.9 range

    # All search words found in project name (stopwords excluded)
    search_words = [w for w in sn.split() if len(w) > 2 and w not in SEARCH_STOPWORDS]
    if search_words:
        found = sum(1 for w in search_words if w in pn)
        if found == len(search_words):
            return 0.85
        if found > 0:
            return 0.6 + (0.2 * found / len(search_words))

    # Fuzzy character similarity
    return difflib.SequenceMatcher(None, sn, pn).ratio()


def _collect_matched_transactions(development_name: str,
                                  from_index: bool = False) -> dict:
    """
    Fuzzy-match a development name against the URA cache and collect every
    transaction across all matched blocks.

    Shared by search_property() and price_trend() so the matching/ambiguity
    logic lives in exactly one place.

    `from_index` picks where the projects come from, not what is returned —
    both paths score the same names by the same rules and answer identically.
    Default (False) is the whole cache via get_ura_data(): what the bot has
    loaded anyway for browse-by-district, and what tests inject by patching
    that one function. True reads cache_ura's name index and then only the
    winner's own document — ~1MB against ~31MB on the wire and ~240MB of
    Python. The webapp passes it because its container cannot afford the
    latter; see cache_ura's lean-read note.

    Returns one of:
      {"error": str}                      — no usable match
      {"ambiguous": True, "candidates": …} — several close matches, ask user
      {"matched_transactions": [...],      — success
       "matched_project_name": str, "street": str,
       "fuzzy_match": str|None, "alternatives": [...]}
    """
    # Scoring only ever reads a project's NAME, so the index is enough to do
    # it with; each row also carries where its project sits, so the winner's
    # transactions are one document further on. A stale or missing index falls
    # back to the full load — which is also the path that refreshes it.
    index = get_project_index() if from_index else None
    if index is not None:
        candidates = index
    else:
        candidates, _pipeline_data = get_ura_data()
    if not candidates:
        return {"error": "Could not load URA transaction data. Please try again later."}

    search_name = development_name.upper().strip()
    matched_transactions = []

    # Score each project against the search term using the shared matcher
    # (see score_name_match for the tier breakdown). Collect all above threshold.
    scored = []
    for project in candidates:
        project_name = project.get("project", "").upper().strip()
        if not project_name:
            continue
        # URA tags an en-bloc'd building with a "(DEMOLISHED)" suffix while its
        # redevelopment carries the same base name (e.g. "CHUAN PARK" new launch +
        # "CHUAN PARK (DEMOLISHED)" old resales). The defunct building is a separate
        # development — don't let its old transactions merge into the live project
        # (they would wrongly flip has_secondary_market and pollute the price trend).
        # Only include it if the user explicitly searched for the demolished block.
        if "DEMOLISHED" in project_name and "DEMOLISHED" not in search_name:
            continue
        score = score_name_match(search_name, project_name)
        if score >= 0.6:
            scored.append((score, project))

    if not scored:
        return {"error": f'No transactions found for "{development_name}".\nTip: Try the official URA project name, e.g. "The Sail" or "Parc Esta".'}

    scored.sort(key=lambda x: x[0], reverse=True)
    best_score = scored[0][0]

    # Ambiguity check: multiple strong projects score closely and no exact match.
    # MIN_AMBIGUITY_SCORE guard prevents firing on weak/partial matches (e.g.
    # "highpark residences" scoring 0.78 against hundreds of "RESIDENCES" projects).
    if MIN_AMBIGUITY_SCORE <= best_score < 1.0:
        close_candidates = [p for s, p in scored if s >= best_score - AMBIGUITY_THRESHOLD]
        if len(close_candidates) >= 2:
            return {
                "ambiguous": True,
                "candidates": [
                    {"project": p.get("project", ""), "street": p.get("street", "")}
                    for p in close_candidates[:5]
                ],
            }

    if best_score >= 0.9:
        # Take all projects at the top score (handles multi-block developments)
        top_projects = [p for s, p in scored if s >= 0.9]
    else:
        # Take single best match
        top_projects = [scored[0][1]]

    # Index rows hold no transactions — fetch the winners' own documents now
    # that scoring has picked them (one read per chunk they sit in).
    if index is not None:
        top_projects = get_projects_at(top_projects)
        if not top_projects:
            return {"error": "Could not load URA transaction data. Please try again later."}

    for project in top_projects:
        for txn in project.get("transaction", []):
            matched_transactions.append({
                "project": project.get("project", ""),
                "street": project.get("street", ""),
                "txn": txn,
            })

    if not matched_transactions:
        return {"error": f'No transactions found for "{development_name}".\nTip: Try the official URA project name, e.g. "The Sail" or "Parc Esta".'}

    # If it was a fuzzy match, note the actual name found
    # Only flag as fuzzy match if the user's search words are NOT all found in the result
    # e.g. "srgn" matched "SERANGOON" — no warning needed, result is clearly correct
    # e.g. "residnces" matched "RESIDENCES" — warn because it was a typo correction
    matched_project_name = top_projects[0].get("project", "").upper()
    search_words = [w for w in search_name.split() if len(w) > 2 and w not in SEARCH_STOPWORDS]
    all_words_found = all(w in matched_project_name for w in search_words)
    fuzzy_name = matched_project_name if (best_score < 0.9 and not all_words_found) else None

    # Collect top 3 alternative matches (excluding the chosen one) for "Did you mean?" flow
    alternatives = [
        p.get("project", "")
        for s, p in scored
        if p.get("project", "").upper() != matched_project_name
    ][:3]

    return {
        "matched_transactions": matched_transactions,
        "matched_project_name": matched_transactions[0]["project"],
        "street": matched_transactions[0]["street"],
        "fuzzy_match": fuzzy_name,
        "alternatives": alternatives,
    }


def _txn_entry(item: dict) -> tuple[str, dict] | None:
    """Parse one matched transaction into its (size band, display entry).

    Returns None for records the band views can't use — landed/non-strata
    stock, or a missing area, band or price. Shared by search_property() and
    band_transactions() so the latest-per-band summary and the full drill-down
    can never disagree about what a transaction is.
    """
    txn = item["txn"]

    # Skip landed / non-strata (no floor range for strata, but area should be reasonable)
    property_type = txn.get("propertyType", "")
    if any(t in property_type.lower() for t in ["detached", "terrace", "bungalow"]):
        return None

    area_sqm = parse_float(txn.get("area", 0))
    if area_sqm is None or area_sqm <= 0:
        return None

    area_sqft = sqm_to_sqft(area_sqm)
    band = get_band(area_sqft)
    if not band:
        return None

    price = parse_float(txn.get("price", 0))
    if not price:
        return None

    contract_date_raw = txn.get("contractDate", "")
    return band, {
        "project": item["project"],
        "street": item["street"],
        "contract_date_raw": contract_date_raw,
        "contract_date_parsed": parse_mmyy_date(contract_date_raw),
        "contract_date_display": format_mmyy_date(contract_date_raw),
        "price": price,
        "psf": round(price / area_sqft) if area_sqft > 0 else None,
        "area_sqft": round(area_sqft),
        "area_sqm": area_sqm,
        "floor_range": txn.get("floorRange", "-"),
        "type_of_sale": _sale_type_label(txn.get("typeOfSale", "")),
        "property_type": property_type,
        "tenure": txn.get("tenure", ""),
    }


def band_transactions(development_name: str, band_label: str,
                      from_index: bool = False) -> dict:
    """Every transaction in one size band, newest first.

    search_property() keeps only the latest sale per band — enough for the
    summary chart, but it can't answer "what else traded in this band?".
    This is that list, fetched on demand so the property payload stays small.
    """
    matched = _collect_matched_transactions(development_name, from_index)
    if "error" in matched or "ambiguous" in matched:
        return matched

    txns = []
    for item in matched["matched_transactions"]:
        parsed = _txn_entry(item)
        if parsed and parsed[0] == band_label:
            txns.append(parsed[1])

    # Newest first. URA occasionally ships an unparseable contractDate; those
    # sort last rather than raising on a None-to-None comparison.
    txns.sort(key=lambda t: t["contract_date_parsed"] or datetime.min, reverse=True)

    return {
        "development": matched["matched_project_name"],
        "band": band_label,
        "transactions": txns,
        "count": len(txns),
    }


def search_property(development_name: str, from_index: bool = False) -> dict:
    """
    Search for the latest transaction per size band for a given development.
    Uses local cache — instant response after first load.
    """
    matched = _collect_matched_transactions(development_name, from_index)
    if "error" in matched or "ambiguous" in matched:
        return matched

    matched_transactions = matched["matched_transactions"]
    fuzzy_name = matched["fuzzy_match"]
    alternatives = matched["alternatives"]
    # Function-local, as liquidity.py's own orchestrator does it: the pure
    # math there stays importable without dragging the cache stack in.
    from liquidity import cache_oldest_date, resolve_total_units
    if from_index:
        # One document each rather than the whole cache: the project's
        # under-construction status, and the start of URA's window (the trust
        # anchor the unit-count tiers need). Its transactions are already read.
        pipeline_data = get_pipeline()
        oldest_txn_date = oldest_contract_date()
    else:
        all_results, pipeline_data = get_ura_data()
        oldest_txn_date = cache_oldest_date(all_results)

    # Find the latest transaction per size band
    band_latest = {}
    band_psf_list = {}    # band -> list of PSF values in last 12 months
    band_price_list = {}  # band -> list of prices in last 12 months (for avg price)

    for item in matched_transactions:
        parsed = _txn_entry(item)
        if not parsed:
            continue
        band, entry = parsed
        price = entry["price"]
        psf = entry["psf"]
        contract_date_parsed = entry["contract_date_parsed"]

        if band not in band_latest:
            band_latest[band] = entry
        else:
            existing = band_latest[band]["contract_date_parsed"]
            new = contract_date_parsed
            if new and (not existing or new > existing):
                band_latest[band] = entry

        # Collect PSF + price for 12-month averages
        if psf and contract_date_parsed:
            cutoff = datetime.now().replace(day=1)
            from dateutil.relativedelta import relativedelta
            cutoff = cutoff - relativedelta(months=12)
            if contract_date_parsed >= cutoff:
                if band not in band_psf_list:
                    band_psf_list[band] = []
                band_psf_list[band].append(psf)
                band_price_list.setdefault(band, []).append(price)

    if not band_latest:
        return {"error": f'Found "{development_name}" but could not parse any valid transactions.\nThe project may only have landed housing records.'}

    # Total units: the pipeline feed covers uncompleted projects; completed
    # ones fall through to the tiered unit-count resolution (harvested
    # pipeline history → derived from new sales → scraped seed).
    matched_project_name = matched_transactions[0]["project"]
    pipeline_info = get_project_info(matched_project_name, pipeline_data)

    expected_top = pipeline_info.get("expected_top")

    total_units, units_source = resolve_total_units(
        matched_project_name,
        [item["txn"] for item in matched_transactions],
        pipeline_info.get("total_units"),
        oldest_txn_date,
    )

    # Compute average PSF per band
    band_avg_psf = {}
    for band, psf_list in band_psf_list.items():
        if psf_list:
            band_avg_psf[band] = {
                "avg_psf": round(sum(psf_list) / len(psf_list)),
                "count": len(psf_list),
            }

    # Compute average transacted price per band (last 12 months) — used by the
    # mortgage helper when the user picks a size band to base the loan on.
    band_avg_price = {}
    for band, price_list in band_price_list.items():
        if price_list:
            band_avg_price[band] = {
                "avg_price": round(sum(price_list) / len(price_list)),
                "count": len(price_list),
            }

    # Overall 12-month average PSF across all size bands (shown in the header)
    all_psf = [psf for psf_list in band_psf_list.values() for psf in psf_list]
    overall_avg_psf = round(sum(all_psf) / len(all_psf)) if all_psf else None
    overall_psf_count = len(all_psf)

    # Is this development still under construction (not yet TOP'd)? URA lists
    # uncompleted projects in the pipeline feed, so presence there (expected_top
    # is populated) means the building isn't finished. Such a project physically
    # has no rental contracts of its own — any rental match for it is stale/wrong
    # (e.g. an en-bloc'd predecessor of the same name), so rentals are suppressed
    # upstream. A COMPLETED development — even a new-sale-only one with no resales
    # yet — is NOT gated and goes to the rental matcher as normal.
    under_construction = expected_top is not None

    return {
        "development": matched_project_name,
        "street": matched_transactions[0]["street"],
        "bands": band_latest,
        "band_avg_psf": band_avg_psf,
        "band_avg_price": band_avg_price,
        "overall_avg_psf": overall_avg_psf,
        "overall_psf_count": overall_psf_count,
        "under_construction": under_construction,
        "fuzzy_match": fuzzy_name,
        "alternatives": alternatives,
        "total_units": total_units,
        "units_source": units_source,
        "expected_top": expected_top,
    }


def _sale_type_label(type_code: str) -> str:
    """Convert URA sale type code to label."""
    return {"1": "New Sale", "2": "Sub Sale", "3": "Resale"}.get(str(type_code), type_code)


# ── Price trend ───────────────────────────────────────────────────────────────
#
# Tracks overall average PSF over time (all size bands combined — PSF is already
# size-normalised). Only resale (typeOfSale 3) and sub-sale (2) are counted;
# new-sale prices reflect the developer's launch pricing, not the resale market,
# so including them would distort the secondary-market trend.

TREND_SALE_TYPES = {"2", "3"}        # sub-sale + resale only
HALF_YEAR_TXN_THRESHOLD = 40         # >= this many txns over >= 2 yrs → half-yearly buckets


def price_trend(development_name: str, from_index: bool = False) -> dict:
    """
    Build an over-time average-PSF trend for a development.

    Buckets adaptively: yearly by default, switching to half-yearly when there
    is enough volume (HALF_YEAR_TXN_THRESHOLD txns spanning >= 2 years) for the
    finer resolution to be meaningful. Empty periods are dropped.

    Returns:
      {"error": str} / {"ambiguous": ...}  — mirrors search_property's contract
      {"development", "street", "fuzzy_match",
       "periods": [{"label", "avg_psf", "count"}, ...],   # ascending in time
       "pct_change": int|None, "span_label": str, "total_txns": int,
       "fit": dict|None}                                  # utils.fit_price_trend

    `fit` is the growth rate the renderers quote and draw. `pct_change` is
    still the plain first-vs-last comparison, kept for callers that want it —
    it is NOT the headline any more, because those two endpoint means are the
    thinnest numbers on the chart.
    """
    matched = _collect_matched_transactions(development_name, from_index)
    if "error" in matched or "ambiguous" in matched:
        return matched

    # (year, half) -> list of PSF values.  half is 1 (Jan–Jun) or 2 (Jul–Dec).
    psf_by_period: dict[tuple[int, int], list[int]] = {}
    fit_points: list[tuple[float, int]] = []
    total = 0

    for item in matched["matched_transactions"]:
        txn = item["txn"]

        if str(txn.get("typeOfSale", "")) not in TREND_SALE_TYPES:
            continue

        property_type = txn.get("propertyType", "")
        if any(t in property_type.lower() for t in ["detached", "terrace", "bungalow"]):
            continue

        area_sqm = parse_float(txn.get("area", 0))
        if area_sqm is None or area_sqm <= 0:
            continue
        area_sqft = sqm_to_sqft(area_sqm)

        price = parse_float(txn.get("price", 0))
        if not price:
            continue

        dt = parse_mmyy_date(txn.get("contractDate", ""))
        if not dt:
            continue

        psf = round(price / area_sqft)
        half = 1 if dt.month <= 6 else 2
        psf_by_period.setdefault((dt.year, half), []).append(psf)
        # The fit runs over individual transactions, not the period means, so
        # a thin period cannot outweigh a busy one (see utils.fit_price_trend).
        fit_points.append((dt.year + (dt.month - 0.5) / 12, psf))
        total += 1

    if total == 0:
        return {"error": f'No resale or sub-sale transactions found for "{development_name}" to build a price trend.'}

    year_span = max(y for y, _ in psf_by_period) - min(y for y, _ in psf_by_period)
    half_yearly = total >= HALF_YEAR_TXN_THRESHOLD and year_span >= 1

    # Re-key into the chosen granularity. For yearly, collapse both halves into half=0.
    buckets: dict[tuple[int, int], list[int]] = {}
    for (year, half), psfs in psf_by_period.items():
        key = (year, half) if half_yearly else (year, 0)
        buckets.setdefault(key, []).extend(psfs)

    # The most recent calendar period may still be in progress (e.g. 2026 H1
    # queried in June 2026): flag it so the visual can mark it as incomplete.
    now = datetime.now()
    cur_half = 1 if now.month <= 6 else 2

    periods = []
    period_times = []
    for (year, half) in sorted(buckets):
        psfs = buckets[(year, half)]
        label = f"{year} H{half}" if half_yearly else str(year)
        partial = (year, half) == (now.year, cur_half) if half_yearly else (year == now.year)
        periods.append({
            "label": label,
            "avg_psf": round(sum(psfs) / len(psfs)),
            "count": len(psfs),
            "partial": partial,
        })
        period_times.append(year + (0.5 if not half_yearly else (0.25 if half == 1 else 0.75)))

    # Kept for callers that want the plain first-vs-last comparison, but it is
    # NOT the headline any more: it rests on two of the thinnest numbers on the
    # chart. `fit` is the trend (utils.fit_price_trend).
    # Headline % change: first vs last populated period.
    if len(periods) >= 2:
        first, last = periods[0]["avg_psf"], periods[-1]["avg_psf"]
        pct_change = round((last - first) / first * 100) if first else None
    else:
        pct_change = None

    span_label = _trend_span_label(periods)

    return {
        "fit": fit_price_trend(fit_points, period_times),
        "development": matched["matched_project_name"],
        "street": matched["street"],
        "fuzzy_match": matched["fuzzy_match"],
        "periods": periods,
        "pct_change": pct_change,
        "span_label": span_label,
        "total_txns": total,
    }


def _trend_span_label(periods: list[dict]) -> str:
    """Human label for the time span covered, e.g. '4 yrs' or '8 mths'."""
    if len(periods) < 2:
        return ""

    def start_month(label: str) -> tuple[int, int]:
        parts = label.split()
        year = int(parts[0])
        month = 7 if (len(parts) > 1 and parts[1] == "H2") else 1
        return year, month

    fy, fm = start_month(periods[0]["label"])
    ly, lm = start_month(periods[-1]["label"])
    months = (ly - fy) * 12 + (lm - fm)
    if months >= 12:
        years = round(months / 12)
        return f"{years} yr" if years == 1 else f"{years} yrs"
    return f"{months} mths"


# Block glyphs for the PSF trend visual.
_BAR_EIGHTHS = "▏▎▍▌▋▊▉█"   # 1/8 .. 8/8 of a cell, for sub-block bar resolution
_SPARK_LEVELS = "▁▂▃▄▅▆▇█"  # 8 vertical levels for the inline sparkline


def _spark(values: list[float]) -> str:
    """One-line sparkline of the series, scaled to its own min/max."""
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    mid = len(_SPARK_LEVELS) // 2
    out = []
    for v in values:
        idx = round((v - lo) / span * (len(_SPARK_LEVELS) - 1)) if span > 0 else mid
        out.append(_SPARK_LEVELS[idx])
    return "".join(out)


def _scaled_bar(value: float, lo: float, hi: float, width: int = 8) -> str:
    """
    Horizontal bar rebased to the series range: lo → empty, hi → full.
    Uses eighth-block glyphs so small period-to-period moves stay visible.
    """
    span = hi - lo
    frac = (value - lo) / span if span > 0 else 1.0
    eighths = round(frac * width * 8)
    full, rem = divmod(eighths, 8)
    bar = "█" * full + (_BAR_EIGHTHS[rem - 1] if rem else "")
    return bar + "░" * (width - full - (1 if rem else 0))


def _trend_stat(result: dict, arrows=("↑", "↓", "→"), ci: bool = False) -> str:
    """The one-line stat beside a trend chart.

    The number is the FITTED annual rate, not first-period-vs-last: those two
    endpoint means are the thinnest points on the chart (see
    utils.fit_price_trend). When the fit can't clear its own error bars the
    honest answer is that there is no measurable trend — say that instead of
    quoting a rate the data doesn't support.
    """
    fit = result.get("fit")
    span = result.get("span_label", "")
    total = result.get("total_txns", 0)
    up, down, flat = arrows

    if fit and fit["significant"]:
        pct = fit["annual_pct"]
        arrow = up if pct > 0 else (down if pct < 0 else flat)
        sign = "+" if pct > 0 else ""
        rate = f"{arrow} {sign}{pct}%/yr"
        if ci:
            rate += f" ({fit['annual_low']:g}–{fit['annual_high']:g}%)"
        return f"{rate} over {span} · {total} txns"
    if fit:
        return f"{flat} No clear trend over {span} · {total} txns — prices too scattered"
    return f"{total} txns · too few sales to measure a trend"


def format_price_trend(result: dict, include_bars: bool = True,
                       footnote: str = "resale + sub-sale only") -> str:
    """
    Render a price_trend() result as a Telegram (Markdown) message.

    With include_bars=True (default) the full text chart is rendered. With
    include_bars=False only the header/stat summary is produced — used as a
    compact caption when the PNG chart carries the per-period detail instead.

    `footnote` is the small italic qualifier under the headline stat; it differs
    by market (private counts resale + sub-sale; HDB is resale-only), so the HDB
    caller overrides the default.
    """
    if "error" in result:
        return f"❌ {result['error']}"
    if "ambiguous" in result:
        return "❌ Multiple matching developments — please search by the exact name first."

    development = result.get("development", "Unknown")
    periods = result.get("periods", [])
    fuzzy = result.get("fuzzy_match")
    has_partial = any(p.get("partial") for p in periods)

    lines = [f"📈 *{development} — PSF trend*"]
    if fuzzy:
        lines.append(f"⚠️ _Did you mean: {fuzzy}?_")

    psf_values = [p["avg_psf"] for p in periods]
    spark = _spark(psf_values)

    stat = _trend_stat(result)
    lines.append(f"`{spark}`  {stat}" if spark else stat)

    lines.append(f"_{footnote}_")

    if include_bars and psf_values:
        lines.append("─────────────────────")
        lo, hi = min(psf_values), max(psf_values)
        psf_w = max(len(f"{v:,}") for v in psf_values)
        cnt_w = max(len(str(p["count"])) for p in periods)
        lbl_w = max(len(p["label"]) + (1 if p.get("partial") else 0) for p in periods)
        for p in periods:
            bar = _scaled_bar(p["avg_psf"], lo, hi)
            psf_str = f"{p['avg_psf']:,}".rjust(psf_w)
            cnt = str(p["count"]).rjust(cnt_w)
            label = p["label"] + ("*" if p.get("partial") else "")
            lines.append(f"`{label:<{lbl_w}} S${psf_str} {bar} ({cnt})`")

    if has_partial and include_bars:
        lines.append("_\\* current period — still in progress_")

    return "\n".join(lines)


def render_price_trend_png(result: dict, footnote: str = "resale + sub-sale only") -> bytes | None:
    """
    Render a price_trend() result as a PNG line chart (bytes), or None when there
    is nothing chartable (error/ambiguous result, or fewer than 2 periods).

    `footnote` is the trailing qualifier in the chart subtitle; HDB overrides the
    private default ("resale + sub-sale only") with "HDB resale".

    matplotlib is imported lazily with the headless Agg backend so a missing or
    broken install only disables the chart — callers fall back to the text view.
    """
    if "error" in result or "ambiguous" in result:
        return None
    periods = result.get("periods", [])
    if len(periods) < 2:
        return None

    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        logger.warning("PSF trend chart disabled — matplotlib unavailable: %s", e)
        return None

    try:
        development = result.get("development", "Unknown")
        fit = result.get("fit")

        labels = [p["label"] for p in periods]
        psf = [p["avg_psf"] for p in periods]
        x = list(range(len(periods)))

        line_color = "#1f77b4"

        fig, ax = plt.subplots(figsize=(8, 4.2), dpi=140)
        ax.plot(x, psf, color=line_color, linewidth=2, zorder=2, label="Avg PSF")

        # The fitted trend rides UNDER the period line, dashed and muted: it is
        # the summary, not the data. Drawn only when the slope clears its own
        # error bars — see utils.fit_price_trend.
        drew_fit = fit and fit["significant"] and len(fit["values"]) == len(x)
        if drew_fit:
            ax.plot(x, fit["values"], color="#8a94a6", linewidth=1.6, linestyle="--",
                    zorder=1, label=f"Trend {fit['annual_pct']:+g}%/yr")

        # Solid markers for completed periods; a hollow marker for an in-progress one.
        for xi, p in zip(x, periods):
            if p.get("partial"):
                ax.plot(xi, p["avg_psf"], marker="o", markersize=9, markerfacecolor="white",
                        markeredgecolor=line_color, markeredgewidth=2, zorder=3)
            else:
                ax.plot(xi, p["avg_psf"], marker="o", markersize=7, color=line_color, zorder=3)

        # Annotate each point with its PSF value.
        drawn = psf + (fit["values"] if drew_fit else [])
        span_psf = (max(drawn) - min(drawn)) or 1
        for xi, p in zip(x, periods):
            note = f"{p['avg_psf']:,}" + (" *" if p.get("partial") else "")
            ax.annotate(note, (xi, p["avg_psf"]), textcoords="offset points",
                        xytext=(0, 9), ha="center", fontsize=9, color="#333")

        ax.set_xticks(x)
        ax.set_xticklabels(labels, rotation=45 if len(labels) > 6 else 0, ha="right" if len(labels) > 6 else "center")
        ax.set_ylabel("Avg PSF (S$)", fontsize=10)
        ax.set_ylim(min(drawn) - span_psf * 0.18, max(drawn) + span_psf * 0.22)
        ax.margins(x=0.06)
        ax.grid(axis="y", linestyle=":", alpha=0.5)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)

        subtitle = f"{_trend_stat(result, arrows=('▲', '▼', '►'), ci=True)}  ·  {footnote}"
        subtitle = subtitle.replace(" · ", "  ·  ")
        has_partial = any(p.get("partial") for p in periods)
        if has_partial:
            subtitle += "   (* current period still in progress)"

        ax.set_title(f"{development} — PSF trend", fontsize=13, fontweight="bold", loc="left", pad=22)
        ax.text(0, 1.02, subtitle, transform=ax.transAxes, fontsize=9, color="#666", va="bottom")
        if drew_fit:
            ax.legend(loc="best", fontsize=8, frameon=False)

        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight")
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        logger.warning("PSF trend chart render failed: %s", e, exc_info=True)
        return None


def format_transactions(result: dict) -> str:
    """Format the transaction result into a readable Telegram message."""
    if "error" in result:
        return f"❌ {result['error']}"

    development = result.get("development", "Unknown")
    street = result.get("street", "")
    bands = result.get("bands", {})
    band_avg_psf = result.get("band_avg_psf", {})
    overall_avg_psf = result.get("overall_avg_psf")
    overall_psf_count = result.get("overall_psf_count", 0)
    fuzzy_match = result.get("fuzzy_match")
    total_units = result.get("total_units")
    expected_top = result.get("expected_top")

    # Pull tenure and sale type from first available band for the header
    first_txn = next(iter(bands.values()), {})
    tenure = first_txn.get("tenure", "")
    sale_type = first_txn.get("type_of_sale", "")
    meta = " · ".join(filter(None, [sale_type, tenure]))

    psf_suffix = f"  ·  📊 S${overall_avg_psf:,} avg psf" if overall_avg_psf else ""
    lines = [
        f"🏢 *{development}*{psf_suffix}",
        f"📍 {street}",
    ]
    if fuzzy_match:
        lines.append(f"⚠️ _Did you mean: {fuzzy_match}?_")
    if meta:
        lines.append(f"🏷 _{meta}_")
    if total_units:
        # Derived counts (summed from new-sale records) are approximate.
        approx = "~" if result.get("units_source") == "derived" else ""
        lines.append(f"🏗 _Total units: {approx}{total_units:,}_")
    if expected_top and expected_top != "na":
        lines.append(f"📆 _Expected TOP: {expected_top}_")
    lines += [
        "",
        "💰 *Latest Transacted Prices*",
        "─────────────────────",
    ]

    for band in SIZE_BANDS:
        label = band["label"]
        # Escape < and > so Telegram markdown does not break
        label_escaped = label.replace("<", "＜").replace(">", "＞")
        if label in bands:
            txn = bands[label]
            price_str = f"S${int(txn['price']):,}"
            psf_str = f"S${txn['psf']:,} psf" if txn.get("psf") else "N/A"
            floor_str = f" · Floor {txn['floor_range']}" if txn.get("floor_range") and txn["floor_range"] != "-" else ""
            avg_info = band_avg_psf.get(label)
            avg_str = f"\n  📊 _12m avg: S${avg_info['avg_psf']:,} psf ({avg_info['count']} txns)_" if avg_info else ""
            lines.append(
                f"_{label_escaped}_\n"
                f"  💵 {price_str} ({psf_str})\n"
                f"  📐 {txn['area_sqft']} sqft{floor_str}\n"
                f"  📅 {txn['contract_date_display']}"
                f"{avg_str}"
            )
        else:
            lines.append(f"_{label_escaped}_\n  No transactions found")
        lines.append("")  # blank line between bands

    return "\n".join(lines)
