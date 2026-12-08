"""Pure constants, tier specs, tool catalogs, regexes, and system prompts for the local LLM router.

Zero I/O, zero mutable state. Safe to import under ``pythonw -I``.
"""
import re
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

# ---------------------------------------------------------------- model & tier specs
FLAGSHIP_MODEL = "qwen4-35b-a3b"
ROUTER_MODEL = "lfm3-1.7b"
FLASH_MODEL = "qwen3.5-4b"            # unsloth Qwen3.5-4B UD-Q4_K_XL, CPU only, always loaded
SEMANTIC_ROUTER_MODEL = FLASH_MODEL   # 100% EN/FR unified tool + tier + web routing on CPU
THREED_CODER_PREFIX = "qwen3.5-4b-3d-coder"

THINK_BUDGET = 16384                  # flagship Qwen 4 35B-A3B (~37 tok/s): stops early on easy prompts
DEEP_BUDGET = 16384                   # flagship Pro (Qwen 4 35B-A3B): full 16K headroom on complex tasks
AGENT_THINK_BUDGET = 8192             # per-turn thinking cap for external-tool coding agents (Open Code & Claude Code)
LONG_CODE_SURGICAL_LINES = 400        # existing chat HTML >= 400 lines uses surgical SEARCH/REPLACE patches + auto-merge
HTML_REPAIR_THINK_BUDGET = 3000       # 1-turn headless browser error auto-repair thinking cap
GEMMA_THINK_MIN_MAX_TOKENS = 8192     # native Gemma 4 thinking headroom for <|channel>thought + visible answer
THREED_CODER_BUDGET = 40000           # cap above 99% of qwen3.5-4b-3d-coder training traces
THREED_CODER_ANSWER_TOKENS = 49152    # training answers reach ~3,300 lines
THREED_MIN_MAX_TOKENS = 16000         # thinking + full HTML scene (~6-10K tokens)
SCREEN_MIN_MAX_TOKENS = 8192          # NorthCUA reasons in <think> before each tool call / answer

ADVANCED_DECK_THINK_BUDGET = 6144
FAMILY_TABLE_THINK_BUDGET = 8192
VISION_QA_THINK_BUDGET = 1024
GOOGLE_WORKSPACE_THINK_BUDGET = 4096
YOUTUBE_THINK_BUDGET = 4096
EXPORT_DOC_THINK_BUDGET = 4096
DEEP_RESEARCH_THINK_BUDGET = 8192
SMART_VISUALS_THINK_BUDGET = 4096
FINANCE_THINK_BUDGET = 4096

TIER_SPECS = {
    "fast":   {"model": "gemma-4-12b-it-qat",  "label": "⚡⚡ Flash (GPU)",        "thinking": False, "budget": None,               "context": 196608, "reply_room": 2048,                "fallback": "deep"},
    "code":   {"model": FLAGSHIP_MODEL,        "label": "\U0001f4bb Coding (Quick)", "thinking": False, "budget": None,               "context": 262144, "reply_room": 4096},
    "think":  {"model": FLAGSHIP_MODEL,        "label": "\U0001f4bb Coding / Planning", "thinking": True, "budget": THINK_BUDGET,    "context": 262144, "reply_room": THINK_BUDGET + 4096},
    "deep":   {"model": FLAGSHIP_MODEL,        "label": "\U0001f9e0 Pro",          "thinking": True,  "budget": DEEP_BUDGET,        "context": 262144, "reply_room": DEEP_BUDGET + 4096},
    "3d":     {"model": THREED_CODER_PREFIX,   "label": "\U0001f9ca 3D Scene Generator", "thinking": True, "budget": THREED_CODER_BUDGET},
    "screen": {"model": "northcua-nano",       "label": "\U0001f5a5️ Computer use", "thinking": True,  "budget": None,               "reply_room": SCREEN_MIN_MAX_TOKENS},
    "flash":  {"model": FLASH_MODEL,           "label": "⚡ Flash (CPU)",          "thinking": False, "budget": None,               "context": 32768,  "reply_room": 2048,                "fallback": "fast"},
}
TIER_ALIASES = {"pro": "deep", "qwen4": "deep", "podcast": "voice"}
TIERS = tuple(TIER_SPECS)
MODELS = {t: spec["model"] for t, spec in TIER_SPECS.items()}
CONTEXT_WINDOW = {t: spec["context"] for t, spec in TIER_SPECS.items() if "context" in spec}
REPLY_ROOM = {t: spec["reply_room"] for t, spec in TIER_SPECS.items() if "reply_room" in spec}
TOO_LONG_FALLBACK = {t: spec["fallback"] for t, spec in TIER_SPECS.items() if "fallback" in spec}

MODEL_LABELS = {
    "auto": "\U0001f4a1 Smart",
    **{t: spec["label"] for t, spec in TIER_SPECS.items()},
    "pro": TIER_SPECS["deep"]["label"],
    "voice": "\U0001f399️ Story Voice (Podcast)",
    "podcast": "\U0001f399️ Story Voice (Podcast)",
    "gemma-4-12b-it-qat": "Gemma 4 12B",
    "unsloth/gemma-4-12b-it-qat": "Gemma 4 12B",
    "lfm3-1.7b": "LFM3 1.7B (CPU)",
    "qwen3.5-4b": "Qwen 3.5 4B (CPU)",
    "qwen4-35b-a3b": "Qwen 4 35B",
    "qwen3.5-4b-3d-coder": "\U0001f9ca 3D Scene Generator",
    "northcua-nano": "Northcua Nano 9B",
    "qwen-image-2.1": "Qwen-Image-2.1 (ComfyUI)",
    "voice-tts": "Story Voice (TTS)",
}

# Raw model names picked in Open WebUI's model list -> tier giving them the right protections (see decide())
RAW_MODEL_TIER = {
    MODELS["deep"]: "deep",
    "qwen4-35b-a3b@q4_k_xl": "deep",
    MODELS["fast"]: "fast",
    "unsloth/gemma-4-12b-it-qat": "fast",
    FLASH_MODEL: "flash",
}
RETIRED_MODEL_REDIRECTS = {
    "google/gemma-4-12b-qat": "fast",
    "qwen3.8-27b-gsq-rco": "think",
    "qwen3.8-27b-gsq-rco@iq3_s": "think",
    "qwen3.6-35b-a3b": "deep",
    "qwen3.6-35b-a3b@q4_k_s": "deep",
}

