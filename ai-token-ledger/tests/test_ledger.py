"""Comprehensive unit tests and malformed JSONL / permission fuzz suite for AI Token Ledger."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

_LEDGER_ROOT = str(Path(__file__).resolve().parents[1])
if _LEDGER_ROOT not in sys.path:
    sys.path.insert(0, _LEDGER_ROOT)

from collectors.antigravity import classify_antigravity_family, collect_antigravity
from collectors.claude_code import collect_claude_code
from collectors.codex_cli import classify_codex_model, collect_codex_cli
from collectors.ssh_fleet import _build_remote_bundle
from collectors.sub2api_pg import collect_sub2api_pg
from ledger.card_renderer import build_card_html, find_chrome_binary, render_card
from ledger.pricing import PricingEngine
from ledger.reconcile import (
    ReconciliationError,
    aggregate_results,
    apply_privacy_mask,
    collect_and_reconcile,
    verify_reconciliation,
)
from ledger.web_server import LedgerWebApp, create_http_server
from token_ledger import format_summary_text, main as cli_main


class TestCollectorsAndDeduplication(unittest.TestCase):
    def test_antigravity_dedup_and_checkpoint_model_inheritance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            conv_id = "11111111-2222-3333-4444-555555555555"
            log_dir = brain / conv_id / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            transcript = log_dir / "transcript.jsonl"

            rows = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "IN_PROGRESS",
                    "created_at": "2026-12-20T08:00:00Z",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 10000,
                    "cache_read_tokens": 0,
                    "output_tokens": 50,
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-20T08:00:05Z",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 10000,
                    "cache_read_tokens": 0,
                    "output_tokens": 500,
                },
                {
                    "step_index": 2,
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "created_at": "2026-12-20T08:05:00Z",
                    "input_tokens": 2000,
                    "cache_read_tokens": 10000,
                    "output_tokens": 300,
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-20T08:10:00Z",
                    "model": "claude-opus-5-5-medium",
                    "input_tokens": 4000,
                    "cache_read_tokens": 20000,
                    "output_tokens": 1000,
                },
            ]
            transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            res = collect_antigravity(brain)
            self.assertTrue(res.available)
            self.assertEqual(res.files_scanned, 1)
            self.assertEqual(res.deduplicated_records, 1)
            self.assertEqual(len(res.events), 3)

            tot_in = sum(e.input_tokens for e in res.events)
            tot_cr = sum(e.cache_read_tokens for e in res.events)
            tot_out = sum(e.output_tokens for e in res.events)
            self.assertEqual(tot_in, 16000)
            self.assertEqual(tot_cr, 30000)
            self.assertEqual(tot_out, 1800)

            models = [e.model for e in res.events]
            self.assertEqual(models.count("gemini-4-carbon-high"), 2)
            self.assertEqual(models.count("claude-opus-5-5-medium"), 1)

            fam = classify_antigravity_family("gemini-4-hydrogen-tiered-high")
            self.assertEqual(fam["family"], "Gemini 4 Hydrogen")
            self.assertEqual(fam["vendor"], "Google")

    def test_claude_code_message_id_dedup_and_1h_cache_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = Path(tmp) / "projects" / "demo-app"
            proj_dir.mkdir(parents=True)

            s1 = proj_dir / "sess-local-001.jsonl"
            s1_rows = [
                {
                    "timestamp": "2026-12-21T02:00:00Z",
                    "cwd": "/workspace/demo-app",
                    "message": {
                        "id": "msg_abc_001",
                        "model": "claude-opus-4-6-20260205",
                        "usage": {
                            "input_tokens": 5000,
                            "output_tokens": 20,
                            "cache_creation_input_tokens": 4000,
                            "cache_creation": {"ephemeral_1h_input_tokens": 1500},
                            "cache_read_input_tokens": 20000,
                        },
                    },
                },
                {
                    "timestamp": "2026-12-21T02:00:04Z",
                    "cwd": "/workspace/demo-app",
                    "message": {
                        "id": "msg_abc_001",
                        "model": "claude-opus-4-6-20260205",
                        "usage": {
                            "input_tokens": 5000,
                            "output_tokens": 800,
                            "cache_creation_input_tokens": 4000,
                            "cache_creation": {"ephemeral_1h_input_tokens": 1500},
                            "cache_read_input_tokens": 20000,
                        },
                    },
                },
            ]
            s1.write_text("\n".join(json.dumps(r) for r in s1_rows) + "\n", encoding="utf-8")

            s2 = proj_dir / "sess-gateway-999.jsonl"
            s2.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-21T03:00:00Z",
                        "message": {
                            "id": "msg_gw_001",
                            "model": "claude-sonnet-4-6",
                            "usage": {
                                "input_tokens": 99999,
                                "output_tokens": 11111,
                                "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0,
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            res = collect_claude_code(Path(tmp) / "projects", skip_sessions={"sess-gateway-999"})
            self.assertEqual(res.skipped_gateway_sessions, 1)
            self.assertEqual(res.deduplicated_records, 1)
            self.assertEqual(res.counted_sessions, {"sess-local-001"})
            self.assertEqual(len(res.events), 1)

            ev = res.events[0]
            self.assertEqual(ev.input_tokens, 5000)
            self.assertEqual(ev.output_tokens, 800)
            self.assertEqual(ev.cache_write_1h_tokens, 1500)
            self.assertEqual(ev.cache_write_5m_tokens, 2500)
            self.assertEqual(ev.cache_write_tokens, 4000)
            self.assertEqual(ev.cache_read_tokens, 20000)
            self.assertEqual(ev.total_tokens, 29800)

    def test_codex_cached_input_split_and_cloud_vs_local_and_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / ".codex"
            day_dir = codex_home / "sessions" / "2026" / "12" / "21"
            day_dir.mkdir(parents=True)

            f_cloud = day_dir / "rollout-2026-12-21T10-00-00-019aaa00-0000-7000-8000-000000000001.jsonl"
            cloud_lines = [
                {
                    "timestamp": "2026-12-21T02:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "019aaa00-0000-7000-8000-000000000001",
                        "cwd": "/workspace/cloud-proj",
                        "model_provider": "openai",
                        "model": "gpt-6.3-astra",
                    },
                },
                {
                    "timestamp": "2026-12-21T02:01:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 10000,
                                "cached_input_tokens": 8000,
                                "output_tokens": 500,
                            }
                        },
                    },
                },
                {
                    "timestamp": "2026-12-21T02:01:01Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 10000,
                                "cached_input_tokens": 8000,
                                "output_tokens": 500,
                            }
                        },
                    },
                },
                {
                    "timestamp": "2026-12-21T02:05:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 25000,
                                "cached_input_tokens": 22000,
                                "output_tokens": 1200,
                            }
                        },
                    },
                },
            ]
            f_cloud.write_text("\n".join(json.dumps(x) for x in cloud_lines) + "\n", encoding="utf-8")

            f_local = day_dir / "rollout-2026-12-21T11-00-00-019bbb00-0000-7000-8000-000000000002.jsonl"
            local_lines = [
                {
                    "timestamp": "2026-12-21T03:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "019bbb00-0000-7000-8000-000000000002",
                        "model_provider": "ollama",
                        "model": "qwen3-32b",
                    },
                },
                {
                    "timestamp": "2026-12-21T03:02:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 6000,
                                "cached_input_tokens": 4000,
                                "output_tokens": 400,
                            }
                        },
                    },
                },
            ]
            f_local.write_text("\n".join(json.dumps(x) for x in local_lines) + "\n", encoding="utf-8")

            db_path = codex_home / "state_5.sqlite"
            conn = sqlite3.connect(str(db_path))
            with conn:
                conn.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY,
                        rollout_path TEXT NOT NULL,
                        created_at INTEGER NOT NULL,
                        created_at_ms INTEGER,
                        model_provider TEXT NOT NULL,
                        model TEXT,
                        cwd TEXT NOT NULL,
                        tokens_used INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "019aaa00-0000-7000-8000-000000000001",
                        str(f_cloud),
                        1797818400,
                        1797818400000,
                        "openai",
                        "gpt-6.3-astra",
                        "/workspace/cloud-proj",
                        26200,
                    ),
                )
                conn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "019ccc00-0000-7000-8000-000000000003",
                        "/nonexistent/migrated.jsonl",
                        1797732000,
                        1797732000000,
                        "openai",
                        "gpt-6.1-sol",
                        "/workspace/hist-proj",
                        100000,
                    ),
                )
            conn.close()

            res = collect_codex_cli(codex_home, include_sqlite=True)
            self.assertEqual(res.deduplicated_records, 1)
            self.assertEqual(res.diagnostics["sqlite_threads_counted"], 1)
            self.assertEqual(res.diagnostics["cloud_tokens"], 26200 + 100000)
            self.assertEqual(res.diagnostics["local_oss_tokens"], 6400)
            for ev in res.events:
                self.assertEqual(
                    ev.input_tokens + ev.output_tokens + ev.cache_write_tokens + ev.cache_read_tokens,
                    ev.total_tokens,
                )

            _, dep_gpt = classify_codex_model("o3-mini", "openai")
            _, dep_ds = classify_codex_model("deepseek-r1", "local")
            self.assertEqual(dep_gpt, "cloud")
            self.assertEqual(dep_ds, "local_oss")

    def test_cross_gateway_session_dedup_and_hard_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw_conn = sqlite3.connect(":memory:")
            with gw_conn:
                gw_conn.execute(
                    """
                    CREATE TABLE usage_logs (
                        created_at TEXT,
                        upstream_model TEXT,
                        model TEXT,
                        requested_model TEXT,
                        session_id TEXT,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        image_output_tokens INTEGER,
                        cache_creation_tokens INTEGER,
                        cache_read_tokens INTEGER,
                        total_cost REAL
                    )
                    """
                )
                gw_conn.execute(
                    "INSERT INTO usage_logs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "2026-12-21T05:00:00Z",
                        "claude-sonnet-4-6",
                        "claude-sonnet-4-6",
                        "claude-sonnet-4-6",
                        "shared-session-uuid-777",
                        12000,
                        3000,
                        0,
                        5000,
                        80000,
                        0.12,
                    ),
                )

            gw_res = collect_sub2api_pg(conn_override=gw_conn)
            self.assertTrue(gw_res.available)
            self.assertEqual(gw_res.gateway_sessions, {"shared-session-uuid-777"})

            cc_root = Path(tmp) / "claude_projects" / "app"
            cc_root.mkdir(parents=True)
            for sid, inp in (("shared-session-uuid-777", 12000), ("pure-local-uuid-888", 4000)):
                (cc_root / f"{sid}.jsonl").write_text(
                    json.dumps(
                        {
                            "timestamp": "2026-12-21T05:05:00Z",
                            "message": {
                                "id": f"msg_{sid}",
                                "model": "claude-sonnet-4-6",
                                "usage": {
                                    "input_tokens": inp,
                                    "output_tokens": 1000,
                                    "cache_creation_input_tokens": 0,
                                    "cache_read_input_tokens": 10000,
                                },
                            },
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )

            cc_res = collect_claude_code(
                Path(tmp) / "claude_projects",
                skip_sessions=gw_res.gateway_sessions,
            )
            self.assertEqual(cc_res.skipped_gateway_sessions, 1)
            self.assertEqual(cc_res.counted_sessions, {"pure-local-uuid-888"})

            pricing = PricingEngine(usd_to_cny="7.25")
            report = aggregate_results([gw_res, cc_res], pricing, period="all")
            self.assertTrue(report["reconciliation"]["passed"])
            self.assertEqual(report["reconciliation"]["gateway_session_overlap"], 0)
            self.assertEqual(report["reconciliation"]["bucket_diff"], 0)
            self.assertEqual(report["totals"]["total_tokens"], 115000)

            broken = json.loads(json.dumps(report))
            broken["totals"]["input_tokens"] += 1
            with self.assertRaises(ReconciliationError):
                verify_reconciliation(broken)

            gw_conn.close()


class TestFuzzDemoAndEdgeCases(unittest.TestCase):
    def test_malformed_jsonl_nanosecond_timestamps_and_chmod_000_fuzz(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. Antigravity fuzz: null/[] lines, string step_index, bool tokens, nanosecond timestamps, chmod 000
            ag_good_dir = base / "ag" / "conv-fuzz" / ".system_generated" / "logs"
            ag_good_dir.mkdir(parents=True)
            ag_locked_dir = base / "ag" / "conv-locked" / ".system_generated" / "logs"
            ag_locked_dir.mkdir(parents=True)
            locked_ag_file = ag_locked_dir / "transcript.jsonl"
            locked_ag_file.write_text('{"input_tokens": 500}\n', encoding="utf-8")

            ag_lines = [
                "null",
                "[]",
                '"just a string tokens"',
                "12345",
                "{corrupted json tokens",
                json.dumps(
                    {
                        "step_index": "step-alpha-01",
                        "created_at": 1766304000123456789,  # nanosecond epoch
                        "model": ["unexpected", "list"],
                        "usage": ["not", "a", "dict"],
                        "metadata": ["not-dict"],
                        "input_tokens": "1200",
                        "cache_read_tokens": True,  # bool must NOT become 1
                        "output_tokens": 300,
                    }
                ),
                # Duplicate string step_index -> deduplicated cleanly
                json.dumps(
                    {
                        "step_index": "step-alpha-01",
                        "created_at": "1766304005123456789",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1200,
                        "cache_read_tokens": 800,
                        "output_tokens": 400,
                    }
                ),
                json.dumps(
                    {
                        "step_index": ["bad_list_index"],
                        "created_at": 99999999999999999999999999999,  # overflow timestamp falls back to mtime
                        "model": "gemini-4-carbon-medium",
                        "input_tokens": -500,  # negative clamped to 0
                        "output_tokens": 250,
                    }
                ),
            ]
            (ag_good_dir / "transcript.jsonl").write_text("\n".join(ag_lines) + "\n", encoding="utf-8")

            # 2. Claude Code fuzz: list message/usage/cache_creation, bool tokens, chmod 000
            cc_dir = base / "cc" / "fuzz-proj"
            cc_dir.mkdir(parents=True)
            locked_cc_file = cc_dir / "locked-sess.jsonl"
            locked_cc_file.write_text('{"usage": {"input_tokens": 100}}\n', encoding="utf-8")

            cc_lines = [
                'null /* "usage" */',
                '["usage", 1, 2]',
                json.dumps({"timestamp": "not-a-date", "message": ["usage-list"], "usage": "bad-str"}),
                json.dumps(
                    {
                        "timestamp": 1766304000123456,  # microsecond epoch
                        "sessionId": ["bad-sid"],
                        "cwd": {"bad": "cwd"},
                        "message": {
                            "id": ["bad-id"],
                            "model": None,
                            "usage": {
                                "input_tokens": 2000,
                                "output_tokens": False,
                                "cache_creation_input_tokens": 500,
                                "cache_creation": ["malformed-list-instead-of-dict"],
                                "cache_read_input_tokens": "3000",
                            },
                        },
                    }
                ),
            ]
            (cc_dir / "fuzz-sess.jsonl").write_text("\n".join(cc_lines) + "\n", encoding="utf-8")

            # 3. Codex CLI fuzz: list payload/info/total_token_usage/input_tokens_details, nanosecond timestamp, chmod 000
            cx_dir = base / "cx" / "sessions" / "2026"
            cx_dir.mkdir(parents=True)
            locked_cx_file = cx_dir / "locked-rollout.jsonl"
            locked_cx_file.write_text('{"type":"token_count"}\n', encoding="utf-8")

            cx_lines = [
                "null",
                "[1, 2, 3]",
                json.dumps({"type": "session_meta", "payload": ["list-payload"]}),
                json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": ["list-info"]}}),
                json.dumps(
                    {
                        "timestamp": 1766304000999888777,  # nanosecond epoch
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "model": "gpt-6.1-sol",
                            "info": {
                                "last_token_usage": ["bad-last-list"],
                                "total_token_usage": {
                                    "input_tokens": 5000,
                                    "cached_input_tokens": ["bad-cached-list"],
                                    "input_tokens_details": ["malformed-details-list"],
                                    "output_tokens": 600,
                                },
                            },
                        },
                    }
                ),
            ]
            (cx_dir / "fuzz-rollout.jsonl").write_text("\n".join(cx_lines) + "\n", encoding="utf-8")

            locked_files = [locked_ag_file, locked_cc_file, locked_cx_file]
            for lf in locked_files:
                os.chmod(lf, 0)

            try:
                report = collect_and_reconcile(
                    period="all",
                    antigravity_dir=base / "ag",
                    claude_dir=base / "cc",
                    codex_dir=base / "cx",
                )
                self.assertTrue(report["reconciliation"]["passed"])
                # AG: (1200+800+400) + 250 = 2650; CC: 2000+500+3000 = 5500; CX: 5000+600 = 5600
                if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
                    self.assertEqual(report["totals"]["total_tokens"], 2650 + 5500 + 5600)
            finally:
                for lf in locked_files:
                    os.chmod(lf, stat.S_IRUSR | stat.S_IWUSR)

    def test_demo_mode_reconciliation_cli_and_empty_machine_web_flow(self) -> None:
        # 1. --demo report across periods passes 100% zero-diff reconciliation & exceeds 30M tokens on 'all'
        demo_all = collect_and_reconcile(period="all", demo=True)
        self.assertTrue(demo_all["is_demo"])
        self.assertTrue(demo_all["reconciliation"]["passed"])
        self.assertGreater(demo_all["totals"]["total_tokens"], 30_000_000)
        self.assertEqual(demo_all["unpriced_models"], [])
        self.assertGreaterEqual(len(demo_all["monthly_timeline"]), 3)

        demo_7d = collect_and_reconcile(period="7d", demo=True)
        self.assertTrue(demo_7d["reconciliation"]["passed"])
        self.assertGreater(demo_7d["totals"]["total_tokens"], 0)

        # 2. Empty machine summary hides Sub2API Gateway [未检出] and empty card uses #e5e5ea neutral bar
        with tempfile.TemporaryDirectory() as empty_tmp:
            empty_base = Path(empty_tmp)
            empty_rep = collect_and_reconcile(
                period="all",
                antigravity_dir=empty_base / "no-ag",
                claude_dir=empty_base / "no-cc",
                codex_dir=empty_base / "no-cx",
            )
            self.assertEqual(empty_rep["totals"]["total_tokens"], 0)
            summary_txt = format_summary_text(empty_rep)
            self.assertNotIn("Sub2API Gateway", summary_txt)

            empty_html, _ = build_card_html(empty_rep)
            self.assertIn("background:#e5e5ea", empty_html)
            self.assertNotIn("flex:1;background:#0071e3", empty_html)

            # Pure-Claude card SVG must ONLY render Anthropic stroke (#d97757), NEVER Google blue (#0071e3) stroke
            cc_only_dir = empty_base / "cc_only" / "proj"
            cc_only_dir.mkdir(parents=True)
            (cc_only_dir / "s1.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-20T05:00:00Z",
                        "cwd": "/private/secret-workspace",
                        "message": {
                            "id": "m_only_claude",
                            "model": "claude-opus-5-5",
                            "usage": {"input_tokens": 5000, "output_tokens": 1000, "cache_read_input_tokens": 20000},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            claude_only_rep = collect_and_reconcile(
                period="all",
                antigravity_dir=empty_base / "no-ag",
                claude_dir=empty_base / "cc_only",
                codex_dir=empty_base / "no-cx",
            )
            cc_card_html, _ = build_card_html(claude_only_rep, privacy=False)
            self.assertIn('stroke="#d97757"', cc_card_html)
            self.assertNotIn('stroke="#0071e3"', cc_card_html)

            # Web server empty-machine detection + ?demo=1 preview toggle + ?privacy=1 server-side masking
            app = LedgerWebApp(
                report_builder=lambda p, demo=False: collect_and_reconcile(
                    period=p,
                    antigravity_dir=empty_base / "no-ag",
                    claude_dir=empty_base / "no-cc",
                    codex_dir=empty_base / "no-cx",
                    demo=demo,
                ),
                default_period="all",
            )
            srv = create_http_server("127.0.0.1", 0, app)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ledger?period=all&demo=0", timeout=5) as r0:
                    d0 = json.loads(r0.read().decode("utf-8"))
                    self.assertEqual(d0["totals"]["total_tokens"], 0)
                    self.assertTrue(d0["local_all_empty"])

                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/ledger?period=all&demo=1&privacy=1", timeout=5
                ) as r1:
                    d1 = json.loads(r1.read().decode("utf-8"))
                    self.assertTrue(d1["is_demo"])
                    self.assertTrue(d1["privacy_masked"])
                    self.assertGreater(d1["totals"]["total_tokens"], 30_000_000)
                    self.assertEqual(d1["workspaces"][0]["workspace"], "Workspace-01")
            finally:
                srv.shutdown()
                srv.server_close()

        # 3. CLI --demo summary succeeds cleanly
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["summary", "--demo"])
        self.assertEqual(rc, 0)
        self.assertIn("合成演示样本", buf.getvalue())
        self.assertNotIn("Sub2API Gateway", buf.getvalue())

    def test_ssh_remote_bundle_python39_compat_windows_chrome_and_install_sh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1. Verify ssh_fleet remote bundle executes cleanly under current Python (and /usr/bin/python3 if present)
            script = _build_remote_bundle(
                {
                    "host_label": "test-remote",
                    "tz_offset_minutes": 480,
                    "start_iso": None,
                    "end_iso": None,
                    "skip_sessions": [],
                    "paths": {
                        "antigravity_brain": str(base / "none-ag"),
                        "claude_projects": str(base / "none-cc"),
                        "codex_home": str(base / "none-cx"),
                    },
                }
            )
            interpreters = [sys.executable]
            if Path("/usr/bin/python3").exists():
                interpreters.append("/usr/bin/python3")
            for py_bin in interpreters:
                proc = subprocess.run(
                    [py_bin, "-"],
                    input=script,
                    text=True,
                    capture_output=True,
                    timeout=15,
                    check=True,
                )
                parsed = json.loads(proc.stdout)
                self.assertEqual(len(parsed), 3)

            # 2. Verify Windows Chrome / Edge path discovery via PROGRAMFILES / LOCALAPPDATA
            fake_pf = base / "ProgramFiles"
            fake_edge = fake_pf / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            fake_edge.parent.mkdir(parents=True)
            fake_edge.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(fake_edge, 0o755)

            old_pf = os.environ.get("PROGRAMFILES")
            os.environ["PROGRAMFILES"] = str(fake_pf)
            try:
                found = find_chrome_binary(str(fake_edge))
                self.assertEqual(found, str(fake_edge))
            finally:
                if old_pf is None:
                    os.environ.pop("PROGRAMFILES", None)
                else:
                    os.environ["PROGRAMFILES"] = old_pf

            # 3. Verify install.sh / install.ps1 inside isolated fake HOME sandbox
            repo_root = Path(__file__).resolve().parent.parent
            fake_home = base / "fake_home"
            fake_home.mkdir()
            if os.name == "nt":
                env = dict(os.environ, USERPROFILE=str(fake_home), HOME=str(fake_home))
                subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(repo_root / "install.ps1")],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=True,
                )
            else:
                env = dict(os.environ, HOME=str(fake_home))
                subprocess.run(
                    ["bash", str(repo_root / "install.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=True,
                )
            for sub_dir in (".agents/skills/ai-token-ledger/SKILL.md", ".claude/skills/ai-token-ledger/SKILL.md"):
                installed = fake_home / sub_dir
                self.assertTrue(installed.is_file())
                content = installed.read_text(encoding="utf-8")
                self.assertNotIn("<REPO_DIR>", content)
                self.assertNotIn(str(repo_root), content)
            wrapper = fake_home / ".local" / "bin" / ("token-ledger.cmd" if os.name == "nt" else "token-ledger")
            self.assertTrue(wrapper.is_file())
            self.assertIn(str(repo_root), wrapper.read_text(encoding="utf-8"))


class TestPricingCliWebAndCard(unittest.TestCase):
    def test_pricing_fuzzy_matching_and_exchange_rate(self) -> None:
        engine = PricingEngine(usd_to_cny=Decimal("7.25"))
        self.assertEqual(engine.resolve("gemini-pro-orchestrator-neon").family, "Orchestrator (Neon)")
        self.assertEqual(engine.resolve("deepseek-v4-pro").family, "DeepSeek V4 Pro")
        r_ag = engine.resolve("gemini-4-carbon-medium")
        self.assertEqual(r_ag.vendor, "Google")
        self.assertEqual(r_ag.input_per_1m, Decimal("4.0"))

        r_cc = engine.resolve("claude-opus-5-5-medium")
        self.assertEqual(r_cc.vendor, "Anthropic")
        self.assertEqual(r_cc.input_per_1m, Decimal("4.0"))
        self.assertEqual(r_cc.cache_write_1h_per_1m, Decimal("8.0"))

        r_gpt = engine.resolve("gpt-6.3-astra-custom")
        self.assertEqual(r_gpt.vendor, "OpenAI")
        self.assertEqual(r_gpt.output_per_1m, Decimal("40.0"))

        _, costs = engine.price_tokens(
            "gemini-4-carbon-high",
            input_tokens=1_000_000,
            output_tokens=500_000,
            cache_read_tokens=10_000_000,
        )
        self.assertEqual(costs["total"], Decimal("16.0"))

    def test_end_to_end_cli_privacy_card_and_web_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ag_dir = base / "ag" / "conv-01" / ".system_generated" / "logs"
            ag_dir.mkdir(parents=True)
            (ag_dir / "transcript.jsonl").write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T01:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 20000,
                        "cache_read_tokens": 80000,
                        "output_tokens": 2000,
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            cc_dir = base / "cc" / "proj-a"
            cc_dir.mkdir(parents=True)
            (cc_dir / "s1.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-22T01:10:00Z",
                        "cwd": "/private/secret/project-alpha",
                        "message": {
                            "id": "m1",
                            "model": "claude-sonnet-4-6",
                            "usage": {
                                "input_tokens": 10000,
                                "output_tokens": 1000,
                                "cache_creation_input_tokens": 2000,
                                "cache_read_input_tokens": 50000,
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            cx_dir = base / "cx" / "sessions" / "2026"
            cx_dir.mkdir(parents=True)
            (cx_dir / "r1.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-22T01:20:00Z",
                        "type": "event_msg",
                        "payload": {
                            "model": "gpt-6.1-sol",
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 30000,
                                    "cached_input_tokens": 25000,
                                    "output_tokens": 1000,
                                }
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            report = collect_and_reconcile(
                period="all",
                antigravity_dir=base / "ag",
                claude_dir=base / "cc",
                codex_dir=base / "cx",
                privacy=False,
            )
            self.assertEqual(report["totals"]["total_tokens"], 102000 + 63000 + 31000)
            masked = apply_privacy_mask(report)
            self.assertEqual(masked["workspaces"][0]["workspace"], "Workspace-01")

            json_out = base / "out.json"
            rc = cli_main(
                [
                    "json",
                    "--period",
                    "all",
                    "--antigravity-dir",
                    str(base / "ag"),
                    "--claude-dir",
                    str(base / "cc"),
                    "--codex-dir",
                    str(base / "cx"),
                    "--privacy",
                    "--out",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            loaded = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertNotIn("project-alpha", json.dumps(loaded))

            card_res = render_card(report, base / "card.html", html_only=True, privacy=True)
            self.assertEqual(card_res["mode"], "html")
            card_text = (base / "card.html").read_text(encoding="utf-8")
            self.assertIn("AI TOKEN LEDGER", card_text)
            self.assertNotIn("project-alpha", card_text)

            app = LedgerWebApp(report_builder=lambda p, demo=False: report, default_period="all")
            srv = create_http_server("127.0.0.1", 0, app)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r1:
                    self.assertEqual(r1.status, 200)
                    self.assertTrue(json.loads(r1.read().decode())["ok"])
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ledger?period=all&privacy=1", timeout=5) as r2:
                    self.assertEqual(r2.status, 200)
                    api_data = json.loads(r2.read().decode())
                    self.assertEqual(api_data["totals"]["total_tokens"], 196000)
                    self.assertTrue(api_data["privacy_masked"])
            finally:
                srv.shutdown()
                srv.server_close()


class TestOrcaMultiRootAndNasMirror(unittest.TestCase):
    def test_orca_sessions_expansion_and_cross_dir_conv_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            gemini_brain = base / "gemini_brain"
            orca_root = base / "orca" / "agy-sessions"

            # Same conv_id appears in both gemini_brain (older partial) and orca session (complete) + a second orca session
            dup_cid = "conv-shared-001"
            for b_dir, out_tok in [
                (gemini_brain / dup_cid / ".system_generated" / "logs", 200),
                (orca_root / "hash_a" / "brain" / dup_cid / ".system_generated" / "logs", 500),
                (orca_root / "hash_b" / "brain" / "conv-orca-only" / ".system_generated" / "logs", 900),
            ]:
                b_dir.mkdir(parents=True)
                (b_dir / "transcript.jsonl").write_text(
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-28T09:00:00Z",
                            "model": "gemini-4-carbon-high",
                            "input_tokens": 1000,
                            "output_tokens": out_tok,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )

            combined_spec = f"{gemini_brain}{os.pathsep}{orca_root}"
            cr = collect_antigravity(combined_spec)
            self.assertTrue(cr.available)
            self.assertEqual(cr.counted_sessions, {dup_cid, "conv-orca-only"})
            # dup_cid keeps max snapshot (1000+500=1500), conv-orca-only is (1000+900=1900) => total 3400
            self.assertEqual(sum(e.total_tokens for e in cr.events), 1500 + 1900)
            self.assertEqual(cr.deduplicated_records, 1)

    def test_remote_bundle_ascii_safety_for_windows_gbk_ssh(self) -> None:
        script = _build_remote_bundle(
            {
                "host_label": "主力台式机-PC",
                "tz_offset_minutes": 480,
                "start_iso": None,
                "end_iso": None,
                "skip_sessions": [],
                "paths": {"antigravity_brain": "C:/Users/中文目录/nonexistent"},
            }
        )
        self.assertTrue(script.isascii())
        proc = subprocess.run(
            [sys.executable, "-"],
            input=script,
            capture_output=True,
            text=True,
            encoding="ascii",
            timeout=15,
            check=True,
        )
        parsed = json.loads(proc.stdout)
        self.assertEqual(len(parsed), 3)

    def test_space_iso_py39_periods_host_conservation_and_web_security(self) -> None:
        from collectors import normalize_iso_for_py39, safe_parse_timestamp, DEFAULT_TZ
        from ledger.reconcile import resolve_period
        import urllib.error

        # 1. Space-separated 9-digit fractional seconds & compact +0800 / -0500 timezone offsets
        norm1 = normalize_iso_for_py39("2026-12-29 03:04:05.123456789+0800")
        self.assertEqual(norm1, "2026-12-29 03:04:05.123456+08:00")
        st1 = safe_parse_timestamp("2026-12-29 03:04:05.1-0500", None, DEFAULT_TZ)
        self.assertIsNotNone(st1)

        # 2. 'week' and 'month' period resolution + 10-dim host conservation check
        s_wk, e_wk, _ = resolve_period("week")
        s_mo, e_mo, _ = resolve_period("month")
        self.assertIsNotNone(s_wk)
        self.assertIsNotNone(e_wk)
        self.assertIsNotNone(s_mo)
        self.assertIsNotNone(e_mo)

        demo_rep = collect_and_reconcile(period="all", demo=True)
        self.assertEqual(demo_rep["reconciliation"]["host_diff"], 0)
        tampered_host = json.loads(json.dumps(demo_rep))
        tampered_host["hosts"][0]["total_tokens"] += 1
        with self.assertRaises(ReconciliationError):
            verify_reconciliation(tampered_host)

        # 3. web_server.py XSS escaping, DNS rebinding Host rejection, LRU cache cap, and default_privacy enforcement
        xss_app = LedgerWebApp(
            report_builder=lambda p, demo=False: demo_rep,
            default_period='all";alert(1);</script>',
            default_privacy=True,
        )
        rendered = xss_app.render_index_html()
        self.assertNotIn('</script><script>', rendered)
        self.assertNotIn('period: "all";alert(1);', rendered)

        for i in range(45):
            xss_app.get_report(f"{i + 1}d", demo=True)
        self.assertLessEqual(len(xss_app._cache), 32)

        srv = create_http_server("127.0.0.1", 0, xss_app)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # Unauthenticated ?privacy=0 must NOT unmask when server was started with default_privacy=True
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ledger?period=all&privacy=0", timeout=5) as r_priv:
                d_priv = json.loads(r_priv.read().decode("utf-8"))
                self.assertTrue(d_priv.get("privacy_masked"))

            # Public Host header (DNS Rebinding) must be rejected with 403
            reb_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/ledger?period=all",
                headers={"Host": "rebind.attacker.com:8795"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(reb_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # Tunnel header CF-Connecting-IP must be rejected with 403 in LAN mode
            cf_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/ledger?period=all",
                headers={"CF-Connecting-IP": "203.0.113.42"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_cf:
                urllib.request.urlopen(cf_req, timeout=5)
            self.assertEqual(ctx_cf.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_round2_codex_cross_period_local_oss_and_antigravity_cache_write(self) -> None:
        from datetime import datetime, timezone
        from collectors.codex_cli import classify_codex_model, collect_codex_cli
        from ledger.pricing import PricingEngine

        # 1. Local OSS models (including codex --oss gpt-oss-* and repo-prefixed models) must resolve to $0 (local_oss)
        for m_name, prov in (("gpt-oss-20b", "ollama"), ("ollama/qwen3:32b", "openai"), ("custom-tune", "lmstudio")):
            _, dep = classify_codex_model(m_name, prov)
            self.assertEqual(dep, "local_oss", msg=f"{m_name}/{prov}")

        pe = PricingEngine()
        for oss_m in ("gpt-oss-20b", "qwen3-32b", "deepseek-r1:70b", "llama-4-scout", "glm-5-local", "mistral-nemo"):
            rate = pe.resolve(oss_m, deployment="local_oss")
            self.assertEqual(rate.matched_key, "(local_oss)", msg=oss_m)
            self.assertTrue(rate.priced)
            _, cost_info = pe.price_tokens(oss_m, input_tokens=500_000, output_tokens=100_000, deployment="local_oss")
            self.assertEqual(cost_info["total"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 2. Antigravity cache_creation_input_tokens & multi-root anonymous step dedup
            ag_logs = base / "ag_brain" / "conv-cw-01" / ".system_generated" / "logs"
            ag_logs2 = base / "ag_brain_orca" / "conv-cw-01" / ".system_generated" / "logs"
            ag_logs.mkdir(parents=True)
            ag_logs2.mkdir(parents=True)
            anon_line = json.dumps(
                {
                    "created_at": "2026-12-29T02:00:00Z",
                    "model": "claude-sonnet-4-6",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 300,
                        "cache_creation_input_tokens": 4000,
                        "cache_read_input_tokens": 2000,
                    },
                }
            ) + "\n"
            (ag_logs / "transcript.jsonl").write_text(anon_line, encoding="utf-8")
            (ag_logs2 / "transcript.jsonl").write_text(anon_line, encoding="utf-8")
            ag_res = collect_antigravity(f"{ag_logs.parents[2]}{os.pathsep}{ag_logs2.parents[2]}")
            self.assertEqual(len(ag_res.events), 1)
            self.assertEqual(ag_res.events[0].cache_write_5m_tokens, 4000)
            self.assertEqual(ag_res.events[0].total_tokens, 7300)

            # 3. Codex cross-period additivity: thread created on Day 1 (in state_5.sqlite), turns executed on Day 2 (in live .jsonl)
            cx_home = base / "codex_home"
            cx_sess = cx_home / "sessions" / "2026" / "12" / "28"
            cx_sess.mkdir(parents=True)
            tid = "019d0000-aaaa-bbbb-cccc-1234567890ab"
            rollout_fp = cx_sess / f"rollout-2026-12-28T23-55-00-{tid}.jsonl"
            rollout_fp.write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": "2026-12-28T15:55:00Z", "type": "session_meta", "payload": {"id": tid, "cwd": "/repo", "model": "gpt-5-codex"}}),
                        json.dumps({"timestamp": "2026-12-29T02:10:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 40000, "cached_input_tokens": 30000, "output_tokens": 10000}}}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # Non-UUID custom rollout file overlapping with gateway skip_session_ids
            custom_fp = cx_sess / "rollout-custom.jsonl"
            custom_fp.write_text(
                json.dumps({"timestamp": "2026-12-29T02:15:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 9000, "cached_input_tokens": 0, "output_tokens": 1000}}}})
                + "\n",
                encoding="utf-8",
            )

            sqlite_db = cx_home / "state_5.sqlite"
            sconn = sqlite3.connect(str(sqlite_db))
            try:
                sconn.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY,
                        rollout_path TEXT,
                        created_at INTEGER,
                        created_at_ms INTEGER,
                        model_provider TEXT,
                        model TEXT,
                        cwd TEXT,
                        tokens_used INTEGER
                    )
                    """
                )
                day1_epoch = int(datetime(2026, 12, 28, 15, 55, tzinfo=timezone.utc).timestamp())
                sconn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (tid, str(rollout_fp), day1_epoch, day1_epoch * 1000, "openai", "gpt-5-codex", "/repo", 50000),
                )
                sconn.commit()
            finally:
                sconn.close()

            d1_start = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
            d2_start = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
            d3_start = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)

            r_day1 = collect_codex_cli(cx_home, start_dt=d1_start, end_dt=d2_start, tz=timezone.utc, skip_sessions={"rollout-custom"})
            r_day2 = collect_codex_cli(cx_home, start_dt=d2_start, end_dt=d3_start, tz=timezone.utc, skip_sessions={"rollout-custom"})
            r_both = collect_codex_cli(cx_home, start_dt=d1_start, end_dt=d3_start, tz=timezone.utc, skip_sessions={"rollout-custom"})

            self.assertEqual(sum(e.total_tokens for e in r_day1.events), 0)
            self.assertEqual(sum(e.total_tokens for e in r_day2.events), 50000)
            self.assertEqual(sum(e.total_tokens for e in r_both.events), 50000)
            self.assertEqual(r_day2.skipped_gateway_sessions, 1)
            self.assertNotIn("rollout-custom", r_day2.counted_sessions)


if __name__ == "__main__":
    unittest.main()
