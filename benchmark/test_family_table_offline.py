"""Offline unittest suite for the 100% local Family Table pipeline and router wiring.

Zero live Met Office HTTP, zero Chromium launches, zero live LLM calls, strictly generic fixtures.
Run standalone: `python -I test_family_table_offline.py`
Or via discovery: `python -I -m unittest discover -s <benchmark_dir> -p "test_*.py"`
"""
from __future__ import annotations

import email
import email.header
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

HOME = Path.home()
SCRIPTS_DIR = HOME / ".lmstudio" / "scripts"
FT_DIR = HOME / "AI" / "family-table"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import router  # noqa: E402


def _load_family_table_offline():
    """Load google_connector & pipeline without importing heavy Google API SDKs during offline tests."""
    if not (FT_DIR / "pipeline.py").is_file() or not (FT_DIR / "config.example.json").is_file():
        return None, None, "family-table backend not installed"
    if str(FT_DIR) not in sys.path:
        sys.path.insert(0, str(FT_DIR))

    def _stub(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        return m

    stubs = {
        "google": _stub("google"),
        "google.auth": _stub("google.auth"),
        "google.auth.exceptions": _stub("google.auth.exceptions", RefreshError=type("RefreshError", (Exception,), {})),
        "google.auth.transport": _stub("google.auth.transport"),
        "google.auth.transport.requests": _stub("google.auth.transport.requests", Request=object),
        "google.oauth2": _stub("google.oauth2"),
        "google.oauth2.credentials": _stub("google.oauth2.credentials", Credentials=object),
        "google_auth_oauthlib": _stub("google_auth_oauthlib"),
        "google_auth_oauthlib.flow": _stub("google_auth_oauthlib.flow", InstalledAppFlow=object),
        "googleapiclient": _stub("googleapiclient"),
        "googleapiclient.discovery": _stub("googleapiclient.discovery", build=lambda *_a, **_kw: None),
    }
    needed_stubs = {k: v for k, v in stubs.items() if k not in sys.modules}
    try:
        with mock.patch.dict(sys.modules, needed_stubs):
            spec_gc = importlib.util.spec_from_file_location("google_connector", str(FT_DIR / "google_connector.py"))
            gc_mod = importlib.util.module_from_spec(spec_gc)
            spec_gc.loader.exec_module(gc_mod)
            with mock.patch.dict(sys.modules, {"google_connector": gc_mod}):
                spec_ft = importlib.util.spec_from_file_location("_ft_pipeline_offline", str(FT_DIR / "pipeline.py"))
                ft_mod = importlib.util.module_from_spec(spec_ft)
                spec_ft.loader.exec_module(ft_mod)
        return ft_mod, gc_mod, None
    except ImportError as exc:
        return None, None, f"family-table optional dependency missing: {exc}"


ft, gc, _FT_SKIP_REASON = _load_family_table_offline()


def _example_cfg() -> dict:
    return json.loads((FT_DIR / "config.example.json").read_text(encoding="utf-8"))


def _sample_met(is_weekend: bool = False) -> dict:
    children = [{"name": "Child One", "tag": "Age 10 · Year 6"}, {"name": "Child Two", "tag": "22 months"}]
    if is_weekend:
        return {
            "file_date": "2026-12-11", "date_long": "Friday 11 December 2026", "subject_date": "Fri 11 Dec",
            "dow_idx": 5, "is_weekend": True, "edition_type": "weekend",
            "edition_title": "The Weekend Family Table", "edition_label": "Breakfast edition",
            "week_title": "The weekend ahead", "next_edition": "Monday, 7:45 am", "children": children,
            "week_days": [
                {"iso": "2026-12-11", "day": "FRI", "num": "11", "weekday": "Friday", "default_pickup": "Parent A", "at8": "9°", "at8_rain": None},
                {"iso": "2026-12-12", "day": "SAT", "num": "12", "weekday": "Saturday", "default_pickup": "", "at8": "8°", "at8_rain": "40% rain"},
                {"iso": "2026-12-13", "day": "SUN", "num": "13", "weekday": "Sunday", "default_pickup": "", "at8": "7°", "at8_rain": None},
                {"iso": "2026-12-14", "day": "MON", "num": "14", "weekday": "Monday", "default_pickup": "Parent A", "at8": "6°", "at8_rain": None},
            ],
            "weather": {"high": "10°", "summary": "Sunny intervals", "at8": "7°", "rain": "10%", "sunrise": "7:55 am", "sunset": "3:52 pm", "tomorrow": "Sat 10° · Sun 8°", "source": "Met Office · London"},
        }
    return {
        "file_date": "2026-12-07", "date_long": "Monday 7 December 2026", "subject_date": "Mon 7 Dec",
        "dow_idx": 1, "is_weekend": False, "edition_type": "weekly",
        "edition_title": "The Weekly Family Table", "edition_label": "Breakfast edition",
        "week_title": "The week ahead", "next_edition": "Friday, 7:45 am", "children": children,
        "week_days": [
            {"iso": f"2026-12-{7 + i:02d}", "day": d, "num": str(7 + i), "weekday": w, "default_pickup": p, "at8": f"{7 + (i % 3)}°", "at8_rain": ("40% rain" if d == "WED" else None)}
            for i, (d, w, p) in enumerate([("MON", "Monday", "Parent A"), ("TUE", "Tuesday", "Parent B"), ("WED", "Wednesday", "Parent A"), ("THU", "Thursday", "Parent B"), ("FRI", "Friday", "Parent A"), ("SAT", "Saturday", ""), ("SUN", "Sunday", "")])
        ],
        "weather": {"high": "8°", "summary": "Sunny", "at8": "3°", "rain": "under 5%", "sunrise": "7:50 am", "sunset": "3:53 pm", "tomorrow": "Tue 9° · Wed 8°", "source": "Met Office · London"},
    }


def _sample_edition(is_weekend: bool = False) -> dict:
    met = _sample_met(is_weekend)
    if is_weekend:
        week = [
            {"day": "FRI", "num": "11", "text": "Swimming club at 4:00 pm.", "pickup": "Parent A"},
            {"day": "SAT", "num": "12", "text": "Sports club 10:00–11:30. **Suggestion:** Visit Kew Gardens for a crisp riverside stroll."},
            {"day": "SUN", "num": "13", "text": "Family lunch at 1:00 pm. **Suggestion:** Cosy afternoon visit to a nearby indoor museum."},
            {"day": "MON", "num": "14", "text": "Back to school. Spelling check and PE.", "pickup": "Parent A"},
        ]
        town = [
            {"title": "Historic Castle and Hall", "text": "Medieval hall. **Open Sat–Sun, winter season Nov – Mar, 10:00–16:00.**", "where": "Heritage Pass · Greenwich"},
            {"title": "City Science Space Show", "text": "Hands-on rocket exhibits for ages 5–10. **Runs 15 Nov – 10 Jan.**", "where": "Central Museum District"},
            {"title": "Riverside Winter Trail", "text": "Riverside lantern walk for all ages. **Runs 20 Nov – 3 Jan.**", "where": "Riverside Park"},
            {"title": "Puppet Theatre Story", "text": "Cosy indoor theatre for siblings. **Runs 18 Nov – 20 Dec.**", "where": "Arts Quarter"},
        ]
        school_run = None
    else:
        week = [{"day": d["day"], "num": d["num"], "text": f"Planned events for {d['weekday']}.", **({"pickup": d["default_pickup"]} if d["default_pickup"] else {})} for d in met["week_days"]]
        town = []
        school_run = {"note": "Mornings: Parent A drops off at 8:30.", "rows": [["Mon", "3:30", "Parent A", "4:00", "Parent B"], ["Tue", "3:30", "Parent B", "4:00", "Parent A"], ["Wed", "3:30", "Parent A", "4:00", "Parent B"], ["Thu", "3:30", "Parent B", "4:00", "Parent A"], ["Fri", "3:30", "Parent A", "4:00", "Parent B"]]}
    return {
        "lede": "Crisp winter sunshine sets up an active day ahead.", "week": week,
        "school_desk": [{"title": "Weekly maths check", "text": "Review multiplication tables before Monday."}],
        "kids": [{"name": "Child One", "tag": "wrong-tag", "text": "Ready for the science fair project and football practice."}, {"name": "Child Two", "tag": "wrong-tag", "text": "Loved painting and music circle at nursery this week."}],
        "watch": [{"lead": "Return trip form:", "text": "Sign and hand in the winter museum permission slip by Wednesday."}],
        "school_run": school_run, "coming_up_note": "Key dates, next 4 weeks.",
        "coming_up": [{"day": "SAT", "num": "28", "when": "In 6 days", "text": "Winter concert at 4:00 pm."}],
        "talk": ["What gadget would you bolt onto a Mars rover?", "Which ocean creature makes the funniest pet?", "What dish should we cook together?"],
        "news": [
            {"title": "Rover spots organic molecules", "text": "Scientists announced new Martian rock findings.", "source": "NASA"},
            {"title": "Deep-sea coral reef mapped", "text": "Marine biologists mapped a thriving reef off the coast.", "source": "ScienceDaily"},
            {"title": "Solar ferry breaks record", "text": "A quiet electric ferry crossed the channel on solar power.", "source": "BBC News"},
        ],
        "town": town,
    }


@unittest.skipIf(_FT_SKIP_REASON is not None, _FT_SKIP_REASON or "")
class TestFamilyTablePipelineOffline(unittest.TestCase):
    def test_lock_deterministic_fields_and_clean_audit(self):
        cfg = _example_cfg()
        memory = {"excluded_permanent": [{"title": "Old Attended Place", "status": "attended"}], "excluded_recent_14d": []}
        for is_wknd in (False, True):
            met, sample = _sample_met(is_wknd), _sample_edition(is_wknd)
            if is_wknd:
                sample["coming_up"] = [{"day": "MON", "num": "20", "when": "In 99 days", "text": "Dec birthday"}, {"day": "THU", "num": "25", "when": "In 99 days", "text": "Christmas Day"}]
                sample["coming_up_note"] = "Replaced note"
                sample["watch"][0]["lead"] = "**Bold Lead:**"
                sample["town"][0]["where"] = "<Heritage Pass> · Greenwich"
            ed = ft.lock_deterministic_fields(sample, met, cfg)
            self.assertEqual((ed["kids"][0]["tag"], ed["kids"][1]["tag"], ed["weather"]["at8"]), ("Age 10 · Year 6", "22 months", met["weather"]["at8"]))
            self.assertTrue(all(d.get("at8") for d in ed["week"]))
            if is_wknd:
                self.assertEqual((ed["coming_up"][0]["day"], ed["coming_up"][0]["when"]), ("SUN", "In 9 days"))
                self.assertEqual((ed["coming_up"][1]["day"], ed["coming_up"][1]["when"]), ("FRI", "In 14 days"))
                self.assertEqual(ed["coming_up_note"], "Birthdays, parties and key dates, next 4 weeks.")
                self.assertTrue("**" not in ed["watch"][0]["lead"] and "<" not in ed["town"][0]["where"] and "pickup" not in ed["week"][1])
            else:
                self.assertEqual(ed["town"], [])
            self.assertEqual(ft.audit_edition(ed, met, cfg, memory), [])

    def test_audit_edition_catches_all_nine_violations(self):
        cfg = _example_cfg()
        cfg["audit"]["banned_kid_filler_terms"] = ["piano session"]
        met = _sample_met(is_weekend=True)
        ed = ft.lock_deterministic_fields(_sample_edition(is_weekend=True), met, cfg)
        ed["week"][1]["text"] = "Morning sports club. Open afternoon."
        ed["week"][2]["text"] = "Family lunch at 1:00 pm."
        ed["week"][3]["text"] += " **Suggestion:** Visit a museum."
        ed["kids"][1]["text"] += " Routine piano session on Tuesday."
        ed["town"][0]["where"] = "Greenwich"
        ed["town"][1]["text"] = "Fun exhibit downtown with a blue plaque outside."
        ed["town"][2]["title"] = "Kew Gardens Christmas Trail"
        ed["news"][0]["text"] += " More details [1]."
        ed["watch"][0]["text"] += " Contact test@example.com about job interview."
        memory = {"excluded_permanent": [], "excluded_recent_14d": [{"title": "Kew Gardens Christmas", "where": "Kew", "date": "2026-11-18"}]}
        joined = "\n".join(ft.audit_edition(ed, met, cfg, memory)).lower()
        for expected in ("suggestion", "monday", "piano session", "heritage pass", "blue plaque", "missing explicit run dates", "repeats excluded", "citation brackets", "privacy violation"):
            self.assertIn(expected, joined, f"audit missed {expected!r}")

    def test_run_pipeline_aborts_on_unresolved_privacy_leak(self):
        met = _sample_met(is_weekend=False)
        leaked = ft.lock_deterministic_fields(_sample_edition(is_weekend=False), met, _example_cfg())
        leaked["watch"][0]["text"] += " Send payment to leak@example.com (IBAN GB29NWBK60161331926819)."
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            snap_path, out_dir = tdp / "snap.json", tdp / "out"
            snap_path.write_text(json.dumps({"metoffice": met, "calendars": {}, "gmail": {}, "memory": {"excluded_permanent": [], "excluded_recent_14d": []}, "research": {}, "family_md": "", "ideas_md": ""}), encoding="utf-8")
            with mock.patch.object(ft, "_ask_pro_json", side_effect=[dict(leaked), dict(leaked)]), \
                    mock.patch.object(ft, "_log"), \
                    mock.patch.object(ft, "render_broadsheet", side_effect=AssertionError("must not render on privacy leak")):
                with self.assertRaises(RuntimeError) as ctx:
                    ft.run_pipeline(config_path=FT_DIR / "config.example.json", create_draft=False, update_memory=False, enable_vision_qa=False, wait_stack=False, snapshot_in=snap_path, output_dir_override=out_dir)
            self.assertIn("unresolved privacy violation", str(ctx.exception).lower())
            self.assertEqual(list(out_dir.rglob("edition-*.json")), [])

    def test_sse_timeout_switching_and_timeout_retry(self):
        sse_chunks = iter([
            b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n',
            b'data: {"choices":[{"delta":{"reasoning_content":"planning..."}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"{\\"ok\\": "}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"true}"}}]}\n\n',
            b"data: [DONE]\n\n", b"",
        ])
        timeouts: list[float] = []
        fake_conn = type("_C", (), {
            "sock": type("_S", (), {"settimeout": lambda s, t: timeouts.append(t)})(),
            "closed": False,
            "request": lambda s, *a, **kw: None,
            "getresponse": lambda s: type("_R", (), {"status": 200, "getheader": lambda r, n, d=None: "text/event-stream" if n.lower() == "content-type" else d, "read1": lambda r, _n: next(sse_chunks, b"")})(),
            "close": lambda s: setattr(s, "closed", True),
        })()
        with mock.patch("http.client.HTTPConnection", return_value=fake_conn):
            content, stats = ft._router_post_sse_chat({"model": "deep", "messages": [{"role": "user", "content": "hi"}]}, first_token_timeout_s=300, idle_timeout_s=120, total_timeout_s=900)
        self.assertEqual(json.loads(content), {"ok": True})
        self.assertTrue(stats["streamed"] and stats["saw_done"] and fake_conn.closed and timeouts[0] == 300.0 and 120.0 in timeouts[1:])

        calls = {"n": 0}

        def _flaky(*_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("timed out")
            return '{"lede": "Recovered"}', {"elapsed_s": 1.0, "content_chars": 21, "reasoning_chars": 50, "streamed": True, "saw_done": True}

        with mock.patch.object(ft, "_router_post_sse_chat", side_effect=_flaky), mock.patch.object(ft.time, "sleep"), mock.patch.object(ft, "_log"):
            self.assertEqual(ft._ask_pro_json("sys", "usr"), {"lede": "Recovered"})
        self.assertEqual(calls["n"], 2)
        self.assertTrue(ft._is_retryable_llm_error(TimeoutError("timed out")) and ft._is_retryable_llm_error(RuntimeError("Router stream error: model_stalled")))

    def test_auto_print_schedule_guards_and_mime_draft(self):
        cfg = _example_cfg()
        cfg["print"] = {"enabled": True, "printer_name": "Sample Printer", "paper_size": "A4", "background": "white", "earliest_time": "07:45", "latest_time": "10:00"}
        self.assertEqual(ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 7, 41, 0), "auto"), (True, "wait_until_07:45", 240))
        self.assertEqual(ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 7, 48, 0), "auto"), (True, "morning_window", 0))
        self.assertEqual(ft._should_auto_print(cfg, "2026-12-04", datetime(2026, 12, 4, 7, 48, 0), "auto"), (True, "morning_window", 0))
        self.assertTrue(not ft._should_auto_print(cfg, "2026-12-02", datetime(2026, 12, 2, 7, 48, 0), "auto")[0])
        self.assertIn("outside_morning_window", ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 14, 30, 0), "auto")[1])
        self.assertEqual(ft._should_auto_print(cfg, "2026-12-01", datetime(2026, 11, 30, 7, 48, 0), "auto")[:2], (False, "not_today_edition"))
        self.assertEqual(ft._should_auto_print(cfg, "2026-12-01", datetime(2026, 11, 30, 14, 30, 0), "force"), (True, "forced", 0))
        self.assertEqual(ft._should_auto_print(cfg, "2026-11-30", datetime(2026, 11, 30, 7, 48, 0), "off")[:2], (False, "disabled_by_flag"))

        ed = ft.lock_deterministic_fields(_sample_edition(is_weekend=False), _sample_met(is_weekend=False), cfg)
        body_md = ft.build_email_body(ed)
        self.assertIn("The full broadsheet edition is attached.", body_md)
        with tempfile.TemporaryDirectory() as td:
            fake_pdf = Path(td) / "family-table-2026-12-07.pdf"
            fake_pdf.write_bytes(b"%PDF-1.4\n% synthetic offline fixture\n%%EOF\n")
            raw_mime = gc.build_draft_mime(["a@example.com", "b@example.com"], "The Family Table · Mon 7 Dec", body_md, fake_pdf)
        parsed = email.message_from_bytes(raw_mime)
        subj = str(email.header.make_header(email.header.decode_header(parsed["Subject"])))
        types_found = [p.get_content_type() for p in parsed.walk()]
        self.assertEqual(subj, "The Family Table · Mon 7 Dec")
        self.assertTrue("a@example.com" in parsed["To"] and "b@example.com" in parsed["To"])
        self.assertTrue({"text/plain", "text/html", "application/pdf"} <= set(types_found))


