import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from google.genai import types

from ai_agent import (
    _get_genai_client,
    _is_retryable_model_error,
    _model_candidates,
    _record_model_failure,
    _record_working_model,
    build_thinking_config,
)
from config import DEFAULT_FX_RATES_TO_IDR, GEMINI_API_KEY, MYBCA_CATEGORIES
from database import init_db, reconcile_and_upsert_statement_transactions
from email_parser import guess_category

logger = logging.getLogger("mybca-bot")
WIB_TZ = timezone(timedelta(hours=7))

# Notifications that are never bank transactions (OTP, login, marketing promos, etc.)
_NOISE_PATTERNS = (
    r"\bkode\s*otp\b",
    r"\botp\b",
    r"\bverifikasi\b",
    r"\blogin\s+berhasil\b",
    r"\bberhasil\s+login\b",
    r"\bpromo\b",
    r"\bdiskon\b",
    r"\bcashback\s+hingga\b",
    r"\bpenawaran\b",
    r"\bmaintenance\b",
    r"\bpemeliharaan\s+sistem\b",
    r"\bpassword\b",
    r"\bpin\s+transaksi\b",
)

_CURRENCY_AMOUNT_RE = re.compile(
    r"(?P<curr>IDR|RP\.?|JPY|¥|￥|USD|US\$|SGD|S\$|EUR|€|MYR|RM)\s*(?P<num>\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE,
)

_INCOMING_MARKERS = (
    "dana masuk",
    "uang masuk",
    "transfer masuk",
    "bi-fast masuk",
    "bifast masuk",
    "berhasil menerima",
    "menerima transfer",
    "menerima dana",
    "incoming transfer",
    "received transfer",
    "credit transfer",
    "kredit sebesar",
    "setoran tunai",
    "refund",
    "pengembalian dana",
    "bunga rekening",
)

_OUTGOING_MARKERS = (
    "dana keluar",
    "uang keluar",
    "transfer keluar",
    "transfer berhasil",
    "transfer ke",
    "berhasil transfer",
    "pembayaran",
    "qris",
    "top up",
    "top-up",
    "topup",
    "isi ulang",
    "pembelian",
    "tarik tunai",
    "virtual account",
    "debit",
    "transaksi berhasil",
    "transaksi di",
    "payment",
    "outgoing transfer",
)

_TOPUP_MARKERS = (
    "top up",
    "top-up",
    "topup",
    "isi ulang",
    "flazz",
    "gopay",
    "ovo",
    "dana ",
    "shopeepay",
    "linkaja",
    "sakuku",
    "e-wallet",
    "ewallet",
    "pulsa",
    "paket data",
)

_MONTH_MAP = {
    "jan": 1, "januari": 1, "january": 1,
    "feb": 2, "februari": 2, "february": 2,
    "mar": 3, "maret": 3, "march": 3,
    "apr": 4, "april": 4,
    "mei": 5, "may": 5,
    "jun": 6, "juni": 6, "june": 6,
    "jul": 7, "juli": 7, "july": 7,
    "agu": 8, "ags": 8, "agustus": 8, "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "des": 12, "desember": 12, "dec": 12, "december": 12,
}


def _normalize_currency_code(raw: str) -> str:
    clean = raw.strip().upper().rstrip(".")
    mapping = {
        "RP": "IDR",
        "IDR": "IDR",
        "JPY": "JPY",
        "¥": "JPY",
        "￥": "JPY",
        "USD": "USD",
        "US$": "USD",
        "SGD": "SGD",
        "S$": "SGD",
        "EUR": "EUR",
        "€": "EUR",
        "MYR": "MYR",
        "RM": "MYR",
    }
    return mapping.get(clean, "IDR")


