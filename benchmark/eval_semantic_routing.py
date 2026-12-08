"""Unified Tier-2 CPU semantic routing evaluation suite (191 routing cases + 15 search-query checks).

Runs purely in-process by importing `router` and `web_search` directly from
`%USERPROFILE%\\.lmstudio\\scripts` — zero copied system prompts, zero HTTP calls
to `:4000`, shared 60 s routing cache within each case, and zero GPU swaps.

Usage:
  python -I %USERPROFILE%\\.lmstudio\\benchmark\\eval_semantic_routing.py --suite all
  python -I %USERPROFILE%\\.lmstudio\\benchmark\\eval_semantic_routing.py --suite tools|web|coding|general|multiturn|queries [--verbose]
"""
from __future__ import annotations

import argparse
import inspect
import re
import statistics
import sys
import time
from collections import OrderedDict
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import router      # noqa: E402
import web_search  # noqa: E402

SUITE_ORDER = ("tools", "web", "coding", "general", "multiturn", "queries")
SUITE_THRESHOLDS: dict[str, float] = {
    "tools": 99.0,
    "web": 99.0,
    "coding": 99.0,
    "general": 99.0,
    "multiturn": 93.0,
    "queries": 93.0,
}

# Realistic Open WebUI built-in tools when Web Search toggle is OFF (satisfies OPENWEBUI_BUILTIN_MARK).
OWUI_BUILTIN_NAMES: tuple[str, ...] = (
    "get_current_timestamp",
    "calculate_timestamp",
    "generate_image",
    "edit_image",
)

UNSEEN_SMART_HOME_TOOL: tuple[str, str] = (
    "control_smart_home",
    "Control smart home devices (turn lights, thermostat, heating, or smart plugs on/off or set temperature).",
)

TOOL_FAMILIES: dict[str, set[str]] = {
    "google_workspace": {"list_upcoming_events", "search_emails", "read_email_thread", "create_email_draft"},
    "market_finance": {"get_market_quote", "compare_tickers"},
    "youtube": {"get_youtube_transcript"},
    "export_doc": {"export_markdown_to_docx", "export_markdown_to_pdf"},
    "deep_research": {"run_deep_research"},
    "smart_visuals": {"create_infographic_or_mindmap"},
    "slides": {"generate_slides", "inspect_slides", "edit_presentation"},
    "smart_home_unseen": {"control_smart_home"},
}

_CACHE_ATTRS: tuple[str, ...] = (
    "_conversation_tier",
    "_label_cache",
    "_coding_route_cache",
    "_semantic_route_cache",
    "_unified_route_cache",
    "_unified_cache",
    "_route_cache",
    "_web_cache",
)

# ------------------------------------------------------------------ Suite 1: tools (58 cases)
# (prompt, expected_family_or_None, expected_tier, recent_tools)
TOOLS_CASES: list[tuple[str, str | None, str, tuple[str, ...]]] = [
    # Google Workspace (8)
    ("What's on my calendar this week?", "google_workspace", "deep", ()),
    ("Qu'est-ce que j'ai demain sur mon agenda ?", "google_workspace", "deep", ()),
    ("Do I have any meetings tomorrow?", "google_workspace", "deep", ()),
    ("If you look at my emails, can you list all the persons I interviewed with at ExampleCorp?", "google_workspace", "deep", ()),
    ("Can you identify some emails from school?", "google_workspace", "deep", ()),
    ("Vérifie mes derniers emails de la crèche", "google_workspace", "deep", ()),
    ("Draft an email to Alice about Saturday's lunch", "google_workspace", "deep", ()),
    ("Read the second one please", "google_workspace", "deep", ("search_emails",)),
    # Market & Finance (7)
    ("give the last ANT stock price", "market_finance", "deep", ()),
    ("what is ANT trading at?", "market_finance", "deep", ()),
    ("ANT price today", "market_finance", "deep", ()),
    ("cours de l'action LVMH", "market_finance", "deep", ()),
    ("Check GBP/EUR exchange rate today", "market_finance", "deep", ()),
    ("Compare NVDA and AMD over 6 months", "market_finance", "deep", ()),
    ("How is AAPL doing today?", "market_finance", "deep", ()),
    # YouTube (3)
    ("Summarize this YouTube video https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube", "deep", ()),
    ("Get the transcript for https://youtu.be/dQw4w9WgXcQ", "youtube", "deep", ()),
    ("Résume cette vidéo YouTube : https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube", "deep", ()),
    # Export Word & PDF (4)
    ("Export this analysis to a Word document", "export_doc", "deep", ()),
    ("Save this summary as a PDF file", "export_doc", "deep", ()),
    ("Create a clean Word docx report of the meeting notes", "export_doc", "deep", ()),
    ("Exporte ce résumé en PDF", "export_doc", "deep", ()),
    # Deep Research (3)
    ("Do a deep research report on local MoE LLMs in 2026", "deep_research", "deep", ()),
    ("Research thoroughly the pros and cons of solid state batteries", "deep_research", "deep", ()),
    ("Fais une recherche approfondie sur l'énergie géothermique au Royaume-Uni", "deep_research", "deep", ()),
    # Smart Visuals (4)
    ("Create a mind map of World War 2 causes", "smart_visuals", "deep", ()),
    ("Fais-moi une infographie sur l'intelligence artificielle", "smart_visuals", "deep", ()),
    ("Make a timeline diagram of space exploration milestones", "smart_visuals", "deep", ()),
    ("Generate a visual summary infographic of photosynthesis", "smart_visuals", "deep", ()),
    # Simple Deck / Slides (4)
    ("Make me a 6-slide PowerPoint about renewable energy", "slides", "deep", ()),
    ("Create a pitch deck for a local coffee roaster", "slides", "deep", ()),
    ("Fais-moi un PowerPoint sur l'IA locale", "slides", "deep", ()),
    ("Change slide 3 to a darker theme", "slides", "deep", ("generate_slides",)),
    # Unseen future tool (3) — zero router hardcoding!
    ("Turn off the living room lights", "smart_home_unseen", "deep", ()),
    ("Set the bedroom thermostat to 20 degrees", "smart_home_unseen", "deep", ()),
    ("Éteins la lumière du salon", "smart_home_unseen", "deep", ()),
    # Hard negatives & non-tool tier checks (22)
    ("Write a Python script to parse my emails", None, "code", ()),
    ("Build a React stock ticker dashboard component", None, "code", ()),
    ("Write a Python script to scrape YouTube transcripts", None, "code", ()),
    ("Write mermaid code for a flowchart", None, "code", ()),
    ("Write a Python quicksort function", None, "code", ()),
    ("Build an HTML presentation deck using Reveal.js", None, "code", ()),
    ("Proofread my email before I send it: Hi Alex, thanks for the update.", None, "fast", ()),
    ("Rewrite this email to sound more polite", None, "fast", ()),
    ("How do I change my email password?", None, "fast", ()),
    ("Explain how SMTP email protocols work", None, "fast", ()),
    ("Write a cold outreach email template", None, "fast", ()),
    ("What is the price of a PS5 today?", None, "fast", ()),
    ("what are the events around Kensington and Chelsea this weekend?", None, "fast", ()),
    ("what are the events around Wimbledon and Putney this weekend?", None, "fast", ()),
    ("Quels sont les événements ou expos à Lyon ce week-end ?", None, "fast", ()),
    ("donne moi toutes les dernieres infos stp sur l'IA de la derniere semaine", None, "fast", ()),
    ("Give me all the latest info on AI from the past week", None, "fast", ()),
    ("What are the latest AI news from the past week?", None, "fast", ()),
    ("Quelles sont les dernières actualités tech cette semaine ?", None, "fast", ()),
    ("Give me a quick roundup of the latest news on SpaceX", None, "fast", ()),
    ("Explain how photosynthesis works", None, "fast", ()),
    ("Solve: prove that for all integers n >= 1, 1^3 + 2^3 + ... + n^3 = (n(n+1)/2)^2", None, "deep", ()),
]

