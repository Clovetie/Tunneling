"""Offline checks for caller-supplied localization entries; never reads Studio."""

import csv
import io
import re

MAX_LOCALIZATION_CSV_BYTES = 2 * 1024 * 1024
MAX_LOCALIZATION_CSV_ROWS = 10_000
MAX_LOCALIZATION_CSV_COLUMNS = 128
MAX_LOCALIZATION_ENTRIES = 200

# Supported subset of Roblox's documented localization parameter syntax.
# https://github.com/Roblox/creator-docs/blob/main/content/en-us/production/localization/translate-dynamic-content.md
_PARAMETER = re.compile(r"([A-Za-z_][A-Za-z0-9_]*|[0-9]+)(?::([A-Za-z][A-Za-z0-9]*))?\Z")
_SPECIFIERS = frozenset(("int", "fixed", "num", "HEX", "hex", "datetime", "iso8601",
                         "shorttime", "shortdatetime", "shortdate", "translate"))
_NUMERIC_SPECIFIERS = _SPECIFIERS - {"translate"}
_STRING_SPECIFIERS = frozenset({"translate"})
_CSV_METADATA_COLUMNS = frozenset(("source", "context", "example", "key", "location"))


def _parameters(text):
    """Return name -> specifiers and offsets of unrecognized brace constructs.

    Double braces are ignored for backwards compatibility; their Roblox runtime
    interpretation is not asserted. This deliberately does not parse nested or
    arbitrary formatting languages.
    """
    params, unsupported = {}, []
    i = 0
    while i < len(text):
        if text.startswith("{{", i) or text.startswith("}}", i):
            i += 2
            continue
        if text[i] == "}":
            unsupported.append(i)
            i += 1
            continue
        if text[i] != "{":
            i += 1
            continue
        end = text.find("}", i + 1)
        if end < 0:
            unsupported.append(i)
            break
        match = _PARAMETER.fullmatch(text[i + 1:end])
        if not match or (match.group(2) and match.group(2) not in _SPECIFIERS):
            unsupported.append(i)
        else:
            params.setdefault(match.group(1), set()).add(match.group(2) or "")
        i = end + 1
    return params, unsupported


def _specified_parameter_types(params):
    """Return parameter names with explicit numeric and string specifiers.

    Roblox documents the supported numeric formats and `translate` as a string
    format, and requires parameters on one entry to use one of those types. An
    unformatted parameter has no type evidence here and is deliberately omitted.
    """
    numbers = sorted(name for name, formats in params.items()
                     if formats & _NUMERIC_SPECIFIERS)
    strings = sorted(name for name, formats in params.items()
                     if formats & _STRING_SPECIFIERS)
    return numbers, strings


def _validate_locales(locales):
    if not isinstance(locales, list) or not 1 <= len(locales) <= 20:
        raise ValueError("locales must contain 1 to 20 locale strings")
    if any(not isinstance(locale, str) or not locale.strip() or len(locale) > 100 for locale in locales):
        raise ValueError("each locale must be a non-empty string of at most 100 characters")
    if len(set(locales)) != len(locales):
        raise ValueError("duplicate requested locales are not allowed")


def _validate_page(cursor, limit):
    if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
        raise ValueError("cursor must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")


