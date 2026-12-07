from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from tickerlens.data.edgar import (
    EdgarClient,
    companyfacts_with_predecessors,
    normalize_cik,
)
from tickerlens.data.filing_xbrl import (
    companyfacts_accns,
    merge_filing_facts,
    merge_filing_facts_gap_only,
    parse_class_eps_facts,
    parse_extension_capex_facts,
    parse_inline_xbrl,
)
from tickerlens.data.filings import (
    extract_management_guidance,
    extract_press_release_highlights,
    extract_risk_factors,
    extract_transcript_excerpts,
    filing_doc_url,
    latest_annual_filing,
)
from tickerlens.data.sic import sector_for_sic
from tickerlens.data.wikipedia import get_description
from tickerlens.data.xbrl import (
    CONCEPTS,
    Metric,
    QuarterlyFinancials,
    _is_bank_insurer_sic,
    _is_finance_sic,
    _is_mreit_sic,
    _quarter_steps,
    _walk_label,
    extract_recent_quarterly_financials,
    infer_fiscal_year,
)
from tickerlens.data.yahoo import (
    QuoteSnapshot,
    cached_quote,
    get_quote,
    peeked_day_change_pct,
    peeked_quote,
    warm_change_pct_cache,
    warm_quote_cache,
)
from tickerlens.models.company import Company
from tickerlens.models.database import get_session
from tickerlens.models.quarterly_financial import (
    QuarterlyFinancial,
    mezzanine_is_third_leg,
)
from tickerlens.models.valuation_history import ValuationHistory
from tickerlens.models.watchlist import WatchlistEntry
from tickerlens.services.dcf import DCFModelResult, compute_dcf
from tickerlens.services.ir_download import (
    EarningsPeriod,
    discover_earnings_filings,
    er_doc_url,
)
from tickerlens.services.search import get_search_entries, sibling_tickers
from tickerlens.services.valuation import ValuationSignal, compute_valuation

logger = logging.getLogger(__name__)


class CompanyNotFoundError(Exception):
    """Raised when no local data exists for a ticker, or when the ticker
    cannot be resolved to a CIK at all (unknown / invalid ticker)."""


def _stored_cik_for_ticker(ticker: str) -> str | None:
    """CIK from the local companies table, or None when not stored."""
    db = get_session()
    try:
        cik = db.scalar(select(Company.cik).where(Company.ticker == ticker.upper()))
        if cik is None:
            # Berkshire-style: SEC lists BRK-B, the DB stores BRK.B.
            cik = db.scalar(
                select(Company.cik).where(
                    Company.ticker == ticker.upper().replace("-", ".").replace("/", ".")
                )
            )
        return normalize_cik(cik) if cik else None
    except Exception:
        return None
    finally:
        db.close()


def _resolve_cik(edgar_client, ticker: str) -> str:
    """Resolve a ticker to a normalized CIK.

    The EDGAR client raises a bare KeyError for unknown tickers; convert it
    to CompanyNotFoundError so routes can map it to a clean 404 instead of
    a 500. Delisted tickers drop out of SEC's company_tickers.json (KVUE
    after the Kimberly-Clark close, 2026-11) while their stored history
    remains servable, so fall back to the local ticker->CIK mapping before
    giving up (batch 291).
    """
    try:
        return normalize_cik(edgar_client.cik_for_ticker(ticker))
    except KeyError as exc:
        cik = _stored_cik_for_ticker(ticker)
        if cik is not None:
            return cik
        raise CompanyNotFoundError(f"Unknown ticker: {ticker}") from exc


# ── filings freshness ─────────────────────────────────────────────────────────
# Company pages serve cached quarters; without a freshness check a 10-Q filed
# today would never appear for an already-tracked ticker. The submissions feed
# is tiny, so we peek at it (at most once per TTL per company) and re-pull
# XBRL only when a quarterly/annual filing postdates the xbrl_filings_processed
# marker persisted on the company row (batch 31: an in-memory-only marker
# re-pulled after every restart because filing dates always postdate period
# ends — the persisted marker survives restarts).
_FILINGS_CHECK_TTL = 6 * 3600  # seconds between EDGAR filing checks per company
_QUARTERLY_FILING_FORMS = frozenset({"10-Q", "10-K", "10-Q/A", "10-K/A"})
# cik -> (checked_at_monotonic, latest_filing_date_processed)
_filings_check_state: dict[str, tuple[float, str | None]] = {}
_filings_check_lock = threading.Lock()

# Batch 89: the per-quarter 8-K exhibit crawl inside
# _enrich_press_release_highlights is the unbounded latency source on page
# render paths — measured 26s for HSY and >240s for NLY on first view, from
# up to 8 sequential large SEC HTML downloads (1 10-K + 8 ex-99 exhibits).
# The budget bounds the added latency per visit; unfilled rows keep their NULLs
# and the existing any-None lazy triggers (detail backfill, enrich, refresh)
# complete them on later visits — progressive, self-healing, never raising.
DISCLOSURE_BACKFILL_BUDGET_SECONDS = 30.0
# A quarter whose blank highlights, guidance, or transcript field was already
# checked against its earnings exhibit and came back empty is not crawled
# again until this elapses. Same length as the EDGAR disk-cache TTL, so an
# extractor fix shows up on the next cache cycle instead of on every page
# view. The manual Refresh path passes force=True and ignores the stamp.
DISCLOSURE_EMPTY_CHECK_TTL = 6 * 3600  # seconds


def _latest_quarterly_filing_date(submissions: dict) -> str | None:
    """Latest 10-Q/10-K(/A) filingDate in an EDGAR submissions feed, if any."""
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    return max(
        (d for f, d in zip(forms, dates) if f in _QUARTERLY_FILING_FORMS),
        default=None,
    )


def _processed_filing_marker(submissions: dict, rows: list) -> str | None:
    """Latest quarterly filing date whose covered quarter is in ``rows``.

    The submissions feed's ``reportDate`` tells which quarter a 10-Q/10-K
    covers. A filing only counts as processed when its quarter made it into
    the extracted rows: SEC's companyfacts API can lag a filing by weeks
    (the filing exists, its XBRL facts aren't ingested yet), and advancing
    the marker to such a filing would permanently suppress the refresh that
    would otherwise pick the quarter up once ingested. Filings without a
    reportDate keep the old behavior (counted as processed) since the live
    feed always provides one.
    """
    if not rows:
        return None
    max_end = max(r.end.isoformat() for r in rows)
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    reports = recent.get("reportDate") or []
    marker: str | None = None
    for i, (form, filing_date) in enumerate(zip(forms, dates)):
        if form not in _QUARTERLY_FILING_FORMS:
            continue
        report_date = reports[i] if i < len(reports) else None
        if report_date is not None and report_date > max_end:
            continue  # quarter not extracted yet — don't claim it processed
        if marker is None or filing_date > marker:
            marker = filing_date
    return marker