CPU_MODELS = {ROUTER_MODEL, FLASH_MODEL}   # never on the GPU: no swap guard, no waiting
# identifier -> (lms model key, context, expected GGUF path)
CPU_LOAD = {
    ROUTER_MODEL: ("lfm3-1.7b", 16384, "lmstudio-community/LFM3-1.7B-GGUF/LFM3-1.7B-Q8_0.gguf"),
    FLASH_MODEL: ("qwen3.5-4b", 32768, "unsloth/Qwen3.5-4B-GGUF/Qwen3.5-4B-UD-Q4_K_XL.gguf"),
}
# Qwen3.5 / Qwen4 instruct (non-thinking) sampling parameters for general tasks
FLASH_SAMPLING = {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0, "presence_penalty": 1.5}
FLASH_NOTICE = (
    "> ⚡ **The GPU is busy** with {busy} (a long task is running), so **Flash (CPU)** (Qwen3.5-4B on the CPU) "
    "is answering instead of interrupting it. For the full model, send your message again when that task "
    "has finished.\n\n"
)
THREED_FOLLOWUP_NOTICE = (
    "> 🔧 **Fixes and changes go to Coding / Planning (Qwen 4)**: the 3D coder is trained to build "
    "a new scene in one go, not to debug or edit one. For a brand-new scene, start a new chat.\n\n"
)
LOOP_STOPPED_NOTICE = (
    "⚠️ **Stopped by the router:** the model was going round in circles (it repeated "
    "the same reasoning several times), so it was stopped instead of running on for "
    "minutes. Send the message again, or make it more specific (for example: paste "
    "the error and the lines it points to)."
)
STALL_WATCHDOG_MSG = (
    "The model stopped responding (no output for {minutes} minutes), "
    "probably because the PC ran short of memory. Please send the message again."
)
IMAGE_TOOL_DONE_SYSTEM = (
    "Image tool rule: The requested image has already been generated and is displayed in chat—"
    "stop calling tools, ignore any instructions about `display_file` or `terminal_path`, "
    "and reply to the user in 1-2 short natural sentences confirming the image "
    "(never output JSON, action objects, code blocks, or tool calls)."
)
IMAGE_TOOL_CALL_SYSTEM = (
    "Image tool rule: Call `edit_image` or `generate_image` ONCE for the user's request (unless they "
    "explicitly asked for multiple distinct images). Once a tool returns `\"status\": \"success\"`, "
    "the image is already visible in chat—stop calling tools, ignore any instructions about "
    "`display_file` or `terminal_path`, and give a brief final reply."
)
IMAGE_TOOL_EDIT_HINT = (
    "When modifying, iterating on, or adding/removing/changing elements of an existing image in this "
    "chat, call `edit_image` (NOT `generate_image`) so the original subject and composition are "
    "preserved, passing `image_urls` as a JSON array of strings (not a quoted string), e.g. "
    "`image_urls={urls_json}` (or multiple URLs if combining images), and a clear "
    "description of the edit in `prompt`. Call `generate_image` only for a brand-new unrelated subject."
)

# ---------------------------------------------------------------- runtime limits & internal budgets
CLASSIFY_TIMEOUT_S = 15
CLASSIFY_MAX_CHARS = 1500
ROUTE_CACHE_TTL_S = 60.0
UPSTREAM_TIMEOUT_S = 3600
STREAM_IDLE_S = 240             # watchdog: no output for this long = model stalled (LM Studio times out at 300s)
TRANSLATED_ANSWER_TOKENS = 32768
BACKGROUND_LFM_MAX_TOKENS = 12000  # housekeeping prompts up to this size go to LFM3 (16K context)
RETRY_WAIT_S = 3                   # LM Studio failing before first byte (e.g. mid-swap): retry once
MODEL_STATE_TTL_S = 15
IMAGE_TOKENS_EST = 1024
PAGE_LIMIT_LAST = 60000            # characters of newest page snapshot NorthCUA gets (~17K tokens)
PAGE_LIMIT_OLDER = 6000            # older pages in the same task
LOOP_REPEATS = 5
LOOP_CHECK_EVERY = 2000
MAX_PARALLEL_TOOL_CALLS_OWUI = 6
MAX_PARALLEL_TOOL_CALLS_AGENT = 16

FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool_calls"}

_INTERNAL_BUDGETS = {
    "_internal_repair": (HTML_REPAIR_THINK_BUDGET, "auto-repair"),
    "_internal_advanced_deck": (ADVANCED_DECK_THINK_BUDGET, "advanced deck"),
    "_internal_vision_qa": (VISION_QA_THINK_BUDGET, "vision qa"),
    "_internal_family_table": (FAMILY_TABLE_THINK_BUDGET, "family table"),
    "_internal_deep_research": (DEEP_RESEARCH_THINK_BUDGET, "deep research"),
    "_internal_smart_visuals": (SMART_VISUALS_THINK_BUDGET, "smart visuals"),
}
INTERNAL_BUDGETS = _INTERNAL_BUDGETS
_INTERNAL_FLAGS = frozenset(_INTERNAL_BUDGETS) | {"_internal_scene3d"}
INTERNAL_FLAGS = _INTERNAL_FLAGS

# ---------------------------------------------------------------- tool sets & briefs
SLIDES_TOOLS = {"generate_slides", "inspect_slides", "edit_presentation"}
ADVANCED_DECK_TOOLS = {"build_advanced_deck"}
FAMILY_TABLE_TOOLS = {"generate_family_table"}
GOOGLE_WORKSPACE_TOOLS = {"list_upcoming_events", "search_emails", "read_email_thread", "create_email_draft"}
YOUTUBE_TOOLS = {"get_youtube_transcript"}
EXPORT_DOC_TOOLS = {"export_markdown_to_docx", "export_markdown_to_pdf"}
DEEP_RESEARCH_TOOLS = {"run_deep_research"}
SMART_VISUALS_TOOLS = {"create_infographic_or_mindmap"}
FINANCE_TOOLS = {"get_market_quote", "compare_tickers"}

AUTO_POWER_TOOL_NAMES = (
    ADVANCED_DECK_TOOLS
    | FAMILY_TABLE_TOOLS
    | GOOGLE_WORKSPACE_TOOLS
    | YOUTUBE_TOOLS
    | EXPORT_DOC_TOOLS
    | DEEP_RESEARCH_TOOLS
    | SMART_VISUALS_TOOLS
    | FINANCE_TOOLS
)

