# Local commands, identical to the strings CI runs (P4-D6.2). `make ci` is the whole
# gate. Nothing here needs a Studio peer or a network service; `lint` needs ruff, a
# lint-time dependency (tools/check_lint.sh prints the install command and exits 2
# rather than passing silently when it is missing).

PYTHON ?= python3
BRIDGE := roblox-bridge

.DEFAULT_GOAL := help

.PHONY: help test test-fast test-unit launcher-test sandbox-test sandbox web-test external-tools-test prompt-test chat-test mesh-test image-test workflow-test designer-test lint verify docs-check facts luau kit harness browser-guard-test secrets release-zip v7-plan chat-harness deslop compact-test research-test ci

help:	## print these targets
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  %-12s %s\n", $$1, $$2}'

test:	## full regression suite plus sandbox/relay, web, curated browser/YouTube, and prompt tests (what CI runs)
	cd $(BRIDGE) && $(PYTHON) -B test_bridge_mcp.py
	cd $(BRIDGE) && $(PYTHON) -B test_launcher.py
	cd $(BRIDGE) && $(PYTHON) -B test_chat_servers.py
	cd $(BRIDGE) && $(PYTHON) -B test_sandbox_relay.py
	cd $(BRIDGE) && $(PYTHON) -B test_webtools.py
	cd $(BRIDGE) && $(PYTHON) -B test_external_tools.py
	cd $(BRIDGE) && $(PYTHON) -B test_entry_prompts.py
	cd $(BRIDGE) && $(PYTHON) -B test_meshgen.py
	cd $(BRIDGE) && $(PYTHON) -B test_imagemesh.py
	cd $(BRIDGE) && $(PYTHON) -B test_workflow_core.py
	cd $(BRIDGE) && $(PYTHON) -B test_state_backup.py
	cd $(BRIDGE) && $(PYTHON) -B test_compact_mode.py
	cd $(BRIDGE) && $(PYTHON) -B test_research_upgrades.py
	cd $(BRIDGE) && $(PYTHON) -B test_ui_designer.py

test-fast:	## every test, minus the two nested self-test suite runs, ~110 s
	cd $(BRIDGE) && $(PYTHON) -B test_bridge_mcp.py --fast
	cd $(BRIDGE) && $(PYTHON) -B test_launcher.py
	cd $(BRIDGE) && $(PYTHON) -B test_chat_servers.py
	cd $(BRIDGE) && $(PYTHON) -B test_sandbox_relay.py
	cd $(BRIDGE) && $(PYTHON) -B test_webtools.py
	cd $(BRIDGE) && $(PYTHON) -B test_external_tools.py
	cd $(BRIDGE) && $(PYTHON) -B test_entry_prompts.py
	cd $(BRIDGE) && $(PYTHON) -B test_meshgen.py
	cd $(BRIDGE) && $(PYTHON) -B test_imagemesh.py
	cd $(BRIDGE) && $(PYTHON) -B test_workflow_core.py
	cd $(BRIDGE) && $(PYTHON) -B test_state_backup.py
	cd $(BRIDGE) && $(PYTHON) -B test_compact_mode.py
	cd $(BRIDGE) && $(PYTHON) -B test_research_upgrades.py
	cd $(BRIDGE) && $(PYTHON) -B test_ui_designer.py

test-unit:	## offline classes only: no port is bound, 63 tests in ~2 s
	cd $(BRIDGE) && $(PYTHON) -B test_bridge_mcp.py --unit
	cd $(BRIDGE) && $(PYTHON) -B test_ui_designer.py

launcher-test:	## double-click launcher, staged updates, verification, rollback, and smoke tests
	cd $(BRIDGE) && $(PYTHON) -B test_launcher.py

chat-test:	## Discord-style chat servers/channels: seeding, posting, polling, persistence, ~0.2 s
	cd $(BRIDGE) && $(PYTHON) -B test_chat_servers.py

sandbox-test:	## virtual Studio launcher + GitHub relay tests only, ~6 s
	cd $(BRIDGE) && $(PYTHON) -B test_sandbox_relay.py