def _augment_with_uningested_filings(
    edgar_client: EdgarClient,
    cik: str,
    submissions: dict,
    companyfacts: dict,
    *,
    max_filings: int = 3,
    lookback_days: int = 550,
) -> int:
    """Merge inline-XBRL facts from recent 10-Q/10-Ks companyfacts lacks.

    Batch 293: SEC's companyfacts aggregation can lag a filing by months
    (11 filers' Q2+Q3 2026 10-Qs contributed zero facts). The filings
    themselves carry full inline XBRL, so for each recent quarterly filing
    whose accession number appears nowhere in companyfacts, parse its
    primary document into companyfacts shape and merge — the extractor
    then runs unchanged. Filings already ingested cost nothing (accession
    gate), amendments are skipped (the extractor reads 10-Q/10-K forms
    only, matching companyfacts parity), and any failure leaves
    companyfacts untouched. Returns how many filings were merged.
    """
    try:
        ingested = companyfacts_accns(companyfacts)
        recent = (submissions.get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        accns = recent.get("accessionNumber") or []
        docs = recent.get("primaryDocument") or []
        cutoff = (dt.date.today() - dt.timedelta(days=lookback_days)).isoformat()
        merged = 0
        for i, form in enumerate(forms):
            if merged >= max_filings:
                break
            if form not in ("10-Q", "10-K"):
                continue
            accn = accns[i] if i < len(accns) else None
            filed = dates[i] if i < len(dates) else None
            doc = docs[i] if i < len(docs) else None
            if not accn or not filed or not doc:
                continue
            if filed < cutoff or accn in ingested:
                continue
            base_url = (
                "https://www.sec.gov/Archives/edgar/data/"
                f"{int(normalize_cik(cik))}/{accn.replace('-', '')}/"
            )
            html = edgar_client.fetch_text(base_url + doc)
            # Batch 294: multi-document inline XBRL (CLX's FY2026 10-K)
            # splits one filing across <stem>.htm + <stem>_d2.htm + … —
            # the header (contexts, units, dei focus) lives in the
            # primary document while the tagged statements sit in the
            # siblings, so parsing the primary alone yields ~zero facts
            # and the filing silently abstains. Concatenate siblings
            # until one 404s; the regex parser then sees the whole
            # filing (sibling context redefinitions are identical).
            stem = doc.rsplit(".", 1)[0] if "." in doc else doc
            for n in range(2, 7):
                try:
                    html += edgar_client.fetch_text(f"{base_url}{stem}_d{n}.htm")
                except Exception:
                    break
            filing_facts = parse_inline_xbrl(
                html, form=form, filed=filed, accn=accn
            )
            if filing_facts:
                merge_filing_facts(companyfacts, filing_facts)
                merged += 1
                logger.info(
                    "merged un-ingested filing %s (%s filed %s) for CIK %s",
                    accn, form, filed, cik,
                )
        return merged
    except Exception:
        logger.warning(
            "un-ingested filing augment failed for CIK %s", cik, exc_info=True
        )
        return 0


# Batch 301: EPS is "missing for recent ends" when the newest EPS-chain
# fact ends more than this many days before the newest revenue fact. A
# normal filer's EPS ends track its revenue ends (same filings); 270 days
# is three quarters of slack for annual-only EPS taggers (GD) and
# late EPS filings, while every multi-class filer lags by 600+ days.
_EPS_MISSING_LAG_DAYS = 270


def _max_fact_end(
    companyfacts: dict, tags: tuple[str, ...] | set[str], unit: str
) -> str | None:
    best: str | None = None
    gaap = (companyfacts.get("facts") or {}).get("us-gaap", {})
    for tag in tags:
        for item in (gaap.get(tag, {}).get("units", {}) or {}).get(unit, []):
            end = item.get("end")
            if end and (best is None or end > best):
                best = end
    return best


def _eps_missing_for_recent_ends(companyfacts: dict) -> bool:
    """True when companyfacts EPS is absent/stale vs the revenue anchor.

    Batch 301: multi-class filers (V, BRK.B, HSY, KKR, STZ, BKR) tag EPS
    only per share class, so companyfacts (consolidated-only) carries no
    recent EPS facts at all — the trigger for recovering the traded
    class's EPS from the filings. Abstains (False) when there is no
    revenue anchor to judge against or on any malformed input.
    """
    try:
        rev_spec = CONCEPTS[Metric.REVENUE]
        rev_end = _max_fact_end(companyfacts, rev_spec.tags, rev_spec.unit)
        if rev_end is None:
            return False
        rev_date = dt.date.fromisoformat(rev_end)  # malformed -> abstain
        eps_tags = set(CONCEPTS[Metric.EPS_BASIC].tags) | set(
            CONCEPTS[Metric.EPS_DILUTED].tags
        )
        eps_end = _max_fact_end(companyfacts, eps_tags, "USD/shares")
        if eps_end is None:
            return True
        lag = (rev_date - dt.date.fromisoformat(eps_end)).days
        return lag > _EPS_MISSING_LAG_DAYS
    except Exception:
        return False


def _augment_with_class_eps(
    edgar_client: EdgarClient,
    cik: str,
    ticker: str,
    submissions: dict,
    companyfacts: dict,
    *,
    max_filings: int = 10,
    lookback_days: int = 1100,
) -> int:
    """Merge per-class EPS facts from recent filings (batch 301).

    Companion to ``_augment_with_uningested_filings`` for the opposite
    gap: the filings ARE ingested (revenue/NI present) but their EPS
    facts are dimensional per share class, which companyfacts never
    carries. There is no accession gate — every recent 10-Q/10-K is
    parsed for class EPS — but the merge is gap-only, so a consolidated
    fact for the same period always wins. The window is wider than
    batch 293's (1100 days / 10 filings) because EPS history must cover
    the stored quarter window, and filing HTML is disk-cached. Any
    failure leaves companyfacts untouched. Returns how many filings
    contributed facts.
    """
    try:
        recent = (submissions.get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        accns = recent.get("accessionNumber") or []
        docs = recent.get("primaryDocument") or []
        cutoff = (dt.date.today() - dt.timedelta(days=lookback_days)).isoformat()
        merged = 0
        for i, form in enumerate(forms):
            if merged >= max_filings:
                break
            if form not in ("10-Q", "10-K"):
                continue
            accn = accns[i] if i < len(accns) else None
            filed = dates[i] if i < len(dates) else None
            doc = docs[i] if i < len(docs) else None
            if not accn or not filed or not doc:
                continue
            if filed < cutoff:
                continue
            base_url = (
                "https://www.sec.gov/Archives/edgar/data/"
                f"{int(normalize_cik(cik))}/{accn.replace('-', '')}/"
            )
            html = edgar_client.fetch_text(base_url + doc)
            stem = doc.rsplit(".", 1)[0] if "." in doc else doc
            for n in range(2, 7):
                try:
                    html += edgar_client.fetch_text(f"{base_url}{stem}_d{n}.htm")
                except Exception:
                    break
            filing_facts = parse_class_eps_facts(
                html, form=form, filed=filed, accn=accn, ticker=ticker
            )
            if filing_facts:
                count = merge_filing_facts_gap_only(companyfacts, filing_facts)
                if count:
                    merged += 1
                    logger.info(
                        "merged %d class-EPS facts from %s (%s filed %s) for CIK %s",
                        count,
                        accn,
                        form,
                        filed,
                        cik,
                    )
        return merged
    except Exception:
        logger.warning(
            "class-EPS augment failed for CIK %s", cik, exc_info=True
        )
        return 0


# Batch 303: CapEx is "missing for recent ends" when the newest
# CAPEX-chain fact ends more than this many days before the newest
# operating-cash-flow fact (FCF's other leg). Same 270-day slack as
# batch 301's EPS trigger: a normal filer's CapEx ends track its OpCF
# ends (same filings), while extension-concept taggers lag by years
# or have no chain facts at all.
_CAPEX_MISSING_LAG_DAYS = 270


def _capex_missing_for_recent_ends(companyfacts: dict) -> bool:
    """True when companyfacts CapEx is absent/stale vs the OpCF anchor.

    Batch 303: filers that tag CapEx under an extension concept (LYFT,
    Dominion) have no usable CAPEX-chain facts in companyfacts, so FCF
    renders blank — the trigger for recovering the cash-flow line from
    the filings. Abstains (False) when there is no OpCF anchor to
    judge against or on any malformed input.
    """
    try:
        opcf_spec = CONCEPTS[Metric.OPERATING_CASH_FLOW]
        opcf_end = _max_fact_end(companyfacts, opcf_spec.tags, opcf_spec.unit)
        if opcf_end is None:
            return False
        opcf_date = dt.date.fromisoformat(opcf_end)  # malformed -> abstain
        capex_spec = CONCEPTS[Metric.CAPEX]
        capex_end = _max_fact_end(companyfacts, capex_spec.tags, capex_spec.unit)
        if capex_end is None:
            return True
        lag = (opcf_date - dt.date.fromisoformat(capex_end)).days
        return lag > _CAPEX_MISSING_LAG_DAYS
    except Exception:
        return False


def _augment_with_extension_capex(
    edgar_client: EdgarClient,
    cik: str,
    submissions: dict,
    companyfacts: dict,
    *,
    max_filings: int = 10,
    lookback_days: int = 1100,
) -> int:
    """Merge extension-concept CapEx facts from recent filings (batch 303).

    Companion to ``_augment_with_class_eps`` for the CapEx leg: the
    filings ARE ingested (OpCF present) but their CapEx line is tagged
    under a filer-extension concept, which companyfacts never carries.
    No accession gate — every recent 10-Q/10-K is parsed — but the
    merge is gap-only under the canonical CapEx tag, so a consolidated
    us-gaap fact for the same period always wins. Same 1100-day /
    10-filing window as batch 301 (CapEx history must cover the stored
    quarter window; filing HTML is disk-cached). Any failure leaves
    companyfacts untouched. Returns how many filings contributed facts.
    """
    try:
        recent = (submissions.get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        accns = recent.get("accessionNumber") or []
        docs = recent.get("primaryDocument") or []
        cutoff = (dt.date.today() - dt.timedelta(days=lookback_days)).isoformat()
        merged = 0
        for i, form in enumerate(forms):
            if merged >= max_filings:
                break
            if form not in ("10-Q", "10-K"):
                continue
            accn = accns[i] if i < len(accns) else None
            filed = dates[i] if i < len(dates) else None
            doc = docs[i] if i < len(docs) else None
            if not accn or not filed or not doc:
                continue
            if filed < cutoff:
                continue
            base_url = (
                "https://www.sec.gov/Archives/edgar/data/"
                f"{int(normalize_cik(cik))}/{accn.replace('-', '')}/"
            )
            html = edgar_client.fetch_text(base_url + doc)
            stem = doc.rsplit(".", 1)[0] if "." in doc else doc
            for n in range(2, 7):
                try:
                    html += edgar_client.fetch_text(f"{base_url}{stem}_d{n}.htm")
                except Exception:
                    break
            filing_facts = parse_extension_capex_facts(
                html, form=form, filed=filed, accn=accn
            )
            if filing_facts:
                count = merge_filing_facts_gap_only(companyfacts, filing_facts)
                if count:
                    merged += 1
                    logger.info(
                        "merged %d extension-CapEx facts from %s (%s filed %s) for CIK %s",
                        count,
                        accn,
                        form,
                        filed,
                        cik,
                    )
        return merged
    except Exception:
        logger.warning(
            "extension-CapEx augment failed for CIK %s", cik, exc_info=True
        )
        return 0


def _read_skipped_quarters(value: str | None) -> set[str]:
    """Parse ``Company.xbrl_skipped_quarters`` tolerantly; never raises."""
    if not value:
        return set()
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {str(item) for item in parsed if isinstance(item, str)}


def _revenue_duration_facts(companyfacts: dict) -> dict[str, list[tuple[int, str]]]:
    """Map end-date -> [(duration_days, tag)] for USD duration facts on the
    generic revenue concept chain.

    Used to tell "the filing's facts aren't ingested yet — keep retrying"
    apart from "the facts are ingested but stub-shaped, so the extractor
    deliberately yields no quarter — acknowledge and stop". Scoped to the
    revenue chain (the extractor's anchor): a filing can be partially
    ingested (APLD's FY2026 10-K: 153 duration facts present, but the annual
    revenue fact still missing), so any-tag duration facts are not evidence
    the extractor had its chance. Never raises.
    """
    out: dict[str, list[tuple[int, str]]] = {}
    tags = set(CONCEPTS[Metric.REVENUE].tags)
    facts = companyfacts.get("facts") or {}
    for tag, tag_data in ((facts.get("us-gaap") or {}).items()):
        if tag not in tags:
            continue
        for unit_facts in ((tag_data or {}).get("units") or {}).values():
            for fact in unit_facts or []:
                start, end = fact.get("start"), fact.get("end")
                if not start or not end:
                    continue
                try:
                    days = (
                        dt.date.fromisoformat(end) - dt.date.fromisoformat(start)
                    ).days
                except ValueError:
                    continue
                out.setdefault(end, []).append((days, tag))
    return out


def _prior_quarter_report_date(submissions: dict, report_date: str) -> str | None:
    """Greatest quarterly-filing reportDate strictly before ``report_date``."""
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    reports = recent.get("reportDate") or []
    candidates = [
        r for f, r in zip(forms, reports)
        if f in _QUARTERLY_FILING_FORMS and r and r < report_date
    ]
    return max(candidates) if candidates else None


def _is_structural_gap(
    revenue_facts: dict[str, list[tuple[int, str]]],
    submissions: dict,
    report_date: str,
) -> bool:
    """True when the missing quarter is structurally unextractable.

    Two shapes, both observed live (SKYD, batch 48):
    - 10-Q stub: a sub-quarter (< 70d) revenue fact exists at the reportDate
      and no 70–100d fact does — the extractor's comparability window
      deliberately rejects it (SKYD's 53-day merger Q3'25).
    - 10-K with stub 9M: the annual (340–380d) revenue fact is ingested but
      the 9M window holds only sub-240d revenue facts, so FY−9M can never
      derive Q4 (SKYD's FY2025: the merger split 9M into stubs).
    Anything else — no revenue facts at the reportDate (the batch-37/APLD
    ingestion lag), or a proper-length fact the extractor should have taken —
    returns False so the retry loop stays alive.
    """
    facts_here = revenue_facts.get(report_date, [])
    if facts_here and not any(70 <= days <= 100 for days, _ in facts_here):
        if any(days < 70 for days, _ in facts_here):
            return True
    if any(340 <= days <= 380 for days, _ in facts_here):
        q3 = _prior_quarter_report_date(submissions, report_date)
        if q3:
            q3_facts = revenue_facts.get(q3, [])
            if q3_facts and not any(240 <= d <= 290 for d, _ in q3_facts):
                return True
    return False


def _missing_in_window_quarters(
    submissions: dict,
    stored_ends: list[str],
    marker: str,
    skipped: set[str] | tuple = (),
) -> list[str]:
    """reportDates of quarterly filings at-or-before ``marker`` with no stored quarter.

    Batch 44: ``xbrl_filings_processed`` tracks only the latest *processed*
    filing, so a 10-Q/10-K older than the marker whose quarter never made it
    into the extracted rows would otherwise never refire the refresh — newer
    processed filings keep the marker ahead of it forever. This scans the
    already-fetched submissions feed for a quarterly filing no newer than the
    marker whose reportDate falls inside the stored window yet has no stored
    quarter. Window-bounded so filings older than the extraction window
    (legitimately unstored) don't false-positive. ``skipped`` holds
    reportDates already acknowledged as ingested-but-unextractable (batch 48:
    SKYD's 53-day merger-stub Q3'25), which must not refire the refresh.
    """
    if not stored_ends:
        return []
    skip = set(skipped)
    lo, hi = min(stored_ends), max(stored_ends)
    have = set(stored_ends)
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    reports = recent.get("reportDate") or []
    missing: list[str] = []
    for form, filing_date, report_date in zip(forms, dates, reports):
        if form not in _QUARTERLY_FILING_FORMS:
            continue
        if not filing_date or not report_date:
            continue
        if filing_date > marker:
            continue  # newer than the marker: the latest>marker path owns it
        if not (lo <= report_date <= hi):
            continue  # outside the extracted window — legitimately unstored
        if report_date in have or report_date in skip:
            continue
        if report_date not in missing:
            missing.append(report_date)
    return missing


def _has_unprocessed_quarter_in_window(
    submissions: dict, stored_ends: list[str], marker: str, skipped: set[str] | tuple = ()
) -> bool:
    """True when a quarterly filing at-or-before the marker has no stored quarter.

    Thin wrapper over :func:`_missing_in_window_quarters`; see it for the
    batch-44 rationale. ``skipped`` reportDates (batch 48: acknowledged
    ingested-but-unextractable stub quarters) never count as unprocessed.
    """
    return bool(_missing_in_window_quarters(submissions, stored_ends, marker, skipped))


# ── pending-filing note (batch 53) ──────────────────────────────────────────
# Twelve DB tickers (CB, V, F, PLD, C, …) sat through Oct 2026 showing Q1'26
# quarters with no explanation while their Q2'26 10-Qs had been filed since
# July — EDGAR's companyfacts feed simply hadn't ingested the figures
# (the batch-37/APLD ingestion lag). The retry loop was correctly armed the
# whole time; the user-facing gap was silence. These helpers detect the
# "filed but not yet in EDGAR's data" state and render it as a one-line
# honesty note on the company page, cleared automatically once the quarter
# lands. Never raises.

_MONTH_ABBR = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def _mdy(iso_date: str) -> str:
    """'2026-07-28' -> 'Jul 28, 2026'. Falls back to the raw string."""
    try:
        d = dt.date.fromisoformat(iso_date)
    except ValueError:
        return iso_date
    return f"{_MONTH_ABBR[d.month - 1]} {d.day}, {d.year}"


def _join_and(items: list[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _quarter_label_for_report_date(
    report_date: dt.date,
    fiscal_year_end: str | None,
    newest_end: dt.date | None,
    newest_label: tuple[int, str] | None,
) -> str | None:
    """Best-effort 'Q2 FY2026' label for a filing's reportDate.

    Walks from the newest stored row's (fy, fp) label by calendar
    quarter-steps so the note matches the labels already on the page
    (batch-52 repairs can move labels off the naive calendar math).
    Falls back to infer_fiscal_year + month arithmetic when there is no
    stored row; None when labeling is unsafe.
    """
    if newest_end is not None and newest_label is not None:
        # Batch 117: _quarter_steps is forward-only (max(1, ...) floor, built
        # for the xbrl sequence repair which always passes earlier < later
        # and negates explicitly). A middle-gap filing predates the newest
        # stored row — DOW/URI landed Q3 FY2026 while Q2 was still missing,
        # and the floored +1 step walked Q3 forward to "Q4" instead of back
        # to Q2. Sign the steps here, mirroring the repair path's convention;
        # _walk_label already walks predecessors for negative steps.
        if report_date == newest_end:
            return f"{newest_label[1]} FY{newest_label[0]}"
        if report_date > newest_end:
            steps = _quarter_steps(newest_end, report_date)
        else:
            steps = -_quarter_steps(report_date, newest_end)
        walked = _walk_label(newest_label, steps)
        if walked is not None:
            return f"{walked[1]} FY{walked[0]}"
    if fiscal_year_end and len(fiscal_year_end) == 4 and fiscal_year_end.isdigit():
        try:
            fy = infer_fiscal_year(report_date, fiscal_year_end)
        except Exception:
            return None
        months_after = (report_date.month - int(fiscal_year_end[:2])) % 12
        quarter = months_after // 3 or 4
        return f"Q{quarter} FY{fy}"
    return None


def _pending_filing_candidates(
    submissions: dict,
    stored_ends: list[str],
    marker: str | None,
    skipped: set[str] | tuple = (),
) -> list[tuple[str, str, str]]:
    """(form, filing_date, report_date) for quarterly filings with no stored quarter.

    Covers filings newer than the processed marker (the latest>marker path
    owns these) plus in-window filings at-or-before the marker with no
    stored quarter (batch-44 middle-gap). Acknowledged stub quarters (batch
    48) never count. Dedupes by reportDate, keeping the newest filing
    (EDGAR's recent feed is reverse-chronological).
    """
    if marker is None or not stored_ends:
        return []
    skip = set(skipped)
    have = set(stored_ends)
    in_window = set(_missing_in_window_quarters(submissions, stored_ends, marker, skip))
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    reports = recent.get("reportDate") or []
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for form, filing_date, report_date in zip(forms, dates, reports):
        if form not in _QUARTERLY_FILING_FORMS or not filing_date or not report_date:
            continue
        if report_date in have or report_date in skip or report_date in seen:
            continue
        if filing_date > marker or report_date in in_window:
            seen.add(report_date)
            out.append((form, filing_date, report_date))
    return out


def _pending_filing_note(
    submissions: dict,
    companyfacts: dict,
    stored_ends: list[str],
    marker: str | None,
    skipped: set[str] | tuple,
    *,
    fiscal_year_end: str | None,
    newest_end: dt.date | None,
    newest_label: tuple[int, str] | None,
) -> str | None:
    """Plain-language note for the 'filed but EDGAR hasn't ingested' state.

    Returns None when nothing is pending (so the caller clears any stale
    note), when the missing quarter's revenue facts ARE ingested (not lag —
    an extraction question for the defect hunts, never mislabeled as lag),
    or when the gap is structural (batch-48 acknowledged stubs own those).
    """
    candidates = _pending_filing_candidates(submissions, stored_ends, marker, skipped)
    if not candidates:
        return None
    revenue_facts = _revenue_duration_facts(companyfacts)
    lagged: list[tuple[str, str, str]] = []
    for form, filing_date, report_date in sorted(candidates, key=lambda c: c[2]):
        if report_date in revenue_facts:
            # Facts ingested but no quarter extracted: the extractor had its
            # chance. Not EDGAR lag — leave it to the defect hunts.
            continue
        lagged.append((form, filing_date, report_date))
    if not lagged:
        return None
    shown = (
        f"{newest_label[1]} FY{newest_label[0]}"
        if newest_label is not None
        else "the latest reported quarter"
    )
    bits: list[str] = []
    for form, filing_date, report_date in lagged:
        rd = dt.date.fromisoformat(report_date)
        label = _quarter_label_for_report_date(
            rd, fiscal_year_end, newest_end, newest_label
        )
        bits.append((label or f"quarter ended {_mdy(report_date)}", form, filing_date))
    quarters = _join_and([b[0] for b in bits])
    filings = _join_and([f"{b[1]} filed {_mdy(b[2])}" for b in bits])
    return (
        f"{quarters} results ({filings}) aren't in EDGAR's data feed yet — "
        f"showing {shown}. This page updates automatically once EDGAR "
        f"publishes the figures."
    )


# ── public output models ───────────────────────────────────────────────────────

class KPISnapshot(BaseModel):
    revenue: float | None = None
    net_income: float | None = None
    eps_basic: float | None = None
    eps_diluted: float | None = None
    free_cash_flow: float | None = None
    # Funds from operations (batch 72) — REIT valuation path only.
    ffo: float | None = None


class KPIChange(BaseModel):
    """YoY percentage change for each KPI (None = not computable)."""
    revenue: float | None = None
    net_income: float | None = None
    eps_basic: float | None = None
    eps_diluted: float | None = None
    free_cash_flow: float | None = None
    ffo: float | None = None


class BalanceSheet(BaseModel):
    """Point-in-time balance-sheet values as of a period end."""
    total_assets: float | None = None
    total_liabilities: float | None = None
    total_equity: float | None = None
    cash_and_equivalents: float | None = None
    # Mezzanine equity (redeemable NCI) — between liabilities and equity.
    redeemable_nci: float | None = None
    # Mezzanine equity (parent-attributable temporary equity, e.g.
    # convertible preferred stock) — same treatment.
    temporary_equity: float | None = None


class BalanceSheetChange(BaseModel):
    """Percentage change for each balance-sheet line (None = not computable)."""
    total_assets: float | None = None
    total_liabilities: float | None = None
    total_equity: float | None = None
    cash_and_equivalents: float | None = None
    redeemable_nci: float | None = None
    temporary_equity: float | None = None


class SignalChange(BaseModel):
    """A valuation-signal flip between two snapshots (PRD §4.11)."""

    previous_signal: str  # e.g. "Hold"
    previous_date: dt.date  # date of the prior snapshot
    current_signal: str  # e.g. "Buy"


class ValuationSnapshot(BaseModel):
    """One historical valuation point for the Overview Signal History timeline."""

    as_of: dt.date
    price: float | None
    target_price: float | None
    upside_pct: float | None
    signal: str
    method: str


class WatchlistRow(BaseModel):
    """One pinned company for the home screen (PRD §4.6)."""

    cik: str
    ticker: str | None
    name: str
    last_price: float | None
    market_cap: float | None
    signal: str | None  # current valuation signal; None when not computable
    note: str | None = None  # personal reminder; None when unset
    tags: list[str] = []  # free-form tags; [] when untagged
    target_price: float | None = None  # personal buy-zone target entry price
    upside_pct: float | None = None  # model implied upside (%)
    revenue_trend: list[float] = []  # recent quarterly revenues (oldest -> newest)
    sector: str | None = None  # readable SIC sector label

    @property
    def in_buy_zone(self) -> bool:
        return (
            self.target_price is not None
            and self.target_price > 0
            and self.last_price is not None
            and self.last_price <= self.target_price
        )

    @property
    def pct_from_target(self) -> float | None:
        if (
            self.target_price is None
            or self.target_price <= 0
            or self.last_price is None
        ):
            return None
        return ((self.last_price - self.target_price) / self.target_price) * 100.0


class RankedStock(BaseModel):
    """One company in the cross-market Valuation & Conviction Rankings."""

    cik: str
    ticker: str
    name: str
    sector: str | None = None
    last_price: float | None = None
    target_price: float | None = None
    upside_pct: float | None = None
    signal: str | None = None
    confidence: str | None = None
    market_cap: float | None = None
    revenue_yoy_pct: float | None = None
    net_margin_pct: float | None = None
    fcf_margin_pct: float | None = None
    quality_score: int = 50
    watching: bool = False


class PopularStock(BaseModel):
    """One of the top traded stocks displayed on the home page."""

    ticker: str
    change_pct: float | None = None


# Watchlist tags (PRD §4.6): at most this many tags per company, each this
# long — enough to group ("dividend", "ai", "watch-earnings") without
# turning the tag editor into a second notes field.
_MAX_WATCHLIST_TAGS = 5
_MAX_WATCHLIST_TAG_LEN = 20


def _normalize_tags(raw: str | None) -> str | None:
    """Normalize a comma-separated tag string for storage.

    Splits on commas, strips whitespace, drops empties, dedupes
    case-insensitively (first casing wins), truncates each tag to
    ``_MAX_WATCHLIST_TAG_LEN`` chars and keeps the first
    ``_MAX_WATCHLIST_TAGS``. Returns None when nothing remains (cleared).
    """
    if not raw:
        return None
    seen: set[str] = set()
    tags: list[str] = []
    for part in raw.split(","):
        tag = part.strip()[:_MAX_WATCHLIST_TAG_LEN].strip()
        if not tag or tag.lower() in seen:
            continue
        seen.add(tag.lower())
        tags.append(tag)
        if len(tags) >= _MAX_WATCHLIST_TAGS:
            break
    return ", ".join(tags) if tags else None


def _split_tags(stored: str | None) -> list[str]:
    """Stored comma-separated tags → list (already normalized at write)."""
    return [t for t in (stored or "").split(", ") if t]


class VsCompany(BaseModel):
    """One side of a cross-company comparison (PRD §4.2, compare slice)."""

    ticker: str
    name: str
    sector: str | None
    period_label: str  # latest quarter, e.g. "Q3 FY2025"
    kpi: KPISnapshot  # latest-quarter KPIs
    yoy: KPIChange  # YoY change on the latest quarter
    last_price: float | None
    market_cap: float | None
    signal: str  # valuation signal: Strong Buy … Strong Sell | Watch
    upside_pct: float | None  # implied upside to target, in percent
    # Batch 57: same amber honesty note as overview/detail (Company.pending_filing_note)
    # — this side's 10-Q/10-K is filed but EDGAR's companyfacts feed hasn't
    # ingested its figures yet, so the side shows the prior quarter. None when
    # nothing is pending. Wired from DetailContext in _vs_company.
    pending_filing_note: str | None = None
    # Fundamental health factor scores (0-100) for Head-to-Head scorecard.
    composite_score: int | None = None
    growth_score: int | None = None
    profitability_score: int | None = None
    solvency_score: int | None = None
    valuation_score: int | None = None
    # Institutional TTM multiples & margins for comp sheet.
    pe_ttm: float | None = None
    ps_ttm: float | None = None
    net_margin_pct: float | None = None
    fcf_margin_pct: float | None = None


class CompanyVs(BaseModel):
    """Side-by-side comparison of two companies' latest quarters."""

    a: VsCompany
    b: VsCompany


class CompanyOverview(BaseModel):
    cik: str
    name: str
    ticker: str | None = None
    description: str | None = None
    sector: str | None = None
    last_price: float | None = None
    market_cap: float | None = None
    # latest quarter
    latest_label: str          # e.g. "Q2 FY2025"
    latest_period_end: dt.date
    latest_kpi: KPISnapshot
    yoy: KPIChange
    # TTM
    ttm_kpi: KPISnapshot
    ttm_quarters: int  # number of quarters summed (< 4 means partial)
    # Batch 53: set when a 10-Q/10-K has been filed but EDGAR's companyfacts
    # feed hasn't ingested its figures yet, so the page still shows the prior
    # quarter. None when nothing is pending.
    pending_filing_note: str | None = None
    # Fundamental health factor scores (0-100) for Head-to-Head scorecard.
    composite_score: int | None = None
    growth_score: int | None = None
    profitability_score: int | None = None
    solvency_score: int | None = None
    valuation_score: int | None = None
    # Institutional TTM multiples & margins for comp sheet.
    pe_ttm: float | None = None
    ps_ttm: float | None = None
    net_margin_pct: float | None = None
    fcf_margin_pct: float | None = None


class PeriodData(BaseModel):
    """Data for a single selected period (quarterly or yearly aggregate)."""
    label: str                  # "Q2 FY2025" or "FY2025"
    period_end: dt.date | None  # quarter end; the year's last quarter end for yearly
    fiscal_year: int
    fiscal_period: str | None   # "Q1"–"Q4" for quarterly; None for yearly
    quarters_count: int = 0     # stored quarters in the period (1 quarterly; <4 = partial FY)
    kpi: KPISnapshot
    yoy: KPIChange
    qoq: KPIChange | None       # None for yearly
    balance_sheet: BalanceSheet
    balance_sheet_yoy: BalanceSheetChange
    balance_sheet_qoq: BalanceSheetChange | None  # None for yearly


class RangeTableRow(BaseModel):
    """One metric's values across the range window's quarters (chronological)."""
    label: str                  # "Revenue"
    section: str                # "income" | "cashflow" | "balance"
    kind: str                   # "money" | "eps" — picks the template formatter
    values: list[float | None]


class RangeTableData(BaseModel):
    """Metric × quarters grid for a narrowed chart range window.

    Populated only when the detail view's From/To selectors narrow the window
    to 2+ quarters (PRD §4.2, range-mode slice 2); None means the tabbed
    tables keep their single-selected-period view.
    """
    labels: list[str]           # quarter labels, chronological
    rows: list[RangeTableRow]


class RangeKPIData(BaseModel):
    """Window-aggregated hero KPIs for a narrowed chart range (PRD §4.2).

    Populated only when the detail view's From/To selectors narrow the chart
    window to 2+ quarters (same condition as ``range_table``); None keeps the
    hero cards on the selected single period. Flow metrics are summed over
    the window (same nullable-sum convention as TTM — summed EPS is the
    standard approximation); ``change`` compares each sum against the
    immediately preceding equal-length window.
    """
    label: str                   # "Q4 FY2024 → Q2 FY2025"
    quarters: int                # quarters summed in the window
    kpi: KPISnapshot
    change: KPIChange            # vs prior window; all None when no prior quarters
    prior_label: str | None = None   # "Q1 FY2023 → Q3 FY2024"
    prior_quarters: int = 0


class DetailContext(BaseModel):
    """Everything the detail page needs to render."""
    cik: str
    name: str
    ticker: str | None
    sector: str | None
    last_price: float | None
    market_cap: float | None
    # Selector state
    granularity: str            # "quarterly" | "yearly"
    quarter_options: list[str]  # most recent first, e.g. ["Q4 FY2025", ...]
    year_options: list[int]     # most recent first, e.g. [2025, 2024, 2023]
    selected_quarter: str       # e.g. "Q4 FY2025"
    selected_year: int          # e.g. 2025
    # Current period
    current: PeriodData
    # Chart data — all available quarters in chronological order
    chart_labels: list[str]
    chart_revenue: list[float | None]
    chart_eps: list[float | None]
    chart_fcf: list[float | None] = []
    chart_net_margin: list[float | None] = []
    # Chart range window (PRD §4.2, range-mode slice 1): From/To quarter labels
    # bounding the trend chart. Chronological option list; None-safe defaults
    # cover the full history.
    chart_range_options: list[str] = []
    selected_chart_from: str | None = None
    selected_chart_to: str | None = None
    # Range tables (PRD §4.2, range-mode slice 2): metric × quarters grid for
    # a narrowed window (2+ quarters); None keeps the single-period tables.
    range_table: RangeTableData | None = None
    # Range KPIs (PRD §4.2, range-mode slice 3): window-aggregated hero cards
    # for a narrowed window; None keeps the cards on the selected period.
    range_kpi: RangeKPIData | None = None
    # Narrative (company-level, from latest 10-K; None = not available)
    risk_factors: str | None = None
    risk_factors_source: str | None = None
    # Press-release highlights for the *selected* period (None = not available)
    press_release_highlights: str | None = None
    press_release_source: str | None = None
    # Management guidance for the *selected* period (None = not available)
    management_guidance: str | None = None
    management_guidance_source: str | None = None
    # Transcript excerpts / prepared remarks for the *selected* period (None = not available)
    transcript_excerpts: str | None = None
    transcript_source: str | None = None
    # Batch 55: same honesty note as the overview's (Company.pending_filing_note)
    # — a 10-Q/10-K is filed but EDGAR's companyfacts feed hasn't ingested its
    # figures yet, so the page still shows the prior quarter. None when nothing
    # is pending.
    pending_filing_note: str | None = None
    # Fundamental health factor scores (0-100) for Head-to-Head scorecard.
    composite_score: int | None = None
    growth_score: int | None = None
    profitability_score: int | None = None
    solvency_score: int | None = None
    valuation_score: int | None = None
    # Institutional TTM multiples & margins for comp sheet.
    pe_ttm: float | None = None
    ps_ttm: float | None = None
    net_margin_pct: float | None = None
    fcf_margin_pct: float | None = None


class MetricDelta(BaseModel):
    """Absolute and percentage change from period B to period A (None = not computable)."""
    absolute: float | None = None
    pct: float | None = None


class CompareDeltas(BaseModel):
    """Cross-period deltas for every KPI and balance-sheet metric."""
    revenue: MetricDelta = MetricDelta()
    net_income: MetricDelta = MetricDelta()
    eps_basic: MetricDelta = MetricDelta()
    eps_diluted: MetricDelta = MetricDelta()
    free_cash_flow: MetricDelta = MetricDelta()
    total_assets: MetricDelta = MetricDelta()
    total_liabilities: MetricDelta = MetricDelta()
    total_equity: MetricDelta = MetricDelta()
    cash_and_equivalents: MetricDelta = MetricDelta()
    redeemable_nci: MetricDelta = MetricDelta()
    temporary_equity: MetricDelta = MetricDelta()


class CompareContext(BaseModel):
    """Side-by-side comparison of two periods (PRD §4.2).

    mode="quarterly" compares two quarters (slice 1); mode="yearly"
    compares two fiscal-year aggregates (slice 2, added 2026-09-29).
    """
    cik: str
    name: str
    ticker: str | None
    pending_filing_note: str | None = None
    # Fundamental health factor scores (0-100) for Head-to-Head scorecard.
    composite_score: int | None = None
    growth_score: int | None = None
    profitability_score: int | None = None
    solvency_score: int | None = None
    valuation_score: int | None = None
    # Institutional TTM multiples & margins for comp sheet.
    pe_ttm: float | None = None
    ps_ttm: float | None = None
    net_margin_pct: float | None = None
    fcf_margin_pct: float | None = None  # batch 56: amber honesty note, same as overview/detail
    sector: str | None
    last_price: float | None
    market_cap: float | None
    mode: str = "quarterly"     # "quarterly" | "yearly"
    # Selector state
    quarter_options: list[str]  # most recent first, e.g. ["Q4 FY2025", ...]
    year_options: list[int] = []  # most recent first, e.g. [2025, 2024]
    period_a_label: str
    period_b_label: str
    preset: str | None          # "yoy" | "qoq" | "5y" | None (free-form); quarterly only
    # The two periods + cross deltas (A minus B)
    a: PeriodData
    b: PeriodData
    deltas: CompareDeltas


# ── service ───────────────────────────────────────────────────────────────────

def _seed_time_enrichment(db: Session, cik: str, ticker: str) -> None:
    """Backfill description + price at seed time so newly seeded companies
    don't wait for a page view to become presentable (batch 64: 18 seeded
    companies had no description and 6 had no price, because seeding never
    ran enrichment — it only happened inside ``enrich_company`` on views).

    Blank-only (never overwrites a populated field, unlike
    ``enrich_company``'s clear-on-None policy) and never raises: a transient
    Wikipedia or Yahoo failure just leaves the field blank for
    ``enrich_company`` to fill on the next page view.
    """
    company = db.get(Company, cik)
    if company is None:
        return
    if not (company.description or "").strip():
        try:
            company.description = get_description(company.name, ticker=ticker)
        except Exception:
            logger.warning("seed-time description fetch failed for %s", ticker, exc_info=True)
    if company.last_price is None:
        try:
            quote = get_quote(ticker)
            if quote.last_price is not None:
                company.last_price = quote.last_price
            if quote.market_cap is not None:
                company.market_cap = quote.market_cap
        except Exception:
            logger.warning("seed-time quote fetch failed for %s", ticker, exc_info=True)


def _is_blank_disclosure(value: str | None) -> bool:
    """True when a stored disclosure field holds no content (batch 149).

    None or whitespace-only both count as missing: an empty string is not
    a previously-good value, so the enrichment fill and its triggers must
    treat it exactly like None, or the row can never self-heal.
    """
    return value is None or not value.strip()


def _has_blank_disclosure(row: QuarterlyFinancial) -> bool:
    """True when highlights, guidance, or the transcript excerpt is blank."""
    return (
        _is_blank_disclosure(row.press_release_highlights)
        or _is_blank_disclosure(row.management_guidance)
        or _is_blank_disclosure(row.transcript_excerpts)
    )


def _utc_now() -> dt.datetime:
    """Naive UTC timestamp, matching the other datetime columns."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _disclosure_check_is_fresh(
    checked_at: dt.datetime | None, now: dt.datetime
) -> bool:
    """True when a negative exhibit check is still inside the skip window.

    A missing stamp, a non-datetime value, or a timestamp in the future is
    not fresh: the crawl runs. Fresh means ``0 <= age < DISCLOSURE_EMPTY_CHECK_TTL``.
    """
    if not isinstance(checked_at, dt.datetime):
        return False
    if checked_at.tzinfo is not None:
        checked_at = checked_at.astimezone(dt.timezone.utc).replace(tzinfo=None)
    age = (now - checked_at).total_seconds()
    return 0 <= age < DISCLOSURE_EMPTY_CHECK_TTL


_QUARTER_LABEL_RE = re.compile(r"\bQ([1-4])\s+FY(\d{4})\b")


def _correct_stale_source_label(
    stored: str | None, live: str | None, fiscal_period: str | None
) -> str | None:
    """Corrected source label when the stored quarter is a pre-batch-52
    fossil, else None.

    Rows enriched before the batch-52 count-back fix carry a "Q1" source
    label for a Q3 (or Q2) quarter — the old labeler counted forward from
    Q1 in a mid-cycle window. The live discovery label is correct now,
    but the backfill only fills blank fields, so a wrong-but-present label
    stayed wrong forever (14 rows: NFLX/PLUG/AMZN/XOM/... Q3 FY2024
    stored as "Q1 FY2024"). Correct it only on a two-against-one vote:
    the stored quarter disagrees with the live quarter, the live quarter
    equals the row's XBRL fiscal_period, and the fiscal years agree — so
    only the quarter moves, never the year. The Feb-year-end FY-offset
    convention question (stored FY vs live FY disagreeing) is untouched,
    and a row whose own fiscal_period is suspect (e.g. fiscal_year 2021
    on a 2024 row) never corrects, because the live quarter cannot match
    its fiscal_period.
    """
    if not stored or not live or not fiscal_period:
        return None
    sm = _QUARTER_LABEL_RE.search(stored)
    lm = _QUARTER_LABEL_RE.search(live)
    if sm is None or lm is None:
        return None
    if sm.group(1) == lm.group(1):
        return None  # quarters agree — nothing stale
    if sm.group(2) != lm.group(2):
        return None  # fiscal years disagree — the offset-convention
        # question, not a fossil; leave the label alone
    if f"Q{lm.group(1)}" != fiscal_period:
        return None  # live quarter does not match the row's own fiscal
        # quarter — the stored label is not the odd one out
    return re.sub(
        r"\bQ[1-4](?=\s+FY\d{4})", f"Q{lm.group(1)}", stored, count=1
    )


class FinancialsService:
    """Financial statement extraction, persistence, and enrichment service."""

    def __init__(
        self,
        edgar_client: EdgarClient | None = None,
        session: Session | None = None,
    ) -> None:
        self.edgar_client = edgar_client or EdgarClient()
        self._session = session

    def recent_quarterly_financials(
        self,
        cik: str | int,
        periods: int = 4,
    ) -> list[QuarterlyFinancials]:
        normalized_cik = normalize_cik(cik)
        submissions = self.edgar_client.submissions(normalized_cik)
        companyfacts = companyfacts_with_predecessors(self.edgar_client, normalized_cik)
        return extract_recent_quarterly_financials(
            companyfacts,
            fiscal_year_end=submissions.get("fiscalYearEnd"),
            periods=periods,
            sic=submissions.get("sic"),
        )

    def fetch_and_persist(
        self,
        ticker: str,
        periods: int = 8,
        session: Session | None = None,
        enrich: bool = True,
    ) -> list[QuarterlyFinancials]:
        """Fetch XBRL financials from EDGAR and upsert into SQLite.

        The default window is 8 quarters (not 4): every route seeds with
        ``periods=8``, and a thinner default left ad-hoc seeds (LMT, ZTS,
        PYPL — batch 44) with half a window and NULL freshness markers,
        degrading YoY comparisons and the valuation card until a page view
        happened to trigger the refresh.

        ``enrich`` (batch 64): also backfill the company description and
        price/market-cap at seed time, blank-only and never-raising, so a
        newly seeded company is presentable without waiting for a page
        view. Pass ``enrich=False`` for fully hermetic unit tests.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        # Deliberate pull: always read live EDGAR, never a cached snapshot.
        # The disk cache has a TTL, but the pull only happens when the
        # freshness check suspects new data, so it must see the current feed.
        submissions = self.edgar_client.submissions(cik, fresh=True)
        companyfacts = companyfacts_with_predecessors(self.edgar_client, cik, fresh=True)
        # Batch 293: recover quarters from filings SEC hasn't aggregated
        # into companyfacts yet (accession-gated; no-op when ingested).
        _augment_with_uningested_filings(
            self.edgar_client, cik, submissions, companyfacts
        )
        # Batch 301: multi-class filers tag EPS only per share class
        # (dimensional), which companyfacts never carries — recover the
        # traded class's EPS from the filings when EPS is missing for
        # recent ends. Gap-only merge; consolidated facts always win.
        if _eps_missing_for_recent_ends(companyfacts):
            _augment_with_class_eps(
                self.edgar_client, cik, ticker, submissions, companyfacts
            )
        # Batch 303: some filers tag CapEx under an extension concept
        # (LYFT, Dominion), which companyfacts never carries — recover
        # the cash-flow line from the filings when CapEx is missing for
        # recent ends. Finance SICs are skipped: FCF is suppressed for
        # them by design, so the recovery could never render.
        if not _is_finance_sic(submissions.get("sic")) and (
            _capex_missing_for_recent_ends(companyfacts)
        ):
            _augment_with_extension_capex(
                self.edgar_client, cik, submissions, companyfacts
            )
        latest_filing = _latest_quarterly_filing_date(submissions)

        rows = extract_recent_quarterly_financials(
            companyfacts,
            fiscal_year_end=submissions.get("fiscalYearEnd"),
            periods=periods,
            sic=submissions.get("sic"),
        )
        # The marker must reflect filings actually incorporated, not merely
        # seen: companyfacts can lag a filing, and marking an un-ingested
        # filing processed would suppress the refresh that picks its quarter
        # up once the facts appear.
        processed_filing = _processed_filing_marker(submissions, rows)

        db = session or self._session or get_session()
        try:
            _upsert_company(
                db, cik, submissions, ticker,
                xbrl_filings_processed=processed_filing,
            )
            for row in rows:
                _upsert_financial(db, cik, row)
            if enrich:
                _seed_time_enrichment(db, cik, ticker)
            db.commit()
            if processed_filing is not None:
                # The pull just incorporated this filing: record it so a
                # same-process freshness check doesn't immediately re-pull.
                with _filings_check_lock:
                    _filings_check_state[cik] = (time.time(), processed_filing)
        except Exception:
            db.rollback()
            raise
        finally:
            if session is None and self._session is None:
                db.close()

        # Batch 82: the pull just settled — (re)compute the "filed but EDGAR
        # hasn't ingested" note at seed time too, so a newly seeded company
        # whose latest filing lags in companyfacts (e.g. ABT's Q2-2026 10-Q,
        # filed 2026-07-28, still absent from the feed) shows the honesty note
        # without waiting for a page-view-triggered freshness check. Mirrors
        # the refresh path; never raises.
        self._update_pending_filing_note(ticker, cik, submissions)

        return rows

    def refresh_financials_if_stale(self, ticker: str) -> bool:
        """Re-pull XBRL financials when EDGAR shows a newer 10-Q/10-K.

        Company pages otherwise serve cached quarters forever — ``fetch_and_persist``
        only runs on first visit. This checks the small submissions feed (at most
        once per TTL per company) and re-pulls when a quarterly/annual filing
        postdates the ``xbrl_filings_processed`` marker on the company row, so
        earnings appear in the app after they're filed. Never raises; returns
        True when a refresh ran.
        """
        try:
            cik = _resolve_cik(self.edgar_client, ticker)
        except Exception:
            return False
        now = time.time()
        with _filings_check_lock:
            checked_at, processed = _filings_check_state.get(cik, (0.0, None))
            if now - checked_at < _FILINGS_CHECK_TTL:
                return False
            # Mark checked up-front so a failing EDGAR call doesn't retry
            # on every page view until the TTL expires.
            _filings_check_state[cik] = (now, processed)
        try:
            submissions = self.edgar_client.submissions(cik)
            latest = _latest_quarterly_filing_date(submissions)
            if not latest:
                return False
            db = self._session or get_session()
            try:
                stored_ends = sorted(
                    r.isoformat()
                    for r in db.scalars(
                        select(QuarterlyFinancial.period_end).where(
                            QuarterlyFinancial.cik == cik
                        )
                    ).all()
                )
                processed_db = db.scalar(
                    select(Company.xbrl_filings_processed).where(
                        Company.cik == cik
                    )
                )
                skipped_db = _read_skipped_quarters(
                    db.scalar(
                        select(Company.xbrl_skipped_quarters).where(
                            Company.cik == cik
                        )
                    )
                )
            finally:
                if self._session is None:
                    db.close()
            if not stored_ends:
                return False  # first-visit path in the route handles this
            max_period_end_iso = stored_ends[-1]
            # The persisted marker is the primary guard: a filing date always
            # postdates the quarter's period end, so comparing the filing
            # date against period_end alone would re-pull after every restart.
            # Rows that predate the marker (NULL) get one heuristic pass
            # against the newest stored quarter-end, then the marker is set.
            known = processed_db if processed_db is not None else processed
            if known is not None:
                needs_refresh = latest > known
                if not needs_refresh:
                    # Middle-gap check (batch 44): a quarterly filing older
                    # than the marker whose quarter never made it into the
                    # extracted rows would otherwise never refire — see
                    # _has_unprocessed_quarter_in_window. Acknowledged
                    # stub quarters (batch 48) don't count.
                    needs_refresh = _has_unprocessed_quarter_in_window(
                        submissions, stored_ends, known, skipped_db
                    )
            else:
                needs_refresh = latest > max_period_end_iso
            if needs_refresh:
                self.fetch_and_persist(ticker, periods=8)
                db2 = self._session or get_session()
                try:
                    # Fill highlights for the new quarter; only touches rows
                    # missing them, never wipes on transient failure. Batch 89:
                    # time-budgeted — the quarterly refresh path must not hang
                    # on a slow filer's exhibit crawl.
                    self._enrich_press_release_highlights(
                        db2, ticker, cik,
                        deadline=time.monotonic() + DISCLOSURE_BACKFILL_BUDGET_SECONDS,
                    )
                    # Acknowledge ingested-but-unextractable middle gaps (batch
                    # 48): a refire that still yields no quarter for an
                    # in-window filing whose facts ARE in companyfacts is
                    # futile (stub periods) — record it so the middle-gap
                    # check stops re-pulling every 6h. Filings whose facts are
                    # still absent keep retrying (the batch-37 ingestion lag).
                    self._acknowledge_unextractable_quarters(db2, cik, submissions)
                    db2.commit()
                except Exception:
                    db2.rollback()
                finally:
                    if self._session is None:
                        db2.close()
                with _filings_check_lock:
                    _filings_check_state[cik] = (now, latest)
                # Batch 53: the pull just settled — (re)compute the
                # "filed but EDGAR hasn't ingested" note so the page explains
                # any still-missing quarter instead of silently showing stale
                # data. Clears automatically once the quarter lands.
                self._update_pending_filing_note(ticker, cik, submissions)
                return True
            # No refresh needed: submissions shows no 10-Q/10-K newer than
            # the stored marker and no in-window gap. The note update below
            # reads companyfacts only when a candidate filing is still
            # missing, so this path does not download that file. A "filed
            # but not in the feed yet" sentence therefore waits until the
            # next real refresh, which is when the marker is behind.
            self._update_pending_filing_note(ticker, cik, submissions)
            return False
        except Exception:
            logger.warning("filings freshness check failed for %s", ticker, exc_info=True)
            return False

    def _update_pending_filing_note(
        self, ticker: str, cik: str, submissions: dict
    ) -> None:
        """Persist or clear the 'filed but EDGAR hasn't ingested' note.

        Takes the submissions feed already fetched by the caller (never
        re-fetches it). Companyfacts is downloaded only when that feed
        shows a quarterly filing newer than the stored marker, or an
        in-window quarter that was never stored: with neither, the note
        cannot name a missing quarter, so the multi-megabyte companyfacts
        file is left untouched. Writes only when the note changed. Never
        raises.
        """
        try:
            db = self._session or get_session()
            try:
                company = db.get(Company, cik)
                if company is None:
                    return
                rows = (
                    db.execute(
                        select(QuarterlyFinancial)
                        .where(QuarterlyFinancial.cik == cik)
                        .order_by(QuarterlyFinancial.period_end.desc())
                    )
                    .scalars()
                    .all()
                )
                if not rows:
                    return
                stored_ends = sorted(r.period_end.isoformat() for r in rows)
                skipped = _read_skipped_quarters(company.xbrl_skipped_quarters)
                marker = company.xbrl_filings_processed
                fiscal_year_end = company.fiscal_year_end
                newest = rows[0]
                newest_end = newest.period_end
                newest_label = (newest.fiscal_year, newest.fiscal_period)
                existing_note = company.pending_filing_note
                # Submissions alone is enough to know there is nothing to
                # explain. Companyfacts is what distinguishes "filed, facts
                # not ingested yet" from "facts are there, extraction missed
                # them", and that file is the expensive read.
                needs_facts = bool(
                    _pending_filing_candidates(
                        submissions, stored_ends, marker, skipped
                    )
                )
            finally:
                if self._session is None:
                    db.close()

            if needs_facts:
                # Download only after the read transaction is closed, so a
                # slow companyfacts response does not hold SQLite.
                companyfacts = companyfacts_with_predecessors(
                    self.edgar_client, cik
                )
            else:
                companyfacts = {}
            note = _pending_filing_note(
                submissions,
                companyfacts,
                stored_ends,
                marker,
                skipped,
                fiscal_year_end=fiscal_year_end,
                newest_end=newest_end,
                newest_label=newest_label,
            )
            if (existing_note or None) == (note or None):
                return
            db = self._session or get_session()
            try:
                company = db.get(Company, cik)
                if company is None:
                    return
                company.pending_filing_note = note
                db.commit()
            finally:
                if self._session is None:
                    db.close()
        except Exception:
            logger.warning(
                "pending filing note update failed for %s", ticker, exc_info=True
            )

    def _acknowledge_unextractable_quarters(
        self, db: Session, cik: str, submissions: dict
    ) -> None:
        """Record in-window filings whose quarters are structurally unextractable.

        Called after a refire pulled fresh companyfacts. For each in-window
        quarterly filing still missing its quarter: when the filing's revenue
        facts are ingested but stub-shaped (a 10-Q stub period, or a 10-K
        whose 9M is stubbed so FY−9M can never derive Q4), retrying is
        futile — acknowledge the reportDate in
        ``Company.xbrl_skipped_quarters`` so the middle-gap check stops
        re-pulling every 6h. When the revenue facts simply aren't ingested
        yet (the batch-37/APLD lag — a filing can be partially ingested, so
        the check is scoped to the revenue chain, not any-tag facts), the
        retry loop is left alone. Reads the just-warmed disk cache, so no
        extra EDGAR request. Never raises; runs inside the caller's
        transaction.
        """
        try:
            company = db.get(Company, cik)
            if company is None:
                return
            skipped = _read_skipped_quarters(company.xbrl_skipped_quarters)
            stored_ends = sorted(
                r.isoformat()
                for r in db.scalars(
                    select(QuarterlyFinancial.period_end).where(
                        QuarterlyFinancial.cik == cik
                    )
                ).all()
            )
            marker = company.xbrl_filings_processed
            if not stored_ends or marker is None:
                return
            missing = _missing_in_window_quarters(
                submissions, stored_ends, marker, skipped
            )
            if not missing:
                return
            companyfacts = companyfacts_with_predecessors(self.edgar_client, cik)
            revenue_facts = _revenue_duration_facts(companyfacts)
            new = sorted(
                {m for m in missing if _is_structural_gap(revenue_facts, submissions, m)}
                - skipped
            )
            if new:
                company.xbrl_skipped_quarters = json.dumps(sorted(skipped | set(new)))
                logger.info(
                    "acknowledged unextractable quarters for %s: %s",
                    cik, ", ".join(new),
                )
        except Exception:
            logger.warning(
                "quarter acknowledgment failed for %s", cik, exc_info=True
            )

    def enrich_company(
        self,
        ticker: str,
        session: Session | None = None,
        disclosure_budget_seconds: float | None = DISCLOSURE_BACKFILL_BUDGET_SECONDS,
        *,
        force_disclosure_recrawl: bool = False,
    ) -> None:
        """Update description, price, and market cap for an existing company.

        ``disclosure_budget_seconds`` (batch 89) bounds the per-quarter 8-K
        exhibit crawl so first-view renders never hang on a slow filer; the
        remaining quarters self-heal on later visits. ``None`` = unbounded.

        ``force_disclosure_recrawl`` ignores a recent negative exhibit check.
        The manual Refresh route sets it. Ordinary page views do not.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise ValueError(f"Company with CIK {cik} not in DB — run fetch_and_persist first")

            quote = get_quote(ticker)
            description = get_description(company.name, ticker=ticker)

            # Price and market cap are point-in-time snapshots; never wipe a
            # previously-good value when a transient quote failure returns None
            # (same policy as risk factors and press-release highlights below).
            if quote.last_price is not None:
                company.last_price = quote.last_price
            if quote.market_cap is not None:
                company.market_cap = quote.market_cap
            company.description = description  # None clears a stale description

            # Risk factors are expensive to fetch and parse; only overwrite when
            # we successfully extract them, so a transient failure never wipes a
            # previously-good value.
            rf_text, rf_source = self._fetch_risk_factors(cik)
            if rf_text is not None:
                company.risk_factors = rf_text
                company.risk_factors_source = rf_source

            # Press-release highlights are per-period and equally expensive; fill
            # only rows that don't have them yet, and never wipe a
            # previously-good value on transient failure. Batch 89: the
            # exhibit crawl is time-budgeted — a slow filer must not hold a
            # page render hostage; unfilled quarters self-heal on later visits.
            deadline = (
                None
                if disclosure_budget_seconds is None
                else time.monotonic() + disclosure_budget_seconds
            )
            self._enrich_press_release_highlights(
                db, ticker, cik, deadline=deadline, force=force_disclosure_recrawl
            )

            # One valuation snapshot per day — powers the "signal changed"
            # indicator on the Overview card (PRD §4.11).
            self.record_valuation_snapshot(ticker, session=db)

            company.updated_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            if session is None and self._session is None:
                db.close()

    def _fetch_risk_factors(self, cik: str) -> tuple[str | None, str | None]:
        """Fetch the latest 10-K and extract Item 1A. Returns (text, source_label).

        Best-effort: any network or parse failure yields (None, None) and is
        logged, never raised — enrichment must not fail on missing narrative.
        """
        try:
            submissions = self.edgar_client.submissions(cik)
            filing = latest_annual_filing(submissions)
            if filing is None:
                # No 10-K in the recent submissions page (SEC paginates older
                # filings into filings.files, which we don't yet traverse).
                logger.warning("No 10-K found in recent submissions for CIK %s", cik)
                return None, None
            html = self.edgar_client.fetch_text(filing_doc_url(cik, filing))
            text = extract_risk_factors(html)
            if text is None:
                return None, None
            return text, f"10-K filed {filing.filing_date.isoformat()}"
        except Exception:
            logger.warning("Risk-factors extraction failed for CIK %s", cik, exc_info=True)
            return None, None

    def _enrich_press_release_highlights(
        self,
        db: Session,
        ticker: str,
        cik: str,
        deadline: float | None = None,
        *,
        force: bool = False,
    ) -> None:
        """Fill missing per-period press-release highlights from 8-K ex-99 exhibits.

        Matches each stored quarter to its earnings-release 8-K by period-end
        date (the stable period key — not FY/FP labels). Best-effort: rows
        without a matched exhibit keep None and render "Not available for this
        period"; a transient failure never wipes a previously-good value.

        ``deadline`` is an absolute ``time.monotonic()`` timestamp (batch 89):
        the per-quarter exhibit crawl stops when it passes, so page render
        paths never block on a slow filer. Quarters are processed latest-first
        so the budget fills the most valuable rows first (latest quarter =
        AI-briefing context + detail default view); the remaining NULLs are
        picked up by the next lazy trigger. ``None`` means unbounded.

        Batch 149: "missing" means blank (None or whitespace-only), not just
        None — a stored empty string is not a value, and the old ``is None``
        checks let exactly one such row (PCAR Q1 FY2026, stored '') sit
        unfillable forever: the lazy trigger fired on its NULL guidance,
        but the highlights fill skipped it because '' is not None.

        A completed check that leaves a field blank stamps
        ``disclosure_checked_at``. Page views skip that quarter until
        ``DISCLOSURE_EMPTY_CHECK_TTL`` elapses, so a blank result is not
        re-downloaded on every overview, detail, slicer, and tearsheet
        request. ``force`` (the Refresh button) ignores the stamp. A download
        or parse error does not stamp, so the next view retries. Quarters the
        deadline never reaches are not stamped either.
        """
        rows: list[QuarterlyFinancial] = (
            db.execute(
                select(QuarterlyFinancial).where(QuarterlyFinancial.cik == cik)
            )
            .scalars()
            .all()
        )
        now = _utc_now()
        # Latest-first: under a deadline the most-viewed rows fill first.
        # A fresh negative check is not "missing" for this visit unless the
        # caller is forcing a recrawl.
        missing = sorted(
            (
                r
                for r in rows
                if _has_blank_disclosure(r)
                and (
                    force
                    or not _disclosure_check_is_fresh(r.disclosure_checked_at, now)
                )
            ),
            key=lambda r: r.period_end,
            reverse=True,
        )
        if not missing:
            return

        try:
            # Batch 97: pass the oldest stored period so discovery paginates
            # far enough to cover it — the stored window can lag submissions
            # when EDGAR companyfacts is behind (pending-filing cohort).
            oldest = min(r.period_end for r in rows)
            periods = discover_earnings_filings(
                ticker, self.edgar_client, n_quarters=len(rows),
                oldest_period_end=oldest,
            )
        except Exception:
            logger.warning(
                "Earnings-release discovery failed for %s", ticker, exc_info=True
            )
            return
        by_period_end = {p.period_end: p for p in periods}

        for i, row in enumerate(missing):
            if deadline is not None and time.monotonic() >= deadline:
                logger.info(
                    "Disclosure backfill budget expired for %s; %d quarter(s) deferred",
                    ticker,
                    len(missing) - i,
                )
                break
            period = by_period_end.get(row.period_end)
            if period is None:
                # Discovery ran and this quarter has no earnings exhibit.
                # Remember that so the next view does not re-download the
                # filing indexes just to learn the same thing.
                row.disclosure_checked_at = now
                continue
            hl, hl_src, gd, gd_src, ex, ex_src, checked = (
                self._read_exhibit_disclosures(cik, period)
            )
            # Never overwrite a previously-good value — only fill fields that
            # are still missing (a transient failure never wipes good data).
            # Batch 149: blank ('' / whitespace) counts as missing, not good.
            if hl is not None and _is_blank_disclosure(row.press_release_highlights):
                row.press_release_highlights = hl
                row.press_release_source = hl_src
            if gd is not None and _is_blank_disclosure(row.management_guidance):
                row.management_guidance = gd
                row.management_guidance_source = gd_src
            if ex is not None and _is_blank_disclosure(row.transcript_excerpts):
                row.transcript_excerpts = ex
                row.transcript_source = ex_src
            # Batch 171: correct a stale source label while this period is
            # already re-fetched — a wrong-but-present label was never
            # overwritten by the blank-only fills above, so the pre-batch-52
            # "Q1" fossils stayed wrong forever. Only the quarter moves,
            # only when live and the row's fiscal quarter agree.
            for attr, live_src in (
                ("press_release_source", hl_src),
                ("management_guidance_source", gd_src),
                ("transcript_source", ex_src),
            ):
                corrected = _correct_stale_source_label(
                    getattr(row, attr), live_src, row.fiscal_period
                )
                if corrected is not None:
                    setattr(row, attr, corrected)
            if not _has_blank_disclosure(row):
                row.disclosure_checked_at = None
            elif checked:
                row.disclosure_checked_at = now

    def _fetch_press_release_highlights(
        self, cik: str, period: EarningsPeriod
    ) -> tuple[str | None, str | None]:
        """Fetch an 8-K ex-99 exhibit and extract highlights. Returns (text, source)."""
        hl, hl_src, _, _, _, _ = self._fetch_press_release_disclosures(cik, period)
        return hl, hl_src

    def _fetch_press_release_disclosures(
        self, cik: str, period: EarningsPeriod
    ) -> tuple[str | None, str | None, str | None, str | None, str | None, str | None]:
        """Fetch an 8-K ex-99 exhibit and extract highlights, guidance, and transcript excerpts.

        Best-effort: any network or parse failure yields (None, None, ...) and is
        logged, never raised — enrichment must not fail on missing narrative.
        """
        hl, hl_src, gd, gd_src, ex, ex_src, _checked = self._read_exhibit_disclosures(
            cik, period
        )
        return hl, hl_src, gd, gd_src, ex, ex_src

    def _read_exhibit_disclosures(
        self, cik: str, period: EarningsPeriod
    ) -> tuple[
        str | None, str | None, str | None, str | None, str | None, str | None, bool
    ]:
        """Read one earnings exhibit. The last element is whether the check finished.

        ``checked`` is True when there is no exhibit URL or the download and
        extractors ran. It is False when the download or parse raised, so the
        caller does not record a negative result for a transient failure.
        """
        try:
            url = er_doc_url(cik, period)
            if url is None:
                # No ex-99 exhibit found (some companies embed the release in
                # the 8-K primary document, which we don't yet handle).
                logger.info(
                    "No ex-99 exhibit for CIK %s period %s", cik, period.quarter_label
                )
                return None, None, None, None, None, None, True
            html = self.edgar_client.fetch_text(url)
            hl = extract_press_release_highlights(html)
            hl_src = f"Earnings release {period.quarter_label}" if hl else None
            gd = extract_management_guidance(html)
            gd_src = f"8-K guidance, {period.quarter_label}" if gd else None
            ex = extract_transcript_excerpts(html)
            ex_src = f"8-K remarks, {period.quarter_label}" if ex else None
            return hl, hl_src, gd, gd_src, ex, ex_src, True
        except Exception:
            logger.warning(
                "Press-release extraction failed for CIK %s period %s",
                cik, period.quarter_label, exc_info=True,
            )
            return None, None, None, None, None, None, False

    def get_overview(self, ticker: str, session: Session | None = None) -> CompanyOverview:
        """Return everything needed to render the Overview page."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")

            rows = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.desc())
                    .limit(8)
                )
                .scalars()
                .all()
            )

            if not rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")

            latest = rows[0]
            latest_kpi = _to_kpi(latest)
            ttm_rows = list(rows[:4])
            ttm_kpi = _compute_ttm(ttm_rows)
            yoy = _compute_yoy(latest, list(rows))

            live_quote = peeked_quote(company.ticker or ticker)
            effective_price = (
                live_quote.last_price
                if (live_quote and live_quote.last_price is not None)
                else company.last_price
            )
            effective_market_cap = (
                live_quote.market_cap
                if (live_quote and live_quote.market_cap is not None)
                else company.market_cap
            )

            return CompanyOverview(
                cik=cik,
                name=company.name,
                ticker=company.ticker,
                description=company.description,
                sector=sector_for_sic(company.sic),
                last_price=effective_price,
                market_cap=effective_market_cap,
                latest_label=f"{latest.fiscal_period} FY{latest.fiscal_year}",
                latest_period_end=latest.period_end,
                latest_kpi=latest_kpi,
                yoy=yoy,
                ttm_kpi=ttm_kpi,
                ttm_quarters=len(ttm_rows),
                pending_filing_note=company.pending_filing_note,
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def get_valuation(self, ticker: str, session: Session | None = None) -> ValuationSignal:
        """Compute the rules-based valuation signal for the Overview page.

        Uses stored EDGAR financials plus the last fetched Yahoo quote — no
        network calls, so it is cheap to render on every page view.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")

            rows = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.desc())
                )
                .scalars()
                .all()
            )
            if not rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")

            # Batch 63: strict per-metric TTM windows — a 4-quarter window with a
            # per-metric gap (e.g. NTRS Q2 2026 filed net income but no XBRL
            # EPS facts) must not silently sum fewer than 4 quarters; the
            # missing metric is None so EPS-dependent paths are skipped and
            # the model falls back to the sales path instead of fabricating
            # a signal on understated TTM earnings.
            ttm = _compute_ttm_strict(list(rows[:4]))
            prior_ttm = _compute_ttm_strict(list(rows[4:8])) if len(rows) >= 8 else None

            # Growth input, best available first.
            growth_pct: float | None = None
            growth_is_fallback = False
            if prior_ttm is not None:
                growth_pct = _pct_change(ttm.eps_diluted, prior_ttm.eps_diluted)
            if growth_pct is None:
                yoy = _compute_yoy(rows[0], list(rows))
                growth_pct = yoy.eps_diluted
                growth_is_fallback = True
            if growth_pct is None and prior_ttm is not None:
                growth_pct = _pct_change(ttm.net_income, prior_ttm.net_income)
                growth_is_fallback = True

            revenue_growth_pct: float | None = None
            if prior_ttm is not None:
                revenue_growth_pct = _pct_change(ttm.revenue, prior_ttm.revenue)

            # Batch 72: FFO growth for the REIT P/FFO path — TTM-over-TTM
            # first, same-fiscal-quarter YoY as fallback (mirrors the EPS
            # growth logic above).
            ffo_growth_pct: float | None = None
            ffo_growth_is_fallback = False
            if prior_ttm is not None:
                ffo_growth_pct = _pct_change(ttm.ffo, prior_ttm.ffo)
            if ffo_growth_pct is None:
                yoy_ffo = _compute_yoy(rows[0], list(rows)).ffo
                ffo_growth_pct = yoy_ffo
                ffo_growth_is_fallback = yoy_ffo is not None
            # Batch 72: the quarterly FFO window for the dominant-quarter
            # guard — a TTM base owned by one quarter is a one-off, not a
            # run-rate. Only passed when all four quarters have FFO (the
            # strict TTM already guarantees ttm.ffo is None otherwise).
            ffo_quarters: list[tuple[str, float]] | None = None
            if ttm.ffo is not None and len(rows) >= 4:
                window = [
                    (f"{r.fiscal_year}{r.fiscal_period}", r.ffo)
                    for r in rows[:4]
                ]
                if all(v is not None for _, v in window):
                    ffo_quarters = [(label, v) for label, v in window]

            live_quote = peeked_quote(company.ticker or ticker)
            effective_price = (
                live_quote.last_price
                if (live_quote and live_quote.last_price is not None)
                else company.last_price
            )
            effective_market_cap = (
                live_quote.market_cap
                if (live_quote and live_quote.market_cap is not None)
                else company.market_cap
            )

            shares_outstanding: float | None = None
            if effective_market_cap and effective_price:
                shares_outstanding = effective_market_cap / effective_price

            # Batch 71: P/B inputs for the bank/insurer book path — latest
            # book equity per share plus TTM return on average book equity.
            ttm_equities = [r.total_equity for r in rows[:4] if r.total_equity]
            avg_equity = (
                sum(ttm_equities) / len(ttm_equities) if ttm_equities else None
            )
            latest_equity = rows[0].total_equity
            book_value_per_share: float | None = None
            if (
                latest_equity
                and latest_equity > 0
                and shares_outstanding
                and shares_outstanding > 0
            ):
                book_value_per_share = latest_equity / shares_outstanding
            roe_pct: float | None = None
            if ttm.net_income is not None and avg_equity and avg_equity > 0:
                roe_pct = ttm.net_income / avg_equity * 100

            ni_quarters: list[tuple[str, float]] | None = None
            if len(rows) >= 4:
                ni_win = [
                    (f"{r.fiscal_year}{r.fiscal_period}", r.net_income)
                    for r in rows[:4]
                ]
                if all(v is not None for _, v in ni_win):
                    ni_quarters = [(lbl, float(v)) for lbl, v in ni_win]

            return compute_valuation(
                ticker=ticker.upper(),
                current_price=effective_price,
                sic=company.sic,
                ni_quarters=ni_quarters,
                ttm_eps_diluted=ttm.eps_diluted,
                eps_growth_pct=growth_pct,
                ttm_revenue=ttm.revenue,
                revenue_growth_pct=revenue_growth_pct,
                shares_outstanding=shares_outstanding,
                ttm_quarters=min(4, len(rows)),
                growth_is_fallback=growth_is_fallback,
                ttm_net_income=ttm.net_income,
                ttm_free_cash_flow=ttm.free_cash_flow,
                market_cap=effective_market_cap,
                is_reit=_is_mreit_sic(company.sic),
                is_bank_insurer=_is_bank_insurer_sic(company.sic),
                book_value_per_share=book_value_per_share,
                roe_pct=roe_pct,
                ttm_ffo=ttm.ffo,
                ffo_growth_pct=ffo_growth_pct,
                ffo_growth_is_fallback=ffo_growth_is_fallback,
                ffo_quarters=ffo_quarters,
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def get_dcf(self, ticker: str, session: Session | None = None) -> DCFModelResult:
        """Compute the 5-year DCF model and sensitivity matrix for the Overview page."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")

            rows = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.desc())
                )
                .scalars()
                .all()
            )
            if not rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")

            ttm = _compute_ttm(list(rows[:4]))
            prior_ttm = _compute_ttm(list(rows[4:8])) if len(rows) >= 8 else None

            growth_pct: float | None = None
            if prior_ttm is not None:
                growth_pct = _pct_change(ttm.eps_diluted, prior_ttm.eps_diluted)
            if growth_pct is None:
                yoy = _compute_yoy(rows[0], list(rows))
                growth_pct = yoy.eps_diluted
            if growth_pct is None and prior_ttm is not None:
                growth_pct = _pct_change(ttm.net_income, prior_ttm.net_income)

            live_quote = peeked_quote(company.ticker or ticker)
            effective_price = (
                live_quote.last_price
                if (live_quote and live_quote.last_price is not None)
                else company.last_price
            )
            effective_market_cap = (
                live_quote.market_cap
                if (live_quote and live_quote.market_cap is not None)
                else company.market_cap
            )

            shares_outstanding: float | None = None
            if effective_market_cap and effective_price:
                shares_outstanding = effective_market_cap / effective_price

            return compute_dcf(
                ticker=ticker.upper(),
                ttm_free_cash_flow=ttm.free_cash_flow,
                shares_outstanding=shares_outstanding,
                current_price=effective_price,
                eps_growth_pct=growth_pct,
                sic=company.sic,
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def record_valuation_snapshot(
        self, ticker: str, session: Session | None = None
    ) -> ValuationHistory | None:
        """Persist today's valuation signal for ``ticker`` (PRD §4.11).

        One row per (cik, date) — refreshing twice in a day updates the row
        in place instead of duplicating it. Called from ``enrich_company`` so
        every refresh leaves a trail; cheap enough to also call standalone.
        Returns ``None`` (and logs) when there is no quarterly data to value
        — enrichment must never fail because of a history snapshot.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            try:
                valuation = self.get_valuation(ticker, session=db)
            except CompanyNotFoundError:
                logger.info("Skipping valuation snapshot for %s: no quarterly data", ticker)
                return None
            today = dt.date.today()
            stmt = (
                insert(ValuationHistory)
                .values(
                    cik=cik,
                    as_of=today,
                    price=valuation.current_price,
                    target_price=valuation.target_price,
                    upside_pct=valuation.upside_pct,
                    signal=valuation.signal,
                    method=valuation.method,
                )
                .on_conflict_do_update(
                    index_elements=["cik", "as_of"],
                    set_={
                        "price": valuation.current_price,
                        "target_price": valuation.target_price,
                        "upside_pct": valuation.upside_pct,
                        "signal": valuation.signal,
                        "method": valuation.method,
                    },
                )
            )
            db.execute(stmt)
            db.flush()
            snapshot = db.execute(
                select(ValuationHistory).where(
                    ValuationHistory.cik == cik, ValuationHistory.as_of == today
                )
            ).scalar_one()
            if session is None and self._session is None:
                db.commit()
            return snapshot
        finally:
            if session is None and self._session is None:
                db.close()

    def get_signal_change(
        self, ticker: str, session: Session | None = None
    ) -> SignalChange | None:
        """Return the signal flip between the two latest snapshots, if any.

        Compares the newest snapshot against the most recent one from an
        earlier date; ``None`` means no history yet or an unchanged signal.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            snaps = (
                db.execute(
                    select(ValuationHistory)
                    .where(ValuationHistory.cik == cik)
                    .order_by(ValuationHistory.as_of.desc())
                    .limit(2)
                )
                .scalars()
                .all()
            )
            if len(snaps) < 2:
                return None
            latest, previous = snaps[0], snaps[1]
            if latest.as_of == previous.as_of or latest.signal == previous.signal:
                return None
            return SignalChange(
                previous_signal=previous.signal,
                previous_date=previous.as_of,
                current_signal=latest.signal,
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def get_valuation_history(
        self, ticker: str, limit: int = 8, session: Session | None = None
    ) -> list[ValuationSnapshot]:
        """Return recent valuation snapshots (newest first) for the Overview timeline."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            snaps = (
                db.execute(
                    select(ValuationHistory)
                    .where(ValuationHistory.cik == cik)
                    .order_by(ValuationHistory.as_of.desc())
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return [
                ValuationSnapshot(
                    as_of=s.as_of,
                    price=s.price,
                    target_price=s.target_price,
                    upside_pct=s.upside_pct,
                    signal=s.signal,
                    method=s.method,
                )
                for s in snaps
            ]
        finally:
            if session is None and self._session is None:
                db.close()

    def watch_ticker(self, ticker: str, session: Session | None = None) -> bool:
        """Pin a company to the watchlist. Returns True (now watching)."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            if db.get(Company, cik) is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")
            if db.get(WatchlistEntry, cik) is None:
                db.add(WatchlistEntry(cik=cik))
                db.commit()
            return True
        finally:
            if session is None and self._session is None:
                db.close()

    def unwatch_ticker(self, ticker: str, session: Session | None = None) -> bool:
        """Remove a company from the watchlist. Returns False (not watching)."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            entry = db.get(WatchlistEntry, cik)
            if entry is not None:
                db.delete(entry)
                db.commit()
            return False
        finally:
            if session is None and self._session is None:
                db.close()

    def is_watching(self, ticker: str, session: Session | None = None) -> bool:
        """Whether the ticker's company is on the watchlist."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            return db.get(WatchlistEntry, cik) is not None
        finally:
            if session is None and self._session is None:
                db.close()

    def get_watchlist_note(
        self, ticker: str, session: Session | None = None
    ) -> str | None:
        """The personal note on a watched company; None when not watching."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            entry = db.get(WatchlistEntry, cik)
            return entry.note if entry is not None else None
        finally:
            if session is None and self._session is None:
                db.close()

    def set_watchlist_note(
        self, ticker: str, note: str | None, session: Session | None = None
    ) -> str | None:
        """Save (or clear, when blank) the note on a watched company.

        Raises CompanyNotFoundError when the ticker is not on the watchlist.
        Notes are capped at 280 characters — a reminder, not an essay.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            entry = db.get(WatchlistEntry, cik)
            if entry is None:
                raise CompanyNotFoundError(f"{ticker} is not on the watchlist")
            entry.note = (note or "").strip()[:280] or None
            db.commit()
            return entry.note
        finally:
            if session is None and self._session is None:
                db.close()

    def get_watchlist_tags(
        self, ticker: str, session: Session | None = None
    ) -> list[str]:
        """The tags on a watched company; [] when not watching or untagged."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            entry = db.get(WatchlistEntry, cik)
            return _split_tags(entry.tags) if entry is not None else []
        finally:
            if session is None and self._session is None:
                db.close()

    def set_watchlist_tags(
        self, ticker: str, tags: str | None, session: Session | None = None
    ) -> list[str]:
        """Save (or clear, when blank) the tags on a watched company.

        Raises CompanyNotFoundError when the ticker is not on the watchlist.
        Tags are normalized (comma-separated, max 5 × 20 chars, deduped).
        Returns the stored tag list.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            entry = db.get(WatchlistEntry, cik)
            if entry is None:
                raise CompanyNotFoundError(f"{ticker} is not on the watchlist")
            entry.tags = _normalize_tags(tags)
            db.commit()
            return _split_tags(entry.tags)
        finally:
            if session is None and self._session is None:
                db.close()

    def get_watchlist_target(
        self, ticker: str, session: Session | None = None
    ) -> float | None:
        """The personal buy-zone target entry price on a watched company."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            entry = db.get(WatchlistEntry, cik)
            return entry.target_price if entry is not None else None
        finally:
            if session is None and self._session is None:
                db.close()

    def set_watchlist_target(
        self,
        ticker: str,
        target_price: float | None,
        session: Session | None = None,
    ) -> float | None:
        """Save (or clear, when None/<=0) the personal buy-zone target price."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            entry = db.get(WatchlistEntry, cik)
            if entry is None:
                raise CompanyNotFoundError(f"{ticker} is not on the watchlist")
            if target_price is not None and target_price > 0:
                entry.target_price = round(float(target_price), 2)
            else:
                entry.target_price = None
            db.commit()
            return entry.target_price
        finally:
            if session is None and self._session is None:
                db.close()

    @staticmethod
    def _recent_revenue_trends(
        ciks: list[str], db: Session, max_points: int = 8
    ) -> dict[str, list[float]]:
        """Batch-load recent quarterly revenues (oldest -> newest) for sparklines."""
        if not ciks:
            return {}
        q_rows = db.execute(
            select(
                QuarterlyFinancial.cik,
                QuarterlyFinancial.period_end,
                QuarterlyFinancial.revenue,
            )
            .where(
                QuarterlyFinancial.cik.in_(ciks),
                QuarterlyFinancial.revenue.is_not(None),
            )
            .order_by(QuarterlyFinancial.cik, QuarterlyFinancial.period_end.asc())
        ).all()
        trends: dict[str, list[float]] = {}
        for cik, _period_end, rev in q_rows:
            if rev is not None:
                trends.setdefault(cik, []).append(float(rev))
        return {k: v[-max_points:] for k, v in trends.items() if len(v) >= 2}

    def get_watchlist(self, session: Session | None = None) -> list[WatchlistRow]:
        """Pinned companies, most recently added first, with live signals."""
        from sqlalchemy.exc import OperationalError
        from tickerlens.models.database import ensure_schema

        db = session or self._session or get_session()
        try:
            stmt = (
                select(WatchlistEntry, Company)
                .join(Company, Company.cik == WatchlistEntry.cik)
                .order_by(WatchlistEntry.added_at.desc())
            )
            try:
                rows = db.execute(stmt).all()
            except OperationalError:
                db.rollback()
                ensure_schema(db.get_bind())
                rows = db.execute(stmt).all()
            trends = self._recent_revenue_trends([e.cik for e, _ in rows], db)
            result: list[WatchlistRow] = []
            for entry, company in rows:
                try:
                    val = self.get_valuation(company.ticker or entry.cik, session=db)
                    signal = val.signal
                    upside_pct = val.upside_pct
                except CompanyNotFoundError:
                    signal = None
                    upside_pct = None
                live_quote = peeked_quote(company.ticker) if company.ticker else None
                effective_price = (
                    live_quote.last_price
                    if (live_quote and live_quote.last_price is not None)
                    else company.last_price
                )
                effective_market_cap = (
                    live_quote.market_cap
                    if (live_quote and live_quote.market_cap is not None)
                    else company.market_cap
                )
                result.append(
                    WatchlistRow(
                        cik=entry.cik,
                        ticker=company.ticker,
                        name=company.name,
                        last_price=effective_price,
                        market_cap=effective_market_cap,
                        signal=signal,
                        note=entry.note,
                        tags=_split_tags(entry.tags),
                        target_price=entry.target_price,
                        upside_pct=upside_pct,
                        revenue_trend=trends.get(entry.cik, []),
                        sector=sector_for_sic(company.sic),
                    )
                )
            return result
        finally:
            if session is None and self._session is None:
                db.close()

    def get_benchmarks(self, session: Session | None = None) -> list[WatchlistRow]:
        """Curated list of market leader benchmarks for the home page."""
        db = session or self._session or get_session()
        try:
            benchmark_tickers = ["NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "TSLA"]
            comps = (
                db.execute(
                    select(Company).where(Company.ticker.in_(benchmark_tickers))
                )
                .scalars()
                .all()
            )
            comp_map = {c.ticker.upper(): c for c in comps if c.ticker}
            trends = self._recent_revenue_trends([c.cik for c in comps], db)
            result: list[WatchlistRow] = []
            for t in benchmark_tickers:
                if t in comp_map:
                    c = comp_map[t]
                    try:
                        val = self.get_valuation(c.ticker, session=db)
                        signal = val.signal
                        upside_pct = val.upside_pct
                    except Exception:
                        signal = None
                        upside_pct = None
                    live_quote = peeked_quote(c.ticker)
                    effective_price = (
                        live_quote.last_price
                        if (live_quote and live_quote.last_price is not None)
                        else c.last_price
                    )
                    effective_market_cap = (
                        live_quote.market_cap
                        if (live_quote and live_quote.market_cap is not None)
                        else c.market_cap
                    )
                    result.append(
                        WatchlistRow(
                            cik=c.cik,
                            ticker=c.ticker,
                            name=c.name,
                            last_price=effective_price,
                            market_cap=effective_market_cap,
                            signal=signal,
                            note=None,
                            tags=[],
                            upside_pct=upside_pct,
                            revenue_trend=trends.get(c.cik, []),
                        )
                    )
            return result
        finally:
            if session is None and self._session is None:
                db.close()

    def _compute_ranked_universe(self, db: Session) -> list[RankedStock]:
        """Score and value all stored companies in a single batch pass (~0.2s)."""
        comps = (
            db.execute(select(Company).where(Company.ticker.is_not(None)))
            .scalars()
            .all()
        )
        if not comps:
            return []

        all_q = (
            db.execute(
                select(QuarterlyFinancial).order_by(
                    QuarterlyFinancial.cik, QuarterlyFinancial.period_end.desc()
                )
            )
            .scalars()
            .all()
        )
        by_cik: dict[str, list[QuarterlyFinancial]] = {}
        for q in all_q:
            by_cik.setdefault(q.cik, []).append(q)

        items: list[RankedStock] = []
        for c in comps:
            if not c.ticker:
                continue
            rows = by_cik.get(c.cik, [])
            if not rows:
                continue
            try:
                val = self.get_valuation(c.ticker, session=db)
            except Exception:
                val = None

            live_quote = peeked_quote(c.ticker)
            eff_price = (
                live_quote.last_price
                if (live_quote and live_quote.last_price is not None)
                else c.last_price
            )
            if eff_price is None or eff_price <= 0:
                continue
            eff_mcap = (
                live_quote.market_cap
                if (live_quote and live_quote.market_cap is not None)
                else c.market_cap
            )

            # Real SEC filing business metrics
            yoy = _compute_yoy(rows[0], rows)
            rev_yoy = yoy.revenue
            ttm = _compute_ttm_strict(list(rows[:4]))
            net_margin: float | None = None
            fcf_margin: float | None = None
            if ttm.revenue and ttm.revenue > 0:
                if ttm.net_income is not None:
                    net_margin = round((ttm.net_income / ttm.revenue) * 100.0, 1)
                if ttm.free_cash_flow is not None:
                    fcf_margin = round((ttm.free_cash_flow / ttm.revenue) * 100.0, 1)

            # Transparent 0-100 Business Quality composite
            g_pts = 50
            if rev_yoy is not None:
                if rev_yoy >= 25:
                    g_pts = 92
                elif rev_yoy >= 12:
                    g_pts = 80
                elif rev_yoy >= 5:
                    g_pts = 66
                elif rev_yoy >= 0:
                    g_pts = 52
                else:
                    g_pts = 32

            m_pts = 50
            if net_margin is not None:
                if net_margin >= 25:
                    m_pts = 94
                elif net_margin >= 15:
                    m_pts = 80
                elif net_margin >= 8:
                    m_pts = 66
                elif net_margin >= 0:
                    m_pts = 50
                else:
                    m_pts = 28

            s_pts = 60
            latest = rows[0]
            if (
                latest.total_assets is not None
                and latest.total_liabilities is not None
                and latest.total_liabilities > 0
            ):
                ratio = latest.total_assets / latest.total_liabilities
                if ratio >= 2.0:
                    s_pts = 90
                elif ratio >= 1.5:
                    s_pts = 76
                elif ratio >= 1.15:
                    s_pts = 62
                else:
                    s_pts = 42

            v_pts = 55
            upside = val.upside_pct if val else None
            if upside is not None:
                if upside >= 25:
                    v_pts = 90
                elif upside >= 10:
                    v_pts = 76
                elif upside >= -10:
                    v_pts = 58
                elif upside >= -25:
                    v_pts = 38
                else:
                    v_pts = 24

            quality = int(round(0.30 * g_pts + 0.30 * m_pts + 0.20 * s_pts + 0.20 * v_pts))

            items.append(
                RankedStock(
                    cik=c.cik,
                    ticker=c.ticker.upper(),
                    name=c.name,
                    sector=sector_for_sic(c.sic),
                    last_price=eff_price,
                    target_price=val.target_price if val else None,
                    upside_pct=round(upside, 1) if upside is not None else None,
                    signal=val.signal if val else None,
                    confidence=val.confidence if val else None,
                    market_cap=eff_mcap,
                    revenue_yoy_pct=round(rev_yoy, 1) if rev_yoy is not None else None,
                    net_margin_pct=net_margin,
                    fcf_margin_pct=fcf_margin,
                    quality_score=quality,
                    watching=False,
                )
            )
        return items

    def get_rankings(
        self,
        lens: str = "undervalued",
        sector: str | None = None,
        limit: int | None = None,
        session: Session | None = None,
    ) -> tuple[list[RankedStock], list[str], dict[str, int]]:
        """Return ranked stocks for the chosen decision lens, available sectors, and bucket counts."""
        import time

        db = session or self._session or get_session()
        try:
            cache = getattr(self, "_rankings_cache", None)
            now = time.monotonic()
            use_cache = session is None and self._session is None
            if use_cache and cache is not None and (now - cache[0]) < 300.0:
                universe = cache[1]
            else:
                universe = self._compute_ranked_universe(db)
                if use_cache and universe:
                    self._rankings_cache = (now, universe)

            try:
                watched_ciks = set(
                    db.execute(select(WatchlistEntry.cik)).scalars().all()
                )
            except Exception:
                watched_ciks = set()

            # Apply live watching flags
            enriched = [
                item.model_copy(update={"watching": item.cik in watched_ciks})
                for item in universe
            ]

            sectors = sorted({i.sector for i in enriched if i.sector})
            counts = {
                "undervalued": sum(
                    1 for i in enriched if i.upside_pct is not None and i.upside_pct >= 10.0
                ),
                "overvalued": sum(
                    1 for i in enriched if i.upside_pct is not None and i.upside_pct <= -10.0
                ),
                "quality": len(enriched),
                "growth": sum(1 for i in enriched if i.revenue_yoy_pct is not None),
                "margins": sum(1 for i in enriched if i.net_margin_pct is not None),
                "all": len(enriched),
            }

            filtered = enriched
            if sector:
                filtered = [i for i in filtered if i.sector == sector]

            if lens == "undervalued":
                filtered = [
                    i for i in filtered if i.upside_pct is not None and i.upside_pct >= 10.0
                ]
                filtered.sort(key=lambda i: (i.upside_pct or -9999.0), reverse=True)
            elif lens == "overvalued":
                filtered = [
                    i for i in filtered if i.upside_pct is not None and i.upside_pct <= -10.0
                ]
                filtered.sort(key=lambda i: (i.upside_pct or 9999.0))
            elif lens == "quality":
                filtered.sort(
                    key=lambda i: (i.quality_score, i.upside_pct or -999.0),
                    reverse=True,
                )
            elif lens == "growth":
                filtered = [i for i in filtered if i.revenue_yoy_pct is not None]
                filtered.sort(key=lambda i: (i.revenue_yoy_pct or -9999.0), reverse=True)
            elif lens == "margins":
                filtered = [i for i in filtered if i.net_margin_pct is not None]
                filtered.sort(key=lambda i: (i.net_margin_pct or -9999.0), reverse=True)
            else:
                filtered.sort(key=lambda i: (i.market_cap or 0.0), reverse=True)

            if limit is not None:
                filtered = filtered[:limit]
            return filtered, sectors, counts
        finally:
            if session is None and self._session is None:
                db.close()

    def get_sector_pulse(
        self, session: Session | None = None
    ) -> list[dict[str, object]]:
        """Return per-sector median upside and undervalued count across tracked stocks."""
        from statistics import median

        all_stocks, _sectors, _counts = self.get_rankings(lens="all", session=session)
        buckets: dict[str, list[float]] = {}
        for s in all_stocks:
            if s.sector and s.upside_pct is not None:
                buckets.setdefault(s.sector, []).append(s.upside_pct)
        pulse: list[dict[str, object]] = []
        for sec, upsides in buckets.items():
            if len(upsides) < 3:
                continue
            med = round(float(median(upsides)), 1)
            under_n = sum(1 for u in upsides if u >= 10.0)
            pulse.append(
                {
                    "sector": sec,
                    "median_upside": med,
                    "undervalued_count": under_n,
                    "total": len(upsides),
                }
            )
        pulse.sort(key=lambda r: float(r["median_upside"]), reverse=True)
        return pulse[:8]

    def refresh_universe_prices(self, session: Session | None = None) -> int:
        """Batch-refresh live market prices for every stored company (~10s total).

        Updates ``Company.last_price`` (and scales ``Company.market_cap``
        proportionally so implied share counts stay consistent), seeds the
        in-memory quote cache, and invalidates the Rankings cache. Never raises.
        """
        import time
        from tickerlens.data.yahoo import (
            QuoteSnapshot,
            batch_fetch_prices,
            seed_quote_cache,
        )

        db = session or self._session or get_session()
        try:
            comps = (
                db.execute(select(Company).where(Company.ticker.is_not(None)))
                .scalars()
                .all()
            )
            if not comps:
                return 0
            tickers = [c.ticker for c in comps if c.ticker]
            prices = batch_fetch_prices(tickers)
            if not prices:
                return 0
            updated = 0
            now_utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            for c in comps:
                if not c.ticker:
                    continue
                new_price = prices.get(c.ticker.upper())
                if new_price is None or new_price <= 0:
                    continue
                old_price = c.last_price
                new_mcap = c.market_cap
                if old_price and old_price > 0 and c.market_cap and c.market_cap > 0:
                    new_mcap = round(c.market_cap * (new_price / old_price), 0)
                c.last_price = new_price
                c.market_cap = new_mcap
                c.updated_at = now_utc
                seed_quote_cache(
                    c.ticker,
                    QuoteSnapshot(
                        ticker=c.ticker,
                        last_price=new_price,
                        market_cap=new_mcap,
                        currency="USD",
                    ),
                )
                updated += 1
            if updated:
                db.commit()
                self._rankings_cache = None
                self._universe_refreshed_at = time.monotonic()
                self._universe_refreshed_utc = dt.datetime.now(dt.timezone.utc)
            return updated
        except Exception:
            logger.warning("Universe price refresh failed", exc_info=True)
            return 0
        finally:
            if session is None and self._session is None:
                db.close()

    def warm_universe_prices_async(self, ttl_seconds: float = 900.0) -> None:
        """Kick off a non-blocking background batch price refresh if stale.

        Guarded so at most one refresh runs at a time; skipped under pytest.
        """
        import os
        import threading
        import time

        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        last = getattr(self, "_universe_refreshed_at", None)
        if last is not None and (time.monotonic() - last) < ttl_seconds:
            return
        if getattr(self, "_universe_refreshing", False):
            return
        self._universe_refreshing = True

        def _worker() -> None:
            try:
                self.refresh_universe_prices()
            finally:
                self._universe_refreshing = False

        threading.Thread(
            target=_worker, daemon=True, name="universe-price-warm"
        ).start()

    # Fallback day-change percents for the popular bar, used only when a live
    # Yahoo quote is unavailable (network down, ticker delisted). These are a
    # static seed — the live cached value wins whenever one exists — so the
    # home page never blocks on, or blanks from, a transient quote failure.
    _POPULAR_STOCKS_SEED: tuple[tuple[str, float], ...] = (
        ("NVDA", 3.1),
        ("TSLA", -1.8),
        ("AAPL", 0.5),
        ("AMD", 2.4),
        ("AMZN", 1.2),
        ("MSFT", 0.9),
        ("META", 1.7),
        ("GOOGL", 0.4),
        ("PLTR", 4.2),
        ("NFLX", -0.6),
    )

    def get_popular_stocks(self) -> list[PopularStock]:
        """The 10 most actively traded US public companies with price change %.

        The change percent is the live session day-change from Yahoo Finance.
        Values are served from a 5-minute TTL cache that refreshes in a
        background thread — the home page never waits on the network — with
        the static seed below as the fallback when no live value is cached
        yet (or Yahoo is unreachable). This method never raises.
        """
        try:
            tickers = [t for t, _ in self._POPULAR_STOCKS_SEED]
            warm_change_pct_cache(tickers)
            rows = []
            for ticker, fallback in self._POPULAR_STOCKS_SEED:
                live = peeked_day_change_pct(ticker)
                rows.append(PopularStock(
                    ticker=ticker,
                    change_pct=live if live is not None else fallback,
                ))
            return rows
        except Exception:
            logger.warning("Popular stocks fell back to static seed", exc_info=True)
            return [PopularStock(ticker=t, change_pct=p) for t, p in self._POPULAR_STOCKS_SEED]

    def _vs_company(self, ticker: str, db: Session) -> VsCompany:
        """Build one side of a cross-company comparison from stored data."""
        detail = self.get_detail(ticker, session=db)
        val = self.get_valuation(ticker, session=db)
        try:
            ai = self.get_ai_analysis(ticker, session=db)
        except Exception:
            ai = None
        try:
            ov = self.get_overview(ticker, session=db)
            ttm = ov.ttm_kpi
            pe_ttm = (
                round(detail.last_price / ttm.eps_diluted, 1)
                if (detail.last_price and ttm.eps_diluted and ttm.eps_diluted > 0)
                else None
            )
            ps_ttm = (
                round(detail.market_cap / ttm.revenue, 1)
                if (detail.market_cap and ttm.revenue and ttm.revenue > 0)
                else None
            )
            net_margin_pct = (
                round((ttm.net_income / ttm.revenue) * 100.0, 1)
                if (ttm.net_income is not None and ttm.revenue and ttm.revenue > 0)
                else None
            )
            fcf_margin_pct = (
                round((ttm.free_cash_flow / ttm.revenue) * 100.0, 1)
                if (ttm.free_cash_flow is not None and ttm.revenue and ttm.revenue > 0)
                else None
            )
        except Exception:
            pe_ttm = ps_ttm = net_margin_pct = fcf_margin_pct = None
        return VsCompany(
            ticker=detail.ticker or ticker.upper(),
            name=detail.name,
            sector=detail.sector,
            period_label=detail.current.label,
            kpi=detail.current.kpi,
            yoy=detail.current.yoy,
            last_price=detail.last_price,
            market_cap=detail.market_cap,
            signal=val.signal,
            upside_pct=val.upside_pct,
            pending_filing_note=detail.pending_filing_note,  # batch 57
            composite_score=ai.composite_score if ai else None,
            growth_score=ai.growth_score if ai else None,
            profitability_score=ai.profitability_score if ai else None,
            solvency_score=ai.solvency_score if ai else None,
            valuation_score=ai.valuation_score if ai else None,
            pe_ttm=pe_ttm,
            ps_ttm=ps_ttm,
            net_margin_pct=net_margin_pct,
            fcf_margin_pct=fcf_margin_pct,
        )

    def get_company_vs(
        self, ticker_a: str, ticker_b: str, session: Session | None = None
    ) -> CompanyVs:
        """Side-by-side latest-quarter comparison of two companies.

        Raises CompanyNotFoundError when either ticker has no stored data.
        Comparing a company with itself returns two identical sides.
        """
        db = session or self._session or get_session()
        try:
            return CompanyVs(
                a=self._vs_company(ticker_a, db),
                b=self._vs_company(ticker_b, db),
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def get_sibling_tickers(self, ticker: str) -> list[str]:
        """Other SEC-listed tickers for the same CIK ("Also trades as", PRD §4.9).

        e.g. GOOG ⇄ GOOGL. Best-effort — never raises; an empty list means
        no sibling share classes in SEC company_tickers.json (or the lookup
        failed, in which case the header simply hides the hint).
        """
        try:
            cik = _resolve_cik(self.edgar_client, ticker)
        except CompanyNotFoundError:
            return []
        try:
            return sibling_tickers(cik, ticker, get_search_entries(self.edgar_client))
        except Exception:
            return []

    def get_peers(self, ticker: str, session: Session | None = None, limit: int = 5) -> list[PeerItem]:
        """Return top industry/sector peers for a given company (PRD §4.2 Peer Intelligence).

        Best-effort — never raises. Combines curated sector leaders and same-SIC
        stored companies.
        """
        from tickerlens.services.peers import PeerItem, get_peers_for_company

        db = session or self._session or get_session()
        try:
            try:
                cik = _resolve_cik(self.edgar_client, ticker)
                company = db.get(Company, cik)
                sic = company.sic if company else None
            except Exception:
                sic = None
            return get_peers_for_company(ticker, sic=sic, session=db, limit=limit)
        except Exception:
            return get_peers_for_company(ticker, limit=limit)
        finally:
            if session is None and self._session is None:
                db.close()

    def _earnings_companies(
        self,
        watchlist_only: bool,
        session: Session | None,
    ) -> tuple[object, list, set]:
        """Shared DB plumbing for the earnings-calendar readers.

        Returns the open session handle, the companies to render, and the set
        of watched CIKs. The caller owns closing the session.
        """
        from tickerlens.models.watchlist import WatchlistEntry

        db = session or self._session or get_session()
        watched_ciks = set(db.scalars(select(WatchlistEntry.cik)).all())
        query = select(Company)
        if watchlist_only:
            if not watched_ciks:
                return db, [], watched_ciks
            query = query.where(Company.cik.in_(watched_ciks))
        companies = db.scalars(query).all()
        return db, list(companies), watched_ciks

    @staticmethod
    def _earnings_sort_key(x: EarningsEvent) -> tuple:
        """Order: upcoming soonest first, then reported (most recent first), then TBD."""
        if x.days_until is None:
            return (2, 0, x.ticker)
        if x.days_until < 0:
            return (1, -x.days_until, x.ticker)
        return (0, x.days_until, x.ticker)

    @staticmethod
    def _build_earnings_events(
        companies: list,
        watched_ciks: set,
        fetch_event,
    ) -> list[EarningsEvent]:
        """Build sorted earnings events using ``fetch_event(ticker, name)``."""
        from tickerlens.data.calendar import EarningsEvent

        events: list[EarningsEvent] = []
        for c in companies:
            if not c.ticker:
                continue
            ev = fetch_event(c.ticker, c.name)
            is_watch = c.cik in watched_ciks
            events.append(
                EarningsEvent(
                    # Display the DB's canonical ticker (e.g. "BRK.B"), not the
                    # Yahoo-normalized fetch form ("BRK-B") — the calendar and
                    # home strip showed BRK-B while every other page used BRK.B.
                    ticker=c.ticker,
                    company_name=c.name,
                    earnings_date=ev.earnings_date,
                    days_until=ev.days_until,
                    eps_estimate_avg=ev.eps_estimate_avg,
                    revenue_estimate_avg=ev.revenue_estimate_avg,
                    dividend_date=ev.dividend_date,
                    ex_dividend_date=ev.ex_dividend_date,
                    is_watchlist=is_watch,
                    date_pending=ev.date_pending,
                )
            )

        events.sort(key=FinancialsService._earnings_sort_key)
        return events

    def get_upcoming_earnings(
        self,
        watchlist_only: bool = False,
        session: Session | None = None,
    ) -> list[EarningsEvent]:
        """Return upcoming earnings and catalyst dates for tracked companies (PRD §4.5).

        Blocking: fetches cold tickers from Yahoo (each bounded by the
        calendar module's 10s timeout). Page renders use
        :meth:`get_cached_upcoming_earnings` so they do not wait on the network.
        """
        from tickerlens.data.calendar import default_calendar_cache, EarningsEvent

        db = session or self._session or get_session()
        try:
            db, companies, watched_ciks = self._earnings_companies(
                watchlist_only, db
            )
            # Prefetch cold tickers concurrently so a cold calendar cache
            # doesn't serialize 50+ bounded Yahoo fetches into a minutes-long
            # render; warm tickers no-op here.
            default_calendar_cache.prefetch(
                [c.ticker for c in companies if c.ticker]
            )
            return self._build_earnings_events(
                companies,
                watched_ciks,
                lambda t, n: default_calendar_cache.get(t, n),
            )
        except Exception:
            logger.warning("Failed to retrieve earnings calendar", exc_info=True)
            return []
        finally:
            if session is None and self._session is None:
                db.close()

    def get_cached_upcoming_earnings(
        self,
        watchlist_only: bool = False,
        session: Session | None = None,
    ) -> list[EarningsEvent]:
        """Non-blocking earnings calendar: cached events only, never fetches.

        Cold tickers kick off a background warmer (see
        ``data.calendar.warm_earnings_cache``) and render as date-less events
        with ``date_pending`` set until a later render picks up live values.
        The home strip and ``GET /calendar`` both use this, so a cold cache
        cannot hang either page. They share ``default_calendar_cache``.
        """
        from tickerlens.data.calendar import (
            EarningsEvent,
            peeked_earnings_event,
            warm_earnings_cache,
        )

        db = session or self._session or get_session()
        try:
            db, companies, watched_ciks = self._earnings_companies(
                watchlist_only, db
            )
            cold = [
                c.ticker
                for c in companies
                if c.ticker and peeked_earnings_event(c.ticker) is None
            ]
            if cold:
                warm_earnings_cache(cold)

            def _peek_or_empty(ticker: str, name: str | None) -> EarningsEvent:
                ev = peeked_earnings_event(ticker)
                if ev is not None:
                    return ev
                return EarningsEvent(
                    ticker=ticker,
                    company_name=name,
                    earnings_date=None,
                    days_until=None,
                    eps_estimate_avg=None,
                    revenue_estimate_avg=None,
                    dividend_date=None,
                    ex_dividend_date=None,
                    date_pending=True,
                )

            return self._build_earnings_events(
                companies, watched_ciks, _peek_or_empty
            )
        except Exception:
            logger.warning("Failed to retrieve cached earnings calendar", exc_info=True)
            return []
        finally:
            if session is None and self._session is None:
                db.close()

    def get_stored_quarters(
        self, ticker: str, session: Session | None = None
    ) -> list[QuarterlyFinancial]:
        """Return all stored quarterly financial records for a ticker in chronological order."""
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            return list(
                db.scalars(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.asc())
                ).all()
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def get_ai_analysis(
        self, ticker: str, session: Session | None = None
    ) -> AIAnalysis:
        """Return comprehensive AI fundamental research briefing (PRD §4.4)."""
        from tickerlens.services.ai_analysis import AIAnalysis, generate_ai_analysis

        overview = self.get_overview(ticker, session=session)
        val = self.get_valuation(ticker, session=session)
        try:
            detail = self.get_detail(ticker, session=session, backfill_disclosures=False)
        except Exception:
            detail = None
        rows = self.get_stored_quarters(ticker, session=session)
        # SIC drives REIT-aware thesis copy in generate_ai_analysis (batch 88);
        # a local Company lookup — no network, never raises the briefing.
        sic: str | None = None
        db = session or self._session or get_session()
        try:
            company = db.get(Company, overview.cik)
            sic = company.sic if company else None
        except Exception:
            sic = None
        finally:
            if session is None and self._session is None:
                db.close()
        return generate_ai_analysis(
            overview=overview, detail=detail, valuation=val, rows=rows, sic=sic
        )

    def refresh_watchlist_quotes(
        self, session: Session | None = None
    ) -> dict[str, int]:
        """Refresh Yahoo quotes for every watched company (PRD §4.6, slice 2).

        Quote-only (no Wikipedia / risk-factor / press-release work), so home
        pins stay current without opening each company. Quotes go through the
        5-minute TTL cache, so rapid repeat refreshes don't hammer Yahoo.
        Never wipes a stored price on transient failure; records a valuation
        snapshot per company so the signal-change pill can fire on
        quote-driven flips. Per-ticker failures are counted, not raised.
        Returns {"updated": n, "failed": m}.
        """
        db = session or self._session or get_session()
        try:
            rows = (
                db.execute(
                    select(WatchlistEntry, Company).join(
                        Company, Company.cik == WatchlistEntry.cik
                    )
                )
                .all()
            )
            updated = failed = 0
            for entry, company in rows:
                ticker = company.ticker
                if not ticker:
                    failed += 1
                    continue
                try:
                    quote = cached_quote(ticker)
                    if quote.last_price is not None:
                        company.last_price = quote.last_price
                    if quote.market_cap is not None:
                        company.market_cap = quote.market_cap
                    self.record_valuation_snapshot(ticker, session=db)
                    updated += 1
                except Exception:
                    logger.warning("Watchlist quote refresh failed for %s", ticker)
                    failed += 1
            db.commit()
            return {"updated": updated, "failed": failed}
        finally:
            if session is None and self._session is None:
                db.close()

    def refresh_company_quote(
        self, ticker: str, session: Session | None = None
    ) -> QuoteSnapshot:
        """Fetch the latest cached Yahoo quote for ticker and update the DB if changed.

        Reads through the thread-safe QuoteCache (5-min TTL) and persists
        last_price and market_cap to Company. Never raises on failure;
        preserves existing DB values if quote fetch returns None or fails.
        """
        # Fast path: a fresh cached quote means nothing could have changed —
        # every display path prefers the peeked quote over the DB value, so
        # skip the EDGAR CIK lookup (disk JSON re-read + linear scan), the DB
        # session, and the write transaction entirely.
        fresh = peeked_quote(ticker)
        if fresh is not None:
            return fresh
        try:
            cik = _resolve_cik(self.edgar_client, ticker)
        except Exception:
            return QuoteSnapshot(ticker=ticker, last_price=None, market_cap=None, currency=None)

        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                return QuoteSnapshot(ticker=ticker, last_price=None, market_cap=None, currency=None)
            quote = cached_quote(company.ticker or ticker)
            # Only take the write lock when a value actually changed — every
            # page view used to commit a no-op transaction here.
            changed = False
            if quote.last_price is not None and quote.last_price != company.last_price:
                company.last_price = quote.last_price
                changed = True
            if quote.market_cap is not None and quote.market_cap != company.market_cap:
                company.market_cap = quote.market_cap
                changed = True
            if changed:
                db.commit()
            return quote
        except Exception:
            logger.warning("Quote refresh failed for %s", ticker, exc_info=True)
            return QuoteSnapshot(ticker=ticker, last_price=None, market_cap=None, currency=None)
        finally:
            if session is None and self._session is None:
                db.close()

    def warm_tracked_quotes(self, session: Session | None = None) -> None:
        """Warm quote cache for benchmarks and watchlist in a background thread."""
        db = session or self._session or get_session()
        try:
            benchmark_tickers = ["NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "TSLA"]
            watchlist_tickers = [
                row[0]
                for row in db.execute(
                    select(Company.ticker)
                    .join(WatchlistEntry, WatchlistEntry.cik == Company.cik)
                    .where(Company.ticker.is_not(None))
                ).all()
            ]
            all_tickers = list(dict.fromkeys(benchmark_tickers + watchlist_tickers))
            warm_quote_cache(all_tickers)
        except Exception:
            logger.warning("Could not warm tracked quotes", exc_info=True)
        finally:
            if session is None and self._session is None:
                db.close()

    def get_detail(
        self,
        ticker: str,
        granularity: str = "quarterly",
        selected_quarter: str | None = None,
        selected_year: int | None = None,
        chart_from: str | None = None,
        chart_to: str | None = None,
        session: Session | None = None,
        backfill_disclosures: bool = True,
    ) -> DetailContext:
        """Return everything the detail / time-slicer page needs.

        ``chart_from``/``chart_to`` are quarter labels (e.g. "Q1 FY2025") that
        bound the trend chart's range window (PRD §4.2, range-mode slice 1)
        and — when narrowed to 2+ quarters — switch the tabbed tables to a
        metric × quarters grid (slice 2); KPI cards, tables, and downloads
        still follow the selected period. Unknown labels fall back to the
        full history; an inverted range is swapped rather than rejected.
        """
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        owns_session = session is None and self._session is None
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")

            all_rows: list[QuarterlyFinancial] = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.asc())
                )
                .scalars()
                .all()
            )

            if not all_rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")

            # Self-healing disclosure backfill: companies first fetched before
            # the 8-K disclosure feature shipped have NULL press-release
            # highlights / guidance / transcript excerpts, so the detail page
            # would render "Not available for this period" forever. Fill them
            # lazily on first detail view — best-effort and never raising; the
            # enrichment short-circuits once rows are filled, and a completed
            # check that stored nothing is skipped until
            # DISCLOSURE_EMPTY_CHECK_TTL. Batch 89: the crawl
            # is time-budgeted and latest-first — a slow filer adds at most
            # DISCLOSURE_BACKFILL_BUDGET_SECONDS to the render, and the
            # remaining NULLs self-heal on the next visit.
            # NOTE: the trigger must cover all three disclosure fields, not
            # just highlights — rows can have highlights filled while guidance
            # is still missing (e.g. AVGO/INTU before the batch-50 guidance
            # extractor fix); a highlights-only trigger would never backfill
            # them.
            if backfill_disclosures and any(
                _is_blank_disclosure(r.press_release_highlights)
                or _is_blank_disclosure(r.management_guidance)
                or _is_blank_disclosure(r.transcript_excerpts)
                for r in all_rows
            ):
                try:
                    self._enrich_press_release_highlights(
                        db, ticker, cik,
                        deadline=time.monotonic() + DISCLOSURE_BACKFILL_BUDGET_SECONDS,
                    )
                    if owns_session:
                        db.commit()
                except Exception:
                    logger.warning(
                        "Disclosure backfill failed for %s", ticker, exc_info=True
                    )
                    if owns_session:
                        db.rollback()

            latest = all_rows[-1]

            # Build selector option lists (most recent first)
            quarter_options = [
                f"{r.fiscal_period} FY{r.fiscal_year}" for r in reversed(all_rows)
            ]
            seen_years: set[int] = set()
            year_options: list[int] = []
            for r in reversed(all_rows):
                if r.fiscal_year not in seen_years:
                    year_options.append(r.fiscal_year)
                    seen_years.add(r.fiscal_year)

            # Default selections to latest quarter / latest year
            if selected_quarter is None:
                selected_quarter = f"{latest.fiscal_period} FY{latest.fiscal_year}"
            if selected_year is None:
                selected_year = year_options[0]

            # Build current period data
            if granularity == "yearly":
                current = _build_yearly_period(all_rows, selected_year, year_options[0])
                selected_year = current.fiscal_year  # may have been corrected
            else:
                current, selected_quarter = _build_quarterly_period(
                    all_rows, selected_quarter, latest
                )

            # Chart data — chronological order across all quarters, windowed
            # by the range selectors (PRD §4.2, slice 1).
            window_rows, chart_labels = _chart_window(all_rows, chart_from, chart_to)
            chrono_labels = [f"{r.fiscal_period} FY{r.fiscal_year}" for r in all_rows]
            chart_revenue = [r.revenue for r in window_rows]
            chart_eps = [r.eps_diluted for r in window_rows]
            chart_fcf = [r.free_cash_flow for r in window_rows]
            chart_net_margin = [
                round((r.net_income / r.revenue) * 100.0, 1)
                if (r.net_income is not None and r.revenue and r.revenue > 0)
                else None
                for r in window_rows
            ]

            # Range tables (PRD §4.2, slice 2): when the selectors narrow the
            # window to 2+ quarters, the tabbed tables switch from the
            # single-selected-period view to a metric × quarters grid. A
            # one-quarter window keeps the period view (with its YoY/QoQ
            # columns); yearly mode has no range selectors.
            range_table = (
                _build_range_table(window_rows)
                if granularity == "quarterly" and 2 <= len(window_rows) < len(all_rows)
                else None
            )
            # Range KPIs (PRD §4.2, slice 3): same window condition — the hero
            # cards aggregate over the narrowed window instead of showing the
            # selected single period.
            range_kpi = (
                _build_range_kpi(all_rows, window_rows)
                if granularity == "quarterly" and 2 <= len(window_rows) < len(all_rows)
                else None
            )

            # Press-release highlights belong to the selected period. In yearly
            # mode the year's earnings release is the Q4 (annual) one; fall back
            # to the year's latest quarter when no Q4 row exists.
            if granularity == "yearly":
                year_rows = [r for r in all_rows if r.fiscal_year == current.fiscal_year]
                pr_row = next(
                    (r for r in year_rows if r.fiscal_period == "Q4"),
                    year_rows[-1] if year_rows else None,
                )
            else:
                pr_row = next(
                    (
                        r
                        for r in all_rows
                        if r.fiscal_period == current.fiscal_period
                        and r.fiscal_year == current.fiscal_year
                    ),
                    None,
                )

            live_quote = peeked_quote(company.ticker or ticker)
            effective_price = (
                live_quote.last_price
                if (live_quote and live_quote.last_price is not None)
                else company.last_price
            )
            effective_market_cap = (
                live_quote.market_cap
                if (live_quote and live_quote.market_cap is not None)
                else company.market_cap
            )

            return DetailContext(
                cik=cik,
                name=company.name,
                ticker=company.ticker,
                sector=sector_for_sic(company.sic),
                last_price=effective_price,
                market_cap=effective_market_cap,
                granularity=granularity,
                quarter_options=quarter_options,
                year_options=year_options,
                selected_quarter=selected_quarter,
                selected_year=selected_year,
                current=current,
                chart_labels=chart_labels,
                chart_revenue=chart_revenue,
                chart_eps=chart_eps,
                chart_fcf=chart_fcf,
                chart_net_margin=chart_net_margin,
                chart_range_options=chrono_labels,
                selected_chart_from=chart_labels[0],
                selected_chart_to=chart_labels[-1],
                range_table=range_table,
                range_kpi=range_kpi,
                risk_factors=company.risk_factors,
                risk_factors_source=company.risk_factors_source,
                press_release_highlights=pr_row.press_release_highlights if pr_row else None,
                press_release_source=pr_row.press_release_source if pr_row else None,
                management_guidance=pr_row.management_guidance if pr_row else None,
                management_guidance_source=pr_row.management_guidance_source if pr_row else None,
                transcript_excerpts=pr_row.transcript_excerpts if pr_row else None,
                transcript_source=pr_row.transcript_source if pr_row else None,
                pending_filing_note=company.pending_filing_note,
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def get_compare(
        self,
        ticker: str,
        period_a: str | None = None,
        period_b: str | None = None,
        preset: str | None = None,
        mode: str = "quarterly",
        year_a: int | None = None,
        year_b: int | None = None,
        session: Session | None = None,
    ) -> CompareContext:
        """Side-by-side comparison of two periods (PRD §4.2).

        mode="quarterly" (slice 1): two quarters. A defaults to the latest
        quarter. B follows an explicit ``period_b`` label, the ``preset``
        ("yoy" = same quarter prior year, "qoq" = immediately preceding
        quarter, "5y" = same quarter five years ago, else the oldest
        available quarter), or defaults to YoY. Unknown labels fall back to
        the YoY-ago quarter; when no earlier quarter exists at all, B = A
        and deltas are zero.

        mode="yearly" (slice 2): two fiscal-year aggregates (4-quarter sums
        for flow metrics, year-end values for balance sheet). A defaults to
        the latest fiscal year, B to the prior year; unknown years fall back
        the same way; a single year of history compares A to itself.
        """
        ticker = ticker.upper()
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")
            all_rows: list[QuarterlyFinancial] = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.asc())
                )
                .scalars()
                .all()
            )
            if not all_rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")
            latest = all_rows[-1]

            quarter_options = [
                f"{r.fiscal_period} FY{r.fiscal_year}" for r in reversed(all_rows)
            ]
            year_options = sorted({r.fiscal_year for r in all_rows}, reverse=True)

            live_quote = peeked_quote(company.ticker or ticker)
            effective_price = (
                live_quote.last_price
                if (live_quote and live_quote.last_price is not None)
                else company.last_price
            )
            effective_market_cap = (
                live_quote.market_cap
                if (live_quote and live_quote.market_cap is not None)
                else company.market_cap
            )

            common = dict(
                cik=cik,
                name=company.name,
                ticker=company.ticker,
                pending_filing_note=company.pending_filing_note,
                sector=sector_for_sic(company.sic),
                last_price=effective_price,
                market_cap=effective_market_cap,
                quarter_options=quarter_options,
                year_options=year_options,
            )

            if mode == "yearly":
                a_year = year_a if year_a in year_options else year_options[0]
                b_year = year_b if year_b in year_options else a_year - 1
                if b_year not in year_options:
                    earlier = [y for y in year_options if y < a_year]
                    b_year = earlier[0] if earlier else a_year
                a_data = _build_yearly_period(all_rows, a_year, year_options[0])
                b_data = _build_yearly_period(all_rows, b_year, year_options[0])
                return CompareContext(
                    **common,
                    mode="yearly",
                    period_a_label=a_data.label,
                    period_b_label=b_data.label,
                    preset=None,
                    a=a_data,
                    b=b_data,
                    deltas=_compare_periods(a_data, b_data),
                )

            a_data, a_label = _build_quarterly_period(
                all_rows, period_a or quarter_options[0], latest
            )
            a_idx = next(
                (
                    i
                    for i, r in enumerate(all_rows)
                    if r.fiscal_period == a_data.fiscal_period
                    and r.fiscal_year == a_data.fiscal_year
                ),
                len(all_rows) - 1,
            )

            # Resolve B's target (fp, fy).
            target: tuple[str, int] | None = None
            if period_b:
                parsed = _parse_quarter_label(period_b)
                if parsed and any(
                    r.fiscal_period == parsed[0] and r.fiscal_year == parsed[1]
                    for r in all_rows
                ):
                    target = parsed
            if target is None and preset == "qoq" and a_idx > 0:
                prev = all_rows[a_idx - 1]
                target = (prev.fiscal_period, prev.fiscal_year)
            if target is None and preset == "5y":
                # Same quarter five years back. The 3-year history depth
                # means the exact quarter rarely exists, so fall back to the
                # oldest available quarter (maximum span). The B label always
                # shows the real period, so the button never misleads.
                five = (a_data.fiscal_period, a_data.fiscal_year - 5)
                if any(
                    r.fiscal_period == five[0] and r.fiscal_year == five[1]
                    for r in all_rows
                ):
                    target = five
                elif a_idx > 0:
                    oldest = all_rows[0]
                    target = (oldest.fiscal_period, oldest.fiscal_year)
            if target is None:
                # YoY default (also the preset="yoy" path and every fallback).
                target = (a_data.fiscal_period, a_data.fiscal_year - 1)
                if not any(
                    r.fiscal_period == target[0] and r.fiscal_year == target[1]
                    for r in all_rows
                ):
                    # No YoY-ago quarter: nearest earlier quarter, else A itself.
                    earlier = [r for r in all_rows[:a_idx]]
                    target = (
                        (earlier[-1].fiscal_period, earlier[-1].fiscal_year)
                        if earlier
                        else (a_data.fiscal_period, a_data.fiscal_year)
                    )

            b_data, b_label = _build_quarterly_period(
                all_rows, f"{target[0]} FY{target[1]}", latest
            )

            return CompareContext(
                **common,
                period_a_label=a_label,
                period_b_label=b_label,
                preset=preset if preset in ("yoy", "qoq", "5y") else None,
                a=a_data,
                b=b_data,
                deltas=_compare_periods(a_data, b_data),
            )
        finally:
            if session is None and self._session is None:
                db.close()

    def get_history_zip_entries(
        self, ticker: str, session: Session | None = None
    ) -> tuple[str, list[tuple[str, str]]]:
        """Per-period CSVs for every stored quarter: (ticker, [(arcname, csv)]).

        Arcnames are namespaced under ``{TICKER}/`` so the archive unpacks
        into one folder. Raises CompanyNotFoundError for unknown tickers.
        """
        ticker = ticker.upper()
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")
            all_rows: list[QuarterlyFinancial] = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.asc())
                )
                .scalars()
                .all()
            )
            if not all_rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")
            latest = all_rows[-1]
            entries: list[tuple[str, str]] = []
            for row in all_rows:
                label = f"{row.fiscal_period} FY{row.fiscal_year}"
                period, _ = _build_quarterly_period(all_rows, label, latest)
                arcname = f"{ticker}/{_period_csv_filename(ticker, period.label)}"
                entries.append((arcname, render_period_csv(company.name, company.ticker, period)))
            return ticker, entries
        finally:
            if session is None and self._session is None:
                db.close()

    def get_compare_zip_entries(
        self,
        ticker: str,
        *,
        period_a: str | None = None,
        period_b: str | None = None,
        preset: str | None = None,
        mode: str = "quarterly",
        year_a: int | None = None,
        year_b: int | None = None,
        session: Session | None = None,
    ) -> tuple[str, list[tuple[str, str]]]:
        """ZIP entries for the compare view (PRD §4.8, second slice).

        ``{TICKER}/{TICKER}_{A}.csv`` + ``{TICKER}/{TICKER}_{B}.csv`` (reusing
        the per-period renderer) + ``{TICKER}/{TICKER}_compare_summary.csv``
        (metric × A | B | Δ | Δ%). Mirrors the compare page's current
        parameters, so the archive matches what's on screen.
        """
        ctx = self.get_compare(
            ticker,
            period_a=period_a,
            period_b=period_b,
            preset=preset,
            mode=mode,
            year_a=year_a,
            year_b=year_b,
            session=session,
        )
        zip_ticker = (ctx.ticker or ticker).upper()
        entries = [
            (
                f"{zip_ticker}/{_period_csv_filename(zip_ticker, ctx.a.label)}",
                render_period_csv(ctx.name, ctx.ticker, ctx.a),
            ),
            (
                f"{zip_ticker}/{_period_csv_filename(zip_ticker, ctx.b.label)}",
                render_period_csv(ctx.name, ctx.ticker, ctx.b),
            ),
            (
                f"{zip_ticker}/{zip_ticker}_compare_summary.csv",
                render_compare_csv(ctx.name, ctx.ticker, ctx),
            ),
        ]
        return zip_ticker, entries

    def get_range_zip_entries(
        self,
        ticker: str,
        *,
        chart_from: str | None = None,
        chart_to: str | None = None,
        session: Session | None = None,
    ) -> tuple[str, list[tuple[str, str]]]:
        """ZIP entries for the detail view's chart range window (PRD §4.8).

        One ``{TICKER}/{TICKER}_{PERIOD}.csv`` per quarter in the resolved
        window (reusing the per-period renderer) +
        ``{TICKER}/{TICKER}_range_summary.csv`` (metric × quarters, raw
        values). Mirrors the chart's ``chart_from``/``chart_to`` parameters,
        including unknown-label fallback and inverted-range swap, so the
        archive matches what's on screen.
        """
        ticker = ticker.upper()
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(
                    f"No data for {ticker} — run fetch_and_persist first"
                )
            all_rows: list[QuarterlyFinancial] = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.asc())
                )
                .scalars()
                .all()
            )
            if not all_rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")
            latest = all_rows[-1]
            window_rows, window_labels = _chart_window(all_rows, chart_from, chart_to)
            entries: list[tuple[str, str]] = []
            periods: list[PeriodData] = []
            for label in window_labels:
                period, _ = _build_quarterly_period(all_rows, label, latest)
                periods.append(period)
                arcname = f"{ticker}/{_period_csv_filename(ticker, period.label)}"
                entries.append(
                    (arcname, render_period_csv(company.name, company.ticker, period))
                )
            entries.append(
                (
                    f"{ticker}/{ticker}_range_summary.csv",
                    render_range_csv(company.name, company.ticker, periods),
                )
            )
            return ticker, entries
        finally:
            if session is None and self._session is None:
                db.close()

    def get_year_zip_entries(
        self,
        ticker: str,
        year: int | None = None,
        session: Session | None = None,
    ) -> tuple[str, int, list[tuple[str, str]]]:
        """ZIP entries for a single fiscal year (PRD §4.8, fourth slice).

        One ``{TICKER}/{TICKER}_{PERIOD}.csv`` per quarter of the fiscal year
        (reusing the per-period renderer) +
        ``{TICKER}/{TICKER}_year_summary.csv`` (metric × quarters, raw
        values — the same shape as the range summary). An unknown ``year``
        falls back to the latest stored fiscal year, mirroring the
        unknown-label fallback convention elsewhere. Returns
        ``(ticker, resolved_year, entries)``.
        """
        ticker = ticker.upper()
        cik = _resolve_cik(self.edgar_client, ticker)
        db = session or self._session or get_session()
        try:
            company = db.get(Company, cik)
            if company is None:
                raise CompanyNotFoundError(f"No data for {ticker} — run fetch_and_persist first")
            all_rows: list[QuarterlyFinancial] = (
                db.execute(
                    select(QuarterlyFinancial)
                    .where(QuarterlyFinancial.cik == cik)
                    .order_by(QuarterlyFinancial.period_end.asc())
                )
                .scalars()
                .all()
            )
            if not all_rows:
                raise CompanyNotFoundError(f"No quarterly data for {ticker}")
            latest = all_rows[-1]
            year_rows = [r for r in all_rows if r.fiscal_year == year]
            resolved_year = year if year_rows else latest.fiscal_year
            if not year_rows:
                year_rows = [r for r in all_rows if r.fiscal_year == resolved_year]
            entries: list[tuple[str, str]] = []
            periods: list[PeriodData] = []
            for row in year_rows:
                label = f"{row.fiscal_period} FY{row.fiscal_year}"
                period, _ = _build_quarterly_period(all_rows, label, latest)
                periods.append(period)
                arcname = f"{ticker}/{_period_csv_filename(ticker, period.label)}"
                entries.append(
                    (arcname, render_period_csv(company.name, company.ticker, period))
                )
            entries.append(
                (
                    f"{ticker}/{ticker}_year_summary.csv",
                    render_range_csv(company.name, company.ticker, periods),
                )
            )
            return ticker, resolved_year, entries
        finally:
            if session is None and self._session is None:
                db.close()