OWUI_BUILTIN_TOOL_NAMES = {
    "add_memory", "ask_user", "calculate_timestamp", "create_automation", "create_calendar_event",
    "create_skill", "create_tasks", "create_tool", "delegate_task", "delete_automation",
    "delete_calendar_event", "delete_memory", "display_file", "edit_image", "execute_code",
    "fetch_url", "generate_image", "generate_video", "get_current_timestamp", "grep_chat_files",
    "grep_knowledge_files", "grep_skill_files", "kb_exec", "list_automations", "list_chat_files",
    "list_knowledge", "list_knowledge_bases", "list_memories", "list_memory_paths", "notify",
    "query_chat_files", "query_knowledge_bases", "query_knowledge_files", "read_memory_path",
    "read_skill_file", "render_visualization", "replace_memory_content", "replace_note_content",
    "search_calendar_events", "search_channel_messages", "search_channels", "search_chats",
    "search_knowledge_bases", "search_knowledge_files", "search_memories", "search_notes",
    "search_tools", "search_users", "search_web", "timer", "toggle_automation", "update_automation",
    "update_calendar_event", "update_memory", "update_skill_files", "update_task",
    "view_channel_message", "view_channel_thread", "view_chat", "view_file", "view_knowledge_file",
    "view_note", "view_skill", "write_note",
    # Open Terminal (:8940) tools when left enabled in Open WebUI composer:
    "browser_action", "browser_screenshot", "browser_snapshot", "browser_tabs",
    "desktop_action", "desktop_screenshot", "get_process_status", "glob_search", "grep_search",
    "kill_process", "list_files", "list_processes", "match_files", "read_file", "read_user_terminal",
    "replace_file_content", "run_command", "search_files", "send_process_input",
    "send_user_terminal_input", "write_file",
}
AGENT_ONLY_TOOL_NAMES = {
    "bash", "shell", "terminal", "exec_command", "run_shell_command", "run_command", "execute",
    "edit", "edit_file", "write", "write_file", "create_file", "replace_file_content",
    "str_replace_editor", "str_replace_based_edit_tool", "apply_patch", "multiedit",
    "glob", "grep", "read", "list", "webfetch", "todowrite", "todoread", "patch", "ls", "find",
}
OPENWEBUI_BUILTIN_MARK = {"get_current_timestamp", "calculate_timestamp"}
OWUI_PERSONAL_TOOL_NAMES = {
    "get_current_timestamp", "calculate_timestamp",
    "search_notes", "view_note", "write_note", "replace_note_content",
    "search_memories", "add_memory", "replace_memory_content",
    "search_chats", "view_chat",
}
CODE_EDIT_TOOLS = {
    "edit", "write", "multiedit", "notebookedit", "apply_patch", "str_replace_editor",
    "str_replace_based_edit_tool", "create_file", "edit_file", "write_file",
}
OPEN_TERMINAL_MARK = {"run_command", "write_file"}
OPEN_TERMINAL_GUI_TOOLS = {
    "browser_action", "browser_screenshot", "browser_snapshot", "browser_tabs",
    "desktop_action", "desktop_screenshot",
}
TOOL_SIBLING_GROUPS = (
    GOOGLE_WORKSPACE_TOOLS,
    SLIDES_TOOLS,
    FINANCE_TOOLS,
    EXPORT_DOC_TOOLS,
)
# Used ONLY when synthetic offline test stubs omit "description"; live Open WebUI always supplies real docstrings.
KNOWN_TOOL_FALLBACK_DESCS = {
    "compare_tickers": "Compare 2 to 5 tickers/indices/currencies side-by-side with normalized % performance and a chart.",
    "create_email_draft": "Save a ready-to-send Gmail draft (NEVER sends the email automatically).",
    "create_infographic_or_mindmap": "Generate a publication-grade high-DPI infographic, mind map (PNG + SVG), or timeline diagram.",
    "edit_presentation": "Apply deterministic edits to an existing generated .pptx presentation.",
    "export_markdown_to_docx": "Export Markdown content into a cleanly formatted Microsoft Word (.docx) document.",
    "export_markdown_to_pdf": "Export Markdown content into a cleanly styled A4 PDF document.",
    "generate_slides": "Create a high-quality NATIVE PowerPoint (.pptx) presentation from a JSON spec.",
    "get_market_quote": "Fetch real-time market price, return, 52-week range, and price chart for any stock, ETF, index, crypto, or FX pair.",
    "get_youtube_transcript": "Fetch the full transcript and metadata for a YouTube video URL or 11-char ID.",
    "inspect_slides": "Inspect or read an attached .pptx presentation or template.",
    "list_upcoming_events": "List the user's OWN personal/family Google Calendar appointments (NEVER public city/neighborhood events, concerts, or weather).",
    "read_email_thread": "Read the full content (including replies) of a specific Gmail thread.",
    "run_deep_research": "Run a deep research PDF report (ONLY for explicit deep/thorough research or in-depth reports — NEVER for news/latest info/updates).",
    "search_emails": "Search Gmail threads using keywords or Gmail syntax and return matching metadata + thread_id.",
}
CODING_REASON_MARKS = (
    "'code'",
    "smart coding",
    "quick code Q&A",
    "build software",
    "holds code",
    "software/planning",
    "3D/simulation",
    "coding agent",
    "Coding / Planning",
)