def _parse_locale_amount(num_str: str) -> float:
    """Parses Indonesian (1.250.000,00) or US/international (1,250,000.00) number strings."""
    s = num_str.strip()
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            # Indonesian: dots are thousands, comma is decimal
            s = s.replace(".", "").replace(",", ".")
        else:
            # US: commas are thousands, dot is decimal
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts[-1]) == 3 and len(parts) >= 2:
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif "." in s:
        parts = s.split(".")
        if len(parts[-1]) == 3 and len(parts) >= 2:
            s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _extract_notification_timestamp(text: str, received_at: Optional[datetime] = None) -> str:
    """Extracts an explicit date/time from notification text or falls back to `received_at` (WIB)."""
    ref = received_at.astimezone(WIB_TZ) if received_at else datetime.now(WIB_TZ)

    # Pattern 1: DD/MM/YYYY HH:MM(:SS)? or DD-MM-YYYY HH:MM
    m = re.search(
        r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})(?:[\s,]+(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?)?",
        text,
    )
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else ref.hour
        mm = int(m.group(5)) if m.group(5) else ref.minute
        ss = int(m.group(6)) if m.group(6) else 0
        try:
            return datetime(y, mo, d, hh, mm, ss).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    # Pattern 2: DD Mon YYYY HH:MM (Indonesian/English month names)
    m = re.search(
        r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})(?:[\s,]+(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?)?",
        text,
    )
    if m and m.group(2).lower() in _MONTH_MAP:
        d, mo, y = int(m.group(1)), _MONTH_MAP[m.group(2).lower()], int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else ref.hour
        mm = int(m.group(5)) if m.group(5) else ref.minute
        ss = int(m.group(6)) if m.group(6) else 0
        try:
            return datetime(y, mo, d, hh, mm, ss).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    # Pattern 3: Time only (e.g. "pukul 14:35 WIB" or "14:35:10 WIB")
    m = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:WIB|WITA|WIT)?\b", text, re.IGNORECASE)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        ss = int(m.group(3)) if m.group(3) else 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return ref.replace(hour=hh, minute=mm, second=ss, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")

    return ref.strftime("%Y-%m-%d %H:%M:%S")


def is_noise_notification(text: str, title: str = "") -> bool:
    combined = f"{title} {text}".strip().lower()
    if not combined:
        return True
    if any(re.search(pat, combined) for pat in _NOISE_PATTERNS):
        # Allow through only if it still explicitly states a completed money movement with an amount
        if not (_CURRENCY_AMOUNT_RE.search(combined) and any(k in combined for k in ("masuk", "keluar", "berhasil", "debit", "kredit"))):
            return True
    return False


