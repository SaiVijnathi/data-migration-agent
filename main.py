"""Profile every CSV and Excel file in the `input` folder and map its columns
to a common customer schema."""

import json
import os
import re
import time
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

load_dotenv(Path(__file__).parent / ".env")

INPUT_DIR = Path(__file__).parent / "input"
CSV_EXTENSIONS = {".csv"}
EXCEL_EXTENSIONS = {".xlsx", ".xlsm"}
SAMPLE_COUNT = 3
UNMAPPED = "unmapped"
BOM = chr(0xFEFF)  # byte-order mark that can sneak into the first header

# Common customer fields and the (normalized) column names that mean the same thing.
FIELD_ALIASES = {
    "customer_id": [
        "customer_id", "cust_id", "customer_no", "customer_number", "cust_no",
        "customer_code", "cust_code", "client_id", "account_id", "account_no",
        "kunnr",
    ],
    "customer_name": [
        "customer_name", "cust_name", "name", "full_name", "company_name",
        "client_name", "account_name", "business_name",
    ],
    "email": [
        "email", "email_address", "e_mail", "mail", "email_id", "mail_id",
    ],
    "phone": [
        "phone", "phone_number", "phone_no", "mobile", "mobile_number",
        "mobile_no", "telephone", "tel", "contact_number", "cell", "cell_phone",
    ],
    "address": [
        "address", "street", "street_address", "address_line", "address_line1",
        "address_line_1", "address1", "addr", "address_line2", "address_line_2",
        "address2",
    ],
    "city": ["city", "town", "city_name"],
    "state": ["state", "region", "province", "state_province", "state_code"],
    "postal_code": [
        "postal_code", "postcode", "post_code", "zip", "zip_code", "zipcode",
        "pin", "pincode", "pin_code",
    ],
    "country": ["country", "country_code", "country_name", "nation"],
}

# Prefixes that are stripped as a second attempt, e.g. "cust_email" -> "email".
STRIPPABLE_PREFIXES = ("customer_", "cust_", "client_", "billing_", "bill_")

# Dataset classification (LLM). Settings come from .env.
DATASET_TYPES = [
    "customer", "supplier", "product", "sales_order_header",
    "sales_order_item", "inventory", "unknown",
]
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
MAX_LLM_ATTEMPTS = 4
RETRYABLE_STATUS_CODES = {429, 500, 503}

# JSON shape Gemini must return.
CLASSIFICATION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "type": {"type": "STRING", "enum": DATASET_TYPES},
        "confidence": {"type": "NUMBER"},
        "reason": {"type": "STRING"},
    },
    "required": ["type", "confidence", "reason"],
}

CLASSIFICATION_PROMPT = """You classify business data files for a data migration project.
You are given profiling metadata for one file: its filename, and for each column
its name, data type and up to 3 sample values. You do not see the full data.

Classify the file as exactly one of these types:
- customer: customer master data (one row per customer, with IDs, names, contact or address details)
- supplier: supplier / vendor master data
- product: product / material master data
- sales_order_header: one row per sales order (order ID, customer, order date, status)
- sales_order_item: order line items (order ID plus line number, product, quantity, price)
- inventory: stock levels or stock movements per product / location
- unknown: none of the above, or not enough evidence

Return JSON with:
- "type": one of the types above
- "confidence": a number from 0 to 1
- "reason": one short sentence naming the evidence

File metadata:
{metadata}
"""

_gemini_client = None

ALIAS_LOOKUP = {
    alias: field for field, aliases in FIELD_ALIASES.items() for alias in aliases
}


def read_csv(path):
    """Read a CSV, falling back to latin-1 if it isn't valid UTF-8."""
    try:
        return pd.read_csv(path, low_memory=False)
    except UnicodeDecodeError:
        return pd.read_csv(path, encoding="latin-1", low_memory=False)


