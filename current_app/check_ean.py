#!/usr/bin/env python3
"""
Check EAN-13, UPC-A, and EAN-8 barcode checksums, optionally against Amazon.

Examples:
    python check_ean.py 8712345678906
    python check_ean.py 194735264250-194735264400
    python check_ean.py 194735264250-194735264400 --amazon --(valid-only/found-only/not-found-only)
    python check_ean.py --file barcodes.txt --valid-only
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent
try:
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")
    load_dotenv(BASE_DIR / ".env")
except ImportError:
    load_dotenv = None


VALID_LENGTHS = {8, 13}
UPC_A_LENGTH = 12
GTIN_LENGTH = 14

MARKETPLACES = [
    ("DE", "A1PA6795UKMFR9", "eu"),
    ("FR", "A13V1IB3VIYZZH", "eu"),
    ("IT", "APJ6JRA9NG5V4", "eu"),
    ("ES", "A1RKKUPIHCS9HS", "eu"),
    ("UK", "A1F83G8C2ARO7P", "eu"),
    ("NL", "A1805IZSGTT6HS", "eu"),
    ("BE", "AMEN7PMS3EDWL", "eu"),
    ("PL", "A1C3SOZRARQ6R3", "eu"),
    ("SE", "A2NODRKZP88ZB9", "eu"),
    ("US", "ATVPDKIKX0DER", "na"),
]


@dataclass(frozen=True)
class EanResult:
    source: str
    kind: str
    body: str
    check_digit: str
    ean: str
    valid: bool
    note: str = ""
    amazon_status: str = ""
    amazon_marketplaces: str = ""
    amazon_asins: str = ""
    amazon_titles: str = ""
    amazon_errors: str = ""


def clean_code(value: str) -> str:
    return re.sub(r"[\s_-]+", "", value.strip())


def calculate_check_digit(body: str) -> str:
    if not body.isdigit() or len(body) not in {7, 11, 12, 13}:
        raise ValueError("Barcode body must be 7, 11, 12, or 13 digits")

    digits = [int(char) for char in body]
    total = 0
    if len(body) == 11:
        for index, digit in enumerate(digits):
            total += digit * (3 if index % 2 == 0 else 1)
    else:
        for index, digit in enumerate(reversed(digits), start=1):
            total += digit * (3 if index % 2 == 1 else 1)

    return str((10 - (total % 10)) % 10)


def validate_ean(code: str) -> EanResult:
    cleaned = clean_code(code)
    if not cleaned.isdigit():
        return EanResult(code, "invalid", "", "", cleaned, False, "contains non-digits")

    if len(cleaned) not in VALID_LENGTHS and len(cleaned) not in {UPC_A_LENGTH, GTIN_LENGTH}:
        return EanResult(code, "invalid", "", "", cleaned, False, "length must be 8, 12, 13, or 14 digits")

    body = cleaned[:-1]
    expected = calculate_check_digit(body)
    actual = cleaned[-1]
    if len(cleaned) == UPC_A_LENGTH:
        kind = "UPC-A"
    elif len(cleaned) == GTIN_LENGTH:
        kind = "GTIN-14"
    else:
        kind = f"EAN-{len(cleaned)}"
    return EanResult(
        code,
        kind,
        body,
        expected,
        cleaned,
        actual == expected,
        "" if actual == expected else f"expected check digit {expected}, got {actual}",
    )


def expand_token(token: str, max_range: int) -> list[str]:
    token = token.strip()
    if not token:
        return []

    if "-" not in token:
        return [token]

    start_raw, end_raw = token.split("-", 1)
    start = clean_code(start_raw)
    end = clean_code(end_raw)
    if not start.isdigit() or not end.isdigit():
        return [token]
    if len(start) != len(end):
        raise ValueError(f"Range endpoints must have the same length: {token}")

    start_num = int(start)
    end_num = int(end)
    if end_num < start_num:
        raise ValueError(f"Range end is before start: {token}")

    count = end_num - start_num + 1
    if count > max_range:
        raise ValueError(f"Range has {count} entries, above --max-range {max_range}: {token}")

    width = len(start)
    return [str(number).zfill(width) for number in range(start_num, end_num + 1)]


def identifiers_type_for(result: EanResult) -> str:
    if result.kind == "UPC-A":
        return "UPC"
    if result.kind == "GTIN-14":
        return "GTIN"
    if result.kind == "EAN-8":
        return "EAN"
    return "EAN"


def selected_marketplaces(codes: str | None) -> list[tuple[str, str, str]]:
    if not codes:
        return MARKETPLACES

    wanted = {code.strip().upper() for code in codes.split(",") if code.strip()}
    selected = [
        marketplace
        for marketplace in MARKETPLACES
        if marketplace[0].upper() in wanted or marketplace[1].upper() in wanted
    ]
    unknown = sorted(wanted - {mp[0].upper() for mp in MARKETPLACES} - {mp[1].upper() for mp in MARKETPLACES})
    if unknown:
        raise ValueError(f"Unknown marketplace code/id: {', '.join(unknown)}")
    return selected


def summarize_amazon_item(item: dict) -> tuple[str, str]:
    asin = item.get("asin") or ""
    title = ""
    summaries = item.get("summaries") or []
    if summaries:
        title = summaries[0].get("itemName") or summaries[0].get("title") or ""
    return asin, title


def log_progress(enabled: bool, message: str) -> None:
    if enabled:
        print(message, file=sys.stderr, flush=True)


def amazon_lookup(
    result: EanResult,
    marketplaces: list[tuple[str, str, str]],
    delay: float,
    progress: bool = False,
    stop_on_first_found: bool = False,
) -> EanResult:
    if not result.valid:
        log_progress(progress, f"  skip invalid checksum: {result.ean}")
        return EanResult(**{**result.__dict__, "amazon_status": "skipped_invalid"})

    try:
        from amazon_api import AmazonAPI
    except Exception as exc:
        return EanResult(**{**result.__dict__, "amazon_status": "error", "amazon_errors": f"import AmazonAPI failed: {exc}"})

    clients = {
        "eu": AmazonAPI(region="eu"),
        "na": AmazonAPI(region="na"),
    }
    identifier_type = identifiers_type_for(result)
    found_marketplaces = []
    found_asins = []
    found_titles = []
    errors = []

    for code, marketplace_id, region in marketplaces:
        api = clients[region]
        params = {
            "marketplaceIds": [marketplace_id],
            "identifiers": [result.ean],
            "identifiersType": identifier_type,
            "includedData": "summaries",
        }
        try:
            response = api.get("catalog/2022-04-01/items", params=params)
            items = response.get("items") or []
            if items:
                found_marketplaces.append(code)
                for item in items:
                    asin, title = summarize_amazon_item(item)
                    if asin and asin not in found_asins:
                        found_asins.append(asin)
                    if title and title not in found_titles:
                        found_titles.append(title)
                log_progress(progress, f"  {code}: found {', '.join(found_asins) or len(items)}")
                if stop_on_first_found:
                    log_progress(progress, "  stopping marketplace checks after first match")
                    break
            else:
                log_progress(progress, f"  {code}: not found")
        except Exception as exc:
            errors.append(f"{code}: {exc}")
            log_progress(progress, f"  {code}: error {exc}")

        if delay:
            time.sleep(delay)

    return EanResult(
        **{
            **result.__dict__,
            "amazon_status": "found" if found_marketplaces else "not_found",
            "amazon_marketplaces": ", ".join(found_marketplaces),
            "amazon_asins": ", ".join(found_asins),
            "amazon_titles": " | ".join(found_titles),
            "amazon_errors": " | ".join(errors),
        }
    )


def read_tokens(args: argparse.Namespace) -> list[str]:
    tokens = list(args.codes or [])
    if args.file:
        path = Path(args.file)
        text = path.read_text(encoding="utf-8-sig")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            tokens.extend(part.strip() for part in re.split(r"[,;\t]+", line) if part.strip())
    return tokens


def print_results(results: list[EanResult], output_csv: bool) -> None:
    fieldnames = [
        "source",
        "kind",
        "body",
        "check_digit",
        "ean",
        "valid",
        "note",
        "amazon_status",
        "amazon_marketplaces",
        "amazon_asins",
        "amazon_titles",
        "amazon_errors",
    ]
    if output_csv:
        writer = csv.DictWriter(sys.stdout, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for result in results:
            writer.writerow(result.__dict__)
        return

    print(f"{'source':<18} {'kind':<12} {'ean':<14} {'valid':<5} {'amazon':<10} {'marketplaces':<18} note")
    print("-" * 120)
    for result in results:
        valid = "yes" if result.valid else "no"
        print(
            f"{result.source:<18} {result.kind:<12} {result.ean:<14} {valid:<5} "
            f"{result.amazon_status:<10} {result.amazon_marketplaces:<18} {result.note}"
        )
        if result.amazon_asins:
            print(f"{'':<18} {'':<12} {'':<14} {'':<5} {'ASINs:':<10} {result.amazon_asins}")
        if result.amazon_titles:
            print(f"{'':<18} {'':<12} {'':<14} {'':<5} {'Titles:':<10} {result.amazon_titles}")
        if result.amazon_errors:
            print(f"{'':<18} {'':<12} {'':<14} {'':<5} {'Errors:':<10} {result.amazon_errors}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate EAN-13, UPC-A, EAN-8, and optionally check Amazon catalog.")
    parser.add_argument("codes", nargs="*", help="EANs, EAN bodies, or inclusive ranges like 194735264250-194735264400")
    parser.add_argument("--file", help="Read codes/ranges from a text or CSV-like file")
    parser.add_argument("--amazon", action="store_true", help="Search valid barcodes in Amazon Catalog Items")
    parser.add_argument("--marketplaces", help="Comma list of marketplace codes or ids to check, e.g. DE,UK,US")
    parser.add_argument("--amazon-delay", type=float, default=0.25, help="Delay in seconds between Amazon marketplace checks")
    parser.add_argument("--progress", action="store_true", help="Print progress to stderr")
    parser.add_argument("--quiet", action="store_true", help="Disable automatic progress logging")
    parser.add_argument("--csv", action="store_true", help="Print CSV output")
    parser.add_argument("--valid-only", action="store_true", help="Only print valid checksum results")
    parser.add_argument("--invalid-only", action="store_true", help="Only print invalid full EANs")
    parser.add_argument("--found-only", action="store_true", help="Only print rows found on Amazon; implies --amazon")
    parser.add_argument("--not-found-only", action="store_true", help="Only print valid rows not found on Amazon; implies --amazon")
    parser.add_argument("--max-range", type=int, default=10000, help="Maximum entries allowed for one range")
    args = parser.parse_args()

    if args.valid_only and args.invalid_only:
        parser.error("--valid-only and --invalid-only cannot be used together")
    if args.found_only and args.not_found_only:
        parser.error("--found-only and --not-found-only cannot be used together")
    if args.found_only or args.not_found_only:
        args.amazon = True

    tokens = read_tokens(args)
    if not tokens:
        parser.error("Provide at least one EAN, body, range, or --file")

    expanded = []
    for token in tokens:
        expanded.extend(expand_token(token, args.max_range))

    progress = args.progress or (args.amazon and not args.quiet)
    log_progress(progress, f"Validating {len(expanded)} barcode(s)...")
    results = [validate_ean(code) for code in expanded]
    valid_count = sum(1 for result in results if result.valid)
    invalid_count = len(results) - valid_count
    log_progress(progress, f"Checksum complete: {valid_count} valid, {invalid_count} invalid.")

    if args.amazon:
        marketplaces = selected_marketplaces(args.marketplaces)
        marketplace_label = ", ".join(code for code, _, _ in marketplaces)
        log_progress(progress, f"Amazon lookup for valid barcodes across: {marketplace_label}")
        amazon_results = []
        for index, result in enumerate(results, start=1):
            log_progress(progress, f"Amazon lookup {index}/{len(results)}: {result.ean}")
            amazon_results.append(
                amazon_lookup(
                    result,
                    marketplaces,
                    args.amazon_delay,
                    progress=progress,
                    stop_on_first_found=args.not_found_only,
                )
            )
        results = amazon_results
        found_count = sum(1 for result in results if result.amazon_status == "found")
        not_found_count = sum(1 for result in results if result.amazon_status == "not_found")
        skipped_count = sum(1 for result in results if result.amazon_status == "skipped_invalid")
        error_count = sum(1 for result in results if result.amazon_errors)
        log_progress(
            progress,
            f"Amazon complete: {found_count} found, {not_found_count} not found, "
            f"{skipped_count} skipped invalid, {error_count} with errors.",
        )

    if args.valid_only:
        results = [result for result in results if result.valid]
    elif args.invalid_only:
        results = [result for result in results if not result.valid]
    if args.found_only:
        results = [result for result in results if result.amazon_status == "found"]
    elif args.not_found_only:
        results = [result for result in results if result.amazon_status == "not_found"]

    print_results(results, args.csv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
