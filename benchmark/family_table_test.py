"""
Offline & deterministic test suite for the 100% local Family Table pipeline.
Uses strictly generic fixture data (no personal info) so it is safe to sync to Git.

Run:
  python -I -X utf8 %USERPROFILE%\\.lmstudio\\benchmark\\family_table_test.py
"""
from __future__ import annotations

import email
import email.header
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

HOME = Path.home()
FT_DIR = HOME / "AI" / "family-table"
SCRIPTS_DIR = HOME / ".lmstudio" / "scripts"
for p in (str(FT_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import google_connector as gc  # noqa: E402
import pipeline as ft  # noqa: E402
import router  # noqa: E402


def _example_cfg() -> dict:
    return json.loads((FT_DIR / "config.example.json").read_text(encoding="utf-8"))


def _sample_met(is_weekend: bool = False) -> dict:
    if is_weekend:
        return {
            "file_date": "2026-12-11",
            "date_long": "Friday 11 December 2026",
            "subject_date": "Fri 11 Dec",
            "dow_idx": 5,
            "is_weekend": True,
            "edition_type": "weekend",
            "edition_title": "The Weekend Family Table",
            "edition_label": "Breakfast edition",
            "week_title": "The weekend ahead",
            "next_edition": "Monday, 7:45 am",
            "children": [
                {"name": "Child One", "tag": "Age 10 · Year 6"},
                {"name": "Child Two", "tag": "22 months"},
            ],
            "week_days": [
                {"iso": "2026-12-11", "day": "FRI", "num": "11", "weekday": "Friday", "default_pickup": "Parent A", "at8": "9°", "at8_rain": None},
                {"iso": "2026-12-12", "day": "SAT", "num": "12", "weekday": "Saturday", "default_pickup": "", "at8": "8°", "at8_rain": "40% rain"},
                {"iso": "2026-12-13", "day": "SUN", "num": "13", "weekday": "Sunday", "default_pickup": "", "at8": "7°", "at8_rain": None},
                {"iso": "2026-12-14", "day": "MON", "num": "14", "weekday": "Monday", "default_pickup": "Parent A", "at8": "6°", "at8_rain": None},
            ],
            "weather": {
                "high": "10°",
                "summary": "Sunny intervals",
                "at8": "7°",
                "rain": "10%",
                "sunrise": "7:55 am",
                "sunset": "3:52 pm",
                "tomorrow": "Sat 10° Sunny · Sun 8° Showers",
                "source": "Met Office · London",
            },
        }
    return {
        "file_date": "2026-12-07",
        "date_long": "Monday 7 December 2026",
        "subject_date": "Mon 7 Dec",
        "dow_idx": 1,
        "is_weekend": False,
        "edition_type": "weekly",
        "edition_title": "The Weekly Family Table",
        "edition_label": "Breakfast edition",
        "week_title": "The week ahead",
        "next_edition": "Friday, 7:45 am",
        "children": [
            {"name": "Child One", "tag": "Age 10 · Year 6"},
            {"name": "Child Two", "tag": "22 months"},
        ],
        "week_days": [
            {"iso": f"2026-12-{7 + i:02d}", "day": d, "num": str(7 + i), "weekday": w, "default_pickup": p, "at8": f"{7 + (i % 3)}°", "at8_rain": ("40% rain" if d == "WED" else None)}
            for i, (d, w, p) in enumerate([
                ("MON", "Monday", "Parent A"),
                ("TUE", "Tuesday", "Parent B"),
                ("WED", "Wednesday", "Parent A"),
                ("THU", "Thursday", "Parent B"),
                ("FRI", "Friday", "Parent A"),
                ("SAT", "Saturday", ""),
                ("SUN", "Sunday", ""),
            ])
        ],
        "weather": {
            "high": "8°",
            "summary": "Sunny",
            "at8": "3°",
            "rain": "under 5%",
            "sunrise": "7:50 am",
            "sunset": "3:53 pm",
            "tomorrow": "Tue 9° cloudy · Wed 8° rain · Thu 7° dry · Fri 9° dry",
            "source": "Met Office · London",
        },
    }


def _sample_edition(is_weekend: bool = False) -> dict:
    met = _sample_met(is_weekend)
    if is_weekend:
        week = [
            {"day": "FRI", "num": "11", "text": "Swimming club at 4:00 pm.", "pickup": "Parent A"},
            {
                "day": "SAT",
                "num": "12",
                "text": "Morning sports club 10:00–11:30. Open afternoon under sunny skies. **Suggestion:** Visit Kew Gardens for a crisp riverside stroll.",
            },
            {
                "day": "SUN",
                "num": "13",
                "text": "Family lunch at 1:00 pm. Showers late afternoon. **Suggestion:** Cosy afternoon visit to a nearby indoor museum.",
            },
            {"day": "MON", "num": "14", "text": "Back to school. Spelling check and PE.", "pickup": "Parent A"},
        ]
        town = [
            {
                "title": "Historic Castle and Hall",
                "text": "Historic mansion and medieval hall. **Open Sat–Sun, winter season Nov – Mar, 10:00–16:00.** Free with your membership.",
                "where": "Heritage Pass · Greenwich",
            },
            {
                "title": "City Science Space Show",
                "text": "Hands-on rocket exhibits for ages 5–10. **Runs 15 Nov – 10 Jan.**",
                "where": "Central Museum District",
            },
            {
                "title": "Riverside Winter Trail",
                "text": "Riverside lantern walk for all ages. **Runs 20 Nov – 3 Jan.**",
                "where": "Riverside Park",
            },
            {
                "title": "Puppet Theatre Story",
                "text": "Cosy indoor theatre for toddlers and older siblings. **Runs 18 Nov – 20 Dec.**",
                "where": "Arts Quarter",
            },
        ]
        school_run = None
    else:
        week = [
            {"day": d["day"], "num": d["num"], "text": f"Planned events for {d['weekday']}.", **({"pickup": d["default_pickup"]} if d["default_pickup"] else {})}
            for d in met["week_days"]
        ]
        town = []
        school_run = {
            "note": "Mornings: Parent A drops off at 8:30.",
            "rows": [
                ["Mon", "3:30", "Parent A", "4:00", "Parent B"],
                ["Tue", "3:30", "Parent B", "4:00", "Parent A"],
                ["Wed", "3:30", "Parent A", "4:00", "Parent B"],
                ["Thu", "3:30", "Parent B", "4:00", "Parent A"],
                ["Fri", "3:30", "Parent A", "4:00", "Parent B"],
            ],
        }
    return {
        "lede": "Crisp winter sunshine sets up an active day ahead.",
        "week": week,
        "school_desk": [
            {"title": "Weekly maths check", "text": "Review multiplication tables and fractions before Monday morning."}
        ],
        "kids": [
            {"name": "Child One", "tag": "wrong-tag-should-be-locked", "text": "Ready for the science fair project and football practice."},
            {"name": "Child Two", "tag": "wrong-tag", "text": "Loved painting and music circle at nursery this week."},
        ],
        "watch": [
            {"lead": "Return trip form:", "text": "Sign and hand in the winter museum permission slip by Wednesday."}
        ],
        "school_run": school_run,
        "coming_up_note": "Key dates, next 4 weeks.",
        "coming_up": [
            {"day": "SAT", "num": "28", "when": "In 6 days", "text": "Winter concert at 4:00 pm."}
        ],
        "talk": [
            "What gadget would you bolt onto a Mars rover?",
            "Which ocean creature would make the funniest pet?",
            "What dish should we cook together this weekend?",
        ],
        "news": [
            {"title": "Rover spots organic molecules", "text": "Scientists announced new Martian rock findings this week.", "source": "NASA"},
            {"title": "Deep-sea coral reef mapped", "text": "Marine biologists mapped a thriving reef off the coast.", "source": "ScienceDaily"},
            {"title": "Solar ferry breaks record", "text": "A quiet electric ferry crossed the channel on solar power.", "source": "BBC News"},
        ],
        "town": town,
    }


def test_metoffice_script():
    cfg_path = FT_DIR / "config.example.json"
    met_mon = ft.fetch_metoffice("2026-12-07", cfg_path)
    assert met_mon["file_date"] == "2026-12-07"
    assert met_mon["is_weekend"] is False and met_mon["edition_title"] == "The Weekly Family Table"
    assert met_mon["week_title"] == "The week ahead" and len(met_mon["week_days"]) == 7
    assert all(d.get("at8") for d in met_mon["week_days"]), f"Missing per-day 8am temp: {met_mon['week_days']}"
    assert met_mon["next_edition"].startswith("Friday,"), met_mon["next_edition"]
    assert met_mon["weather"]["high"] is not None, f"Missing Met Office high: {met_mon['weather']}"
    assert len(met_mon["children"]) == 2
    assert "Year 6" in met_mon["children"][0]["tag"]
    assert "months" in met_mon["children"][1]["tag"]

    met_fri = ft.fetch_metoffice("2026-12-11", cfg_path)
    assert met_fri["is_weekend"] is True and met_fri["edition_title"] == "The Weekend Family Table"
    assert met_fri["week_title"] == "The weekend ahead"
    assert [d["day"] for d in met_fri["week_days"]] == ["FRI", "SAT", "SUN", "MON"], met_fri["week_days"]
    assert all(d.get("at8") for d in met_fri["week_days"]), f"Missing weekend 8am temp: {met_fri['week_days']}"
    assert met_fri["next_edition"].startswith("Monday,"), met_fri["next_edition"]
    print(f"  [PASS] fetch_metoffice.js Mon '{met_mon['edition_title']}' (7d 8am) & Fri '{met_fri['edition_title']}' (4d 8am)")


def test_lock_and_clean_audit():
    cfg = _example_cfg()
    memory = {"excluded_permanent": [{"title": "Old Attended Place", "status": "attended"}], "excluded_recent_14d": []}
    for is_wknd in (False, True):
        met = _sample_met(is_wknd)
        sample = _sample_edition(is_wknd)
        if is_wknd:
            sample["coming_up"] = [
                {"day": "MON", "num": "20", "when": "In 99 days", "text": "Dec birthday"},
                {"day": "THU", "num": "25", "when": "In 99 days", "text": "Christmas Day"},
            ]
            sample["coming_up_note"] = "Dumped list of events that should be replaced"
            sample["watch"][0]["lead"] = "**Bold Lead:**"
            sample["town"][0]["where"] = "<Heritage Pass> · Greenwich"
        ed = ft.lock_deterministic_fields(sample, met, cfg)
        assert ed["kids"][0]["tag"] == "Age 10 · Year 6"
        assert ed["kids"][1]["tag"] == "22 months"
        assert ed["weather"]["at8"] == met["weather"]["at8"]
        assert ed["edition_title"] == ("The Weekend Family Table" if is_wknd else "The Weekly Family Table")
        assert all(d.get("at8") for d in ed["week"]), ed["week"]
        if is_wknd:
            assert ed["coming_up"][0]["day"] == "SUN" and ed["coming_up"][0]["num"] == "20" and ed["coming_up"][0]["when"] == "In 9 days", ed["coming_up"][0]
            assert ed["coming_up"][1]["day"] == "FRI" and ed["coming_up"][1]["num"] == "25" and ed["coming_up"][1]["when"] == "In 14 days", ed["coming_up"][1]
            assert ed["coming_up_note"] == "Birthdays, parties and key dates, next 4 weeks."
            assert "**" not in ed["watch"][0]["lead"]
            assert "<" not in ed["town"][0]["where"] and ">" not in ed["town"][0]["where"]
            assert ed["week"][0].get("pickup") == "Parent A"
            assert "pickup" not in ed["week"][1] and "pickup" not in ed["week"][2]
            assert ed["week"][3].get("pickup") == "Parent A"
        else:
            assert ed["town"] == [], "Weekly edition must clear Around town"
        issues = ft.audit_edition(ed, met, cfg, memory)
        assert not issues, f"Unexpected issues (weekend={is_wknd}): {issues}"
    print("  [PASS] lock_deterministic_fields (incl. coming_up weekday fixer & angle-bracket/lead cleanup) + clean audit")


def test_audit_catches_all_violations():
    cfg = _example_cfg()
    cfg["audit"]["banned_kid_filler_terms"] = ["piano session"]
    met = _sample_met(is_weekend=True)
    ed = ft.lock_deterministic_fields(_sample_edition(is_weekend=True), met, cfg)
    # Inject 9 distinct violations (Friday Weekend edition)
    ed["week"][1]["text"] = "Morning sports club. Open afternoon."  # missing **Suggestion:** on Sat
    ed["week"][2]["text"] = "Family lunch at 1:00 pm."  # missing **Suggestion:** on Sun
    ed["week"][3]["text"] += " **Suggestion:** Visit a museum."  # forbidden Suggestion on Mon
    ed["kids"][1]["text"] += " Routine piano session on Tuesday."  # banned filler
    ed["town"][0]["where"] = "Greenwich"  # missing Heritage Pass
    ed["town"][1]["text"] = "Fun exhibit downtown with a blue plaque outside."  # missing run date + blue plaque
    ed["town"][2]["title"] = "Kew Gardens Christmas Trail"  # repeats recent memory
    ed["news"][0]["text"] += " More details [1]."  # citation bracket
    ed["watch"][0]["text"] += " Contact test@example.com about job interview."  # email + interview privacy leak

    memory = {
        "excluded_permanent": [],
        "excluded_recent_14d": [{"title": "Kew Gardens Christmas", "where": "Kew", "date": "2026-11-18"}],
    }
    issues = ft.audit_edition(ed, met, cfg, memory)
    joined = "\n".join(issues).lower()
    for expected in ("suggestion", "monday", "piano session", "heritage pass", "blue plaque", "missing explicit run dates", "repeats excluded", "citation brackets", "privacy violation"):
        assert expected in joined, f"Audit failed to catch `{expected}`! Got:\n{joined}"
    print(f"  [PASS] audit_edition caught all {len(issues)} injected violations")


def test_broadsheet_playwright_render_and_mime():
    cfg = _example_cfg()
    met = _sample_met(is_weekend=False)
    ed = ft.lock_deterministic_fields(_sample_edition(is_weekend=False), met, cfg)
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        ed_path = tdp / "edition.json"
        ed_path.write_text(json.dumps(ed, ensure_ascii=False, indent=2), encoding="utf-8")
        info = ft.render_broadsheet(ed_path, tdp, FT_DIR / "config.example.json")
        assert info.get("engine") == "playwright", f"Expected playwright engine, got {info}"
        pdf_p = Path(info["pdf"])
        png_p = Path(info["preview"])
        assert pdf_p.is_file() and pdf_p.stat().st_size > 20_000
        assert png_p.is_file() and png_p.stat().st_size > 40_000
        assert isinstance(info.get("columns"), list) and len(info["columns"]) == 3

        body_md = ft.build_email_body(ed)
        assert "The full broadsheet edition is attached." in body_md
        raw_mime = gc.build_draft_mime(["a@example.com", "b@example.com"], "The Family Table · Mon 7 Dec", body_md, pdf_p)
        parsed = email.message_from_bytes(raw_mime)
        subj = str(email.header.make_header(email.header.decode_header(parsed["Subject"])))
        assert subj == "The Family Table · Mon 7 Dec", f"Decoded subject mismatch: {subj!r}"
        assert "a@example.com" in parsed["To"] and "b@example.com" in parsed["To"]
        types = [part.get_content_type() for part in parsed.walk()]
        assert "text/plain" in types and "text/html" in types and "application/pdf" in types
        print(f"  [PASS] build_broadsheet.js (playwright, {info['height']}px, spread={info['spread']}px) + MIME draft")


def test_router_family_table_wiring():
    ft_tool = {"type": "function", "function": {"name": "generate_family_table", "parameters": {"type": "object", "properties": {}}}}
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "Generate today's Family Table newsletter"}],
        "tools": [ft_tool],
    }
    rc = router.route_check(body)
    assert rc.get("dispatch") == "chat" and rc.get("tier") == "deep", f"Bad route_check: {rc}"
    tier, reason, forced = router.decide(body, "openai")
    assert tier == "deep" and forced and "Family Table" in reason, f"Bad decide: {(tier, reason, forced)}"
    assert router.add_live_info(body, "openai", "deep", reason) is None
    internal_body = {"model": "deep", "_internal_family_table": True, "messages": [{"role": "user", "content": "write json"}]}
    assert router.add_live_info(internal_body, "openai", "deep", "forced") is None
    print("  [PASS] router.py FAMILY_TABLE_TOOLS + _internal_family_table wiring")