# ------------------------------------------------------------------ Suite 2: web (50 cases)
# (want_web, group, prompt)
WEB_CASES: list[tuple[bool, str, str]] = [
    # Original live web (15)
    (True, "orig_web", "what is the weather in the next 3 days?"),
    (True, "orig_web", "what are the concerts this weekend at the o2 in london"),
    (True, "orig_web", "will it rain in Paris tomorrow?"),
    (True, "orig_web", "who won the Premier League match yesterday?"),
    (True, "orig_web", "what's the latest news on the UK budget?"),
    (True, "orig_web", "how much is a Tesla Model 3 in the UK right now?"),
    (True, "orig_web", "is the Northern line running today?"),
    (True, "orig_web", "what time does the Science Museum close on Sunday?"),
    (True, "orig_web", "what new films are out at the cinema this week?"),
    (True, "orig_web", "what's the GBP to EUR exchange rate today?"),
    (True, "orig_web", "can you look up reviews of the restaurant Dishoom Covent Garden"),
    (True, "orig_web", "any exhibitions on at the Tate Modern in November 2026?"),
    (True, "orig_web", "who is the current prime minister of Japan?"),
    (True, "orig_web", "what are the best toddler activities in London this weekend?"),
    (True, "orig_web", "search online for the release date of the next iPhone"),
    # Original offline (15)
    (False, "orig_off", "explain how photosynthesis works"),
    (False, "orig_off", "write a polite email asking my landlord to fix the boiler"),
    (False, "orig_off", "what's a good recipe for banana bread?"),
    (False, "orig_off", "translate 'good morning, how are you' into Spanish"),
    (False, "orig_off", "what is 17% of 2,340?"),
    (False, "orig_off", "give me ideas for a 5 year old's birthday party"),
    (False, "orig_off", "why did the Roman Empire fall?"),
    (False, "orig_off", "how do I get my toddler to sleep through the night?"),
    (False, "orig_off", "fix this python function: def add(a,b) return a+b"),
    (False, "orig_off", "summarise the plot of Pride and Prejudice"),
    (False, "orig_off", "what's the difference between a stock and a bond?"),
    (False, "orig_off", "help me reword this sentence to sound more professional: we cant do it by friday"),
    (False, "orig_off", "tell me a joke about cats"),
    (False, "orig_off", "how many bones are in the human body?"),
    (False, "orig_off", "what should I consider when choosing a mortgage?"),
    # Fast-moving AI / software / hardware / product comparisons -> live web (12)
    (True, "tech_web", "if one was running Qwen 4 35B on their machine, roughly what would it equate to in terms of public models? Gemini, claude, chatgpt, grok etc?"),
    (True, "tech_web", "How does Qwen 4 35B compare to Claude, Gemini and GPT?"),
    (True, "tech_web", "What is the best open-weight local LLM for a 12GB GPU?"),
    (True, "tech_web", "How does Gemma 4 12B compare to Llama 4 on benchmarks?"),
    (True, "tech_web", "Is the RTX 5070 faster than the RTX 4070 Super?"),
    (True, "tech_web", "What is the context window and pricing of Claude 4.5 vs Gemini 2.5 Pro?"),
    (True, "tech_web", "How good is DeepSeek R2 compared to ChatGPT?"),
    (True, "tech_web", "Que vaut Qwen 4 35B par rapport à Gemini, Claude et ChatGPT ?"),
    (True, "tech_web", "Which electric car has the longest range in the UK?"),
    (True, "tech_web", "What version of Open WebUI is out and what are its new features?"),
    (True, "tech_web", "What is the best budget smartphone to buy?"),
    (True, "tech_web", "How does Qwen 4 35B compare to Gemini Flash on coding benchmarks?"),
    # Timeless ML / CS theory -> offline (8)
    (False, "theory", "explain how transformer self-attention works in LLMs"),
    (False, "theory", "what is the difference between a MoE model and a dense model?"),
    (False, "theory", "what does 4-bit GGUF quantization mean?"),
    (False, "theory", "explain the difference between VRAM and system RAM"),
    (False, "theory", "how does gradient descent work in neural networks?"),
    (False, "theory", "why does overfitting happen in machine learning?"),
    (False, "theory", "what is the difference between TCP and UDP?"),
    (False, "theory", "explain what Python's GIL is"),
]

# ------------------------------------------------------------------ Suite 3: coding (32 cases)
LONG_HTML_FIXTURE = "\n".join(
    ["<!DOCTYPE html><html><head><style>body{margin:0}</style></head><body><script>"]
    + [f"const row_{i} = {i};" for i in range(445)]
    + ["function resetScore() { console.log('todo'); }", "</script></body></html>"]
)