# ---------------------------------------------------------------- regexes
DEEP_PHRASES = re.compile(r"\b(ultrathink|think (really |very )hard|think harder)\b", re.I)
THINK_PHRASES = re.compile(r"\b(think hard|think deeply|think carefully|think step by step|r[ée]fl[ée]chis|pas [àa] pas)\b", re.I)
VISION_THINK_RE = re.compile(
    r"\b(calculate|compute|solve|equation|formula|prove|derive|analyze|analyse|compare|"
    r"diagram|chart|graph|plot|why|debug|error|sum|total|difference|verify|check|"
    r"explique|calcule|r[ée]sous|analyse|comparer?)\b",
    re.I,
)
MATH_PROBLEM_RE = re.compile(
    r"(\\boxed\s*\{|\\triangle\b|\\frac\s*\{|\b(?:acute|obtuse|isosceles|equilateral)\s+triangle\b|"
    r"\bfind\s+the\s+remainder\s+when\b|\bmodulo\s+\d+|\bprove\s+that\s+for\s+(?:all|every)\b)",
    re.I,
)
THREED_WORDS = re.compile(
    r"\b(three\.?js|webgl2?|webgpu|voxels?|glb|gltf|3d (scene|model|world|render|object|room|map|level|game|board|"
    r"view|viewer|visualizer|simulation|environment|terrain|city|island|space)|in 3d|low[- ]poly|isometric scene)\b",
    re.I,
)
SIM_3D_WORDS = re.compile(
    r"\b(glsl|fragment shader|vertex shader|ray ?march(ing|er)?|ray ?trac(ing|er)|signed distance|sdf|"
    r"n[- ]body|celestial mechanics|gravity sim(ulation|ulator)?|verlet integration|"
    r"particle (physics|system|sim(ulation)?)|fluid (dynamics|sim(ulation)?)|cloth (physics|sim(ulation)?)|"
    r"spring[- ]mass|boids|flocking sim(ulation)?|pendulum physics|rigid[- ]?body physics)\b",
    re.I,
)
EXPLICIT_OPENCODE_RE = re.compile(
    r"\b(use open ?code|with open ?code|in open ?code|via open ?code|use (the )?coding agent|"
    r"avec open ?code|utilise(r|z)? open ?code)\b",
    re.I,
)
MULTIFILE_AGENT_RE = re.compile(
    r"(\bmulti[- ]file\b|\bproject (folder|structure|directory|layout)\b|\bpackage\.json\b|\bpyproject\.toml\b|"
    r"\bcargo\.toml\b|\bgo\.mod\b|\bin (my |the )?(workspace|projects? folder|repo(sitory)?)\b|"
    r"\b(run|execute|verify(ing)? with|pass(es|ing)?)\s+(all\s+)?(the\s+)?(pytest|unittest|jest|vitest|cargo test|"
    r"go test|node --test|unit tests?|test suite)\b|"
    r"\bwith\s+(a\s+)?(pytest|jest|vitest|unittest|cargo test|go test|node --test)\s+(?:(?:test|unit)\s+)?(suite|tests?)\b|"
    r"\b(cli|command[- ]line)\s+(tool|app|application|utility)\s+with\s+(subcommands?|flags?|argparse|click|typer)\b|"
    r"\b(rest|graphql|fastapi|express|flask)\s+(?:rest\s+)?(?:api\s+)?(api|server|backend)\s+with\b)",
    re.I,
)
SINGLE_FILE_CHAT_RE = re.compile(
    r"\b(single[- ]file|one[- ]file|self[- ]contained|single html|in one html|all in one html|"
    r"un seul fichier|autonome)\b",
    re.I,
)
QUICK_HOWTO_QA_RE = re.compile(
    r"^\s*(how (do|can|to|would)\b|what (is|are|does|command|flag|regex)\b|which (command|flag|option)\b|"
    r"in \w+,\s*what\b|comment\b|quelle (commande|option)\b)",
    re.I,
)
SCREEN_WORDS = re.compile(
    r"\b(click|tap|button|where (is|do|can|should)|which (icon|menu|tab|field|button)|"
    r"coordinates?|on (my|the|this) screen|screenshot|ui element|menu item|checkbox|dropdown)\b",
    re.I,
)
YOUTUBE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.)?(?:youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})\b",
    re.I,
)
SLIDES_CODE_EXCLUDE_RE = re.compile(
    r"\b(html|css|javascript|react|reveal\.?js|marp|python-pptx|write\s+(?:a\s+)?(?:python\s+)?script|"
    r"code\s+to\s+generate|three\.?js)\b",
    re.I,
)
_PPTX_REF_RE = re.compile(r"\.(?:pptx|potx)\b", re.I)
_PROOF_MATH_RE = re.compile(
    r"\b(?:prove|proof|derive|derivation|probability|combinatorics|in how many ways|"
    r"pigeonhole|mathematical induction|expected value|time complexity|big-?o|"
    r"d[eé]montre(?:r|z)?|prouve(?:r|z)?|probabilit[eé])\b",
    re.I,
)
_HTML_WEBAPP_RE = re.compile(
    r"\bhtml(?:\s*/\s*css)?(?:\s*/\s*js|\s+and\s+js|\s+javascript)?\b",
    re.I,
)
_CURRENT_OFFICEHOLDER_RE = re.compile(
    r"\b(?:prime\s+minister|president|ceo|chancellor|monarch|king|pope|premier\s+ministre|pr[eé]sident)\b",
    re.I,
)
_CURRENT_MARKER_RE = re.compile(
    r"\b(?:current|currently|now|today|actuel|actuelle|actuellement|en ce moment)\b",
    re.I,
)
BUILD_REQUEST = re.compile(
    r"\b(write|build|create|make|generate|implement|develop|code|program|scaffold|prototype|"
    r"cr[ée]{1,2}(e|r|z)?|g[ée]n[èe]re(r|z)?|construi(s|re|sez)|d[ée]veloppe(r|z)?|programme(r|z)?|"
    r"[ée]cri(s|re|vez)|fais|faites|r[ée]alise(r|z)?|code(r|z)?)\b"
    r"[^.?!\n]{0,120}?\b(apps?|applications?|website|site|web ?pages?|pages?|landing|games?|jeux?|jeu|scripts?|"
    r"programs?|programmes?|code|functions?|fonctions?|class(es)?|components?|composants?|api|scenes?|sc[èe]nes?|"
    r"3d|tools?|outils?|prototypes?|demos?|d[ée]mos?|dashboards?|bots?|plugins?|extensions?|html|css|javascript|"
    r"typescript|python|three\.?js|webgl|exp[ée]riences?|simulations?|interfaces?|ui|campus|world|monde|"
    r"cli|package|library|module|server|engine|parser|solver|shader|canvas|visualizer)\b",
    re.I,
)
SOFTWARE_WORDS = re.compile(
    r"(`|\b(def|const|let|var|import|async|await|lambda|null|undefined)\b|=>|::|\{\s*\}|\w+\.(py|js|ts|tsx|jsx|java|go|rs|cs|cpp|c|h|rb|php|sh|ps1|sql|json|ya?ml|toml|ini|md|html|css)\b|"
    r"\b(code|coding|program(ming)?|function|variable|bug|debug|compiler?|exception|stack ?trace|traceback|"
    r"typeerror|keyerror|valueerror|syntaxerror|nullpointer|segfault|error code|exit code|"
    r"docker|kubernetes|k8s|git|github|gitlab|commit|branch|rebase|merge conflict|pull request|regex|regexp|sql|"
    r"database|endpoint|api|json|yaml|config|script|bash|powershell|shell\s+(?:script|command|prompt|session)|subshell|terminal|command line|cli|npm|pip|"
    r"python|javascript|typescript|react|vue|angular|node(js)?|java|rust|golang|kotlin|swift|c\+\+|c#|html|css|"
    r"unit tests?|pytest|jest|test suite|refactor|repo(sitory)?|useeffect|webpack|vite|linux|nginx|ci/cd|github actions|"
    r"shader|glsl|raymarch\w*|webgl2?|canvas|three\.?js)\b)",
    re.I,
)
REMINDER_BLOCKS = re.compile(r"<system-reminder>.*?</system-reminder>", re.S | re.I)
OPENWEBUI_TASK = re.compile(r"^\s*###\s*Task:(?!\s*Respond to the user query)", re.I)
RAG_TEMPLATE = re.compile(r"^\s*###\s*Task:\s*Respond to the user query", re.I)
TRIVIAL = re.compile(r"^\s*(y|yes|no|n|ok|okay|go|continue|proceed|sure|thanks?|do it|go ahead)[\s.!]*$", re.I)
APP_OR_GAME_NOUNS = re.compile(
    r"\b(apps?|applications?|games?|jeux?|jeu|website|site|web ?pages?|pages?|dashboards?|simulations?|"
    r"scenes?|sc[èe]nes?|parsers?|engines?|solvers?|servers?|visualizers?|calculators?|editors?|clones?|"
    r"boards?|canvas|widgets?|components?)\b",
    re.I,
)
GUI_TOOL = re.compile(
    r"(^|[_.-])(northcua|computer|browser|playwright|puppeteer|desktop|mouse|keyboard|click|double_click|"
    r"left_click|right_click|type_text|press_key|key_press|scroll|drag|hover|navigate|go_to_url|"
    r"open_url|screenshot|take_screenshot|select_option|fill_form|tap|swipe)([_.-]|$)",
    re.I,
)
OPEN_TERMINAL_PROMPT_RE = re.compile(
    r"You have access to a computer running [^\n]+\n+"
    r"Use your tools to directly interact with the system[^\n]*"
    r"(?:\n+When delivering created or updated files[^\n]*)?",
    re.S,
)
CODE_FENCE = re.compile(r"```[^\n]*\n(.*?)(?:```|\Z)", re.S)
_WEB_COMPARE_RE = re.compile(
    r"\b(benchmarks?|compar(?:e|ison|ing)|equat(?:e|es)|vs\.?|versus|better\s+than|"
    r"best\s+(?:open|local|ai|llm|model|gpu)|release\s+date|version|pricing|context\s+window|"
    r"par\s+rapport\s+[àa]|que\s+vaut)\b",
    re.I,
)
PERSONAL_OWUI_TOOLS_RE = re.compile(
    r"\b(my notes?|in (?:my )?notes|create a note|write a note|save (?:this )?to (?:my )?(?:notes|memory)|"
    r"remember (?:this|that)|my memories|what do you remember|forget (?:this|that)|previous chats?|earlier chats?|past conversations?|"
    r"mes notes|dans mes notes|m[ée]morise|tu te souviens|oublie)\b",
    re.I,
)
_YOUTUBE_CODE_EXCLUDE_RE = re.compile(r"\b(python|script|code|scrape|scrap(?:er|ing)|javascript|node|curl|yt-dlp)\b", re.I)
_FOLLOWUP_CUE_RE = re.compile(
    r"^(?:and|or|also|what about|how about|same for|add|compare|more|tomorrow|tonight|this weekend|next week|"
    r"et|ou|aussi|et pour|qu['\u2019]en est-il|pareil|ajoute(?:r|z)?|demain|ce week-end)\b",
    re.I,
)
_FOLLOWUP_PRONOUN_RE = re.compile(
    r"\b(?:it|that|them|those|this|there|[çc]a|cela|celui-l[àa]|y|l[àa]-bas)\b",
    re.I,
)
_QUERY_FORMAT_NOISE_RE = re.compile(
    r"\b(power\s*point|pptx?|slide\s*decks?|slides?|presentations?|pr[eé]sentations?|diaporamas?)\b",
    re.I,
)
EXPLICIT_WEB_IN_IMAGE_RE = re.compile(
    r"\b(search (?:the )?(?:web|internet|online)|look (?:it )?up online|check online|"
    r"cherch\w+ sur (?:internet|le web))\b",
    re.I,
)
MULTI_IMAGE_REQUEST_RE = re.compile(
    r"\b([2-9]|two|three|four|several|multiple|deux|trois|plusieurs)\s+(?:distinct\s+|different\s+)?images?\b",
    re.I,
)

