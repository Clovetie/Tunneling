#!/usr/bin/env python3
"""UI de-slop gate (see .claude/skills/de-slop-and-visual-clarity/SKILL.md).

Fails when the shipped web UI or the in-Studio plugin dashboard reintroduces
the markers the 2026 overhaul removed:

CSS (dashboard.css, chat.css), comments stripped:
  conic gradients, gradient-clipped text, backdrop blur, the animated aurora /
  grid body backgrounds, entrance/spin keyframes, hero glow rings.

JS / HTML / Lua dashboard copy (comments skipped):
  em-dashes and banned filler words (Furthermore / Moreover / Additionally /
  Delve / Tapestry) in user-facing strings. Two teaching lines in dashboard.js
  mention the banned tokens *as examples* and are allowlisted by substring.

Lua (ArenaBridge.lua, dashboard section only):
  UIGradient washes. The plugin dashboard is flat solid surfaces.

Run by `make deslop` (part of `make ci`). Stdlib only, like the rest of the
tooling in this directory.
"""
import argparse
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BRIDGE = ROOT / "roblox-bridge"
STATIC = BRIDGE / "static"

CSS_TOKENS = [
    "conic-gradient(",
    "background-clip:text",
    "backdrop-filter",
    "@keyframes aura",
    "@keyframes spin",
    "@keyframes fadeUp",
    "@keyframes paneIn",
    "@keyframes chipIn",
    "@keyframes slideDown",
    "body::before",
    "body::after",
    "hero-glow",
]

FILLER = ["Furthermore", "Moreover", "Additionally", "Delve", "Tapestry"]
ALLOW_SUBSTRINGS = [
    # dashboard.js prompt text that teaches the de-slop rule by example.
    "Furthermore — delve into this seamless quest!",
    "Never use AI-slop artifacts such as em-dashes",
]


def css_findings(path):
    # Strip comments but keep their newlines, so reported lines match the file.
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"),
                  path.read_text(encoding="utf-8"), flags=re.S)
    lines = text.splitlines()
    out = []
    for token in CSS_TOKENS:
        for i, line in enumerate(lines, 1):
            if token in line:
                out.append(f"{path.name}:{i}: CSS slop token {token!r}: {line.strip()[:90]}")
    return out


def js_findings(path):
    """Line-based scan. Block-comment state only opens on a line whose first
    non-space characters are `/*`, matching this codebase's formatting: a `/*`
    inside a string literal mid-line never flips the state."""
    out = []
    in_block = False
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.lstrip()
        if in_block:
            if "*/" in line:
                in_block = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block = True
            continue
        if stripped.startswith("//") or stripped.startswith("*"):
            continue
        if any(a in line for a in ALLOW_SUBSTRINGS):
            continue
        if "—" in line:
            out.append(f"{path.name}:{i}: em-dash in UI string: {line.strip()[:100]}")
        for word in FILLER:
            if re.search(rf"\b{word}\b", line):
                out.append(f"{path.name}:{i}: banned filler {word!r}: {line.strip()[:100]}")
    return out


def html_findings(path):
    text = re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        if "de_slop_audit" in line or any(a in line for a in ALLOW_SUBSTRINGS):
            continue  # demo fixture button: banned tokens are the payload on purpose
        if "—" in line:
            out.append(f"{path.name}:{i}: em-dash in markup copy: {line.strip()[:100]}")
        for word in FILLER:
            if re.search(rf"\b{word}\b", line):
                out.append(f"{path.name}:{i}: banned filler {word!r}: {line.strip()[:100]}")
    return out


#: Inline `style=` budget for the console markup (research tranche 3).
#: Inline styles bypass the token system and the forced-colors/coarse-pointer
#: packs, so new layout belongs in dashboard.css. The budget is the count when
#: the gate landed; lowering it is welcome, raising it needs a reason here.
INLINE_STYLE_BUDGET = {"index.html": 189, "chat.html": 0}


def inline_style_findings():
    out = []
    for name, budget in INLINE_STYLE_BUDGET.items():
        text = re.sub(r"<!--.*?-->", "", (STATIC / name).read_text(encoding="utf-8"), flags=re.S)
        count = text.count('style="')
        if count > budget:
            out.append(
                f"{name}: {count} inline style= attributes exceed the budget of {budget} "
                "(move new layout into dashboard.css; see INLINE_STYLE_BUDGET)"
            )
    return out


def lua_findings(path):
    out = []
    in_dashboard = False
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if "In-Studio DockWidgetPluginGui Dashboard" in line:
            in_dashboard = True
            continue
        if not in_dashboard:
            continue
        stripped = line.lstrip()
        if stripped.startswith("--"):
            continue
        if "UIGradient" in line:
            out.append(f"{path.name}:{i}: gradient wash in plugin dashboard: {line.strip()[:100]}")
        if "—" in line:
            out.append(f"{path.name}:{i}: em-dash in plugin dashboard copy: {line.strip()[:100]}")
        for word in FILLER:
            if re.search(rf"\b{word}\b", line):
                out.append(f"{path.name}:{i}: banned filler {word!r}: {line.strip()[:100]}")
    return out


def main():
    argparse.ArgumentParser(
        description="UI de-slop gate: fail on gradient/glow CSS tokens and "
                    "em-dash or filler copy in the shipped web UI and plugin dashboard."
    ).parse_args()
    findings = []
    for name in ("dashboard.css", "chat.css"):
        findings += css_findings(STATIC / name)
    for name in ("dashboard.js", "chat.js", "workflow_canvas.js", "facility.js"):
        findings += js_findings(STATIC / name)
    for name in ("index.html", "chat.html"):
        findings += html_findings(STATIC / name)
    findings += lua_findings(BRIDGE / "ArenaBridge.lua")
    findings += inline_style_findings()
    if findings:
        print("UI slop gate FAILED (%d):" % len(findings))
        for f in findings:
            print("  " + f)
        return 1
    print("ui-slop: clean (no gradient/glow CSS, no em-dash or filler copy in shipped UI)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