web-test:	## web tools only: policy, SSRF guards, redirects, downloads, ~2 s
	cd $(BRIDGE) && $(PYTHON) -B test_webtools.py

external-tools-test:	## curated browser/YouTube wrappers and egress safety, ~1 s
	cd $(BRIDGE) && $(PYTHON) -B test_external_tools.py

prompt-test:	## the six entry briefs: rendering, live state, chat contract, ~0.2 s
	cd $(BRIDGE) && $(PYTHON) -B test_entry_prompts.py

mesh-test:	## procedural mesh generation: geometry, OBJ, PNG, Luau, sinks, ~4 s
	cd $(BRIDGE) && $(PYTHON) -B test_meshgen.py

image-test:	## image -> silhouette -> mesh -> skinned rig -> Luau, ~28 s
	cd $(BRIDGE) && $(PYTHON) -B test_imagemesh.py

workflow-test:	## workflow canvas: board model, push/pull/review, brief, HTTP, MCP, ~2 s
	cd $(BRIDGE) && $(PYTHON) -B test_workflow_core.py
	cd $(BRIDGE) && $(PYTHON) -B test_state_backup.py
	cd $(BRIDGE) && $(PYTHON) -B test_compact_mode.py

designer-test:	## UI Designer documents, Luau, rasterization, Studio jobs and timer
	cd $(BRIDGE) && $(PYTHON) -B test_ui_designer.py

compact-test: ## --compact tool-result rendering (text only; structuredContent stays complete)
	cd $(BRIDGE) && $(PYTHON) -B test_compact_mode.py

research-test: ## --defer-tools, property suggestions, tunnel doctor
	cd $(BRIDGE) && $(PYTHON) -B test_research_upgrades.py

deslop: ## UI de-slop gate: no gradient/glow CSS or em-dash/filler copy in shipped UI
	$(PYTHON) -B tools/check_ui_slop.py

sandbox:	## run a virtual Studio sandbox in the foreground (no Roblox install)
	cd $(BRIDGE) && $(PYTHON) -B sandbox_up.py

lint:	## ruff, plus the blind-except ratchet
	bash tools/check_lint.sh

verify:	## kit asset licence manifest
	$(PYTHON) -B tools/verify_licences.py

deadlines:	## Jan 2027 platform-deadline sweep (GetProductInfoAsync ProductId, PlayerOwnsBundleAsync, GameId)
	$(PYTHON) -B tools/check_kit_deadlines.py

docs-check:	## docs/FACTS.md and every doc claim agree with the tree
	$(PYTHON) -B tools/emit_facts.py --check

facts:	## regenerate docs/FACTS.md
	$(PYTHON) -B tools/emit_facts.py

luau:	## undefined-global scan over the bridge and the kit's Luau
	bash $(BRIDGE)/tools/check_globals.sh $(BRIDGE)
	bash $(BRIDGE)/tools/check_globals.sh roblox-kit

kit:	## committed asset manifest matches the tree (writes nothing)
	$(PYTHON) $(BRIDGE)/image_pipeline.py --check

harness:	## dashboard XSS/CSP contract (needs node)
	node $(BRIDGE)/tools/dashboard_harness.js

browser-guard-test:	## compile and exercise the curated Playwright network guard (needs node/npm)
	npx --yes esbuild@0.25.11 $(BRIDGE)/browser_guard.ts --format=esm --outfile=/tmp/browser_guard_check.mjs
	node $(BRIDGE)/test_browser_guard.cjs /tmp/browser_guard_check.mjs

chat-harness:	## Agent Chat UI against a throwaway bridge (needs node, ~10 s)
	bash $(BRIDGE)/tools/chat_smoke.sh

secrets:	## nothing credential-shaped is tracked
	bash tools/check_secrets.sh

release-zip:	## build and SHA-256-verify the curated source distribution archive
	$(PYTHON) -B $(BRIDGE)/tools/build_release.py --verify-after

v7-plan:	## offline V7 release-gate preview (B1–B6 requirements + local B7 Luau 0.748 check)
	$(PYTHON) -B jobs/live_acceptance.py --v7-plan

ci: luau lint verify kit deadlines docs-check harness browser-guard-test chat-harness secrets deslop test	## every gate, in CI order
