# OneRTX-AI-Stack

[![Clean Windows CI](https://github.com/theogoogle/OneRTX-AI-Stack/actions/workflows/ci-clean-windows.yml/badge.svg)](https://github.com/theogoogle/OneRTX-AI-Stack/actions/workflows/ci-clean-windows.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> **A full, private local AI workstation running on a single 12 GB consumer RTX GPU + 64 GB RAM (Windows 11).**

Built around a **zero-dependency Python stdlib router** speaking both OpenAI (`/v1/chat/completions`, `/v1/images/*`, `/v1/audio/speech`) and Anthropic (`/v1/messages`) APIs, **OneRTX-AI-Stack** turns one endpoint (`http://127.0.0.1:4000`) into an intelligent multi-model orchestrator for **Open WebUI**, **Open Code**, **Claude Code**, and any OpenAI-compatible SDK.

---

## Architecture

```mermaid
flowchart TD
    Clients["Clients: Open WebUI (:8282) · Mobile (Tailscale) · Open Code · Claude Code · OpenAI SDKs"] --> Router["Smart Router (:4000, Python 3.12 stdlib)"]

    subgraph CPU["Always-Loaded CPU Models (Zero GPU Swap)"]
        LFM["lfm3-1.7b Q8_0 (16K): Isolated Housekeeping (Titles, Tags, Follow-Ups)"]
        Q4B["qwen3.5-4b UD-Q4_K_XL (32K): Unified 5-Way Router (206/206), CPU Flash & Memory"]
    end

    subgraph GPU["Single-Slot 12 GB GPU Pool (Swap-Guarded)"]
        Gemma["⚡⚡ Flash GPU: gemma-4-12b-it-qat (192K, Vision + Opt-In Think)"]
        Qwen4["🧠 Pro / 💻 Coding: qwen4-35b-a3b UD-Q4_K_XL + mmproj-BF16 (262K, q8_0 KV, ~37 tok/s)"]
        NorthCUA["🖥️ Computer Use: northcua-nano 9B (128K, GUI & Browser)"]
        Coder3D["🧊 3D Coder: qwen3.5-4b-3d-coder (Three.js / WebGL)"]
        Comfy["🎨 ComfyUI (:8188): Qwen-Image-2.1 int8"]
        TTS["🎙️ Voice Studio (:8945): Qwen3-TTS 1.7B + Chatterbox"]
    end

    subgraph Tools["Sidecars & Open WebUI Power Tools"]
        Web["Live Tavily Web Search + Open-Meteo 7-Day Weather + Rich UI"]
        HTML["HTML App Server (:4001) + Headless Chromium Self-Repair"]
        Agents["Open Terminal (:8940) + MCPs (scene3d, pptx_studio)"]
        GUI["Playwright MCP (:8931/:8932) + NorthCUA Desktop HUD (:8933)"]
        Power["Decks (.pptx) · Deep Research · Finance · Workspace · Smart Visuals · Broadsheet"]
    end

    Router --> CPU
    Router --> GPU
    Router --> Tools
```

---

## Quick Start (Windows 11)

`install.ps1` checks what is already installed (`git`, Python 3.12, Node.js LTS, `uv`, LM Studio, plus optional `ffmpeg` / LibreOffice), installs missing tools cleanly via `winget`, creates isolated venvs, generates fresh local secrets, and deploys your selected modules idempotently:

```powershell
git clone https://github.com/theogoogle/OneRTX-AI-Stack.git
cd OneRTX-AI-Stack

# Interactive module picker (or pass flags below):
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

### Modular Install Flags

| Flag | What it installs |
|---|---|
| *(default Core)* | Zero-dep Router (`:4000`), LM Studio presets, Open WebUI (`:8282`), HTML Server (`:4001`), Token Ledger, unit test suite |
| `-WithPowerTools` | `Simple Deck` & `Advanced Deck` (`.pptx`), Deep Research, Live Market & Finance, Smart Visuals, YouTube Transcript, Word/PDF Export, Google Workspace, Adaptive Memory |
| `-WithCodingAgents` | Open Terminal (`:8940`), OpenCode & Claude Code configs (`Qwen4-35B-A3B` `262K` native ctx, `8K` per-turn think cap, native BF16 vision), `claude-local`, `scene3d` & `pptx_studio` MCPs |
| `-WithComputerUse` | Playwright MCP (`:8931`/`:8932`) + keep-alive, NorthCUA Windows desktop & browser harness presets (`:8933`) |
| `-WithImages` | ComfyUI launcher, `extra_model_paths.yaml`, Qwen-Image-2.1 prompt enhancer |
| `-WithVoice` | Podcast & Story Voice-Cloning Studio (`:8945`, Qwen3-TTS 1.7B + Chatterbox Multilingual + `-16 LUFS` MP3 mastering) |
| `-WithBroadsheet` | Scheduled daily 1-page PDF broadsheet newspaper pipeline (`family-table/` with generic `config.example.json`) |
| `-All` | Installs every module above |

Useful flags for scripted or sandbox runs: `-SkipModels`, `-SkipSystemInstalls`, `-SkipScheduledTask`, `-InstallDir <path>`, `-RouterPort <port>`, `-WebUIPort <port>`, `-TailscaleHost <hostname>`, `-CheckOnly`, `-NonInteractive`.

### Verify Everything Offline / With Mock LM Studio

```powershell
python -I -X utf8 .\verify.py --install-dir "$env:USERPROFILE" --mock-lmstudio --run-unit-tests
```

Start or heal all configured services at any time:
```powershell
powershell -ExecutionPolicy Bypass -File %USERPROFILE%\.lmstudio\scripts\start-llm-stack.ps1
```

---

## What It Can Do

- **Unified Static-Prefix 5-Way Router (`206/206 = 100%` benchmarked on `qwen3.5-4b`):** One invariant-prefix CPU call (with a 60 s shared cache across `/route-check`, `decide()`, and live web filtering — `web_decision_ms: 0` downstream, zero GPU KV-cache wipes) handles dynamic Open WebUI tool discovery (`58/58`, `0/22` false positives, `3/3` unseen tools), coding/OpenCode shape (`32/32`), general reasoning tier (`36/36`), live web/weather classification (`50/50`), multi-turn follow-ups (`15/15`), and search query writing (`15/15`).
- **Smart Warm-Stay + Native OpenCode Dispatch:** Everyday `Smart` turns and quick coding Q&A stay fast on warm non-thinking **Qwen4 35B-A3B** (zero VRAM swap, `warm-qwen4` badge, analytical vision auto-promoted to `deep`) or **Gemma 4 12B** on cold GPU; single-file logic/UI apps, complex reasoning, and 3D/physics simulations run on **Qwen4 35B-A3B (`UD-Q4_K_XL` + `mmproj-BF16`, `262K` ctx, `q8_0` KV)** with `16K` `<think>`; multi-file repos and test-verified builds automatically dispatch to **🧑‍💻 Open Code** (`262K` ctx, `8K` per-turn think cap) via `/route-check`.
- **Up-to-Date Live Web Search & Weather (`50/50` benchmarked on `qwen3.5-4b`):** Triggers automatically for news, local events, schedules, prices, and fast-moving AI/software/hardware comparisons while keeping timeless science/CS theory offline. Uses pipelined 3.0 s wall-clock image collection (skipped on text/research calls), clickable favicon citations, 7-day **Open-Meteo** weather cards, and standalone `custom.css` (`10–21 ms` Open WebUI boot patching).
- **HTML App Server + Adaptive Headless Chromium Self-Repair:** Complete HTML/JS outputs save automatically to `:4001`, run through adaptive `html_check.js` in headless Chromium (55%–70% faster), auto-repair JS/overlay errors in 1 surgical `SEARCH/REPLACE` pass, and use surgical diff patches for follow-ups.
- **Computer Use (`NorthCUA-Nano 9B`):** Persistent Playwright browser control (`:8931`/`:8932` with page compression, transient LLM retry, and loop guards) and native Windows 11 desktop automation (`:8933` `ExclusiveServer`) guarded by an on-screen Allow/Deny popup, capture-excluded border HUD, Win32 Kill-On-Close Job Objects, and hardware `STOP` / `F8` emergency stop.
- **Local Images, Voice Cloning & Slide Studios:** ComfyUI (`Qwen-Image-2.1`) generation & conversational photo editing; `Qwen3-TTS` / `Chatterbox` EN/FR voice cloning; fast JSON-based `Simple Deck` (`.pptx`) and Vision-QA polished `Advanced Deck`; plus private **Deep Research**, **Live Market & Finance**, **Smart Visuals**, **YouTube Transcript**, **Word/PDF Export**, **Google Workspace**, and **Adaptive Long-Term Memory**.
- **Built-in Reliability & Security:** Modular 4-file stdlib router (`router.py`, `router_prompts.py`, `router_protocol.py`, `router_gpu.py`) with a deadlock-free single-Condition GPU state machine (CPU tiers never block on or evict GPU), CPU **⚡ Flash (CPU)** GPU-busy fallback, streaming parallel tool-call loop guard, empty-after-thinking recovery, instant client-disconnect abort, `local_guard` SSRF/DNS-rebinding protection (`127.0.0.1` only), a CSV Token Ledger with `<1 ms` Open WebUI Analytics sync, and a 78-test offline stdlib `unittest` CI suite.

---

## Models Used (`models.json`)

| Tier | Model Key | Quantization | Placement | Context | Role |
|---|---|---|---|---|---|
| `background` | `lfm3-1.7b` | `Q8_0` | CPU (always loaded) | 16K | Isolated housekeeping (titles, tags, follow-ups; 0 VRAM, skips GPU locks) |
| `flash` / router | `qwen3.5-4b` | `UD-Q4_K_XL` | CPU (always loaded) | 32K | Unified 5-way router (`206/206 = 100%`: tools, coding/OpenCode, tier, web, weather, query), GPU-busy chat fallback, memory |
| `fast` | `gemma-4-12b-it-qat` | Unsloth `UD-Q4_K_XL` + `F32` `mmproj` | Full GPU (~53–55 tok/s) | 192K | Everyday chat (cold GPU / explicit `fast`), vision, image-gen tools, web-grounded answers, opt-in thinking |
| `deep` / `pro` / `think` / `code` | `qwen4-35b-a3b` | Unsloth `UD-Q4_K_XL` + `mmproj-BF16` (`q8_0` KV) | Hybrid GPU/CPU MoE (~37 tok/s) | 262K | Unified flagship: complex reasoning, single-file apps, 3D simulations, Open Code & Claude Code (`8K` agent / `16K` chat think), power tools, no-swap Vision QA & warm-stay non-thinking chat |
| `screen` | `northcua-nano` | `Q4_K_S` (9B VLM) | GPU (~73 tok/s) | 128K | Browser Use (`:8931`/`:8932`) & Desktop Use (`:8933`) |
| `3d` | `qwen3.5-4b-3d-coder` | `Q8_0` | GPU | 128K | Dedicated Three.js / WebGL scenes (`3d` tier & `scene3d` MCP) |
| `image` | `Qwen-Image-2.1` | `int8` (ComfyUI) | GPU | — | Local image generation & conversational/reference photo editing |
| `voice` | `Qwen3-TTS-1.7B` & `Chatterbox` | FP16/BF16 (sidecar) | GPU | — | EN/FR voice cloning & `-16 LUFS` mastered narration |

See [`models.json`](models.json) for exact Hugging Face repositories and filenames.

---

## Testing in Windows Sandbox (Optional)

If **Windows Sandbox** is enabled on Windows 11 Pro, double-click [`sandbox/OneRTX-Sandbox.wsb`](sandbox/OneRTX-Sandbox.wsb) to open a disposable Windows desktop with this repo mounted read-only and run:
```powershell
.\install.ps1 -WithPowerTools -SkipModels -NonInteractive
```

Clean-VM Continuous Integration runs on every push via [`.github/workflows/ci-clean-windows.yml`](.github/workflows/ci-clean-windows.yml) (`windows-latest`), testing `-CheckOnly`, clean installation, idempotent re-execution, `py_compile`, core unit tests, security origin guards, and live router endpoints against a mock LM Studio backend.

---

## License

MIT — see [`LICENSE`](LICENSE). Contributions welcome via [`CONTRIBUTING.md`](CONTRIBUTING.md).