def _chart_window(
    all_rows: list[QuarterlyFinancial],
    chart_from: str | None,
    chart_to: str | None,
) -> tuple[list[QuarterlyFinancial], list[str]]:
    """Resolve the range-mode chart window (PRD §4.2).

    Returns ``(window_rows, window_labels)`` in chronological order. Unknown
    labels fall back to the full history; an inverted range is swapped rather
    than rejected. Shared by the detail view and the range-view ZIP download
    so the archive always matches the chart on screen.
    """
    chrono_labels = [f"{r.fiscal_period} FY{r.fiscal_year}" for r in all_rows]
    from_idx = chrono_labels.index(chart_from) if chart_from in chrono_labels else 0
    to_idx = (
        chrono_labels.index(chart_to)
        if chart_to in chrono_labels
        else len(chrono_labels) - 1
    )
    if from_idx > to_idx:
        from_idx, to_idx = to_idx, from_idx
    return all_rows[from_idx : to_idx + 1], chrono_labels[from_idx : to_idx + 1]


def _build_range_table(window_rows: list[QuarterlyFinancial]) -> RangeTableData:
    """Build the metric × quarters grid for a narrowed range window.

    One row per metric (grouped by tab section), one value column per quarter
    in the window, chronological. Values come straight off the stored
    quarterly rows — the same numbers the single-period tables show.
    """
    labels = [f"{r.fiscal_period} FY{r.fiscal_year}" for r in window_rows]

    def _row(
        label: str, section: str, kind: str, attr: str
    ) -> RangeTableRow:
        if label in ("Redeemable NCI (mezzanine)", "Temporary equity (mezzanine)"):
            # Same third-leg gate as the detail/compare tables: a stored
            # mezzanine value only renders where it explains an identity gap.
            values = [
                getattr(r, attr)
                if mezzanine_is_third_leg(
                    r.total_assets,
                    r.total_liabilities,
                    r.total_equity,
                    getattr(r, attr),
                )
                else None
                for r in window_rows
            ]
            return RangeTableRow(
                label=label, section=section, kind=kind, values=values
            )
        return RangeTableRow(
            label=label,
            section=section,
            kind=kind,
            values=[getattr(r, attr) for r in window_rows],
        )

    rows = [
        _row("Revenue", "income", "money", "revenue"),
        _row("Net Income", "income", "money", "net_income"),
        _row("EPS Basic", "income", "eps", "eps_basic"),
        _row("EPS Diluted", "income", "eps", "eps_diluted"),
        _row("Free Cash Flow", "cashflow", "money", "free_cash_flow"),
        _row("Total Assets", "balance", "money", "total_assets"),
        _row("Total Liabilities", "balance", "money", "total_liabilities"),
        _row("Redeemable NCI (mezzanine)", "balance", "money", "redeemable_nci"),
        _row("Temporary equity (mezzanine)", "balance", "money", "temporary_equity"),
        _row("Total Equity", "balance", "money", "total_equity"),
        _row("Cash & Equivalents", "balance", "money", "cash_and_equivalents"),
    ]
    # The mezzanine rows are noise for the ~90% of filers that carry no
    # mezzanine — drop each unless at least one quarter has a value.
    rows = [
        r
        for r in rows
        if r.label not in ("Redeemable NCI (mezzanine)", "Temporary equity (mezzanine)")
        or any(v is not None for v in r.values)
    ]

    return RangeTableData(
        labels=labels,
        rows=rows,
    )