def test_google_workspace_routing():
    gw_tools = [
        {"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
        for n in ("list_upcoming_events", "search_emails", "read_email_thread", "create_email_draft")
    ]
    positives = [
        "What's on my calendar this week?",
        "List upcoming events for the next 14 days",
        "Any recent emails from school?",
        "Check my inbox for unpaid invoices",
        "If you look at my emails, can you list all the persons I interviewed with at ExampleCorp?",
        "Can you identify some emails from ExampleCorp?",
        "Look through my emails for invoices",
        "Who emailed me about the nursery fees?",
        "Do I have any meetings tomorrow?",
        "Draft an email to Alice about Saturday's lunch",
        "Qu'est-ce que j'ai sur mon agenda cette semaine ?",
        "Vérifie mes emails récents",
        "Identifie les emails concernant la crèche",
    ]
    for q in positives:
        body = {"model": "auto", "messages": [{"role": "user", "content": q}], "tools": gw_tools}
        assert router.has_google_workspace_intent(body), f"Missed positive GW query: {q!r}"
        rc = router.route_check(body)
        assert rc.get("dispatch") == "chat" and rc.get("tier") == "deep", f"Bad GW route_check for {q!r}: {rc}"
        tier, reason, forced = router.decide(body, "openai")
        assert tier == "deep" and forced and "Google Workspace" in reason, f"Bad GW decide for {q!r}: {(tier, reason, forced)}"
        assert router.add_live_info(body, "openai", "deep", reason) is None

    negatives = [
        "Explain how black holes form",
        "Write a Python script to parse an email MIME file",
        "Build a React calendar component with drag and drop",
        "What is the weather in London tomorrow?",
        "Proofread my email before I send it: Hi Alex, thanks for sending the slides.",
        "Rewrite this email to sound more polite",
        "How do I change my email password?",
        "Explain how SMTP email protocols work",
        "Write a cold outreach email template",
    ]
    for q in negatives:
        body = {"model": "auto", "messages": [{"role": "user", "content": q}], "tools": gw_tools}
        assert not router.has_google_workspace_intent(body), f"False positive GW query: {q!r}"

    # Follow-up in a chat where search_emails already ran
    followup = {
        "model": "auto",
        "tools": gw_tools,
        "messages": [
            {"role": "user", "content": "Check my inbox"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "search_emails", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
            {"role": "assistant", "content": "Found 3 emails."},
            {"role": "user", "content": "Read the second one please"},
        ],
    }
    assert router.has_google_workspace_intent(followup), "Failed follow-up GW detection"
    print(f"  [PASS] router.py GOOGLE_WORKSPACE_TOOLS ({len(positives)} positives, {len(negatives)} negatives, follow-up)")


def test_pipeline_aborts_on_unresolved_privacy_violation():
    met = _sample_met(is_weekend=False)
    leaked = ft.lock_deterministic_fields(_sample_edition(is_weekend=False), met, _example_cfg())
    leaked["watch"][0]["text"] += " Send payment to leak@example.com (IBAN GB29NWBK60161331926819)."
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        snap_path = tdp / "snap.json"
        snap_path.write_text(
            json.dumps(
                {
                    "metoffice": met,
                    "calendars": {},
                    "gmail": {},
                    "memory": {"excluded_permanent": [], "excluded_recent_14d": []},
                    "research": {},
                    "family_md": "",
                    "ideas_md": "",
                }
            ),
            encoding="utf-8",
        )
        out_dir = tdp / "out"
        with mock.patch.object(ft, "_ask_pro_json", side_effect=[dict(leaked), dict(leaked)]), \
                mock.patch.object(ft, "render_broadsheet", side_effect=AssertionError("render_broadsheet must not run on privacy failure")):
            try:
                ft.run_pipeline(
                    config_path=FT_DIR / "config.example.json",
                    create_draft=False,
                    update_memory=False,
                    enable_vision_qa=False,
                    wait_stack=False,
                    snapshot_in=snap_path,
                    output_dir_override=out_dir,
                )
            except RuntimeError as exc:
                assert "unresolved privacy violation" in str(exc).lower(), str(exc)
            else:
                raise AssertionError("Expected RuntimeError when privacy violation persisted after LLM repair pass")
        assert not list(out_dir.rglob("edition-*.json")), "Unresolved privacy violation edition must not be written to disk"
    print("  [PASS] run_pipeline aborted delivery when privacy violation persisted across LLM repair pass")


def test_streaming_and_timeout_retry():
    # 1. Verify SSE reassembly collects content separately from reasoning and tightens socket timeout after first token
    sse_chunks = [
        b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n',
        b'data: {"choices":[{"delta":{"reasoning_content":"planning..."}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"{\\"ok\\": "}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"true}"}}]}\n\n',
        b'data: [DONE]\n\n',
        b"",
    ]

    class _FakeSock:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)

    class _FakeResp:
        status = 200

        def __init__(self, chunks):
            self._it = iter(chunks)

        def getheader(self, name, default=None):
            return "text/event-stream; charset=utf-8" if name.lower() == "content-type" else default

        def read1(self, _n):
            return next(self._it, b"")

    class _FakeConn:
        def __init__(self, chunks):
            self.sock = _FakeSock()
            self._resp = _FakeResp(chunks)
            self.closed = False

        def request(self, *_a, **_kw):
            pass

        def getresponse(self):
            return self._resp

        def close(self):
            self.closed = True

    fake_conn = _FakeConn(sse_chunks)
    with mock.patch("http.client.HTTPConnection", return_value=fake_conn):
        content, stats = ft._router_post_sse_chat(
            {"model": "deep", "messages": [{"role": "user", "content": "hi"}]},
            first_token_timeout_s=300,
            idle_timeout_s=120,
            total_timeout_s=900,
        )
    assert json.loads(content) == {"ok": True}, content
    assert stats["streamed"] is True and stats["saw_done"] is True
    assert stats["reasoning_chars"] == len("planning...")
    assert fake_conn.closed is True
    assert fake_conn.sock.timeouts[0] == 300.0 and any(t == 120.0 for t in fake_conn.sock.timeouts[1:]), fake_conn.sock.timeouts

    # 2. Verify _ask_pro_json retries once on TimeoutError and succeeds on attempt 2
    calls = {"n": 0}

    def _flaky_sse(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("timed out")
        return '{"lede": "Recovered after retry"}', {
            "elapsed_s": 1.2,
            "content_chars": 32,
            "reasoning_chars": 100,
            "streamed": True,
            "saw_done": True,
        }

    with mock.patch.object(ft, "_router_post_sse_chat", side_effect=_flaky_sse), \
            mock.patch.object(ft.time, "sleep"):
        out = ft._ask_pro_json("sys", "usr")
    assert out == {"lede": "Recovered after retry"} and calls["n"] == 2
    assert ft._is_retryable_llm_error(TimeoutError("timed out"))
    assert ft._is_retryable_llm_error(RuntimeError("Router stream error: model_stalled"))
    print("  [PASS] streaming SSE client (first-token -> idle timeout) + TimeoutError automatic retry")


def test_print_a4_render_and_schedule_guard():
    from datetime import datetime

    cfg = _example_cfg()
    cfg["print"] = {
        "enabled": True,
        "printer_name": "Sample Printer",
        "paper_size": "A4",
        "background": "white",
        "earliest_time": "07:45",
        "latest_time": "10:00",
    }

    # Morning guard cases
    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 7, 41, 0), "auto")
    assert ok and reason == "wait_until_07:45" and wait_s == 240, (ok, reason, wait_s)

    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 7, 48, 0), "auto")
    assert ok and reason == "morning_window" and wait_s == 0, (ok, reason, wait_s)

    # Friday (scheduled print day) prints; Wednesday (unscheduled) skips
    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-12-04", datetime(2026, 12, 4, 7, 48, 0), "auto")
    assert ok and reason == "morning_window" and wait_s == 0, (ok, reason, wait_s)

    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-12-02", datetime(2026, 12, 2, 7, 48, 0), "auto")
    assert (not ok) and "not_scheduled_print_day" in reason, (ok, reason, wait_s)

    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 14, 30, 0), "auto")
    assert (not ok) and "outside_morning_window" in reason, (ok, reason, wait_s)

    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-12-01", datetime(2026, 11, 30, 7, 48, 0), "auto")
    assert (not ok) and reason == "not_today_edition", (ok, reason, wait_s)

    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-12-01", datetime(2026, 11, 30, 14, 30, 0), "force")
    assert ok and reason == "forced" and wait_s == 0, (ok, reason, wait_s)

    ok, reason, wait_s = ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 7, 48, 0), "off")
    assert (not ok) and reason == "disabled_by_flag", (ok, reason, wait_s)

    # Render white-background A4 print PNG via Playwright
    met = _sample_met(is_weekend=False)
    ed = ft.lock_deterministic_fields(_sample_edition(is_weekend=False), met, cfg)
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        ed_path = tdp / "edition.json"
        ed_path.write_text(json.dumps(ed, ensure_ascii=False, indent=2), encoding="utf-8")
        info = ft.render_broadsheet(ed_path, tdp, FT_DIR / "config.example.json", print_a4=True, print_bg="white")
        print_png = Path(info["print_png"])
        assert print_png.is_file() and print_png.stat().st_size > 50_000, info
        assert info.get("print_bg") == "white"
        assert info.get("print_ratio", 99) <= 1.44, f"Expected A4 portrait aspect ratio <= 1.44, got {info}"
        try:
            from PIL import Image  # type: ignore

            with Image.open(print_png) as im:
                assert im.width >= 2300, f"Expected ~300 DPI print width >= 2300px, got {im.size}"
                corner = im.convert("RGB").getpixel((5, 5))
                assert corner == (255, 255, 255), f"Expected pure white print background, got {corner}"
        except ImportError:
            pass
    print(f"  [PASS] A4 white print PNG ({info['print_width']}x{info['print_height']} CSS @3x, ratio={info['print_ratio']}) + 07:45 guard")


def main() -> int:
    tests = [
        test_metoffice_script,
        test_lock_and_clean_audit,
        test_audit_catches_all_violations,
        test_pipeline_aborts_on_unresolved_privacy_violation,
        test_streaming_and_timeout_retry,
        test_print_a4_render_and_schedule_guard,
        test_broadsheet_playwright_render_and_mime,
        test_router_family_table_wiring,
        test_google_workspace_routing,
    ]
    for fn in tests:
        fn()
    print(f"\nALL {len(tests)}/{len(tests)} FAMILY TABLE TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