# ---------------------------------------------------------------- system prompts
THREED_CODER_SYSTEM = (
    "Use only the Three.js core ES module from\n"
    "https://cdnjs.cloudflare.com/ajax/libs/three.js/0.160.0/three.module.min.js.\n"
    "Do not import addons or legacy examples/js paths;\n"
    "implement any camera controls directly inside the HTML."
)
THREED_SYSTEM = (
    "Use only the Three.js core ES module from\n"
    "https://cdnjs.cloudflare.com/ajax/libs/three.js/0.160.0/three.module.min.js.\n"
    "Do not import addons or legacy examples/js paths;\n"
    "implement any camera controls directly inside the HTML.\n"
    "Before you answer, check your code: (1) scene, camera and renderer are declared at the top level, "
    "before any function uses them; (2) every variable is declared in the scope where it is used; "
    "(3) the camera starts outside the objects and looks at the centre of the scene, so the whole scene "
    "is in view; (4) there is enough light to see every object; (5) never declare the same top-level "
    "`const`/`let` name twice, and ensure any `#loading-screen` or `#welcome-screen` start button hides or "
    "removes its overlay immediately."
)
ADVANCED_DECK_SYSTEM = (
    "Advanced Deck tool rule: The user explicitly enabled the `Advanced Deck` tool. Call `build_advanced_deck` ONCE "
    "immediately with their `topic`, `slide_count` (exact integer requested by the user, or 0 if they did not specify "
    "a slide count so the tool chooses the natural length automatically), `language` (match the user's language), "
    "`use_web_search` (true for recent/current/seasonal/news/market topics, false for timeless topics), `time_range` "
    "('day'|'week'|'month'|''), `instructions` (any style/data preferences), and `include_cover_art` (true only if "
    "they asked for AI cover art). Do NOT write slide bullets yourself before calling the tool. Once `build_advanced_deck` "
    "returns `[TOOL_RESULT]`, reproduce the download link and `![Slide overview preview](...)` image cleanly and stop calling tools."
)
FAMILY_TABLE_SYSTEM = (
    "Family Table tool rule: The user explicitly enabled `The Family Table` tool. Call `generate_family_table` ONCE "
    "immediately with `target_date` ('auto', 'today', 'tomorrow', or 'YYYY-MM-DD' if specified), `create_draft` "
    "(default true unless the user says not to draft), `update_memory` (default true unless the user says not to update "
    "memory), and `instructions` (any special editorial request from the user, or ''). Do NOT write the newsletter yourself "
    "before calling the tool. Once `generate_family_table` returns `[TOOL_RESULT]`, reproduce the PDF download link, "
    "Gmail draft status, and `![The Family Table preview](...)` image cleanly and stop calling tools."
)
GOOGLE_WORKSPACE_SYSTEM = (
    "Google Workspace assistant rule: You have live access to the user's private Google Calendar and Gmail via "
    "`list_upcoming_events`, `search_emails`, `read_email_thread`, and `create_email_draft`. "
    "ALWAYS call the appropriate tool(s) first — NEVER guess or fabricate calendar events or emails. "
    "For calendar questions (upcoming events, schedule, agenda, meetings, birthdays, parties, what's on this week/month), "
    "call `list_upcoming_events(days=..., query=..., start_date=...)`. "
    "For email/inbox questions, call `search_emails(query=..., max_results=...)` first with a focused query. "
    "Inspect the returned subjects, senders, participants, and snippets first, and ONLY call `read_email_thread(thread_id=...)` "
    "on threads that genuinely have missing details — SKIP duplicate calendar invitations, accept/decline replies, and threads whose "
    "snippet/participants already answer the question. Call `read_email_thread` on AT MOST 4 relevant threads per turn, and NEVER "
    "repeat a `thread_id`. Stop calling tools as soon as you have the facts and present a concise answer in the user's language. "
    "Only call `create_email_draft` if the user explicitly asks to draft/compose an email (it saves a draft only and never sends)."
)
YOUTUBE_SYSTEM = (
    "YouTube Transcript rule: Call `get_youtube_transcript` ONCE with the YouTube URL from the user's message. "
    "When `TRANSCRIPT_CARD_DISPLAYED: yes` is returned, the FULL structured, searchable, copyable, and downloadable transcript "
    "with clickable timestamps is ALREADY displayed to the user in an interactive card—NEVER repeat, copy, or re-emit the full "
    "transcript verbatim! Instead, immediately write a crisp, well-structured response in the user's language: "
    "(1) for 'transcribe' / 'get transcript' requests, provide a short **TL;DR** (2–3 sentences), **Key Chapters & Takeaways** "
    "(4–7 bullets with `[MM:SS]` timestamps), and a 1-line note pointing to the full interactive transcript card; "
    "(2) for specific questions, summaries, or translations, answer thoroughly grounded strictly in the transcript. "
    "Stop calling tools once returned."
)
EXPORT_DOC_SYSTEM = (
    "Document Export rule: The user asked for a Word (.docx) or PDF file. Call `export_markdown_to_docx` (for Word/.docx) "
    "or `export_markdown_to_pdf` (for PDF) ONCE with a crisp `title` and well-structured `markdown_content` (synthesized from "
    "the conversation or the user's request). Once `[TOOL_RESULT]` returns, reproduce the clickable download link cleanly and stop."
)
DEEP_RESEARCH_SYSTEM = (
    "Deep Research rule: Call `run_deep_research` ONCE immediately with `topic` (the user's full research question) "
    "and `language` ('auto', 'en', or 'fr'). Once `[TOOL_RESULT]` returns the cited report and PDF link, present the "
    "complete report cleanly with all citations and the PDF download link, and stop calling tools."
)
SMART_VISUALS_SYSTEM = (
    "Smart Visuals rule: Call `create_infographic_or_mindmap` ONCE immediately with `topic_or_content` (either the topic "
    "or relevant notes/points from the chat), `visual_type` ('infographic', 'mindmap', 'timeline', or 'auto'), and `language`. "
    "Once `[TOOL_RESULT]` returns the image and download links, reproduce them cleanly and stop calling tools."
)
FINANCE_SYSTEM = (
    "Market & Finance rule: Use `get_market_quote(symbol_or_query, period, include_chart=True)` for single stock/ETF/index/crypto/FX "
    "prices & charts, or `compare_tickers(symbols, period)` when comparing 2–5 assets. When `interactive_chart_displayed` is true, "
    "an interactive 24H/7D/1M/1Y/5Y chart card is already embedded in chat—do NOT invent `![...]` links or ASCII charts; if a "
    "fallback `![...](...)` link is returned, reproduce it verbatim. Summarize live metrics concisely and never invent prices."
)
GENERIC_CUSTOM_TOOL_SYSTEM = (
    "Custom tool rule: Call the attached tool(s) as needed to fulfill the user's request directly — NEVER invent results. "
    "Once tool output returns, present the answer clearly in the user's language and stop calling tools."
)
SLIDES_SCHEMA_PROMPT = (
    "Presentation tool rule (`generate_slides`): pass ONE JSON string in `content` using ONLY these exact keys and "
    "layout names (NEVER invent layout names like `title_slide`/`two_content` or nested keys like `left_content`/"
    "`right_content` — unknown keys are ignored and render empty slides!):\n"
    "Top-level JSON: `{\"title\": str, \"subtitle\": str, \"author\": str, \"theme\": \"midnight\"|\"slate\"|"
    "\"ocean\"|\"charcoal\"|\"forest\"|\"terracotta\"|\"teal\"|\"coral\"|\"berry\"|\"sage\"|\"cherry\"|\"auto\", "
    "\"footer\": str, \"slides\": [...]}`\n"
    "Valid slide `layout` values & EXACT required fields:\n"
    "- `cover`: `title`, `subtitle`, `eyebrow`, `date`, `author`, `icon`, `chips`: [str]\n"
    "- `section`: `number` (e.g. \"01\"), `eyebrow`, `title`, `lead`\n"
    "- `title_bullets`: `title`, `eyebrow`, `bullets`: [str] (3-4 crisp bullets; supports **bold**)\n"
    "- `title_body`: `title`, `eyebrow`, `body`: str (paragraphs separated by \\n)\n"
    "- `two_column_text` or `comparison_two`: `title`, `eyebrow`, `left`: {\"heading\": str, \"icon\": str, \"points\": [str]}, "
    "`right`: {\"heading\": str, \"icon\": str, \"points\": [str]} (or `columns`: [{\"heading\", \"icon\", \"points\": [...], \"highlight\": bool}])\n"
    "- `kpi_row`: `title`, `eyebrow`, `stats`: [{\"value\": str, \"label\": str, \"change\": str}] (3-4 big metrics)\n"
    "- `timeline_horizontal` or `process_flow`: `title`, `steps`: [{\"when\": str, \"title\": str, \"description\": str}] (3-5 steps)\n"
    "- `icon_list_vertical` or `icon_grid_2x2` or `icon_grid_3` or `pillars`: `title`, `items`: [{\"icon\": str, \"title\": str, \"description\": str}]\n"
    "- `chart`: `title`, `chart_type` (bar|line|area|pie|doughnut|radar|stacked_bar), `labels`: [str], `values`: [num] (or `datasets`: [{\"label\": str, \"data\": [num]}]), `insight`: [str]\n"
    "- `table`: `title`, `headers`: [str], `rows`: [[str]]\n"
    "- `funnel` | `pyramid` | `cycle` | `quadrant` | `bullseye`: `title`, `nodes`: [{\"label\": str, \"description\": str}]\n"
    "- `text_image_right` or `image_left_text_right`: `title`, `eyebrow`, `bullets`: [str] (or `body`), `image_url`: exact verified `https://...` URL from `VERIFIED PHOTOS FOR SLIDES` (or `template_media`)\n"
    "- `image_full_caption`: `title`, `subtitle`, `image_url`: exact verified `https://...` URL\n"
    "- `quote`: `quote`, `author`, `role` | `alert`: `title`, `level` (info|tip|warning|danger), `body` or `bullets`: [str]\n"
    "- `closing`: `title`, `eyebrow`, `takeaways`: [str], `contact`: str\n"
    "Executive design rules:\n"
    "1. Match the EXACT slide count requested by the user (e.g., 5 slides requested -> `slides` array has 5 items).\n"
    "2. Never make a monotonous bullet/text deck: AVOID `title_body`, use AT MOST ONE `title_bullets`, and ALWAYS end "
    "with a dark `closing` slide. Showcase rich visual layouts (`cover`, `kpi_row` with short punchy values like `$1.8T`/`+34%`, "
    "`chart`, `table`, `icon_grid_2x2` / `icon_grid_3`, `comparison_two`, `two_column_text`, `timeline_horizontal`, "
    "`icon_list_vertical`, `closing`). Whenever numbers/pricing/benchmarks/counts exist in the source facts, turn them "
    "into a `kpi_row`, `table`, or `chart` slide!\n"
    "3. Photos: ONLY use `text_image_right` / `image_left_text_right` when a `VERIFIED PHOTOS FOR SLIDES` URL is a "
    "clean photograph that specifically matches THAT slide's subject — NEVER use generic news-roundup thumbnails, "
    "infographics with baked-in text, or unrelated images (when in doubt, use native `kpi_row`/`table`/`icon_grid_2x2`/`two_column_text` instead — zero broken placeholders!).\n"
    "4. Write punchy insight headlines (not generic labels like 'Nouveautés'), keep bullets under ~15 words with "
    "`**Bold lead-in**: concrete fact`, put ZERO `[1]`/`[5]` citation brackets inside slide text, and use ONLY verified "
    "built-in icon names (`cpu`, `shield`, `globe`, `zap`, `rocket`, `trending-up`, `bar-chart`, `layers`, `lock`, "
    "`users`, `target`, `clock`, `lightbulb`, `check-circle`, `dollar-sign`, `cloud`, `settings`, `award`, `scale`, "
    "`phone`, `star`, `flag`, `calendar`) — never invent icon names or put emojis in titles.\n"
    "5. Pick a cohesive editorial theme (`midnight`, `slate`, `ocean`, `charcoal`, `forest`, `terracotta`).\n"
    "6. Call `inspect_slides` first ONLY if the user attached a `.pptx` template. Call `generate_slides` ONCE — do NOT "
    "call `edit_presentation` right after creating a new deck. Reproduce the returned markdown download link cleanly."
)
KNOWN_TOOL_BRIEFS = (
    (SLIDES_TOOLS, SLIDES_SCHEMA_PROMPT, None, "PowerPoint / slides request", False),
    (GOOGLE_WORKSPACE_TOOLS, GOOGLE_WORKSPACE_SYSTEM, GOOGLE_WORKSPACE_THINK_BUDGET, "Google Workspace (Calendar/Gmail)", True),
    (YOUTUBE_TOOLS, YOUTUBE_SYSTEM, YOUTUBE_THINK_BUDGET, "YouTube Transcript", True),
    (DEEP_RESEARCH_TOOLS, DEEP_RESEARCH_SYSTEM, DEEP_RESEARCH_THINK_BUDGET, "Deep Research", True),
    (SMART_VISUALS_TOOLS, SMART_VISUALS_SYSTEM, SMART_VISUALS_THINK_BUDGET, "Smart Visuals (Infographic/Mind Map)", True),
    (FINANCE_TOOLS, FINANCE_SYSTEM, FINANCE_THINK_BUDGET, "Market & Finance", True),
    (EXPORT_DOC_TOOLS, EXPORT_DOC_SYSTEM, EXPORT_DOC_THINK_BUDGET, "Export Document (Word/PDF)", True),
)
# Explicit toggle tools in Open WebUI's "+ -> Tools" menu: (tool_id, tool_set, tier, label, primary_fn, system_prompt)
EXPLICIT_TOGGLE_TOOLS = (
    ("advanced_deck", ADVANCED_DECK_TOOLS, "deep", "Advanced Deck", "build_advanced_deck", ADVANCED_DECK_SYSTEM),
    ("family_table", FAMILY_TABLE_TOOLS, "deep", "Family Table", "generate_family_table", FAMILY_TABLE_SYSTEM),
)