def load_tables(path):
    """Return a list of (label, DataFrame) pairs; Excel files yield one per sheet."""
    suffix = path.suffix.lower()
    if suffix in CSV_EXTENSIONS:
        return [(path.name, read_csv(path))]
    sheets = pd.read_excel(path, sheet_name=None)
    return [(f"{path.name} [sheet: {name}]", df) for name, df in sheets.items()]


def build_profile(label, df):
    """Collect profiling metadata for a table so later steps can reuse it."""
    columns = {}
    for col in df.columns:
        series = df[col]
        columns[col] = {
            "dtype": str(series.dtype),
            "nulls": int(series.isna().sum()),
            "unique": int(series.nunique()),
            "samples": series.dropna().unique()[:SAMPLE_COUNT].tolist(),
        }
    return {"label": label, "rows": len(df), "columns": columns}


def print_profile(prof):
    print("=" * 80)
    print(f"File:    {prof['label']}")
    print(f"Rows:    {prof['rows']}")
    print(f"Columns: {len(prof['columns'])}")
    print(f"Column names: {list(prof['columns'])}")
    print("-" * 80)
    for col, stats in prof["columns"].items():
        print(f"  {col}")
        print(f"    dtype:   {stats['dtype']}")
        print(f"    nulls:   {stats['nulls']}")
        print(f"    unique:  {stats['unique']}")
        print(f"    samples: {stats['samples']}")
    print()


def classification_metadata(prof):
    """Only the profiling metadata sent to the LLM: filename, columns, dtypes, samples."""
    return {
        "filename": prof["label"],
        "columns": [
            {"name": str(col), "dtype": stats["dtype"], "samples": stats["samples"]}
            for col, stats in prof["columns"].items()
        ],
    }


def get_gemini_client():
    """Create the Gemini client once, using GEMINI_API_KEY from .env."""
    global _gemini_client
    if _gemini_client is None:
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not set. Add it to the .env file.")
        # JSON mode / response_schema is only available on the v1beta API.
        _gemini_client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(api_version="v1beta"),
        )
    return _gemini_client


def generate_with_retry(**kwargs):
    """Call Gemini, retrying on temporary errors.

    429 = rate limit (the free tier allows only a few requests per minute):
          wait for Gemini's suggested "retry in Ns" delay, or 30s.
    500/503 = server busy or overloaded: back off 5s, 10s, 20s...
    """
    client = get_gemini_client()
    for attempt in range(1, MAX_LLM_ATTEMPTS + 1):
        try:
            return client.models.generate_content(**kwargs)
        except genai_errors.APIError as exc:
            daily_quota_used_up = "PerDay" in str(exc)  # waiting won't help
            if (exc.code not in RETRYABLE_STATUS_CODES or daily_quota_used_up
                    or attempt == MAX_LLM_ATTEMPTS):
                raise
            if exc.code == 429:
                match = re.search(r"retry in ([\d.]+)s", str(exc))
                delay = float(match.group(1)) + 1 if match else 30.0
            else:
                delay = 5.0 * 2 ** (attempt - 1)
            print(f"  (Gemini returned {exc.code}, retrying in {delay:.0f}s...)")
            time.sleep(delay)