def audit_localization(entries, locales, cursor=0, limit=50, *,
                       max_entries=MAX_LOCALIZATION_ENTRIES, allow_missing_keys=False):
    if not isinstance(entries, list) or not 1 <= len(entries) <= max_entries:
        raise ValueError(f"entries must contain 1 to {max_entries} entries")
    _validate_locales(locales)
    _validate_page(cursor, limit)

    issues = []
    total_issues = 0

    def emit(issue):
        nonlocal total_issues
        if cursor <= total_issues < cursor + limit:
            issues.append(issue)
        total_issues += 1

    def entry_issue(code, index, key, **details):
        issue = {"code": code, "entryIndex": index}
        if key is not None:
            issue["key"] = key
        issue.update(details)
        return issue

    seen_keys = {}
    seen_source_context = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"entry {index} must be an object")
        raw_key = entry.get("key")
        if allow_missing_keys and (raw_key is None or (isinstance(raw_key, str) and not raw_key.strip())):
            key = None
        elif not isinstance(raw_key, str) or not raw_key.strip() or len(raw_key) > 200:
            raise ValueError(f"entry {index} key must be a non-empty string of at most 200 characters")
        else:
            key = raw_key
        source, translations = entry.get("source"), entry.get("translations")
        context_supplied = "context" in entry
        context = entry.get("context", "")
        if not isinstance(source, str) or not source.strip() or len(source) > 4000:
            raise ValueError(f"entry {index} source must be a non-empty string of at most 4000 characters")
        if not isinstance(context, str) or len(context) > 4000:
            raise ValueError(f"entry {index} context must be a string of at most 4000 characters")
        if not isinstance(translations, dict) or len(translations) > 20:
            raise ValueError(f"entry {index} translations must be an object with at most 20 locales")
        for locale, text in translations.items():
            if not isinstance(locale, str) or not locale.strip() or len(locale) > 100 or not isinstance(text, str) or len(text) > 4000:
                raise ValueError(f"entry {index} has an invalid translation locale or text")

        if key is not None:
            if key in seen_keys:
                emit(entry_issue("duplicate_key", index, key, firstIndex=seen_keys[key]))
            else:
                seen_keys[key] = index

        if context_supplied:
            source_context = (source, context)
            if source_context in seen_source_context:
                emit(entry_issue("duplicate_source_context", index, key,
                                 firstIndex=seen_source_context[source_context]))
            else:
                seen_source_context[source_context] = index

        expected, source_unsupported = _parameters(source)
        for offset in source_unsupported:
            emit(entry_issue("unsupported_placeholder", index, key,
                             field="source", offset=offset))
        number_parameters, string_parameters = _specified_parameter_types(expected)
        if number_parameters and string_parameters:
            emit(entry_issue("mixed_parameter_types", index, key, field="source",
                             numberParameters=number_parameters,
                             stringParameters=string_parameters))
        for locale in locales:
            text = translations.get(locale)
            if text is None or not text.strip():
                emit(entry_issue("missing_translation", index, key, locale=locale))
                continue
            actual, unsupported = _parameters(text)
            for offset in unsupported:
                emit(entry_issue("unsupported_placeholder", index, key,
                                 field="translation", locale=locale, offset=offset))
            number_parameters, string_parameters = _specified_parameter_types(actual)
            if number_parameters and string_parameters:
                emit(entry_issue("mixed_parameter_types", index, key, field="translation",
                                 locale=locale, numberParameters=number_parameters,
                                 stringParameters=string_parameters))
            missing, extra = sorted(expected.keys() - actual.keys()), sorted(actual.keys() - expected.keys())
            if missing or extra:
                emit(entry_issue("placeholder_mismatch", index, key,
                                 locale=locale, missing=missing, extra=extra))
            for parameter in sorted(expected.keys() & actual.keys()):
                if expected[parameter] != actual[parameter]:
                    emit(entry_issue("format_mismatch", index, key, locale=locale,
                                     parameter=parameter,
                                     sourceFormats=sorted(expected[parameter]),
                                     translationFormats=sorted(actual[parameter])))
    return {"ok": total_issues == 0, "entriesChecked": len(entries), "localesChecked": locales,
            "totalIssues": total_issues, "issues": issues,
            "nextCursor": cursor + limit if cursor + limit < total_issues else None,
            "limitations": ["Only caller-supplied entries or CSV export data are checked; no Studio session or Roblox cloud localization table is read or modified.",
                            "Parameters and documented specifiers are compared as sets; mixed explicitly typed numeric/string specifiers are flagged, while format differences require review and may be intentional. Repeated occurrences, runtime argument types, unformatted parameter types and double-brace interpretation are not validated.",
                            "Does not verify translation accuracy, locale fallback, layout, font coverage, or runtime behavior."]}


