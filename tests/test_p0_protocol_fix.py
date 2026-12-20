"""P0 协议与流式回归测试。"""

import json
import os
import sys
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_SRC = os.path.join(_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from cc_pulse import cli as mod


class ProtocolEnumSanity(unittest.TestCase):
    def test_provider_accepts_explicit_protocol(self):
        provider = mod.Provider(
            name="test",
            app_type="claude",
            base_url="https://example.test",
            api_key="test",
            auth_mode="bearer",
            protocol=mod.Protocol.OPENAI_CHAT_COMPLETIONS,
        )
        self.assertEqual(provider.protocol, mod.Protocol.OPENAI_CHAT_COMPLETIONS)
        self.assertEqual(
            mod.detect_protocol(provider)["detected"], "openai_chat_completions"
        )


class ProbeStreamConsistency(unittest.TestCase):
    def test_stream_uses_supplied_expected_answer(self):
        answer = "答案是 13"
        self.assertTrue(mod._answer_correct(answer, "13"))
        self.assertFalse(mod._answer_correct(answer, "5"))
        with open(os.path.join(_SRC, "cc_pulse", "probe.py"), encoding="utf-8") as file:
            source = file.read()
        start = source.index("def probe_stream(")
        end = source.index("\n\ndef _status_badge", start)
        self.assertIn("_answer_correct(answer_text, expected)", source[start:end])


class HealthCheckWrongAnswerDetail(unittest.TestCase):
    def test_http_200_wrong_answer_shows_reason(self):
        provider = mod.Provider(
            name="WrongAnswer",
            app_type="claude",
            base_url="https://example.test",
            api_key="",
            auth_mode="none",
            tiers=[mod.ModelTier("haiku", "model", "model")],
        )
        args = type(
            "Args",
            (),
            {
                "current_only": False,
                "failover_only": False,
                "stealth": False,
                "workers": 1,
                "timeout": 1,
                "db": ":memory:",
                "probe_max_tokens": 16,
                "probe_enable_thinking": False,
                "user_agent": None,
                "stainless_version": None,
                "with_history": False,
                "json": False,
                "skip_tls_verify": False,
                "retry": 0,
            },
        )()
        result = {
            "name": "WrongAnswer",
            "type": "claude",
            "base_url": "https://example.test",
            "auth_mode": "none",
            "overall_ok": False,
            "best_tier": None,
            "attempts": [
                {
                    "tier": "haiku",
                    "model": "model",
                    "status": 200,
                    "elapsed": 0.1,
                    "error": "",
                    "correct": False,
                    "answer": "错误答案",
                }
            ],
        }
        original_probe = mod.probe
        lines = []
        try:
            mod.probe = lambda *args, **kwargs: result
            with patch.object(mod, "_archive_check_results"):
                rc = mod.run_health_check(args, [provider], lines.append)
        finally:
            mod.probe = original_probe
        output = "\n".join(lines)
        self.assertEqual(rc, 3)
        self.assertIn("不可用详情", output)
        self.assertIn("答案不符，实际回答", output)
        self.assertIn("错误答案", output)


class HealthCheckProbeBinding(unittest.TestCase):
    def test_run_health_check_calls_probe_without_shadowing(self):
        calls = []
        providers = [
            mod.Provider(
                name=name,
                app_type="claude",
                base_url="https://example.test",
                api_key="",
                auth_mode="none",
                tiers=[mod.ModelTier("haiku", "model", "model")],
            )
            for name in ("Provider-A", "Provider-B")
        ]
        args = type(
            "Args",
            (),
            {
                "current_only": False,
                "failover_only": False,
                "stealth": False,
                "workers": 1,
                "timeout": 1,
                "db": ":memory:",
                "probe_max_tokens": 16,
                "probe_enable_thinking": False,
                "user_agent": None,
                "stainless_version": None,
                "with_history": False,
                "json": False,
                "skip_tls_verify": False,
                "retry": 0,
            },
        )()

        def fake_probe(provider, *probe_args, **probe_kwargs):
            calls.append(provider.name)
            return {
                "name": provider.name,
                "type": "claude",
                "base_url": provider.base_url,
                "auth_mode": "none",
                "overall_ok": True,
                "best_tier": "haiku",
                "attempts": [
                    {
                        "tier": "haiku",
                        "model": "model",
                        "status": 200,
                        "elapsed": 0.1,
                        "error": "",
                        "correct": True,
                        "answer": "5",
                    }
                ],
            }

        original_probe = mod.probe
        lines = []
        try:
            mod.probe = fake_probe
            with patch.object(mod, "_archive_check_results"):
                rc = mod.run_health_check(args, providers, lines.append)
        finally:
            mod.probe = original_probe
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["Provider-A", "Provider-B"])
        self.assertIn("可用详情", "\n".join(lines))