def classify_dataset(prof):
    """Ask Gemini what type of business data a table holds.

    Returns {"type": ..., "confidence": ..., "reason": ...}. On any error the
    type is "unknown" with confidence 0 and the error as the reason.
    """
    metadata = json.dumps(classification_metadata(prof), indent=2, default=str)
    try:
        response = generate_with_retry(
            model=os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL,
            contents=CLASSIFICATION_PROMPT.format(metadata=metadata),
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CLASSIFICATION_SCHEMA,
                temperature=0,
            ),
        )
        result = json.loads(response.text)
    except genai_errors.APIError as exc:
        message = (exc.message or "").splitlines()[0] if exc.message else str(exc)
        return {"type": "unknown", "confidence": 0.0,
                "reason": f"LLM error: {exc.code} {exc.status}: {message}"}
    except Exception as exc:
        return {"type": "unknown", "confidence": 0.0, "reason": f"LLM error: {exc}"}

    dataset_type = result.get("type")
    if dataset_type not in DATASET_TYPES:
        dataset_type = "unknown"
    try:
        confidence = min(max(float(result.get("confidence", 0)), 0.0), 1.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return {
        "type": dataset_type,
        "confidence": confidence,
        "reason": str(result.get("reason", "")),
    }


def print_classification(label, result):
    print(f"Dataset classification for {label}:")
    print(f"  detected type: {result['type']}")
    print(f"  confidence:    {result['confidence']:.2f}")
    print(f"  reason:        {result['reason']}")
    print()


def normalize_column_name(name):
    """Lowercase, drop BOMs, and turn any run of non-alphanumerics into '_'.

    "Email Address" -> "email_address", "Cust-Name" -> "cust_name",
    "PostalCode" -> "postal_code".
    """
    text = str(name).replace(BOM, "").strip()
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)  # split camelCase
    text = re.sub(r"[^0-9a-zA-Z]+", "_", text.lower())
    return text.strip("_")


def map_column(name):
    """Return the common customer field for a column name, or UNMAPPED."""
    normalized = normalize_column_name(name)
    if normalized in ALIAS_LOOKUP:
        return ALIAS_LOOKUP[normalized]
    for prefix in STRIPPABLE_PREFIXES:
        if normalized.startswith(prefix):
            stripped = normalized[len(prefix):]
            if stripped in ALIAS_LOOKUP:
                return ALIAS_LOOKUP[stripped]
    return UNMAPPED


def map_schema(df):
    """Map every column of a DataFrame to a common customer field."""
    return {col: map_column(col) for col in df.columns}


def print_mapping(label, mapping):
    print(f"Schema mapping for {label}:")
    width = max(len(str(col)) for col in mapping)
    for col, field in mapping.items():
        print(f"  {str(col):<{width}}  ->  {field}")
    mapped = sum(1 for f in mapping.values() if f != UNMAPPED)
    print(f"  ({mapped} of {len(mapping)} columns mapped)")
    print()


def print_mapping_summary(all_mappings):
    """Show, for each common field, which columns in which files map to it."""
    print("=" * 80)
    print("Schema mapping summary (common field -> source columns)")
    print("-" * 80)
    for field in FIELD_ALIASES:
        sources = [
            f"{label}.{col}"
            for label, mapping in all_mappings
            for col, mapped_field in mapping.items()
            if mapped_field == field
        ]
        print(f"  {field:<14} {', '.join(sources) if sources else '(none found)'}")
    print()


def main():
    if not INPUT_DIR.is_dir():
        print(f"Input folder not found: {INPUT_DIR}")
        return

    files = sorted(
        p for p in INPUT_DIR.iterdir()
        if p.is_file()
        and p.suffix.lower() in CSV_EXTENSIONS | EXCEL_EXTENSIONS
        and not p.name.startswith("~$")  # skip Excel lock files
    )
    if not files:
        print(f"No CSV or Excel files found in {INPUT_DIR}")
        return

    all_mappings = []
    classifications = []
    for path in files:
        try:
            for label, df in load_tables(path):
                prof = build_profile(label, df)
                print_profile(prof)
                result = classify_dataset(prof)
                print_classification(label, result)
                classifications.append((label, result))
                mapping = map_schema(df)
                print_mapping(label, mapping)
                all_mappings.append((label, mapping))
        except Exception as exc:
            print("=" * 80)
            print(f"File:    {path.name}")
            print(f"ERROR reading file: {exc}\n")

    if classifications:
        print("=" * 80)
        print("Dataset classification summary")
        print("-" * 80)
        width = max(len(label) for label, _ in classifications)
        for label, result in classifications:
            print(f"  {label:<{width}}  ->  {result['type']:<20} "
                  f"(confidence {result['confidence']:.2f})")
        print()

    if all_mappings:
        print_mapping_summary(all_mappings)


if __name__ == "__main__":
    main()