def audit_roblox_localization_csv(csv_text, locales, cursor=0, limit=50):
    """Audit a bounded Roblox Cloud Localization Table CSV export, without uploading it."""
    if not isinstance(csv_text, str):
        raise ValueError("csvText must be a string")
    _validate_locales(locales)
    _validate_page(cursor, limit)
    try:
        encoded_size = len(csv_text.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("csvText must be valid UTF-8 text") from None
    if encoded_size > MAX_LOCALIZATION_CSV_BYTES:
        raise ValueError("CSV input must be at most 2 MiB when encoded as UTF-8")

    text = csv_text[1:] if csv_text.startswith("\ufeff") else csv_text
    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        raw_headers = next(reader, None)
        if not raw_headers:
            raise ValueError("CSV must start with a header row")
        if len(raw_headers) > MAX_LOCALIZATION_CSV_COLUMNS:
            raise ValueError(f"CSV may contain at most {MAX_LOCALIZATION_CSV_COLUMNS} columns")
        headers = [header.strip() for header in raw_headers]
        if any(not header for header in headers):
            raise ValueError("CSV header names must be non-empty")
        folded_headers = [header.casefold() for header in headers]
        if len(set(folded_headers)) != len(folded_headers):
            raise ValueError("CSV header names must be unique (case-insensitive)")
        metadata = {name: index for index, name in enumerate(folded_headers)
                    if name in _CSV_METADATA_COLUMNS}
        if "source" not in metadata:
            raise ValueError("Roblox localization CSV must contain a Source column")
        locale_columns = {header: index for index, header in enumerate(headers)
                          if header.casefold() not in _CSV_METADATA_COLUMNS}
        missing_locales = [locale for locale in locales if locale not in locale_columns]
        if missing_locales:
            raise ValueError("requested locale column(s) not found exactly in CSV header: "
                             + ", ".join(missing_locales))

        entries, csv_rows = [], []
        previous_line = reader.line_num
        for row in reader:
            row_start = previous_line + 1
            previous_line = reader.line_num
            if not row or all(not cell.strip() for cell in row):
                continue
            if len(row) > len(headers):
                raise ValueError(f"CSV row {row_start} has more fields than the header")
            if len(entries) >= MAX_LOCALIZATION_CSV_ROWS:
                raise ValueError(f"CSV may contain at most {MAX_LOCALIZATION_CSV_ROWS:,} non-empty data rows")
            row.extend([""] * (len(headers) - len(row)))
            source = row[metadata["source"]]
            context = row[metadata["context"]] if "context" in metadata else ""
            key = row[metadata["key"]] if "key" in metadata else ""
            translations = {locale: row[locale_columns[locale]] for locale in locales}
            if not source.strip() or len(source) > 4000:
                raise ValueError(f"CSV row {row_start} Source must be non-empty and at most 4000 characters")
            if key.strip() and len(key) > 200:
                raise ValueError(f"CSV row {row_start} Key must be at most 200 characters")
            if len(context) > 4000:
                raise ValueError(f"CSV row {row_start} Context must be at most 4000 characters")
            for locale, translation in translations.items():
                if len(translation) > 4000:
                    raise ValueError(f"CSV row {row_start} {locale} translation exceeds 4000 characters")
            entries.append({"key": key or None, "source": source,
                            "context": context, "translations": translations})
            csv_rows.append(row_start)
    except csv.Error:
        raise ValueError("CSV is malformed or exceeds the parser's field limit") from None

    if not entries:
        raise ValueError("CSV must contain at least one non-empty data row")
    result = audit_localization(entries, locales, cursor, limit,
                                max_entries=MAX_LOCALIZATION_CSV_ROWS,
                                allow_missing_keys=True)
    for issue in result["issues"]:
        index = issue.get("entryIndex")
        if isinstance(index, int) and 0 <= index < len(csv_rows):
            issue["csvRow"] = csv_rows[index]
        first_index = issue.get("firstIndex")
        if isinstance(first_index, int) and 0 <= first_index < len(csv_rows):
            issue["firstCsvRow"] = csv_rows[first_index]
    result["inputFormat"] = "roblox-cloud-localization-csv"
    result["limitations"].append(
        "CSV support maps Source, optional Context/Key and explicitly selected exact locale columns; Example and Location metadata are ignored. Fields over the Python CSV parser's configured limit are rejected. No CSV is uploaded or changed.")
    return result