class TestRouterFamilyTableWiring(unittest.TestCase):
    def test_explicit_family_table_tool_and_internal_flag_wiring(self):
        ft_tool = {"type": "function", "function": {"name": "generate_family_table", "parameters": {"type": "object", "properties": {}}}}
        body = {"model": "auto", "messages": [{"role": "user", "content": "Generate today's Family Table newsletter"}], "tools": [ft_tool]}
        rc = router.route_check(body)
        self.assertEqual((rc.get("dispatch"), rc.get("tier")), ("chat", "deep"))
        tier, reason, forced = router.decide(body, "openai")
        self.assertTrue(tier == "deep" and forced and "Family Table" in reason)
        self.assertIsNone(router.add_live_info(body, "openai", "deep", reason))

        internal_body = {"model": "deep", "_internal_family_table": True, "messages": [{"role": "user", "content": "write json"}]}
        self.assertTrue(router.is_internal_call(internal_body))
        self.assertIsNone(router.add_live_info(internal_body, "openai", "deep", "forced"))
        ent_brief = {"reason": "forced by model name"}
        router.Handler._coding_brief(internal_body, "deep", ent_brief)
        self.assertNotIn("brief", ent_brief)

        captured = []

        class _SpyRoute(router.Handler):
            def __init__(self): self.headers, self._sse_started = {}, False
            def _is_openwebui_stream(self, door, b): return False
            def _dispatch(self, path, door, b, t, m, th, bud, models, entry): captured.append((t, m, th, bud))

        with mock.patch.object(router, "lmstudio_models", return_value={router.MODELS["deep"]: "loaded"}), \
                mock.patch.object(router, "gpu_busy_with", return_value=None), \
                mock.patch.object(router, "gpu_llm_slot", lambda _m: mock.MagicMock(__enter__=lambda s: 0, __exit__=lambda *a: False)):
            _SpyRoute()._route("/v1/chat/completions", "openai", internal_body)
        self.assertEqual(captured[-1], ("deep", router.MODELS["deep"], True, router.FAMILY_TABLE_THINK_BUDGET))


if __name__ == "__main__":
    unittest.main()