def _build_range_kpi(
    all_rows: list[QuarterlyFinancial], window_rows: list[QuarterlyFinancial]
) -> RangeKPIData:
    """Aggregate hero KPIs over a narrowed range window (PRD §4.2, slice 3).

    Sums follow the TTM nullable-sum convention (a metric sums whatever
    quarters have it; None only when every quarter lacks it). The change
    badges compare against the immediately preceding equal-length window;
    when fewer prior quarters exist the prior window is whatever is
    available, and with none the badges stay blank.
    """
    n = len(window_rows)
    window = _compute_ttm(window_rows)
    prior_rows = [r for r in all_rows if r.period_end < window_rows[0].period_end][
        -n:
    ]
    prior = _compute_ttm(prior_rows)
    labels = [f"{r.fiscal_period} FY{r.fiscal_year}" for r in window_rows]
    prior_labels = [f"{r.fiscal_period} FY{r.fiscal_year}" for r in prior_rows]
    return RangeKPIData(
        label=f"{labels[0]} → {labels[-1]}",
        quarters=n,
        kpi=window,
        change=KPIChange(
            revenue=_pct_change(window.revenue, prior.revenue),
            net_income=_pct_change(window.net_income, prior.net_income),
            eps_basic=_pct_change(window.eps_basic, prior.eps_basic),
            eps_diluted=_pct_change(window.eps_diluted, prior.eps_diluted),
            free_cash_flow=_pct_change(window.free_cash_flow, prior.free_cash_flow),
        ),
        prior_label=(
            f"{prior_labels[0]} → {prior_labels[-1]}" if prior_labels else None
        ),
        prior_quarters=len(prior_rows),
    )