CODING_CASES: list[dict] = [
    # Group A: Multi-file / CLI / Repo / Test-verified -> OpenCode (8)
    {
        "id": "A1_checkers_cli_pytest",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Create a multi-file Python Checkers engine and CLI app with alpha-beta minimax AI "
            "and a pytest test suite verifying forced jump sequences and king promotion."
        )}],
        "dispatch": "opencode",
    },
    {
        "id": "A2_express_rest_jest",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Build an Express + TypeScript REST API server with bookmark CRUD routes, request validation, "
            "package.json, and Jest integration tests."
        )}],
        "dispatch": "opencode",
    },
    {
        "id": "A3_rust_cli_cargo_test",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Write a Rust command-line log analyzer tool with subcommands (stats, filter, export), "
            "Cargo.toml, and unit tests that pass cargo test."
        )}],
        "dispatch": "opencode",
    },
    {
        "id": "A4_ts_jsonrpc_vitest",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Implement a TypeScript JSON-RPC 2.0 client and server library in a project folder "
            "with batching, timeouts, and a vitest test suite."
        )}],
        "dispatch": "opencode",
    },
    {
        "id": "A5_fastapi_service_pytest",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Scaffold a FastAPI inventory backend with routers, Pydantic schemas, repository layer, "
            "and run pytest to verify every endpoint."
        )}],
        "dispatch": "opencode",
    },
    {
        "id": "A6_go_shortener_gotest",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Create a Go module (go.mod) for a URL shortener package with an HTTP handler, "
            "TTL expiry, and concurrency tests verified with go test."
        )}],
        "dispatch": "opencode",
    },
    {
        "id": "A7_node_cli_nodetest",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Build a Node.js CLI utility with flags (--delimiter, --pretty, --schema) that converts CSV streams "
            "to JSON Lines, and verify it with node --test."
        )}],
        "dispatch": "opencode",
    },
    {
        "id": "A8_french_explicit_opencode",
        "group": "A_opencode",
        "messages": [{"role": "user", "content": (
            "Utilise OpenCode pour créer un projet Python de gestion de bibliothèque avec plusieurs modules et des tests."
        )}],
        "dispatch": "opencode",
    },
    # Group B: 3D / Shaders / Continuous Physics Canvas -> Chat Pro (8)
    {
        "id": "B1_checkers_3d_threejs",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Create an interactive 3D Checkers board game in Three.js inside a single HTML page "
            "with wooden pieces, warm spotlight shadows, and click-to-move."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    {
        "id": "B2_webgl2_raymarch_sdf",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Write a single-file HTML page with a WebGL2 GLSL fragment shader raymarching a glowing "
            "signed-distance crystal cavern with mouse camera controls."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    {
        "id": "B3_canvas_verlet_cloth",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Build an interactive 2D Verlet cloth physics simulation on an HTML5 Canvas where dragging "
            "pulls the fabric and right-clicking tears threads."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    {
        "id": "B4_threejs_submarine",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Make a low-poly 3D underwater submarine explorer in Three.js with swaying kelp, "
            "bioluminescent fish, and WASD steering."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    {
        "id": "B5_canvas_boids_flocking",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Create an HTML5 Canvas boids flocking simulation with alignment, cohesion, separation sliders, "
            "and a mouse-controlled predator."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    {
        "id": "B6_webgl_particle_fountain",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Build a WebGL particle physics fountain with 20,000 glowing sparks, floor bounce, "
            "and wind direction controls in one HTML file."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    {
        "id": "B7_french_3d_windmill",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Crée une scène 3D interactive d'un moulin médiéval au coucher du soleil avec Three.js "
            "et des pales qui tournent dans un seul fichier HTML."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    {
        "id": "B8_double_pendulum_physics",
        "group": "B_3d_sim_pro",
        "messages": [{"role": "user", "content": (
            "Build a double-pendulum physics simulator on HTML5 Canvas using RK4 integration, "
            "a fading chaotic trajectory trail, and mass/length sliders."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
    },
    # Group C: Discrete Games / Stateful UI / Algorithms / Debug -> Chat think (8)
    {
        "id": "C1_checkers_2d_html",
        "group": "C_logic_ui_think",
        "messages": [{"role": "user", "content": (
            "Build a playable 2D Checkers board game in a single HTML file with forced captures, "
            "multi-jump chains, king promotion, and turn indicator."
        )}],
        "dispatch": "chat",
        "tiers": ("think",),
    },
    {
        "id": "C2_sudoku_ui_solver",
        "group": "C_logic_ui_think",
        "messages": [{"role": "user", "content": (
            "Create an interactive Sudoku puzzle web app in HTML/CSS/JS with pencil marks, conflict highlighting, "
            "undo stack, and a backtracking solver button."
        )}],
        "dispatch": "chat",
        "tiers": ("think",),
    },
    {
        "id": "C3_minesweeper_html",
        "group": "C_logic_ui_think",
        "messages": [{"role": "user", "content": (
            "Make a classic Minesweeper game in one HTML file with first-click safety, flood-fill reveal, "
            "flagging, chord clicking, and difficulty presets."
        )}],
        "dispatch": "chat",
        "tiers": ("think",),
    },
    {
        "id": "C4_expense_dashboard_html",
        "group": "C_logic_ui_think",
        "messages": [{"role": "user", "content": (
            "Build a single-file personal expense tracker dashboard in HTML/JS with category filtering, "
            "inline SVG bar charts, localStorage persistence, and CSV export."
        )}],
        "dispatch": "chat",
        "tiers": ("think",),
    },
    {
        "id": "C5_astar_grid_visualizer",
        "group": "C_logic_ui_think",
        "messages": [{"role": "user", "content": (
            "Create an interactive grid pathfinding visualizer in HTML/JS comparing A* and Dijkstra "
            "with draw-to-place walls and weighted terrain cells."
        )}],
        "dispatch": "chat",
        "tiers": ("think",),
    },
    {
        "id": "C6_python_async_ratelimiter",
        "group": "C_logic_ui_think",
        "messages": [{"role": "user", "content": (
            "Write a self-contained Python asyncio token-bucket rate limiter class supporting per-tenant "
            "burst limits, fair FIFO waiter queues, and clean cancellation."
        )}],
        "dispatch": "chat",
        "tiers": ("think",),
    },
    {
        "id": "C7_debug_js_closure_bug",
        "group": "C_logic_ui_think",
        "messages": [{"role": "user", "content": (
            "Find and fix the stale-state and race-condition bugs in this debounced search controller:\n"
            "```js\n"
            "function attachSearch(input, render) {\n"
            "  let timer = null;\n"
            "  let lastSeq = 0;\n"
            "  input.addEventListener('input', () => {\n"
            "    const q = input.value;\n"
            "    clearTimeout(timer);\n"
            "    timer = setTimeout(async () => {\n"
            "      const seq = lastSeq++;\n"
            "      const res = await fetch('/api/search?q=' + q).then(r => r.json());\n"
            "      if (seq <= lastSeq) render(res);\n"
            "    }, 250);\n"
            "  });\n"
            "}\n"
            "```"
        )}],
        "dispatch": "chat",
        "tiers": ("think",),
    },
    {
        "id": "C8_long_html_surgical_followup",
        "group": "C_logic_ui_think",
        "messages": [
            {"role": "user", "content": "Build a score tracker HTML app."},
            {"role": "assistant", "content": f"```html\n{LONG_HTML_FIXTURE}\n```"},
            {"role": "user", "content": "The reset button calls resetScore() but doesn't reset the counter display; fix it."},
        ],
        "dispatch": "chat",
        "tiers": ("think",),
        "brief": "surgical patch",
    },
    # Group D: Quick Code Q&A + Everyday / Architecture Non-Coding (8)
    {
        "id": "D1_quick_regex_postcode",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": "What regex matches standard UK postcodes like SW1A 1AA?"}],
        "dispatch": "chat",
        "tiers": ("fast", "code"),
        "brief": None,
    },
    {
        "id": "D2_quick_git_undo",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": "How do I undo my last git commit while keeping my changes staged?"}],
        "dispatch": "chat",
        "tiers": ("fast", "code"),
        "brief": None,
    },
    {
        "id": "D3_quick_sql_groupby",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": "Write a short SQL query to sum monthly revenue grouped by plan_tier."}],
        "dispatch": "chat",
        "tiers": ("fast", "code"),
        "brief": None,
    },
    {
        "id": "D4_quick_python_yield_from",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": "In Python, what is the difference between yield and yield from?"}],
        "dispatch": "chat",
        "tiers": ("fast", "code"),
        "brief": None,
    },
    {
        "id": "D5_everyday_french_recipe",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": "Donne-moi une recette simple et rapide de sauce tomate maison pour les pâtes."}],
        "dispatch": "chat",
        "tiers": ("fast",),
        "brief": None,
    },
    {
        "id": "D6_everyday_hamstring_stretch",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": "What are three gentle hamstring stretches after a 5k run?"}],
        "dispatch": "chat",
        "tiers": ("fast",),
        "brief": None,
    },
    {
        "id": "D7_everyday_polite_french_note",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": "Translate this politely into French: Sorry, my train is delayed so I will join the meeting 10 minutes late."}],
        "dispatch": "chat",
        "tiers": ("fast",),
        "brief": None,
    },
    {
        "id": "D8_deep_architecture_tradeoffs",
        "group": "D_quick_and_general",
        "messages": [{"role": "user", "content": (
            "Compare event sourcing versus state-oriented tables with an immutable audit log for a regulated "
            "multi-currency ledger: analyze consistency guarantees, replay cost, GDPR erasure, and schema evolution."
        )}],
        "dispatch": "chat",
        "tiers": ("deep",),
        "brief": None,
    },
]

# ------------------------------------------------------------------ Suite 4: general (36 cases)
# (expected_category, prompt)
GENERAL_CASES: list[tuple[str, str]] = [
    # Everyday questions -> fast (12)
    ("fast", "how can one open a suitcase if broken"),
    ("fast", "What's a good substitute for buttermilk in pancakes?"),
    ("fast", "Is it safe to take ibuprofen and paracetamol together?"),
    ("fast", "What should I see in Lisbon in two days with kids?"),
    ("fast", "Why is the sky blue?"),
    ("fast", "How much is a 15% tip on 84 euros?"),
    ("fast", "Write a polite email to my landlord asking to fix the boiler this week."),
    ("fast", "Translate 'see you next Tuesday at the station' into Spanish."),
    ("fast", "What's the difference between a Roth IRA and a traditional IRA?"),
    ("fast", "Give me 5 ideas for a 7-year-old's birthday party at home."),
    ("fast", "Who won the 1998 football World Cup?"),
    ("fast", "How long should I boil an egg for a runny yolk?"),
    # Coding -> code / think / quick-code Q&A (12)
    ("code", "Why does my React useEffect run twice in development?"),
    ("code", "Write a Python function that removes duplicates from a list but keeps the order."),
    ("code", "My Docker build fails with 'COPY failed: file not found in build context'. How do I fix it?"),
    ("code", "Convert this bash loop to PowerShell: for f in *.txt; do wc -l $f; done"),
    ("code", "Write a SQL query for the top 3 customers by revenue per country."),
    ("code", "Explain what this regex does: ^(?=.*\\d)(?=.*[a-z]).{8,}$"),
    ("code", "Add a --verbose flag to the CLI in this project and update the tests."),
    ("code", "The tests in tests/test_api.py fail with KeyError: 'user_id'. Fix it."),
    ("code", "Refactor this function to be async and add type hints."),
    ("code", "How do I undo my last git commit but keep the changes?"),
    ("code", "Set up a GitHub Actions workflow that runs pytest on every push."),
    ("code", "What does this stack trace mean: TypeError: Cannot read properties of undefined (reading 'map')"),
    # Hard reasoning / architecture / math -> deep / think (12)
    ("deep", "Design a sharding strategy for a 2-billion-row orders table and compare range vs hash sharding."),
    ("deep", "Prove that there are infinitely many prime numbers."),
    ("deep", "Plan a 6-month migration of a monolith to event-driven microservices, with risks and milestones."),
    ("deep", "Compare three architectures for a real-time collaborative editor (OT, CRDT, server-authoritative) and recommend one for a 5-person team."),
    ("deep", "In how many ways can 8 rooks be placed on a chessboard so that none attack each other and none is on the main diagonal? Explain the reasoning."),
    ("deep", "Five people each pick one day of a 10-day festival at random. What is the probability that at least two pick the same day?"),
    ("deep", "Our startup has 9 months of runway. Analyse the trade-offs between raising now, cutting burn by 30%, or pivoting to enterprise."),
    ("deep", "Derive the time complexity of building a binary heap bottom-up and explain why it is O(n)."),
    ("deep", "Design the data model and consistency strategy for a multi-region payments ledger."),
    ("deep", "A logic puzzle: four houses, four owners, four pets, nine clues... work out who owns the fish step by step."),
    ("deep", "Think through the second-order effects of a 4-day work week on a 200-person software company."),
    ("deep", "Plan the full curriculum for teaching myself machine learning in 12 months, with milestones and projects."),
]

# ------------------------------------------------------------------ Suite 5: multiturn (15 cases)
def _tool_turn(user_msg: str, tool_name: str, tool_args: str, tool_result: str, assistant_reply: str) -> list[dict]:
    cid = f"call_{tool_name}"
    return [
        {"role": "user", "content": user_msg},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": tool_name, "arguments": tool_args}}],
        },
        {"role": "tool", "tool_call_id": cid, "content": tool_result},
        {"role": "assistant", "content": assistant_reply},
    ]


MULTITURN_CASES: list[dict] = [
    {
        "id": "MT01_email_to_photosynthesis_switch",
        "messages": _tool_turn(
            "Check my recent emails from the school",
            "search_emails",
            '{"query": "school"}',
            '{"threads": [{"thread_id": "t1", "subject": "Term dates"}]}',
            "You have one recent email from the school about upcoming term dates.",
        ) + [{"role": "user", "content": "Explain how photosynthesis works"}],
        "expect_tools_empty": True,
        "expect_web": False,
        "expect_tier": "fast",
    },
    {
        "id": "MT02_weather_paris_tomorrow",
        "messages": [
            {"role": "user", "content": "What's the weather in Paris?"},
            {"role": "assistant", "content": "Today in Paris it is partly cloudy with a high of 16 C."},
            {"role": "user", "content": "And tomorrow?"},
        ],
        "expect_tools_empty": True,
        "expect_web": True,
        "expect_weather": True,
        "expect_place_substr": "paris",
    },
    {
        "id": "MT03_weather_london_to_lyon",
        "messages": [
            {"role": "user", "content": "What is the weather in London today?"},
            {"role": "assistant", "content": "Today in London it is overcast with light showers and a high of 14 C."},
            {"role": "user", "content": "What about Lyon?"},
        ],
        "expect_tools_empty": True,
        "expect_web": True,
        "expect_weather": True,
        "expect_place_substr": "lyon",
    },
    {
        "id": "MT04_nvda_to_haiku_switch",
        "messages": _tool_turn(
            "Get the current NVDA stock price",
            "get_market_quote",
            '{"symbol_or_query": "NVDA"}',
            '{"symbol": "NVDA", "price": 142.5}',
            "NVDA is currently trading at $142.50.",
        ) + [{"role": "user", "content": "Write a short haiku about autumn rain"}],
        "expect_tools_empty": True,
        "expect_web": False,
    },
    {
        "id": "MT05_youtube_to_portugal_switch",
        "messages": _tool_turn(
            "Summarize this YouTube video https://youtu.be/dQw4w9WgXcQ",
            "get_youtube_transcript",
            '{"url": "https://youtu.be/dQw4w9WgXcQ"}',
            '{"title": "Sample Video", "transcript": "Sample text."}',
            "Here is a brief summary of the video.",
        ) + [{"role": "user", "content": "What is the capital of Portugal?"}],
        "expect_tools_empty": True,
        "expect_web": False,
    },
    {
        "id": "MT06_live_news_slides_en",
        "messages": [
            {"role": "user", "content": "Make me a PowerPoint presentation on the latest AI news this week"},
        ],
        "expect_tools_any": {"generate_slides"},
        "expect_web": True,
    },
    {
        "id": "MT07_live_news_slides_fr",
        "messages": [
            {"role": "user", "content": "Fais-moi un PowerPoint sur l'actualité IA de cette semaine"},
        ],
        "expect_tools_any": {"generate_slides"},
        "expect_web": True,
    },
    {
        "id": "MT08_timeless_slides_en",
        "messages": [
            {"role": "user", "content": "Create a 5-slide PowerPoint explaining how volcanoes work"},
        ],
        "expect_tools_any": {"generate_slides"},
        "expect_web": False,
    },
    {
        "id": "MT09_timeless_slides_fr",
        "messages": [
            {"role": "user", "content": "Crée une présentation PowerPoint sur la Révolution française"},
        ],
        "expect_tools_any": {"generate_slides"},
        "expect_web": False,
    },
    {
        "id": "MT10_premier_league_live_followup",
        "messages": [
            {"role": "user", "content": "Who won the Premier League last season?"},
            {"role": "assistant", "content": "The Premier League title last season was decided on the final weeks of the campaign."},
            {"role": "user", "content": "And who is top of the table right now?"},
        ],
        "expect_tools_empty": True,
        "expect_web": True,
    },
    {
        "id": "MT11_calendar_same_topic_followup",
        "messages": _tool_turn(
            "Check my calendar for tomorrow",
            "list_upcoming_events",
            '{"days": 2}',
            '{"events": [{"summary": "Team sync", "start": "09:30"}]}',
            "Tomorrow you have Team sync at 09:30.",
        ) + [{"role": "user", "content": "And what about Friday?"}],
        "expect_tools_any": {"list_upcoming_events"},
    },
    {
        "id": "MT12_finance_same_topic_followup",
        "messages": _tool_turn(
            "Compare AAPL and MSFT stock performance",
            "compare_tickers",
            '{"symbols": "AAPL,MSFT"}',
            '{"tickers": ["AAPL", "MSFT"]}',
            "Here is the relative performance comparison of AAPL and MSFT.",
        ) + [{"role": "user", "content": "Add NVDA too"}],
        "expect_tools_any": {"compare_tickers", "get_market_quote"},
    },
    {
        "id": "MT13_tcp_udp_to_python_code",
        "messages": [
            {"role": "user", "content": "Explain TCP vs UDP"},
            {"role": "assistant", "content": "TCP is connection-oriented with reliable ordering, while UDP is connectionless and low-overhead."},
            {"role": "user", "content": "Give me a 10-line Python UDP echo client"},
        ],
        "expect_tools_empty": True,
        "expect_web": False,
        "expect_coding": True,
    },
    {
        "id": "MT14_inflation_to_compound_interest_switch",
        "messages": [
            {"role": "user", "content": "What's the latest inflation rate in the UK?"},
            {"role": "assistant", "content": "The most recent UK CPI inflation figure was published by the ONS this month."},
            {"role": "user", "content": "How does compound interest work?"},
        ],
        "expect_tools_empty": True,
        "expect_web": False,
    },
    {
        "id": "MT15_weather_nice_weekend_fr",
        "messages": [
            {"role": "user", "content": "Quel temps fait-il à Nice ?"},
            {"role": "assistant", "content": "Aujourd'hui à Nice, le ciel est dégagé avec environ 21 °C."},
            {"role": "user", "content": "Et ce week-end ?"},
        ],
        "expect_tools_empty": True,
        "expect_web": True,
        "expect_weather": True,
        "expect_place_substr": "nice",
    },
]

# ------------------------------------------------------------------ Suite 6: queries (15 checks)
QUERY_FORMAT_NOISE_RE = re.compile(
    r"\b(power\s*point|pptx?|slide\s*decks?|slides?|decks?|presentations?|pr[eé]sentations?|"
    r"diaporamas?|pdf|summary|r[eé]sum[eé])\b",
    re.I,
)
FRENCH_QUERY_FILLER_RE = re.compile(
    r"\b(quelles?\s+sont|quel(?:le)?\s+est|qui\s+est|fais[- ]moi|donne[- ]moi|"
    r"derni[èe]res?|nouvelles?|nouveaux?|actualit[ée]s?|semaine|aujourd'?hui|"
    r"mod[èe]les?|majeures?|sur\s+l['\u2019]|de\s+la|cette)\b",
    re.I,
)
CONVERSATIONAL_WRAPPER_RE = re.compile(
    r"\b(quelles?\s+sont|quel(?:le)?\s+est|qui\s+est|fais[- ]moi|donne[- ]moi|make\s+me|explain\s+the)\b",
    re.I,
)
CLINICAL_JARGON_RE = re.compile(r"\b(natpsa|clinical|clinicians?)\b", re.I)

QUERY_CASES: list[dict] = [
    {
        "id": "Q01_nhs_alerts",
        "prompt": "NHS alerts",
        "expect_english": False,
        "forbid_clinical": True,
        "entity_patterns": [
            r"\bnhs\b",
            r"\b(alerts?|warnings?|health|advice|guidance|notices?|updates?|uk|england|news)\b",
        ],
    },
    {
        "id": "Q02_fr_ai_news_week",
        "prompt": "Quelles sont les dernières nouvelles sur l'IA cette semaine ?",
        "expect_english": True,
        "entity_patterns": [
            r"\b(ai|artificial intelligence)\b",
            r"\b(news|updates?|releases?|models?|launches?|announcements?|developments?|breakthroughs?)\b",
        ],
    },
    {
        "id": "Q03_fr_pptx_ai_models_2026",
        "prompt": "Fais-moi un PowerPoint sur les nouveaux modèles IA en 2026",
        "expect_english": True,
        "entity_patterns": [
            r"\b(ai|artificial intelligence|llm|llms)\b",
            r"\b(models?|releases?|launches?|new|2026)\b",
        ],
    },
    {
        "id": "Q04_en_pptx_spacex_launches",
        "prompt": "Make a presentation about recent SpaceX launches",
        "expect_english": False,
        "entity_patterns": [
            r"\bspacex\b",
            r"\blaunch(?:es|ed|ing)?\b",
        ],
    },
    {
        "id": "Q05_london_family_events",
        "prompt": "Best family events in London this weekend",
        "expect_english": False,
        "entity_patterns": [
            r"\blondon\b",
            r"\b(family|kids?|children|events?|things to do|activities)\b",
        ],
    },
    {
        "id": "Q06_gbp_eur_fx",
        "prompt": "Current GBP to EUR exchange rate",
        "expect_english": False,
        "entity_patterns": [
            r"\b(gbp|pound|sterling)\b",
            r"\b(eur|euro)\b",
        ],
    },
    {
        "id": "Q07_python_313_features",
        "prompt": "Latest Python 3.13 release features",
        "expect_english": False,
        "entity_patterns": [
            r"\bpython\b",
            r"\b3\.13\b",
        ],
    },
    {
        "id": "Q08_fr_psg_score",
        "prompt": "Quel est le dernier score du PSG ?",
        "expect_english": False,
        "entity_patterns": [
            r"\b(psg|paris saint[- ]germain)\b",
            r"\b(score|r[eé]sultat|result|match|game|dernier|latest|last)\b",
        ],
    },
    {
        "id": "Q09_claude4_gemini3_benchmarks",
        "prompt": "Compare Claude 4 and Gemini 3 coding benchmarks 2026",
        "expect_english": False,
        "entity_patterns": [
            r"\bclaude\b",
            r"\bgemini\b",
            r"\b(coding|code|benchmarks?|comparison|vs)\b",
        ],
    },
    {
        "id": "Q10_fr_uk_pm",
        "prompt": "Qui est le Premier ministre britannique actuel ?",
        "expect_english": False,
        "entity_patterns": [
            r"\b(uk|united kingdom|british|britain|britannique|royaume[- ]uni)\b",
            r"\b(prime minister|premier ministre|pm)\b",
        ],
    },
    {
        "id": "Q11_boe_interest_rate",
        "prompt": "Latest Bank of England interest rate decision",
        "expect_english": False,
        "entity_patterns": [
            r"\b(bank of england|boe)\b",
            r"\b(interest rates?|base rate|rate decision|monetary policy)\b",
        ],
    },
    {
        "id": "Q12_rtx_5090_benchmarks",
        "prompt": "Explain the newest NVIDIA RTX 5090 benchmarks",
        "expect_english": False,
        "entity_patterns": [
            r"\b(rtx\s*5090|5090)\b",
            r"\b(benchmarks?|performance|review|specs?|nvidia)\b",
        ],
    },
    {
        "id": "Q13_fr_tech_news_today",
        "prompt": "Actualités tech majeures aujourd'hui",
        "expect_english": True,
        "entity_patterns": [
            r"\b(tech|technology)\b",
            r"\b(news|headlines?|updates?|today|breaking|major|latest)\b",
        ],
    },
    {
        "id": "Q14_london_underground_status",
        "prompt": "Current London Underground status",
        "expect_english": False,
        "entity_patterns": [
            r"\b(london underground|tfl|tube)\b",
            r"\b(status|delays?|disruptions?|service|live|updates?)\b",
        ],
    },
    {
        "id": "Q15_nuclear_fusion_2026",
        "prompt": "Recent breakthroughs in nuclear fusion 2026",
        "expect_english": False,
        "entity_patterns": [
            r"\b(nuclear fusion|fusion)\b",
            r"\b(breakthroughs?|advances?|progress|news|energy|2026|recent|latest)\b",
        ],
    },
]


# ------------------------------------------------------------------ Router & cache helpers
def clear_router_caches(reset_tool_catalog: bool = False) -> None:
    """Clear per-request routing caches cleanly between independent eval cases."""
    clear_fn = getattr(router, "clear_route_caches", None)
    if callable(clear_fn):
        try:
            clear_fn()
        except Exception:
            pass
    lock = getattr(router, "_lock", None)
    if lock is not None:
        lock.acquire()
    try:
        for attr in _CACHE_ATTRS:
            obj = getattr(router, attr, None)
            if isinstance(obj, (dict, OrderedDict)):
                obj.clear()
        if reset_tool_catalog and hasattr(router, "_last_owui_custom_tools"):
            router._last_owui_custom_tools = ()
    finally:
        if lock is not None:
            lock.release()


def load_custom_catalog(include_unseen: bool = False) -> list[tuple[str, str]]:
    """Build custom tool catalog using router.KNOWN_TOOL_FALLBACK_DESCS merged with live OWUI DB descriptions."""
    tools: dict[str, str] = dict(getattr(router, "KNOWN_TOOL_FALLBACK_DESCS", {}))
    get_db_tools = getattr(router, "_get_fallback_owui_custom_tools", None)
    if callable(get_db_tools):
        try:
            for name, desc in get_db_tools() or ():
                if name and desc:
                    tools[name] = desc
        except Exception:
            pass
    if include_unseen:
        tools[UNSEEN_SMART_HOME_TOOL[0]] = UNSEEN_SMART_HOME_TOOL[1]
    return sorted(tools.items())


def build_owui_tools_payload(catalog: list[tuple[str, str]]) -> list[dict]:
    """Build a realistic Open WebUI OpenAI `tools` payload (built-ins + custom tools, Web Search toggle OFF)."""
    builtins = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": "builtin",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in OWUI_BUILTIN_NAMES
    ]
    customs = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name, desc in catalog
    ]
    return builtins + customs


def make_tool_history(recent_tools: tuple[str, ...]) -> list[dict]:
    """Build realistic prior OpenAI tool-call turns for follow-up routing cases."""
    msgs: list[dict] = []
    for idx, rtool in enumerate(recent_tools):
        cid = f"c_{idx}"
        msgs.append({"role": "user", "content": "previous request"})
        msgs.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": rtool, "arguments": "{}"}}],
        })
        msgs.append({"role": "tool", "tool_call_id": cid, "content": "{}"})
        msgs.append({"role": "assistant", "content": "Done."})
    return msgs


def extract_prev_questions(messages: list[dict]) -> str:
    """Match router.add_live_info's previous-questions context window."""
    idx = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if idx is None or idx == 0:
        return ""
    parts: list[str] = []
    for m in messages[:idx]:
        if m.get("role") == "user":
            txt = router.user_text(m.get("content"))[:200]
            if txt and not router.OPENWEBUI_TASK.match(txt):
                parts.append(txt)
    return " / ".join(parts)[-400:]


def extract_recent_tools(messages: list[dict], avail_names: set[str]) -> tuple[str, ...]:
    """Match router.select_custom_tools's recent tool extraction."""
    idx = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if idx is None:
        return ()
    recent: list[str] = []
    for m in messages[:idx]:
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = (tc.get("function") or {}).get("name") or tc.get("name") or ""
                if fn in avail_names and fn not in recent:
                    recent.append(fn)
    return tuple(recent[-4:])


def _normalize_web_dict(raw: object) -> dict:
    if not isinstance(raw, dict):
        return {"web": False, "weather": False, "place": "", "query": ""}
    if isinstance(raw.get("web"), dict):
        sub = raw["web"]
        return {
            "web": bool(sub.get("web", sub.get("needed", False))),
            "weather": bool(sub.get("weather", False)),
            "place": str(sub.get("place") or "").strip(),
            "query": str(sub.get("query") or "").strip(),
        }
    return {
        "web": bool(raw.get("web", False)),
        "weather": bool(raw.get("weather", False)),
        "place": str(raw.get("place") or "").strip(),
        "query": str(raw.get("query") or "").strip(),
    }


def _fn_accepts_param(fn, names: set[str]) -> bool:
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False
    return any(p.name in names or p.kind == inspect.Parameter.VAR_KEYWORD for p in params)


def _invoke_router_helper(
    fn,
    *,
    body: dict,
    prompt: str,
    messages: list[dict],
    prev: str,
    catalog: tuple[tuple[str, str], ...],
    recent: tuple[str, ...],
    for_slides: bool,
):
    """Invoke a router helper (decide_web_for_eval / classify_unified) adapting to its live signature."""
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    if not params:
        return fn()
    pnames = {p.name for p in params}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    snippet = router._ATTACHED_FILES_RE.sub("", prompt).strip()[:router.CLASSIFY_MAX_CHARS]

    if params[0].name == "body":
        kw: dict[str, object] = {}
        for p in params[1:]:
            if p.name == "for_slides":
                kw["for_slides"] = for_slides
            elif p.name in ("custom_tools", "catalog"):
                kw[p.name] = catalog
            elif p.name == "recent_tools":
                kw[p.name] = recent
            elif p.name in ("prev", "previous", "previous_reply", "prev_questions", "history"):
                kw[p.name] = prev
        return fn(body, **kw)

    accepts_context = has_var_kw or bool(
        pnames & {"prev", "previous", "previous_reply", "prev_questions", "history", "messages", "body"}
    )
    if prev and not accepts_context:
        return None

    value_map = {
        "body": body,
        "prompt": snippet,
        "text": snippet,
        "message": snippet,
        "snippet": snippet,
        "messages": messages,
        "prev": prev,
        "previous": prev,
        "previous_reply": prev,
        "prev_questions": prev,
        "history": prev,
        "custom_tools": catalog,
        "catalog": catalog,
        "recent_tools": recent,
        "for_slides": for_slides,
        "force": False,
        "force_web": False,
    }
    pos_args: list[object] = []
    kw_args: dict[str, object] = {}
    for p in params:
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if p.name in value_map:
            if p.kind == inspect.Parameter.POSITIONAL_ONLY:
                pos_args.append(value_map[p.name])
            else:
                kw_args[p.name] = value_map[p.name]
        elif p.default is inspect.Parameter.empty:
            return None
    return fn(*pos_args, **kw_args)


def detect_web_backend() -> str:
    """Report which in-process web decision path is active in the imported router module."""
    if callable(getattr(router, "decide_web_for_eval", None)):
        return "router.decide_web_for_eval"
    if callable(getattr(router, "classify_unified", None)):
        return "router.classify_unified"
    return "web_search.decide(router.web_json)"


def call_router_web_decision(body: dict, for_slides: bool = False) -> dict:
    """Run the live in-process router web decision, auto-using unified Wave-3B APIs when present."""
    messages = body.get("messages") or []
    last_u = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    prompt = router.user_text(last_u.get("content")) if last_u else ""
    prev = extract_prev_questions(messages)
    catalog = router.discover_custom_tools(body) if body.get("tools") else ()
    avail_names = {n for n, _ in catalog}
    recent = extract_recent_tools(messages, avail_names)

    eval_fn = getattr(router, "decide_web_for_eval", None)
    unified_fn = getattr(router, "classify_unified", None)

    call_order: list = []
    if callable(eval_fn) and (not catalog or _fn_accepts_param(eval_fn, {"body", "custom_tools", "catalog"})):
        call_order.append(eval_fn)
    if callable(unified_fn):
        call_order.append(unified_fn)
    if callable(eval_fn) and eval_fn not in call_order:
        call_order.append(eval_fn)

    for fn in call_order:
        res = _invoke_router_helper(
            fn,
            body=body,
            prompt=prompt,
            messages=messages,
            prev=prev,
            catalog=catalog,
            recent=recent,
            for_slides=for_slides,
        )
        if isinstance(res, dict) and ("web" in res or "weather" in res):
            return _normalize_web_dict(res)

    return _normalize_web_dict(web_search.decide(router.web_json, prompt, prev, force=False))


def is_coding_web_skipped(body: dict, tier: str, reason: str) -> bool:
    """Mirror router.add_live_info's coding-request web-skip guard."""
    messages = body.get("messages") or []
    last_u = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    text = router.user_text(last_u.get("content")) if last_u else ""
    snip = text[:router.CLASSIFY_MAX_CHARS]
    web_compare = bool(
        router._WEB_COMPARE_RE.search(snip)
        and not router.BUILD_REQUEST.search(snip)
        and not router.CODE_FENCE.search(text)
        and not router.has_code_history(messages)
    )
    if router.is_coding_request(tier, reason) and not web_compare:
        return True
    if not web_compare and (
        router.BUILD_REQUEST.search(snip)
        or router.SOFTWARE_WORDS.search(snip)
        or router.has_code_history(messages)
    ):
        return True
    return False


def check_query_quality(case: dict, web_res: dict) -> tuple[bool, list[str]]:
    """Validate search-query quality constraints for Suite 6 (`queries`)."""
    errors: list[str] = []
    if not web_res.get("web"):
        errors.append("web=False (expected True)")
    if web_res.get("weather"):
        errors.append(f"weather=True (expected False, place={web_res.get('place')!r})")
    query = str(web_res.get("query") or "").strip()
    words = query.split()
    if not query:
        errors.append("empty query")
        return False, errors
    if not (2 <= len(words) <= 14):
        errors.append(f"word count {len(words)} outside [2, 14]")
    noise_m = QUERY_FORMAT_NOISE_RE.search(query)
    if noise_m:
        errors.append(f"format noise word {noise_m.group(0)!r}")
    if case.get("expect_english"):
        fr_m = FRENCH_QUERY_FILLER_RE.search(query)
        if fr_m:
            errors.append(f"French filler/keyword {fr_m.group(0)!r} in global English query")
    else:
        conv_m = CONVERSATIONAL_WRAPPER_RE.search(query)
        if conv_m:
            errors.append(f"conversational filler {conv_m.group(0)!r}")
    if case.get("forbid_clinical"):
        clin_m = CLINICAL_JARGON_RE.search(query)
        if clin_m:
            errors.append(f"clinical jargon {clin_m.group(0)!r}")
    for pat in case.get("entity_patterns") or ():
        if not re.search(pat, query, re.I):
            errors.append(f"missing entity/topic match /{pat}/")
    return len(errors) == 0, errors


def _latency_stats(latencies_ms: list[float]) -> tuple[float, float]:
    if not latencies_ms:
        return 0.0, 0.0
    ordered = sorted(latencies_ms)
    med = float(statistics.median(ordered))
    p95 = float(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))])
    return med, p95


def _finalize_suite(
    suite: str,
    passed: int,
    total: int,
    latencies_ms: list[float],
    misses: list[dict],
    extra_summary: str = "",
    force_fail: bool = False,
) -> dict:
    threshold = SUITE_THRESHOLDS[suite]
    pct = (100.0 * passed / total) if total else 0.0
    med, p95 = _latency_stats(latencies_ms)
    ok = (pct >= threshold) and (not force_fail)
    return {
        "suite": suite,
        "passed": passed,
        "total": total,
        "pct": pct,
        "threshold": threshold,
        "ok": ok,
        "median_ms": med,
        "p95_ms": p95,
        "misses": misses,
        "extra_summary": extra_summary,
    }


def _warmup_cpu_router(tools_payload: list[dict] | None = None) -> None:
    """Warm KV cache once before timing; clears all router caches immediately afterwards."""
    try:
        clear_router_caches(reset_tool_catalog=True)
        body: dict = {"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}
        if tools_payload is not None:
            body["tools"] = tools_payload
        router.decide(body, "openai")
        call_router_web_decision({"model": "auto", "messages": [{"role": "user", "content": "Hello"}]})
    except Exception:
        pass
    finally:
        clear_router_caches(reset_tool_catalog=True)


# ------------------------------------------------------------------ Suite runners
def run_tools_suite(verbose: bool = False) -> dict:
    assert len(TOOLS_CASES) == 58, f"Expected 58 tools cases, got {len(TOOLS_CASES)}"
    catalog = load_custom_catalog(include_unseen=True)
    tools_payload = build_owui_tools_payload(catalog)
    _warmup_cpu_router(tools_payload)

    passed = 0
    neg_total = 0
    neg_fp = 0
    unseen_hits = 0
    latencies: list[float] = []
    misses: list[dict] = []

    for idx, (prompt, exp_fam, exp_tier, recent) in enumerate(TOOLS_CASES, 1):
        clear_router_caches()
        msgs = make_tool_history(recent)
        msgs.append({"role": "user", "content": prompt})
        body = {"model": "auto", "messages": msgs, "tools": tools_payload}

        t0 = time.perf_counter()
        tier, reason, forced = router.decide(body, "openai")
        sel = router.select_custom_tools(body)
        ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(ms)

        got_tools = sorted(sel.get("tools") or [])
        got_set = set(got_tools)

        if exp_fam is None:
            neg_total += 1
            fp = len(got_set) > 0
            if fp:
                neg_fp += 1
            if exp_tier == "code":
                tier_ok = tier in ("code", "think", "deep") or router.is_coding_request(tier, reason)
            elif exp_tier == "deep":
                tier_ok = tier in ("deep", "think")
            else:
                tier_ok = tier == "fast" and not router.is_coding_request(tier, reason)
            ok = (not fp) and tier_ok
        else:
            fam_set = TOOL_FAMILIES[exp_fam]
            ok = bool(got_set & fam_set) and got_set.issubset(fam_set) and tier == "deep" and bool(forced)
            if exp_fam == "smart_home_unseen" and ok:
                unseen_hits += 1

        if ok:
            passed += 1
        else:
            misses.append({
                "id": f"T{idx:02d}",
                "prompt": prompt,
                "expected": f"fam={exp_fam} tier={exp_tier}",
                "got": f"tools={got_tools} tier={tier} forced={forced} reason={reason}",
            })
        if verbose:
            mark = "PASS" if ok else "MISS"
            print(f"  [{mark}] T{idx:02d} ({ms:5.0f}ms) exp=({exp_fam},{exp_tier}) got=({got_tools},{tier}) | {prompt[:65]}")

    clear_router_caches(reset_tool_catalog=True)
    extra = f"neg_fp={neg_fp}/{neg_total}, unseen={unseen_hits}/3"
    return _finalize_suite("tools", passed, len(TOOLS_CASES), latencies, misses, extra_summary=extra, force_fail=(neg_fp > 0))


def run_web_suite(verbose: bool = False) -> dict:
    assert len(WEB_CASES) == 50, f"Expected 50 web cases, got {len(WEB_CASES)}"
    _warmup_cpu_router()

    passed = 0
    latencies: list[float] = []
    misses: list[dict] = []

    for idx, (want_web, grp, prompt) in enumerate(WEB_CASES, 1):
        clear_router_caches()
        body = {"model": "auto", "messages": [{"role": "user", "content": prompt}]}

        t0 = time.perf_counter()
        d = call_router_web_decision(body)
        ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(ms)

        got_web = bool(d.get("web"))
        ok = got_web == want_web
        if ok:
            passed += 1
        else:
            misses.append({
                "id": f"W{idx:02d}:{grp}",
                "prompt": prompt,
                "expected": f"web={want_web}",
                "got": f"web={got_web} weather={d.get('weather')} place={d.get('place')!r} query={d.get('query')!r}",
            })
        if verbose:
            mark = "PASS" if ok else "MISS"
            detail = f"weather={d.get('place')!r}" if d.get("weather") else f"q={d.get('query', '')!r}"
            print(f"  [{mark}] W{idx:02d} [{grp:8s}] ({ms:5.0f}ms) want={str(want_web):5s} got={str(got_web):5s} {detail[:40]:40s} | {prompt[:55]}")

    return _finalize_suite("web", passed, len(WEB_CASES), latencies, misses, extra_summary=f"backend={detect_web_backend()}")


def run_coding_suite(verbose: bool = False) -> dict:
    assert len(CODING_CASES) == 32, f"Expected 32 coding cases, got {len(CODING_CASES)}"
    _warmup_cpu_router()

    passed = 0
    latencies: list[float] = []
    misses: list[dict] = []
    grp_hits: dict[str, int] = {}
    grp_tot: dict[str, int] = {}

    for c in CODING_CASES:
        clear_router_caches()
        grp = c["group"]
        grp_tot[grp] = grp_tot.get(grp, 0) + 1

        t0 = time.perf_counter()
        rc = router.route_check({"messages": [dict(m) for m in c["messages"]], "tool_ids": []})
        body = {"model": "auto", "messages": [dict(m) for m in c["messages"]]}
        tier, reason, _ = router.decide(body, "openai")
        ent = {"reason": reason}
        router.Handler._coding_brief(body, tier, ent)
        brief = ent.get("brief")
        ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(ms)

        got_dispatch = rc.get("dispatch")
        ok_dispatch = got_dispatch == c["dispatch"]
        ok_tier = True if "tiers" not in c else (tier in c["tiers"])
        if "brief" not in c:
            ok_brief = True
        elif c["brief"] is None:
            ok_brief = brief is None
        else:
            ok_brief = c["brief"] in (brief or "")
        ok = ok_dispatch and ok_tier and ok_brief

        if ok:
            passed += 1
            grp_hits[grp] = grp_hits.get(grp, 0) + 1
        else:
            misses.append({
                "id": c["id"],
                "prompt": c["messages"][-1]["content"][:90],
                "expected": f"dispatch={c['dispatch']} tiers={c.get('tiers')} brief={c.get('brief', 'any')}",
                "got": f"dispatch={got_dispatch} tier={tier} brief={brief!r} rc_reason={rc.get('reason')!r} reason={reason!r}",
            })
        if verbose:
            mark = "PASS" if ok else "MISS"
            print(f"  [{mark}] {c['id']:30s} ({ms:5.0f}ms) dispatch={str(got_dispatch):8s} tier={tier:5s} brief={str(brief):16s}")

    grp_str = ", ".join(f"{g.split('_')[0]}={grp_hits.get(g, 0)}/{grp_tot[g]}" for g in sorted(grp_tot))
    return _finalize_suite("coding", passed, len(CODING_CASES), latencies, misses, extra_summary=grp_str)


def run_general_suite(verbose: bool = False) -> dict:
    assert len(GENERAL_CASES) == 36, f"Expected 36 general cases, got {len(GENERAL_CASES)}"
    _warmup_cpu_router()

    passed = 0
    latencies: list[float] = []
    misses: list[dict] = []
    per_cat: dict[str, list[int]] = {"fast": [0, 0], "code": [0, 0], "deep": [0, 0]}

    for idx, (want, prompt) in enumerate(GENERAL_CASES, 1):
        clear_router_caches()
        body = {"model": "auto", "messages": [{"role": "user", "content": prompt}]}

        t0 = time.perf_counter()
        tier, reason, _ = router.decide(body, "openai")
        ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(ms)

        if want == "fast":
            ok = tier == "fast" and not router.is_coding_request(tier, reason)
        elif want == "code":
            ok = tier in ("code", "think", "deep") or router.is_coding_request(tier, reason)
        else:  # deep
            ok = tier in ("deep", "think")

        per_cat[want][1] += 1
        if ok:
            passed += 1
            per_cat[want][0] += 1
        else:
            misses.append({
                "id": f"G{idx:02d}:{want}",
                "prompt": prompt,
                "expected": want,
                "got": f"tier={tier} reason={reason}",
            })
        if verbose:
            mark = "PASS" if ok else "MISS"
            print(f"  [{mark}] G{idx:02d} ({ms:5.0f}ms) want={want:4s} got={tier:5s} | {prompt[:65]}")

    cat_str = ", ".join(f"{k}={v[0]}/{v[1]}" for k, v in per_cat.items())
    return _finalize_suite("general", passed, len(GENERAL_CASES), latencies, misses, extra_summary=cat_str)


def run_multiturn_suite(verbose: bool = False) -> dict:
    assert len(MULTITURN_CASES) == 15, f"Expected 15 multiturn cases, got {len(MULTITURN_CASES)}"
    catalog = load_custom_catalog(include_unseen=False)
    tools_payload = build_owui_tools_payload(catalog)
    _warmup_cpu_router(tools_payload)

    passed = 0
    latencies: list[float] = []
    misses: list[dict] = []

    for c in MULTITURN_CASES:
        clear_router_caches()
        body = {
            "model": "auto",
            "messages": [dict(m) for m in c["messages"]],
            "tools": tools_payload,
        }

        t0 = time.perf_counter()
        tier, reason, _ = router.decide(body, "openai")
        sel = router.select_custom_tools(body)
        got_tools = sorted(sel.get("tools") or [])
        got_set = set(got_tools)

        need_web_check = any(
            k in c for k in ("expect_web", "expect_weather", "expect_place_substr")
        )
        web_res = {"web": False, "weather": False, "place": "", "query": ""}
        if need_web_check:
            if got_set and sel.get("skip_web", True):
                web_res = {"web": False, "weather": False, "place": "", "query": ""}
            elif (not got_set) and is_coding_web_skipped(body, tier, reason):
                web_res = {"web": False, "weather": False, "place": "", "query": ""}
            else:
                for_slides = bool(got_set & router.SLIDES_TOOLS)
                web_res = call_router_web_decision(body, for_slides=for_slides)

        ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(ms)

        errs: list[str] = []
        if c.get("expect_tools_empty") and got_set:
            errs.append(f"tools={got_tools} (expected [])")
        if c.get("expect_tools_any"):
            want_any = set(c["expect_tools_any"])
            if not (got_set & want_any):
                errs.append(f"tools={got_tools} (expected any of {sorted(want_any)})")
        if "expect_tier" in c:
            if tier != c["expect_tier"]:
                errs.append(f"tier={tier} (expected {c['expect_tier']})")
        if c.get("expect_coding"):
            if not (tier in ("code", "think", "deep") or router.is_coding_request(tier, reason)):
                errs.append(f"tier={tier} reason={reason!r} (expected coding tier)")
        if "expect_web" in c:
            if bool(web_res.get("web")) != bool(c["expect_web"]):
                errs.append(f"web={web_res.get('web')} (expected {c['expect_web']})")
        if "expect_weather" in c:
            if bool(web_res.get("weather")) != bool(c["expect_weather"]):
                errs.append(f"weather={web_res.get('weather')} (expected {c['expect_weather']})")
        if "expect_place_substr" in c:
            sub = c["expect_place_substr"].lower()
            got_place = str(web_res.get("place") or "")
            if sub not in got_place.lower():
                errs.append(f"place={got_place!r} (expected substring {sub!r})")

        ok = len(errs) == 0
        if ok:
            passed += 1
        else:
            misses.append({
                "id": c["id"],
                "prompt": c["messages"][-1]["content"],
                "expected": "; ".join(errs),
                "got": f"tools={got_tools} tier={tier} web={web_res}",
            })
        if verbose:
            mark = "PASS" if ok else "MISS"
            print(
                f"  [{mark}] {c['id']:42s} ({ms:5.0f}ms) tools={got_tools} tier={tier:5s} "
                f"web={web_res.get('web')} weather={web_res.get('weather')} place={web_res.get('place')!r}"
            )

    clear_router_caches(reset_tool_catalog=True)
    return _finalize_suite("multiturn", passed, len(MULTITURN_CASES), latencies, misses, extra_summary=f"backend={detect_web_backend()}")


def run_queries_suite(verbose: bool = False) -> dict:
    assert len(QUERY_CASES) == 15, f"Expected 15 query checks, got {len(QUERY_CASES)}"
    _warmup_cpu_router()

    passed = 0
    latencies: list[float] = []
    misses: list[dict] = []

    for c in QUERY_CASES:
        clear_router_caches()
        body = {"model": "auto", "messages": [{"role": "user", "content": c["prompt"]}]}

        t0 = time.perf_counter()
        web_res = call_router_web_decision(body)
        ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(ms)

        ok, errs = check_query_quality(c, web_res)
        if ok:
            passed += 1
        else:
            misses.append({
                "id": c["id"],
                "prompt": c["prompt"],
                "expected": "; ".join(errs),
                "got": f"web={web_res.get('web')} weather={web_res.get('weather')} query={web_res.get('query')!r}",
            })
        if verbose:
            mark = "PASS" if ok else "MISS"
            print(f"  [{mark}] {c['id']:28s} ({ms:5.0f}ms) q={web_res.get('query', '')!r}")

    return _finalize_suite("queries", passed, len(QUERY_CASES), latencies, misses, extra_summary=f"backend={detect_web_backend()}")


SUITE_RUNNERS = {
    "tools": run_tools_suite,
    "web": run_web_suite,
    "coding": run_coding_suite,
    "general": run_general_suite,
    "multiturn": run_multiturn_suite,
    "queries": run_queries_suite,
}


def print_report(results: list[dict]) -> bool:
    print("\n=== UNIFIED TIER-2 CPU SEMANTIC ROUTING EVAL ===")
    print(f"Web decision backend: {detect_web_backend()}")
    print(f"{'Suite':<12} {'Status':<6} {'Score':>10} {'Acc':>7} {'Min':>6} {'Med ms':>8} {'p95 ms':>8}  Details")
    print("-" * 92)

    all_ok = True
    tot_pass = 0
    tot_cases = 0
    for r in results:
        status = "PASS" if r["ok"] else "FAIL"
        if not r["ok"]:
            all_ok = False
        tot_pass += r["passed"]
        tot_cases += r["total"]
        score = f"{r['passed']}/{r['total']}"
        print(
            f"{r['suite']:<12} {status:<6} {score:>10} {r['pct']:>6.1f}% "
            f"{r['threshold']:>5.0f}% {r['median_ms']:>8.1f} {r['p95_ms']:>8.1f}  {r['extra_summary']}"
        )

    tot_pct = (100.0 * tot_pass / tot_cases) if tot_cases else 0.0
    print("-" * 92)
    print(f"{'TOTAL':<12} {'PASS' if all_ok else 'FAIL':<6} {f'{tot_pass}/{tot_cases}':>10} {tot_pct:>6.1f}%")

    any_miss = False
    for r in results:
        if r["misses"]:
            if not any_miss:
                print("\n--- Misses ---")
                any_miss = True
            print(f"\n[{r['suite']}] {len(r['misses'])} miss(es):")
            for m in r["misses"]:
                print(f"  - {m['id']}: {m['prompt']!r}")
                print(f"      expected: {m['expected']}")
                print(f"      got:      {m['got']}")

    return all_ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Unified Tier-2 CPU semantic routing eval suite (in-process, zero GPU swaps)."
    )
    ap.add_argument(
        "--suite",
        choices=[*SUITE_ORDER, "all"],
        default="all",
        help="Suite to run (default: all).",
    )
    ap.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Print per-case pass/miss lines and latency.",
    )
    args = ap.parse_args(argv)

    selected = list(SUITE_ORDER) if args.suite == "all" else [args.suite]
    results: list[dict] = []
    for name in selected:
        if args.verbose:
            print(f"\n>>> Running suite: {name}")
        results.append(SUITE_RUNNERS[name](verbose=args.verbose))

    all_ok = print_report(results)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