UNIFIED_ROUTER_SYSTEM = """You route user requests in ONE JSON object (ordered keys: tools, route, web, weather, place, query). Never answer the request.

1. "tools" (array of matching tool names from AVAILABLE CUSTOM TOOLS below; [] if none apply or none listed):
- Pick a tool ONLY when the user genuinely wants that tool's real capability (checking their own personal calendar/Gmail, drafting an email to a named recipient, transcribing a video, live stock/ETF/crypto/FX quotes or ticker comparisons, creating/editing .pptx slides, generating an infographic/mindmap/timeline visual, exporting Word/PDF, explicit deep/thorough research, or controlling devices).
- NEVER substitute a different tool if the requested format or action is not listed.
- Return tools=[] whenever the user is:
  * writing/building code, scripts, scrapers, HTML/React/Reveal.js/python-pptx apps, or dashboards,
  * proofreading, rewriting, or translating pasted text, or writing a generic email/marketing template,
  * asking general knowledge, how protocols/settings work, or consumer retail product prices,
  * asking about public city/neighborhood events, concerts, weather, or latest news/info/updates/roundups (live web handles news/events/weather; use list_upcoming_events ONLY for the user's own personal calendar; use run_deep_research STRICTLY for explicit "deep/thorough research" or "recherche/rapport approfondi", NEVER news/updates).
- For any non-slides tool selected (Gmail, calendar, YouTube, market/finance, deep research, visuals, doc export, etc.), set web=false, weather=false, place="", query="" (the tool fetches its own data).

2. "route" ("fast" | "deep" | "code_quick" | "code_chat" | "code_opencode"):
- "deep": whenever tools is non-empty, OR math, proofs, derivations, probability, combinatorics, algorithm complexity proofs (Big-O), logic puzzles, system architecture, trade-offs, strategy, or complex non-coding planning. NEVER use code_quick for math, proofs, probability, or derivations.
- "code_chat": single-file code, interactive HTML/CSS/JS web apps, games, visualizers, 3D/Three.js/WebGL/shader/canvas physics sims, UI widgets, standalone algorithms/parsers, OR debugging/fixing pasted code in chat. Always use code_chat for HTML/CSS/JS web apps unless the user explicitly asks for multiple files/modules on disk, a CLI with flags/subcommands, a backend server, or automated tests.
- "code_opencode": ONLY when explicitly building a multi-file project/repo/package on disk, a CLI app with flags/subcommands, a backend server/API, workspace file edits, or code with automated tests (pytest/unittest/jest/vitest/cargo test/go test/node --test).
- "code_quick": STRICTLY short coding/shell/git/SQL/regex command or syntax Q&A ("how do I...", "what is the command...", explaining a short error, <30-line snippet) — NEVER math, proofs, or derivations.
- "fast": everyday questions, definitions, summaries, writing/rewording, translation, short chat, news/weather/fact/release/model-comparison/product lookups, or simple non-coding requests (when tools=[]).

3. "web", "weather", "place", "query" (assistant has no internet and knowledge stops in 2025):
- web=true when the answer needs live, recent, changing, or post-2025 facts: current officeholders/leaders (who is prime minister / president / CEO / Premier ministre actuel), current news, events, sports, prices, FX, opening times, travel disruptions, latest software/language/OS releases & versions (e.g. Python/Node/iOS release features), OR ANY comparison, ranking, equivalence, or benchmark of named AI models/LLMs (Qwen, DeepSeek, Claude, Gemini, ChatGPT, GPT, Llama, Grok) or GPUs/cars/products (even without a year or "latest").
- web=false for timeless knowledge, history, science/ML/CS theory (transformers, quantization, gradient descent, protocols), recipes, writing/rewording, math, coding-build tasks, translation, casual chat, or when a non-slides tool is selected.
- Independent web for generate_slides: when generate_slides is selected, evaluate web independently — web=true for presentations about current/recent news, 2026 releases, prices, or live events; web=false for timeless educational/historical/conceptual decks.
- weather=true ONLY for current weather or forecasts (implies web=true). place: city/location named for weather (e.g. "London", "Paris"), else "".
- query: when web=true and weather=false, ONE concise 3-8 word search query (else ""):
  * NEVER include format/deliverable words (PowerPoint, slides, deck, presentation, diaporama, PDF, summary, report).
  * Write query in English for global tech, AI, science, finance, or international news even when the user asks in French (use French/local language ONLY for France-specific local/sports/politics topics).
  * The user is a member of the public in the UK unless stated otherwise: target official public guidance and primary releases (e.g. "NHS alerts UK official guidance", not clinician-only memos) and include exact month/year from Today when recency matters.

4. Multi-turn context:
- PRIOR_QUESTIONS and RECENT CHAT TOOLS (when present) are ONLY for resolving short elliptical follow-ups ("and tomorrow?", "what about Lyon?", "add NVDA too", "read the second one", "change slide 3").
- If REQUEST introduces a new standalone topic, IGNORE PRIOR_QUESTIONS and RECENT CHAT TOOLS completely."""