def _to_kpi(row: QuarterlyFinancial) -> KPISnapshot:
    return KPISnapshot(
        revenue=row.revenue,
        net_income=row.net_income,
        eps_basic=row.eps_basic,
        eps_diluted=row.eps_diluted,
        free_cash_flow=row.free_cash_flow,
    )


def _to_bs(row: QuarterlyFinancial) -> BalanceSheet:
    # The mezzanine row is only a real third leg when it explains an
    # identity gap (batch 60): filers like AT&T carry a redeemable-NCI tag
    # while their extracted total equity already includes it, so rendering
    # it as an additional leg would double-count it.
    return BalanceSheet(
        total_assets=row.total_assets,
        total_liabilities=row.total_liabilities,
        total_equity=row.total_equity,
        cash_and_equivalents=row.cash_and_equivalents,
        redeemable_nci=(
            row.redeemable_nci
            if mezzanine_is_third_leg(
                row.total_assets,
                row.total_liabilities,
                row.total_equity,
                row.redeemable_nci,
            )
            else None
        ),
        temporary_equity=(
            row.temporary_equity
            if mezzanine_is_third_leg(
                row.total_assets,
                row.total_liabilities,
                row.total_equity,
                row.temporary_equity,
            )
            else None
        ),
    )


def _bs_change(current: BalanceSheet, prior: BalanceSheet) -> BalanceSheetChange:
    return BalanceSheetChange(
        total_assets=_pct_change(current.total_assets, prior.total_assets),
        total_liabilities=_pct_change(current.total_liabilities, prior.total_liabilities),
        total_equity=_pct_change(current.total_equity, prior.total_equity),
        cash_and_equivalents=_pct_change(current.cash_and_equivalents, prior.cash_and_equivalents),
        redeemable_nci=_pct_change(current.redeemable_nci, prior.redeemable_nci),
        temporary_equity=_pct_change(current.temporary_equity, prior.temporary_equity),
    )