def _clean_party_name(raw: str) -> str:
    cleaned = re.split(
        r"\b(?:ke\s+rekening|dari\s+rekening|pada|pukul|tgl|tanggal|no\.?\s*ref|ref\.?\s*no|dengan\s+no|berhasil|sukses|via\s+mybca|melalui\s+mybca)\b",
        raw,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    cleaned = re.sub(r"[\s.,;:\-]+$", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:100]


def _extract_party_and_type(combined: str, direction: str) -> Tuple[str, str]:
    lower = combined.lower()

    # Detect top-ups first (Flazz, GoPay, OVO, DANA, ShopeePay, LinkAja, Sakuku, Pulsa)
    is_topup = any(m in lower for m in _TOPUP_MARKERS) and direction == "OUT"
    if is_topup:
        for target_kw, label in (
            ("flazz", "Flazz Card Top-Up"),
            ("gopay", "GoPay Top-Up"),
            ("ovo", "OVO Top-Up"),
            ("shopeepay", "ShopeePay Top-Up"),
            ("linkaja", "LinkAja Top-Up"),
            ("sakuku", "Sakuku Top-Up"),
            ("dana", "DANA Top-Up"),
            ("pulsa", "Pulsa / Data Top-Up"),
            ("paket data", "Pulsa / Data Top-Up"),
        ):
            if target_kw in lower:
                m_detail = re.search(rf"({re.escape(target_kw)}[^\n.,;]*)", combined, re.IGNORECASE)
                party = _clean_party_name(m_detail.group(1)) if m_detail else label
                return party or label, label
        return "E-Wallet Top-Up", "Top-Up"

    if direction == "IN":
        m = re.search(r"\b(?:dari|from)\s+([^\n.,;]+)", combined, re.IGNORECASE)
        party = _clean_party_name(m.group(1)) if m else "Incoming Transfer"
        tx_type = "Incoming Transfer"
        if "bi-fast" in lower or "bifast" in lower:
            tx_type = "Incoming BI-FAST Transfer"
        elif "refund" in lower or "pengembalian" in lower:
            tx_type = "Refund"
        return party or "Incoming Transfer", tx_type

    # Outgoing transfer / QRIS / VA / Debit
    if "qris" in lower:
        m = re.search(r"\b(?:di|ke|at|merchant)\s+([^\n.,;]+)", combined, re.IGNORECASE)
        party = _clean_party_name(m.group(1)) if m else "QRIS Merchant"
        return party or "QRIS Merchant", "QRIS Payment"

    if "virtual account" in lower or " va " in lower:
        m = re.search(r"\b(?:ke|to|pembayaran\s+va|virtual\s+account)\s+([^\n.,;]+)", combined, re.IGNORECASE)
        party = _clean_party_name(m.group(1)) if m else "Virtual Account"
        return party or "Virtual Account", "Virtual Account Payment"

    if "tarik tunai" in lower or "atm" in lower:
        m = re.search(r"\b(?:di|at)\s+([^\n.,;]+)", combined, re.IGNORECASE)
        party = _clean_party_name(m.group(1)) if m else "ATM Withdrawal"
        return party or "ATM Withdrawal", "ATM Cash Withdrawal"

    if "transfer" in lower or "bi-fast" in lower or "bifast" in lower:
        m = re.search(r"\b(?:ke|kepada|to)\s+([^\n.,;]+)", combined, re.IGNORECASE)
        party = _clean_party_name(m.group(1)) if m else "Outgoing Transfer"
        tx_type = "Outgoing BI-FAST Transfer" if ("bi-fast" in lower or "bifast" in lower) else "Outgoing Transfer"
        return party or "Outgoing Transfer", tx_type

    m = re.search(r"\b(?:di|ke|at|to|merchant)\s+([^\n.,;]+)", combined, re.IGNORECASE)
    party = _clean_party_name(m.group(1)) if m else "myBCA Transaction"
    tx_type = "Debit Card Payment" if "debit" in lower else "myBCA Payment"
    return party or "myBCA Transaction", tx_type


def parse_mybca_notification_regex(
    text: str,
    title: str = "",
    received_at: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """
    Fast deterministic parser for Indonesian & English myBCA push notifications
    (money-in / Dana Masuk, money-out, transfers, QRIS, Virtual Account, and Flazz/e-wallet top-ups).
    Returns a normalized transaction dict, or None if the text cannot be parsed deterministically.
    """
    if is_noise_notification(text, title):
        return None

    combined = f"{title.strip()}\n{text.strip()}".strip() if title else text.strip()
    lower = combined.lower()

    amount_match = _CURRENCY_AMOUNT_RE.search(combined)
    if not amount_match:
        return None

    currency = _normalize_currency_code(amount_match.group("curr"))
    amount_orig = _parse_locale_amount(amount_match.group("num"))
    if amount_orig <= 0:
        return None

    has_in = any(marker in lower for marker in _INCOMING_MARKERS) or bool(re.search(r"\bcr\b", lower))
    has_out = any(marker in lower for marker in _OUTGOING_MARKERS) or bool(re.search(r"\bdb\b", lower))
    if not has_in and not has_out:
        return None

    # Incoming keywords ("dana masuk", "uang masuk", "transfer masuk") take priority over generic "berhasil"
    direction = "IN" if has_in and not any(k in lower for k in ("uang keluar", "dana keluar", "transfer keluar", "pembayaran", "top up", "topup", "qris", "tarik tunai")) else "OUT"

    # If notification lists both foreign currency and exact IDR equivalent, capture both
    amount_idr = amount_orig
    fx_rate = 1.0
    if currency != "IDR":
        idr_match = re.search(
            r"(?:IDR|RP\.?)\s*(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
            combined,
            re.IGNORECASE,
        )
        if idr_match:
            parsed_idr = _parse_locale_amount(idr_match.group(1))
            if parsed_idr > 0:
                amount_idr = parsed_idr
                fx_rate = round(amount_idr / amount_orig, 4)
        if amount_idr == amount_orig:
            fx_rate = float(DEFAULT_FX_RATES_TO_IDR.get(currency, 1.0))
            amount_idr = round(amount_orig * fx_rate, 2)

    party, tx_type = _extract_party_and_type(combined, direction)
    country = "JAPAN" if currency == "JPY" else ("INDONESIA" if currency == "IDR" else "OVERSEAS")
    category = "Income / Earning" if direction == "IN" else guess_category(party, tx_type, combined)
    tx_date = _extract_notification_timestamp(combined, received_at=received_at)

    return {
        "reference_no": None,
        "email_message_id": None,
        "tx_date": tx_date,
        "direction": direction,
        "source_channel": "myBCA Notification",
        "tx_type": tx_type,
        "merchant_or_party": party,
        "location": country,
        "country": country,
        "category": category,
        "currency": currency,
        "amount_original": amount_orig,
        "fx_rate_to_idr": fx_rate,
        "amount_idr": amount_idr,
        "remarks": text.strip()[:300],
        "raw_excerpt": combined[:500],
    }


def _parse_notification_with_gemini(
    text: str,
    title: str = "",
    received_at: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Gemini fallback for unusual myBCA notification wording or multi-notification text batches."""
    if not GEMINI_API_KEY:
        return []

    ref = received_at.astimezone(WIB_TZ) if received_at else datetime.now(WIB_TZ)
    now_str = ref.strftime("%Y-%m-%d %H:%M:%S")
    prompt = f"""
You parse Bank Central Asia (myBCA / BCA mobile) push notifications or SMS/text alerts into structured financial transactions.
Current local date/time (WIB): {now_str}

Extract ALL actual financial transactions (money-in / Dana Masuk / Uang Masuk / CR, money-out / DB, transfers, QRIS, Virtual Account, Flazz/e-wallet/pulsa top-ups).
Ignore OTP codes, login alerts, promos, and non-transaction messages (return [] for those).

Notification Title: {title or "(none)"}
Notification Body:
{text}

Return ONLY a valid JSON array where each element has:
{{
  "tx_date": "YYYY-MM-DD HH:MM:SS",
  "direction": "IN" or "OUT",
  "tx_type": "Incoming Transfer | Outgoing Transfer | QRIS Payment | Top-Up | Virtual Account Payment | Debit Card Payment",
  "merchant_or_party": "Clean sender, recipient, e-wallet target, or merchant name",
  "country": "INDONESIA or JAPAN or OVERSEAS",
  "category": "Strictly one of {json.dumps(MYBCA_CATEGORIES)}",
  "currency": "IDR or JPY or USD etc.",
  "amount_original": 50000.0,
  "amount_idr": 50000.0,
  "remarks": "Short summary from notification"
}}
"""
    client = _get_genai_client(timeout_ms=15000)
    response = None
    for model_name in _model_candidates():
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    thinking_config=build_thinking_config(model_name),
                    temperature=0.0,
                ),
            )
            _record_working_model(model_name)
            break
        except Exception as e:
            if _is_retryable_model_error(e):
                _record_model_failure(model_name, e)
                continue
            raise

    if response is None:
        return []

    parsed = json.loads(response.text or "[]")
    items = parsed if isinstance(parsed, list) else []
    results: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        amt_orig = float(item.get("amount_original") or 0.0)
        amt_idr = float(item.get("amount_idr") or amt_orig)
        if amt_idr <= 0 and amt_orig <= 0:
            continue
        curr = str(item.get("currency") or "IDR").upper()
        if amt_idr <= 0 and amt_orig > 0:
            fx = float(DEFAULT_FX_RATES_TO_IDR.get(curr, 1.0))
            amt_idr = round(amt_orig * fx, 2)
        else:
            fx = round(amt_idr / amt_orig, 4) if amt_orig > 0 else 1.0
        direction = str(item.get("direction", "OUT")).upper()
        if direction not in ("IN", "OUT"):
            direction = "OUT"
        merchant = str(item.get("merchant_or_party") or "myBCA Transaction").strip()
        tx_type = str(item.get("tx_type") or ("Incoming Transfer" if direction == "IN" else "myBCA Payment")).strip()
        remarks = str(item.get("remarks") or text.strip()[:250]).strip()
        raw_cat = str(item.get("category") or "").strip()
        if direction == "IN":
            category = "Income / Earning"
        elif raw_cat in MYBCA_CATEGORIES and raw_cat != "Miscellaneous":
            category = raw_cat
        else:
            category = guess_category(merchant, tx_type, remarks)
        tx_date = str(item.get("tx_date") or now_str).strip()
        if len(tx_date) == 10:
            tx_date += " 12:00:00"
        country = str(item.get("country") or ("JAPAN" if curr == "JPY" else "INDONESIA")).upper()

        results.append({
            "reference_no": None,
            "email_message_id": None,
            "tx_date": tx_date,
            "direction": direction,
            "source_channel": "myBCA Notification",
            "tx_type": tx_type,
            "merchant_or_party": merchant,
            "location": country,
            "country": country,
            "category": category,
            "currency": curr,
            "amount_original": amt_orig or amt_idr,
            "fx_rate_to_idr": fx,
            "amount_idr": amt_idr,
            "remarks": remarks,
            "raw_excerpt": f"{title}\n{text}".strip()[:500],
        })
    return results


def parse_and_ingest_mybca_notification(
    text: str,
    title: str = "",
    received_at: Optional[datetime] = None,
    allow_ai_fallback: bool = True,
) -> Dict[str, Any]:
    """
    Parses one or more myBCA push notifications (regex first, Gemini fallback for unfamiliar
    formats) and reconciles/upserts them into the database with 1-to-1 deduplication against
    existing Gmail, screenshot, and e-Statement records.
    """
    init_db()
    clean_text = (text or "").strip()
    clean_title = (title or "").strip()
    if not clean_text and not clean_title:
        return {
            "ignored": True,
            "extracted_count": 0,
            "inserted": 0,
            "skipped_duplicates": 0,
            "fx_updated": 0,
            "new_income_idr": 0.0,
            "new_spending_idr": 0.0,
            "inserted_items": [],
        }

    if is_noise_notification(clean_text, clean_title):
        return {
            "ignored": True,
            "extracted_count": 0,
            "inserted": 0,
            "skipped_duplicates": 0,
            "fx_updated": 0,
            "new_income_idr": 0.0,
            "new_spending_idr": 0.0,
            "inserted_items": [],
        }

    tx_records: List[Dict[str, Any]] = []
    # Check if text contains multiple currency amounts on separate lines (batch paste)
    lines = [ln.strip() for ln in clean_text.splitlines() if ln.strip()]
    multi_amount_lines = [ln for ln in lines if _CURRENCY_AMOUNT_RE.search(ln)]
    if len(multi_amount_lines) > 1:
        for ln in multi_amount_lines:
            parsed_line = parse_mybca_notification_regex(ln, title="", received_at=received_at)
            if parsed_line:
                tx_records.append(parsed_line)
    else:
        parsed_single = parse_mybca_notification_regex(clean_text, title=clean_title, received_at=received_at)
        if parsed_single:
            tx_records.append(parsed_single)

    if not tx_records and allow_ai_fallback and _CURRENCY_AMOUNT_RE.search(f"{clean_title} {clean_text}"):
        try:
            tx_records = _parse_notification_with_gemini(clean_text, title=clean_title, received_at=received_at)
        except Exception as e:
            logger.warning("Gemini notification fallback failed: %s", e)

    if not tx_records:
        return {
            "ignored": True,
            "extracted_count": 0,
            "inserted": 0,
            "skipped_duplicates": 0,
            "fx_updated": 0,
            "new_income_idr": 0.0,
            "new_spending_idr": 0.0,
            "inserted_items": [],
        }

    reconcile_res = reconcile_and_upsert_statement_transactions(tx_records)
    inserted_items = reconcile_res["inserted_items"]
    in_total = sum(float(t["amount_idr"]) for t in inserted_items if t.get("direction") == "IN")
    out_total = sum(float(t["amount_idr"]) for t in inserted_items if t.get("direction") != "IN")

    return {
        "ignored": False,
        "extracted_count": len(tx_records),
        "inserted": reconcile_res["inserted"],
        "skipped_duplicates": reconcile_res["skipped_duplicates"],
        "fx_updated": reconcile_res["fx_updated"],
        "new_income_idr": in_total,
        "new_spending_idr": out_total,
        "inserted_items": [
            {
                "tx_date": t["tx_date"],
                "direction": t["direction"],
                "tx_type": t["tx_type"],
                "merchant_or_party": t["merchant_or_party"],
                "category": t["category"],
                "currency": t["currency"],
                "amount_original": t["amount_original"],
                "amount_idr": t["amount_idr"],
            }
            for t in inserted_items
        ],
    }
