#!/usr/bin/env python3
"""Jan-2027 platform-deadline sweep over the kit's Luau (handoff I4).

Roblox has three dated removals landing in January 2027; kit code that
relies on the pre-removal behavior breaks on those dates, not gradually:

- 2027-01-21: `MarketplaceService:GetProductInfoAsync` stops populating
  the `ProductId` field of its result table. Read the catalog id from
  `Id` instead. (This is NOT `PurchaseReceiptInfo.ProductId`, the
  developer-product field receipts carry; that one is unaffected, which
  is why the rule only fires in files that call GetProductInfoAsync.)
- 2027-01-15: `PlayerOwnsBundleAsync` server enforcement. Client-side
  reliance stops working, so the kit must not call it at all.
- 2027-01-14: non-sequential Game IDs. Any arithmetic or formatting
  assumption about `game.GameId` (ordering, smallness) is unsafe; every
  use needs an explicit review marker.

A line carrying a `-- deadline-ok` comment is treated as reviewed and
skipped. Exit 1 if any finding remains. Stdlib only, like the bridge.
"""

import argparse
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_ROOTS = (REPO / "roblox-kit", REPO / "roblox-bridge" / "ArenaBridge.lua")

PRODUCT_ID_RE = re.compile(r"\.ProductId\b")
OWNS_BUNDLE_RE = re.compile(r"PlayerOwnsBundleAsync")
GAME_ID_RE = re.compile(r"\.GameId\b")
GET_PRODUCT_INFO = "GetProductInfoAsync"
SUPPRESS = "deadline-ok"


def scan_text(text: str, display: str) -> list:
    """Return findings for one file's text as 'path:line: rule: message'."""
    findings = []
    # Mentions in comments do not count: ReceiptService's deadline note names
    # GetProductInfoAsync precisely to explain why its receipt reads are safe.
    code_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("--")]
    uses_product_info = any(GET_PRODUCT_INFO in ln for ln in code_lines)
    for lineno, line in enumerate(text.splitlines(), 1):
        if SUPPRESS in line:
            continue
        if uses_product_info and PRODUCT_ID_RE.search(line):
            findings.append(
                f"{display}:{lineno}: productid-field: .ProductId read in a file that calls "
                f"{GET_PRODUCT_INFO}; the field stops being populated 2027-01-21, use .Id")
        if OWNS_BUNDLE_RE.search(line):
            findings.append(
                f"{display}:{lineno}: owns-bundle: PlayerOwnsBundleAsync reliance fails when "
                f"server enforcement lands 2027-01-15; keep ownership checks server-side")
        if GAME_ID_RE.search(line):
            findings.append(
                f"{display}:{lineno}: game-id: .GameId reference needs a non-sequential-ID "
                f"review (2027-01-14); add a `-- deadline-ok: <why>` comment once reviewed")
    return findings


def iter_luau_files(roots):
    for root in roots:
        root = Path(root)
        if root.is_file():
            yield root
        elif root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file() and path.suffix in (".lua", ".luau"):
                    yield path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Jan-2027 platform-deadline sweep: GetProductInfoAsync ProductId "
                    "(removed 2027-01-21), PlayerOwnsBundleAsync (server enforcement "
                    "2027-01-15), unreviewed .GameId uses (non-sequential IDs 2027-01-14).")
    parser.add_argument("roots", nargs="*", help="files/dirs to scan (default: roblox-kit + ArenaBridge.lua)")
    args = parser.parse_args(argv)
    roots = [Path(a) for a in args.roots] or list(DEFAULT_ROOTS)
    findings = []
    for path in iter_luau_files(roots):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            findings.append(f"{path}: unreadable ({exc})")
            continue
        try:
            display = str(path.relative_to(REPO))
        except ValueError:
            display = str(path)
        findings.extend(scan_text(text, display))
    for finding in findings:
        print(finding)
    if findings:
        print(f"check_kit_deadlines: {len(findings)} finding(s) against the Jan 2027 deadlines")
        return 1
    print("check_kit_deadlines: clean (no ProductId-field reads, PlayerOwnsBundleAsync, or unreviewed GameId use)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