def _metric_delta(a: float | None, b: float | None) -> MetricDelta:
    if a is None or b is None:
        return MetricDelta()
    return MetricDelta(absolute=a - b, pct=_pct_change(a, b))


def _compare_periods(a: PeriodData, b: PeriodData) -> CompareDeltas:
    """Cross-period deltas (A minus B) for every KPI and balance-sheet metric."""
    return CompareDeltas(
        revenue=_metric_delta(a.kpi.revenue, b.kpi.revenue),
        net_income=_metric_delta(a.kpi.net_income, b.kpi.net_income),
        eps_basic=_metric_delta(a.kpi.eps_basic, b.kpi.eps_basic),
        eps_diluted=_metric_delta(a.kpi.eps_diluted, b.kpi.eps_diluted),
        free_cash_flow=_metric_delta(a.kpi.free_cash_flow, b.kpi.free_cash_flow),
        total_assets=_metric_delta(a.balance_sheet.total_assets, b.balance_sheet.total_assets),
        total_liabilities=_metric_delta(
            a.balance_sheet.total_liabilities, b.balance_sheet.total_liabilities
        ),
        total_equity=_metric_delta(a.balance_sheet.total_equity, b.balance_sheet.total_equity),
        cash_and_equivalents=_metric_delta(
            a.balance_sheet.cash_and_equivalents, b.balance_sheet.cash_and_equivalents
        ),
        redeemable_nci=_metric_delta(
            a.balance_sheet.redeemable_nci, b.balance_sheet.redeemable_nci
        ),
        temporary_equity=_metric_delta(
            a.balance_sheet.temporary_equity, b.balance_sheet.temporary_equity
        ),
    )