class ExtractAnswerProtocolFallback(unittest.TestCase):
    """extract_answer 与 build_probe_request 必须走同一协议解析（回归：UNKNOWN 误判）。"""

    def test_unknown_protocol_openrouter_extracts_openai_answer(self):
        provider = mod.Provider(
            name="t",
            app_type="claude",
            base_url="https://example.test/v1/chat/completions",
            api_key="k",
            auth_mode="bearer",
            tiers=[mod.ModelTier("default", "m", "m")],
            is_openrouter=True,
            protocol=mod.Protocol.UNKNOWN,
        )
        body = json.dumps({"choices": [{"message": {"content": "5"}}]})
        self.assertEqual(mod.extract_answer(provider, body), "5")

    def test_unknown_protocol_codex_extracts_responses_answer(self):
        provider = mod.Provider(
            name="t",
            app_type="codex",
            base_url="https://example.test/v1",
            api_key="k",
            auth_mode="bearer",
            tiers=[mod.ModelTier("default", "m", "m")],
            protocol=mod.Protocol.UNKNOWN,
        )
        self.assertEqual(mod.extract_answer(provider, '{"output_text": "5"}'), "5")
        reason = mod._response_failure_reason(provider, '{"status": "failed"}', "")
        self.assertIn("failed", reason)


class BuildProtoUrlDedup(unittest.TestCase):
    """base_url 已含 /v1/messages 时不得重复拼接（回归：/v1/messages/v1/messages）。"""

    def _provider(self, base_url):
        return mod.Provider(
            name="t",
            app_type="claude",
            base_url=base_url,
            api_key="k",
            auth_mode="authtoken",
            tiers=[mod.ModelTier("default", "m", "m")],
            protocol=mod.Protocol.ANTHROPIC_MESSAGES,
        )

    def test_base_with_messages_suffix_not_duplicated(self):
        p = self._provider("https://example.test/v1/messages")
        self.assertEqual(
            mod._build_proto_url(p, mod.Protocol.ANTHROPIC_MESSAGES),
            "https://example.test/v1/messages",
        )

    def test_plain_base_appends_messages_once(self):
        p = self._provider("https://example.test")
        self.assertEqual(
            mod._build_proto_url(p, mod.Protocol.ANTHROPIC_MESSAGES),
            "https://example.test/v1/messages",
        )
        self.assertEqual(
            mod._build_proto_url(p, mod.Protocol.UNKNOWN),
            "https://example.test/v1/messages",
        )


class RedirectClassificationTest(unittest.TestCase):
    """3xx 归 protocol_incompatible（回归：重定向被归 UNKNOWN 无提示）。"""

    def test_redirect_status_is_protocol_incompatible(self):
        for status in (301, 302, 307, 308):
            cat, _ = mod.classify_error("{}", status)
            self.assertEqual(cat, mod.ErrorCategory.PROTOCOL_INCOMPATIBLE)

    def test_redirect_body_includes_location_hint(self):
        body = "HTTP 301 重定向（已拒绝跟随以保护凭据）→ https://x/v1/messages"
        cat, display = mod.classify_error(body, 301)
        self.assertEqual(cat, mod.ErrorCategory.PROTOCOL_INCOMPATIBLE)
        self.assertIn("/v1/messages", display)


class RetryAfterPrecisionTest(unittest.TestCase):
    """retry-after 仅认显式重置语义（回归：任意时间被当预计恢复）。"""

    def test_plain_timestamp_without_reset_word_is_none(self):
        self.assertIsNone(
            mod._parse_retry_after("request at 2026-08-07 23:10:15 failed")
        )
        self.assertIsNone(mod._parse_retry_after("log 23:10:15"))

    def test_reset_word_before_and_after_timestamp(self):
        self.assertIsNotNone(mod._parse_retry_after("reset at 23:10:15"))
        self.assertIsNotNone(
            mod._parse_retry_after("限额将在 2026-08-07 23:10:15 重置")
        )
        self.assertIsNotNone(mod._parse_retry_after("将在 23:10:15 恢复"))

    def test_retry_after_seconds_still_works(self):
        r = mod._parse_retry_after("retry-after: 120")
        self.assertIsNotNone(r)
        self.assertIn("分钟", r)


class ClaudeCmdDetectionTest(unittest.TestCase):
    """Windows 优先 claude.cmd（回归：无 shell 找不到 claude.cmd 永远回退默认版本）。"""

    def test_win32_tries_cmd_first(self):
        import unittest.mock as mock

        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd[0])
            if cmd[0] == "claude.cmd":
                return type(
                    "R", (), {"returncode": 0, "stdout": "2.3.1 (Claude Code)"}
                )()
            raise OSError("not found")

        with (
            mock.patch.object(mod.subprocess, "run", fake_run),
            mock.patch.object(mod.sys, "platform", "win32"),
        ):
            self.assertEqual(mod._detect_claude_cli_version(), "2.3.1")
        self.assertEqual(calls[0], "claude.cmd")

    def test_all_candidates_fail_falls_back(self):
        import unittest.mock as mock

        with (
            mock.patch.object(mod.subprocess, "run", side_effect=OSError("nope")),
            mock.patch.object(mod.sys, "platform", "linux"),
        ):
            self.assertEqual(
                mod._detect_claude_cli_version(), mod._DEFAULT_CLAUDE_CLI_VERSION
            )


if __name__ == "__main__":
    unittest.main()