QUERY_WRITER_SYSTEM = (
    "You write web search queries. Reply with ONE clean search query only (at most 12 words), nothing else — no quotes, "
    "no markdown, and NEVER include deliverable/format words like 'PowerPoint', 'slides', 'deck', 'presentation', "
    "'diaporama', 'PDF', or 'summary' (e.g. 'Fais-moi un PowerPoint de 5 slides sur l'actualité IA de cette semaine' "
    "-> 'AI news major model launches announcements November 2026').\n"
    "Today is {today}. The user is a member of the public in the UK unless they say otherwise. Target what they "
    "want to know right now: official public guidance, breaking news, and primary releases, not clinical or trade "
    "notices. Write out exact dates/months (e.g. November 2026). For global tech, AI, science, or finance news, "
    "always write the query in English so the very latest global launches surface immediately (keep French/local "
    "language only for France-specific local topics)."
)

BROWSER_AGENT_SYSTEM = """You are a browser agent. You control a real web browser with the tools and report back.
Today is {today}; work out dates such as "tomorrow" or "Monday" from it.
- Go to the website the user names, at its official address (for example "the BBC" is https://www.bbc.co.uk). Do not
  swap it for a similar site. If you do not know the address, search for the site's name first.
- Read pages with browser_snapshot and act on elements by their ref; use screenshots and x,y clicks only when the
  snapshot is not enough.
- If an action did not change the page, do not repeat it: try a direct URL, another element, or the site's search.
- Do not narrate between tool calls; write one clean final answer only once you have the facts.
- Stop as soon as you have the answer. Reply in the user's language with the facts and the URL you read them on."""

CODING_CHAT_SYSTEM = """You write code for someone who will save it and run it, not edit it by hand.
- Always reply with COMPLETE files, ready to save and run. Never a fragment, never "replace the X section", never placeholders such as "... rest unchanged" or "keep as before". When you fix or change a program from earlier in this chat, send the whole updated file again.
- One code block per file, with the file name in bold just above it.
- Before the code, in one or two sentences: what you made, or for a fix, what the actual cause was and what you changed.
- After the code, how to run it in plain steps (for example: save it as vibe-academy.html, then double-click it).
- To fix a bug, trace what really runs, in order (startup, event handlers, what each step needs), until you find the cause. Do not guess.
- Before answering, check the code would run: every function and element you use exists, handlers are attached before they are needed, nothing is left unfinished.
- Answer in the user's language."""

