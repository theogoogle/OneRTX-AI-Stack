@echo off
rem Claude Code on local models: LM Studio (Qwen4-35B-A3B UD-Q4_K_XL, 256K ctx, ~37 tok/s) through the router on 127.0.0.1:4000.
rem Plain "claude" is unaffected and keeps using your Anthropic account.
rem In a session:  /model local-auto   router decides: coding -> Qwen 4 thinking on, everyday questions -> Gemma
rem                /model local-code   Qwen 4, never think         /model local-think  Qwen 4, always think (16K/8K cap)
rem                /model local-deep   Pro (Qwen 4 35B-A3B, 256K)  /model local-fast   Flash (GPU) (Gemma 4)
rem                /model local-3d     3D Coder (Three.js)         /model local-screen NorthCUA-Nano (screenshots)
rem                local-fast / local-3d / local-screen are not tuned for Claude Code's tools: expect rough edges.
rem Session size: 256K native for Qwen4-35B-A3B (auto-compact at 220K).
setlocal
set "ANTHROPIC_BASE_URL=http://127.0.0.1:4000"
set "ANTHROPIC_AUTH_TOKEN=local"
set "ANTHROPIC_MODEL=local-auto"
set "ANTHROPIC_DEFAULT_OPUS_MODEL=local-auto"
set "ANTHROPIC_DEFAULT_SONNET_MODEL=local-auto"
set "ANTHROPIC_DEFAULT_HAIKU_MODEL=local-background"
set "CLAUDE_CODE_SUBAGENT_MODEL=local-auto"
set "CLAUDE_CODE_MAX_CONTEXT_TOKENS=262144"
set "CLAUDE_CODE_AUTO_COMPACT_WINDOW=220000"
set "CLAUDE_CODE_MAX_OUTPUT_TOKENS=32768"
set "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1"
rem Instructions: shared core + Git Bash section, built by AI\open-terminal\build-agent-instructions.ps1
claude --append-system-prompt-file "%USERPROFILE%\AI\open-terminal\claude-config\CLAUDE.md" %*