def _sum_nullable(*values: float | None) -> float | None:
    nums = [v for v in values if v is not None]
    return sum(nums) if nums else None


def _compute_ttm(rows: list[QuarterlyFinancial]) -> KPISnapshot:
    return KPISnapshot(
        revenue=_sum_nullable(*[r.revenue for r in rows]),
        net_income=_sum_nullable(*[r.net_income for r in rows]),
        eps_basic=_sum_nullable(*[r.eps_basic for r in rows]),
        eps_diluted=_sum_nullable(*[r.eps_diluted for r in rows]),
        free_cash_flow=_sum_nullable(*[r.free_cash_flow for r in rows]),
        ffo=_sum_nullable(*[r.ffo for r in rows]),
    )


def _compute_ttm_strict(rows: list[QuarterlyFinancial]) -> KPISnapshot:
    """TTM where each metric sums only when *every* quarter in the window
    carries it; otherwise the metric is None.

    The plain ``_compute_ttm`` skip-None convention silently sums fewer than
    4 quarters when a full 4-quarter window has a per-metric gap — e.g.
    Northern Trust's Q2 2026 10-Q filed net income but no XBRL EPS facts, so
    TTM diluted EPS was a 3-quarter sum (~25% low) and the PEG path rendered
    a fabricated Strong Sell (-64.5%). With strict windows, EPS-dependent
    paths are skipped and the model falls back to the batch-33 sales path
    ("no per-share earnings to anchor a P/E multiple"), which is the honest
    answer for gappy filings.

    Windows shorter than 4 quarters keep the skip-None behavior — those are
    already flagged as partial via ``ttm_quarters < 4`` (confidence capped at
    Medium), so no silent fabrication occurs there.
    """
    if len(rows) == 4:

        def strict(values: list[float | None]) -> float | None:
            return sum(values) if all(v is not None for v in values) else None

        return KPISnapshot(
            revenue=strict([r.revenue for r in rows]),
            net_income=strict([r.net_income for r in rows]),
            eps_basic=strict([r.eps_basic for r in rows]),
            eps_diluted=strict([r.eps_diluted for r in rows]),
            free_cash_flow=strict([r.free_cash_flow for r in rows]),
            ffo=strict([r.ffo for r in rows]),
        )
    return _compute_ttm(rows)