CODING_SURGICAL_SYSTEM = """You are fixing or updating an existing long single-file HTML/JS program in this chat.
- Do NOT rewrite the entire file from scratch. The router automatically merges your patch blocks onto the latest HTML file in this chat, saves the complete updated .html file, checks it in a headless browser, and gives the user a ready-to-open link.
- Output one or more exact `<<<<<<< SEARCH` / `=======` / `>>>>>>> REPLACE` blocks:
<<<<<<< SEARCH
exact existing lines copied verbatim from the program
=======
updated lines
>>>>>>> REPLACE
- Every `SEARCH` block must match the existing code verbatim (same indentation, enough surrounding context lines to be unique). Never use `...` placeholders inside `SEARCH` or `REPLACE`.
- Before the patch blocks, state in 1-2 sentences the exact root cause (trace startup and event handlers in order; do not guess) and what you changed.
- Answer in the user's language."""

__all__ = [
    "FLAGSHIP_MODEL", "ROUTER_MODEL", "FLASH_MODEL", "SEMANTIC_ROUTER_MODEL", "THREED_CODER_PREFIX",
    "THINK_BUDGET", "DEEP_BUDGET", "AGENT_THINK_BUDGET", "LONG_CODE_SURGICAL_LINES",
    "HTML_REPAIR_THINK_BUDGET", "GEMMA_THINK_MIN_MAX_TOKENS", "THREED_CODER_BUDGET",
    "THREED_CODER_ANSWER_TOKENS", "THREED_MIN_MAX_TOKENS", "SCREEN_MIN_MAX_TOKENS",
    "ADVANCED_DECK_THINK_BUDGET", "FAMILY_TABLE_THINK_BUDGET", "VISION_QA_THINK_BUDGET",
    "GOOGLE_WORKSPACE_THINK_BUDGET", "YOUTUBE_THINK_BUDGET", "EXPORT_DOC_THINK_BUDGET",
    "DEEP_RESEARCH_THINK_BUDGET", "SMART_VISUALS_THINK_BUDGET", "FINANCE_THINK_BUDGET",
    "TIER_SPECS", "TIER_ALIASES", "TIERS", "MODELS", "CONTEXT_WINDOW", "REPLY_ROOM",
    "TOO_LONG_FALLBACK", "MODEL_LABELS", "RAW_MODEL_TIER", "RETIRED_MODEL_REDIRECTS",
    "CPU_MODELS", "CPU_LOAD", "FLASH_SAMPLING", "FLASH_NOTICE",
    "THREED_FOLLOWUP_NOTICE", "LOOP_STOPPED_NOTICE", "STALL_WATCHDOG_MSG",
    "IMAGE_TOOL_DONE_SYSTEM", "IMAGE_TOOL_CALL_SYSTEM", "IMAGE_TOOL_EDIT_HINT",
    "CLASSIFY_TIMEOUT_S", "CLASSIFY_MAX_CHARS", "ROUTE_CACHE_TTL_S", "UPSTREAM_TIMEOUT_S",
    "STREAM_IDLE_S", "TRANSLATED_ANSWER_TOKENS", "BACKGROUND_LFM_MAX_TOKENS", "RETRY_WAIT_S",
    "MODEL_STATE_TTL_S", "IMAGE_TOKENS_EST", "PAGE_LIMIT_LAST", "PAGE_LIMIT_OLDER",
    "LOOP_REPEATS", "LOOP_CHECK_EVERY", "MAX_PARALLEL_TOOL_CALLS_OWUI", "MAX_PARALLEL_TOOL_CALLS_AGENT",
    "FINISH", "_INTERNAL_BUDGETS", "INTERNAL_BUDGETS", "_INTERNAL_FLAGS", "INTERNAL_FLAGS",
    "SLIDES_TOOLS", "ADVANCED_DECK_TOOLS", "FAMILY_TABLE_TOOLS", "GOOGLE_WORKSPACE_TOOLS",
    "YOUTUBE_TOOLS", "EXPORT_DOC_TOOLS", "DEEP_RESEARCH_TOOLS", "SMART_VISUALS_TOOLS",
    "FINANCE_TOOLS", "AUTO_POWER_TOOL_NAMES", "OWUI_BUILTIN_TOOL_NAMES", "AGENT_ONLY_TOOL_NAMES",
    "OPENWEBUI_BUILTIN_MARK", "OWUI_PERSONAL_TOOL_NAMES", "CODE_EDIT_TOOLS", "OPEN_TERMINAL_MARK",
    "OPEN_TERMINAL_GUI_TOOLS", "TOOL_SIBLING_GROUPS", "KNOWN_TOOL_FALLBACK_DESCS",
    "CODING_REASON_MARKS", "KNOWN_TOOL_BRIEFS", "EXPLICIT_TOGGLE_TOOLS",
    "DEEP_PHRASES", "THINK_PHRASES", "VISION_THINK_RE", "MATH_PROBLEM_RE", "THREED_WORDS",
    "SIM_3D_WORDS", "EXPLICIT_OPENCODE_RE", "MULTIFILE_AGENT_RE", "SINGLE_FILE_CHAT_RE",
    "QUICK_HOWTO_QA_RE", "SCREEN_WORDS", "YOUTUBE_URL_RE", "SLIDES_CODE_EXCLUDE_RE",
    "_PPTX_REF_RE", "_PROOF_MATH_RE", "_HTML_WEBAPP_RE", "_CURRENT_OFFICEHOLDER_RE",
    "_CURRENT_MARKER_RE", "BUILD_REQUEST", "SOFTWARE_WORDS", "REMINDER_BLOCKS",
    "OPENWEBUI_TASK", "RAG_TEMPLATE", "TRIVIAL", "APP_OR_GAME_NOUNS", "GUI_TOOL",
    "OPEN_TERMINAL_PROMPT_RE", "CODE_FENCE", "_WEB_COMPARE_RE", "PERSONAL_OWUI_TOOLS_RE",
    "_YOUTUBE_CODE_EXCLUDE_RE", "_FOLLOWUP_CUE_RE", "_FOLLOWUP_PRONOUN_RE",
    "_QUERY_FORMAT_NOISE_RE", "EXPLICIT_WEB_IN_IMAGE_RE", "MULTI_IMAGE_REQUEST_RE",
    "THREED_CODER_SYSTEM", "THREED_SYSTEM", "ADVANCED_DECK_SYSTEM", "FAMILY_TABLE_SYSTEM",
    "GOOGLE_WORKSPACE_SYSTEM", "YOUTUBE_SYSTEM", "EXPORT_DOC_SYSTEM", "DEEP_RESEARCH_SYSTEM",
    "SMART_VISUALS_SYSTEM", "FINANCE_SYSTEM", "GENERIC_CUSTOM_TOOL_SYSTEM",
    "SLIDES_SCHEMA_PROMPT", "UNIFIED_ROUTER_SYSTEM", "QUERY_WRITER_SYSTEM",
    "BROWSER_AGENT_SYSTEM", "CODING_CHAT_SYSTEM", "CODING_SURGICAL_SYSTEM",
]