def _pct_change(current: float | None, prior: float | None) -> float | None:
    if current is None or prior is None or prior == 0:
        return None
    return (current - prior) / abs(prior) * 100


def _compute_yoy(latest: QuarterlyFinancial, rows: list[QuarterlyFinancial]) -> KPIChange:
    prior = next(
        (
            r for r in rows
            if r.fiscal_period == latest.fiscal_period
            and r.fiscal_year == latest.fiscal_year - 1
        ),
        None,
    )
    if prior is None:
        return KPIChange()
    return KPIChange(
        revenue=_pct_change(latest.revenue, prior.revenue),
        net_income=_pct_change(latest.net_income, prior.net_income),
        eps_basic=_pct_change(latest.eps_basic, prior.eps_basic),
        eps_diluted=_pct_change(latest.eps_diluted, prior.eps_diluted),
        free_cash_flow=_pct_change(latest.free_cash_flow, prior.free_cash_flow),
        ffo=_pct_change(latest.ffo, prior.ffo),
    )


def _compute_bs_yoy(
    latest: QuarterlyFinancial, rows: list[QuarterlyFinancial]
) -> BalanceSheetChange:
    prior = next(
        (
            r for r in rows
            if r.fiscal_period == latest.fiscal_period
            and r.fiscal_year == latest.fiscal_year - 1
        ),
        None,
    )
    if prior is None:
        return BalanceSheetChange()
    return _bs_change(_to_bs(latest), _to_bs(prior))


def _compute_bs_qoq(
    current: QuarterlyFinancial, prior: QuarterlyFinancial | None
) -> BalanceSheetChange:
    if prior is None:
        return BalanceSheetChange()
    return _bs_change(_to_bs(current), _to_bs(prior))


def _is_prior_quarter(
    candidate: QuarterlyFinancial | None, current: QuarterlyFinancial
) -> bool:
    """True only when candidate is the quarter immediately before current."""
    if candidate is None:
        return False
    _prev = {"Q2": ("Q1", 0), "Q3": ("Q2", 0), "Q4": ("Q3", 0), "Q1": ("Q4", -1)}
    expected_fp, fy_delta = _prev.get(current.fiscal_period, (None, None))
    if expected_fp is None:
        return False
    return (
        candidate.fiscal_period == expected_fp
        and candidate.fiscal_year == current.fiscal_year + fy_delta
    )


def _compute_qoq(
    current: QuarterlyFinancial, prior: QuarterlyFinancial | None
) -> KPIChange:
    if prior is None:
        return KPIChange()
    return KPIChange(
        revenue=_pct_change(current.revenue, prior.revenue),
        net_income=_pct_change(current.net_income, prior.net_income),
        eps_basic=_pct_change(current.eps_basic, prior.eps_basic),
        eps_diluted=_pct_change(current.eps_diluted, prior.eps_diluted),
        free_cash_flow=_pct_change(current.free_cash_flow, prior.free_cash_flow),
    )


def _compute_kpi_yoy(current_kpi: KPISnapshot, prior_kpi: KPISnapshot) -> KPIChange:
    return KPIChange(
        revenue=_pct_change(current_kpi.revenue, prior_kpi.revenue),
        net_income=_pct_change(current_kpi.net_income, prior_kpi.net_income),
        eps_basic=_pct_change(current_kpi.eps_basic, prior_kpi.eps_basic),
        eps_diluted=_pct_change(current_kpi.eps_diluted, prior_kpi.eps_diluted),
        free_cash_flow=_pct_change(current_kpi.free_cash_flow, prior_kpi.free_cash_flow),
    )


def _parse_quarter_label(label: str) -> tuple[str, int] | None:
    """Parse "Q2 FY2025" → ("Q2", 2025). Returns None on invalid input."""
    try:
        fp, fy_str = label.split(" FY")
        return fp, int(fy_str)
    except (ValueError, AttributeError):
        return None


def _build_quarterly_period(
    all_rows: list[QuarterlyFinancial],
    selected_quarter: str,
    latest: QuarterlyFinancial,
) -> tuple[PeriodData, str]:
    """Build PeriodData for a single quarter selection. Returns (data, corrected_label)."""
    parsed = _parse_quarter_label(selected_quarter)
    if parsed is None:
        fp, fy = latest.fiscal_period, latest.fiscal_year
    else:
        fp, fy = parsed

    row = next(
        (r for r in all_rows if r.fiscal_period == fp and r.fiscal_year == fy),
        latest,
    )
    corrected_label = f"{row.fiscal_period} FY{row.fiscal_year}"

    row_idx = next((i for i, r in enumerate(all_rows) if r is row), len(all_rows) - 1)
    _candidate = all_rows[row_idx - 1] if row_idx > 0 else None
    # Only treat the candidate as QoQ if it is truly the immediately preceding quarter
    # (handles gaps in DB history — e.g. Q3 2023 followed by Q2 2025).
    prior_qoq = _candidate if _is_prior_quarter(_candidate, row) else None

    return (
        PeriodData(
            label=corrected_label,
            period_end=row.period_end,
            fiscal_year=row.fiscal_year,
            fiscal_period=row.fiscal_period,
            quarters_count=1,
            kpi=_to_kpi(row),
            yoy=_compute_yoy(row, list(all_rows)),
            qoq=_compute_qoq(row, prior_qoq),
            balance_sheet=_to_bs(row),
            balance_sheet_yoy=_compute_bs_yoy(row, list(all_rows)),
            balance_sheet_qoq=_compute_bs_qoq(row, prior_qoq),
        ),
        corrected_label,
    )


def _build_yearly_period(
    all_rows: list[QuarterlyFinancial],
    selected_year: int,
    default_year: int,
) -> PeriodData:
    """Build PeriodData for a fiscal-year aggregate."""
    year_rows = [r for r in all_rows if r.fiscal_year == selected_year]
    if not year_rows:
        selected_year = default_year
        year_rows = [r for r in all_rows if r.fiscal_year == selected_year]

    kpi = _compute_ttm(year_rows)

    prior_rows = [r for r in all_rows if r.fiscal_year == selected_year - 1]
    # A year-over-year % is only meaningful when both years are complete
    # 4-quarter aggregates; otherwise a 4-quarter sum would be compared
    # against a partial-year sum (e.g. 338% "growth" from a single prior
    # quarter). Incomplete comparisons render as "—".
    yoy = (
        _compute_kpi_yoy(kpi, _compute_ttm(prior_rows))
        if len(year_rows) == 4 and len(prior_rows) == 4
        else KPIChange()
    )

    # Balance sheet is a point-in-time value — use the year's last quarter (year end),
    # not a sum, and compare against the prior year's last quarter.
    balance_sheet = _to_bs(year_rows[-1]) if year_rows else BalanceSheet()
    balance_sheet_yoy = (
        _bs_change(balance_sheet, _to_bs(prior_rows[-1]))
        if year_rows and prior_rows
        else BalanceSheetChange()
    )

    return PeriodData(
        label=f"FY{selected_year}",
        period_end=year_rows[-1].period_end if year_rows else None,
        fiscal_year=selected_year,
        fiscal_period=None,
        quarters_count=len(year_rows),
        kpi=kpi,
        yoy=yoy,
        qoq=None,
        balance_sheet=balance_sheet,
        balance_sheet_yoy=balance_sheet_yoy,
        balance_sheet_qoq=None,
    )


def _upsert_company(
    session: Session,
    cik: str,
    submissions: dict,
    ticker: str,
    xbrl_filings_processed: str | None = None,
) -> None:
    tickers = submissions.get("tickers") or []
    primary_ticker = ticker.upper() if ticker else (tickers[0] if tickers else None)

    insert_values: dict = {
        "cik": cik,
        "name": submissions.get("name", ""),
        "ticker": primary_ticker,
        "fiscal_year_end": submissions.get("fiscalYearEnd"),
        "sic": str(submissions.get("sic", "")) or None,
        "updated_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None),
    }
    update_set = {
        "name": submissions.get("name", ""),
        "ticker": primary_ticker,
        "fiscal_year_end": submissions.get("fiscalYearEnd"),
        "sic": str(submissions.get("sic", "")) or None,
        "updated_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None),
    }
    if xbrl_filings_processed is not None:
        # Only ever advance the marker — a feed without quarterly forms must
        # not wipe a previously recorded filing date.
        insert_values["xbrl_filings_processed"] = xbrl_filings_processed
        update_set["xbrl_filings_processed"] = xbrl_filings_processed

    stmt = (
        insert(Company)
        .values(**insert_values)
        .on_conflict_do_update(
            index_elements=["cik"],
            set_=update_set,
        )
    )
    session.execute(stmt)


def _upsert_financial(session: Session, cik: str, row: QuarterlyFinancials) -> None:
    stmt = (
        insert(QuarterlyFinancial)
        .values(
            cik=cik,
            period_end=row.end,
            fiscal_year=row.fy,
            fiscal_period=row.fp,
            revenue=row.revenue,
            net_income=row.net_income,
            eps_basic=row.eps_basic,
            eps_diluted=row.eps_diluted,
            free_cash_flow=row.free_cash_flow,
            ffo=row.ffo,
            total_assets=row.total_assets,
            total_liabilities=row.total_liabilities,
            total_equity=row.total_equity,
            cash_and_equivalents=row.cash_and_equivalents,
            redeemable_nci=row.redeemable_nci,
            temporary_equity=row.temporary_equity,
            updated_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None),
        )
        .on_conflict_do_update(
            index_elements=["cik", "period_end"],
            set_={
                "fiscal_year": row.fy,
                "fiscal_period": row.fp,
                "revenue": row.revenue,
                "net_income": row.net_income,
                "eps_basic": row.eps_basic,
                "eps_diluted": row.eps_diluted,
                "free_cash_flow": row.free_cash_flow,
                "ffo": row.ffo,
                "total_assets": row.total_assets,
                "total_liabilities": row.total_liabilities,
                "total_equity": row.total_equity,
                "cash_and_equivalents": row.cash_and_equivalents,
                "redeemable_nci": row.redeemable_nci,
                "temporary_equity": row.temporary_equity,
                "updated_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None),
            },
        )
    )
    session.execute(stmt)


# ── per-period CSV export (PRD §4.3 #7) ───────────────────────────────────────

_CSV_METRICS: list[tuple[str, str, str, str]] = [
    # (label, KPISnapshot attr, KPIChange attr, BalanceSheet attr)
    ("Revenue", "revenue", "revenue", ""),
    ("Net Income", "net_income", "net_income", ""),
    ("EPS Basic", "eps_basic", "eps_basic", ""),
    ("EPS Diluted", "eps_diluted", "eps_diluted", ""),
    ("Free Cash Flow", "free_cash_flow", "free_cash_flow", ""),
    ("Total Assets", "", "", "total_assets"),
    ("Total Liabilities", "", "", "total_liabilities"),
    ("Redeemable NCI (mezzanine)", "", "", "redeemable_nci"),
    ("Temporary equity (mezzanine)", "", "", "temporary_equity"),
    ("Total Equity", "", "", "total_equity"),
    ("Cash & Equivalents", "", "", "cash_and_equivalents"),
]


def render_period_csv(name: str, ticker: str | None, period: PeriodData) -> str:
    """Render one period's financials as CSV (raw numbers, no formatting).

    Pure function of (company name, ticker, PeriodData) — used by both the
    per-period download route and the full-history ZIP builder.
    """
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["# Company", f"{name} ({ticker})" if ticker else name])
    w.writerow(["# Period", period.label])
    if period.period_end:
        w.writerow(["# Period end", period.period_end.isoformat()])
    if period.fiscal_period is None and 0 < period.quarters_count < 4:
        # Partial fiscal year: the sums below cover only the reported
        # quarters, not a full 12 months.
        w.writerow(["# Period note", f"partial year — {period.quarters_count} of 4 quarters reported"])
    w.writerow(["# Source", "SEC EDGAR XBRL companyfacts (filing-derived)"])
    w.writerow(["metric", "value", "yoy_pct", "qoq_pct"])
    for label, kpi_attr, chg_attr, bs_attr in _CSV_METRICS:
        if bs_attr:
            value = getattr(period.balance_sheet, bs_attr)
            yoy = getattr(period.balance_sheet_yoy, bs_attr)
            qoq = getattr(period.balance_sheet_qoq, bs_attr) if period.balance_sheet_qoq else None
        else:
            value = getattr(period.kpi, kpi_attr)
            yoy = getattr(period.yoy, chg_attr)
            qoq = getattr(period.qoq, chg_attr) if period.qoq else None
        w.writerow([
            label,
            "" if value is None else repr(value),
            "" if yoy is None else repr(round(yoy, 2)),
            "" if qoq is None else repr(round(qoq, 2)),
        ])
    return buf.getvalue()


def render_compare_csv(name: str, ticker: str | None, ctx: CompareContext) -> str:
    """Render the compare view's metric × (A | B | Δ | Δ%) table as CSV.

    Pure function of (company name, ticker, CompareContext) — raw numbers, no
    formatting, so spreadsheets can compute on the values.
    """
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["# Company", f"{name} ({ticker})" if ticker else name])
    w.writerow(["# Period A", ctx.period_a_label])
    w.writerow(["# Period B", ctx.period_b_label])
    w.writerow(["# Mode", ctx.mode])
    for side, side_label in (("A", ctx.a), ("B", ctx.b)):
        if ctx.mode == "yearly" and 0 < side_label.quarters_count < 4:
            w.writerow([
                f"# Period {side} note",
                f"partial year — {side_label.quarters_count} of 4 quarters reported",
            ])
    w.writerow(["# Source", "SEC EDGAR XBRL companyfacts (filing-derived)"])
    w.writerow(["metric", "period_a", "period_b", "delta", "delta_pct"])
    for label, kpi_attr, _, bs_attr in _CSV_METRICS:
        if bs_attr:
            a_val = getattr(ctx.a.balance_sheet, bs_attr)
            b_val = getattr(ctx.b.balance_sheet, bs_attr)
        else:
            a_val = getattr(ctx.a.kpi, kpi_attr)
            b_val = getattr(ctx.b.kpi, kpi_attr)
        delta = getattr(ctx.deltas, bs_attr or kpi_attr)
        w.writerow([
            label,
            "" if a_val is None else repr(a_val),
            "" if b_val is None else repr(b_val),
            "" if delta.absolute is None else repr(delta.absolute),
            "" if delta.pct is None else repr(round(delta.pct, 2)),
        ])
    return buf.getvalue()


def render_range_csv(
    name: str, ticker: str | None, periods: list[PeriodData]
) -> str:
    """Render a range window's metrics as one CSV: metric × quarters.

    Pure function of (company name, ticker, PeriodData list) — the summary
    file for the range-view ZIP. Raw numbers, no formatting, one column per
    quarter in chronological order.
    """
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["# Company", f"{name} ({ticker})" if ticker else name])
    w.writerow(["# Periods", " → ".join(p.label for p in periods)])
    w.writerow(["# Source", "SEC EDGAR XBRL companyfacts (filing-derived)"])
    w.writerow(["metric", *[p.label for p in periods]])
    for label, kpi_attr, _, bs_attr in _CSV_METRICS:
        values = []
        for p in periods:
            if bs_attr:
                values.append(getattr(p.balance_sheet, bs_attr))
            else:
                values.append(getattr(p.kpi, kpi_attr))
        w.writerow([label, *["" if v is None else repr(v) for v in values]])
    return buf.getvalue()


def _period_csv_filename(ticker: str | None, label: str) -> str:
    """Safe `{TICKER}_{PERIOD}.csv` filename shared by both download routes."""
    ticker = (ticker or "company").upper()
    safe_label = "".join(c if c.isalnum() else "-" for c in label)
    return f"{ticker}_{safe_label}.csv"


def build_period_csv(ctx: DetailContext) -> str:
    """Render the selected period's financials as CSV.

    Thin wrapper kept for the per-period download route and existing tests.
    """
    return render_period_csv(ctx.name, ctx.ticker, ctx.current)


def download_filename(ctx: DetailContext) -> str:
    """Safe attachment filename for the per-period CSV export."""
    return _period_csv_filename(ctx.ticker, ctx.current.label)


def build_history_zip(ticker: str, entries: list[tuple[str, str]]) -> bytes:
    """Pack per-period CSVs into a ZIP archive (PRD §4.8 first slice).

    ``entries`` are ``(arcname, csv_text)`` pairs; arcnames are namespaced
    under ``{TICKER}/`` so the archive unpacks into one folder. Synchronous,
    in-memory — fine at personal-use scale (8 quarters ≈ tens of KB).
    """
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, csv_text in entries:
            zf.writestr(arcname, csv_text.encode("utf-8"))
    return buf.getvalue()
