#!/usr/bin/env python3
"""
CC-Pulse — cc-switch 供应商健康检测脚本（独立运行，不改 cc-switch 任何东西）

直接只读 cc-switch 的 SQLite 数据库，对每个供应商的上游 endpoint 发一次
真实问题探测请求，收集状态码、完整错误信息和实际回答内容。

特点:
  - 不依赖 cc-switch 运行状态（只读它的数据库）
  - 不依赖 CLIProxyAPI（直接打上游）
  - 批量并发 + 完整错误信息透传
  - 认证头按 cc-switch 配置走（AUTH_TOKEN→Bearer，API_KEY→x-api-key）
  - 路径拼接不去重（和真实 Claude Code 一致，muyuan.do/v1 → /v1/v1/messages）
  - 模型多档回退：haiku→sonnet→opus→fable→default，每档结果都报告
  - 探测真实问题：发 "2+3=?" 校验能否正确回答，而非只测连通

用法:
    python check_ccswitch_health.py
    python check_ccswitch_health.py --failover-only --workers 8
    python check_ccswitch_health.py check --type claude --timeout 60
"""

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from pathlib import Path

if __package__ in (None, ""):
    _src_dir = str(Path(__file__).resolve().parent.parent)
    if _src_dir not in sys.path:
        sys.path.insert(0, _src_dir)

from cc_pulse import net as _ccpulse_net
from cc_pulse import output as _ccpulse_output
from cc_pulse import probe as ccpulse_probe

# 拆分后子模块的私有名经 module __getattr__ 透传，保证 importlib.util
# 加载本文件时外部仍可按原名访问 net/output/probe/store 层符号。
from cc_pulse import store as ccpulse_store
from cc_pulse.archive import parse_since, run_trend
from cc_pulse.env import run_env_check
from cc_pulse.net import (  # noqa: F401
    STREAM_DONE_MARKERS,
    ErrorCategory,
    HttpResponse,
    StreamEvent,
    _category_from_status,
    _error_category_for_urlerror,
    _http_request,
    _is_tls_error,
    _parse_retry_after,
    _process_sse_event,
    _read_httperror_body,
    _sanitize_display,
    _sanitize_raw_body,
    _sse_event_to_dict,
    _ssl_contexts,
    classify_error,
    create_ssl_context,
    open_url_no_redirect,
    parse_sse_lines,
)
from cc_pulse.output import (
    _output_stream,
    _sanitize_for_terminal,
    _sanitize_url_for_display,
    ensure_utf8_stdio,
    say,
)
from cc_pulse.probe import (  # noqa: F401
    _CLAUDE_CLI_VERSION_CACHE,
    _CLAUDE_VERSION_LOCK,
    _COMPARE_DEFAULT_INCLUDE,
    _DEFAULT_CLAUDE_CLI_VERSION,
    _INSPECT_DEFAULT_INCLUDE,
    _MODEL_SUFFIX_PATTERNS,
    _MODEL_SUFFIX_REGEX,
    _PROBE_PNG_B64,
    _STAINLESS_PACKAGE_VERSION,
    _THINKING_PRONE_RE,
    _TOOL_DESC,
    _TOOL_NAME,
    EXPECTED_ANSWER,
    PROBE_MAX_TOKENS,
    PROBE_PROMPTS,
    PROBE_QUESTION,
    STEALTH_JITTER_MAX,
    STEALTH_JITTER_MIN,
    STEALTH_MAX_WORKERS,
    TIER_ENV_KEYS,
    TIER_ORDER,
    FetchModelsResult,
    HistoryResult,
    InspectDimensionResult,
    ModelTier,
    ProbeStreamResult,
    ProbeTierResult,
    Protocol,
    Provider,
    _answer_correct,
    _authenticity_verdict,
    _build_context_filler,
    _build_proto_payload,
    _build_proto_url,
    _check_usage_consistency,
    _claude_cli_version,
    _claude_code_headers,
    _collect_models_for_probe,
    _detect_claude_cli_version,
    _detect_cloud_backend,
    _detect_crosspack_fields,
    _drain_non_sse_stream,
    _drain_sse_stream,
    _extract_thinking_signatures,
    _has_valid_thinking_signature,
    _inspect_model_consistency,
    _inspect_one_model,
    _inspect_text,
    _inspect_thinking,
    _inspect_verdict,
    _is_rate_limited,
    _is_thinking_prone_model,
    _normalize_model_id,
    _probe_cache_replay,
    _probe_one_model,
    _probe_tools,
    _probe_vision,
    _resolve_protocol,
    _response_has_thinking_signal,
    _status_badge,
    _user_agent,
    build_auth_headers,
    build_probe_request,
    compare_models,
    detect_protocol,
    extract_answer,
    extract_model_ids,
    extract_usage,
    fetch_models,
    probe,
    probe_context_smoke,
    probe_model_metadata,
    probe_stream,
    probe_tier,
    rebuild_provider_for_inspect,
)
from cc_pulse.store import (  # noqa: F401
    build_manual_provider,
    load_providers,
    load_standalone_providers,
    parse_provider,
    query_stats,
    select_provider_history,
    summarize_provider_history,
)


def __getattr__(name: str):
    for _m in (_ccpulse_net, _ccpulse_output, ccpulse_probe, ccpulse_store):
        try:
            return getattr(_m, name)
        except AttributeError:
            continue
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


DB_PATH = str(Path.home() / ".cc-switch" / "cc-switch.db")


def run_list_models(args, providers, say) -> int:
    """拉取每个供应商的 /v1/models 模型目录（不进行健康探测）。"""
    if getattr(args, "current_only", False):
        scope = "仅当前激活"
    elif getattr(args, "failover_only", False):
        scope = "故障转移队列"
    else:
        scope = "全部"
    args_type = getattr(args, "type", "claude")
    source_label = getattr(args, "_config_source_label", None) or args.db
    if getattr(args, "configured_only", False):
        if getattr(args, "probe", False):
            say("--configured-only 与 --probe 不能同时使用")
            return 2
        rows = [
            {
                "name": p.name,
                "configured_models": [
                    {"tier": t.tier, "model": t.model} for t in p.tiers
                ],
                "models": [],
            }
            for p in providers
        ]
        if getattr(args, "json", False):
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "command": "list-models",
                        "scope": scope,
                        "type": args_type,
                        "providers": rows,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                flush=True,
            )
        else:
            for row in rows:
                say(row["name"])
                for model in row["configured_models"]:
                    say(f"  {model['tier']}: {model['model']}")
        return 0
    say(f"从 {source_label} 加载 {len(providers)} 个供应商 ({scope})")
    say(
        f"拉取模型列表: GET /v1/models  并发: {args.workers}  超时: {args.timeout}s (type={args_type})\n"
    )
    results = []
    result_by_provider = {}
    _ua = getattr(args, "user_agent", None)
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {
            ex.submit(
                copy_context().run,
                fetch_models,
                p,
                args.timeout,
                args.skip_tls_verify,
                _ua,
            ): p
            for p in providers
        }
        for i, fut in enumerate(as_completed(futs), 1):
            p = futs[fut]
            try:
                r = fut.result()
            except Exception as exc:
                r = {
                    "name": getattr(p, "name", "?"),
                    "base_url": _sanitize_url_for_display(
                        getattr(p, "base_url", "?"), getattr(p, "api_key", None)
                    ),
                    "status": 0,
                    "elapsed": 0,
                    "error": _sanitize_display(
                        f"内部异常: {type(exc).__name__}: {exc}",
                        getattr(p, "api_key", None),
                    ),
                    "error_category": ErrorCategory.UNKNOWN.value,
                    "models": [],
                }
            results.append(r)
            result_by_provider[id(p)] = r
            if r["status"] == 200:
                say(
                    f"[{i:>2}/{len(providers)}] ✅ {r['name'][:24]:24} {len(r['models'])} 个模型"
                )
            else:
                say(
                    f"[{i:>2}/{len(providers)}] ❌ {r['name'][:24]:24} [{r['status']}] {r['error'][:40]}"
                )

    ok = [r for r in results if r["status"] == 200]
    say(f"\n{'=' * 60}")
    say(f"完成: ✅ {len(ok)} 个供应商返回模型列表  共 {len(results)} 个")
    say(f"{'=' * 60}")
    for r in ok:
        say(f"\n■ {r['name']}  ({len(r['models'])} 个模型)  {r['base_url']}")
        for mid in r["models"]:
            say(f"    {mid}")
    fail = [r for r in results if r["status"] != 200]
    if fail:
        say(f"\n未返回模型列表的供应商（{len(fail)} 个）:")
        for r in fail:
            say(f"  ❌ {r['name'][:24]:24} [{r['status']}] {r['error']}")

    # --probe：拉列表后逐模型轻量探测（验证真实可用）
    probe_reports = []
    if getattr(args, "probe", False):
        source = getattr(args, "source", "listed")
        say(f"\n{'=' * 60}")
        say(f"探测模式: 轻量(text)  来源: {source}")
        say(f"{'=' * 60}")
        for p in providers:
            fr = result_by_provider[id(p)]
            model_ids = _collect_models_for_probe(p, fr, source)
            if not model_ids:
                say(f"\n■ {p.name}: 无可探测模型（source={source}）")
                continue
            say(f"\n■ {p.name}  待探测 {len(model_ids)} 个模型")
            model_reports = []
            for j, mid in enumerate(model_ids, 1):
                rep = _probe_one_model(p, mid, args)
                model_reports.append(rep)
                tr = rep["text"]
                badge = (
                    "✅"
                    if tr["status"] == "pass"
                    else ("⚠" if tr["status"] == "fail" else "❌")
                )
                line = (
                    f"  [{j:>2}/{len(model_ids)}] {badge} {mid[:32]:32} "
                    f"[{tr['http_status']}] {tr['elapsed_seconds']}s"
                    f'  "{tr["answer"][:20]}"'
                )
                say(line)
            probe_reports.append(
                {
                    "provider": p.name,
                    "app_type": p.app_type,
                    "base_url": _sanitize_url_for_display(p.base_url, p.api_key),
                    "models": model_reports,
                }
            )

    if getattr(args, "json", False):
        # 给每个 provider 附配置档位（带档位名），供启动器标注「[haiku 档位]」
        for p in providers:
            result_by_provider[id(p)]["configured_models"] = [
                {"tier": t.tier, "model": t.model} for t in p.tiers
            ]
        report = {
            "schema_version": 1,
            "command": "list-models",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "scope": scope,
            "type": args_type,
            "providers": results,
        }
        if getattr(args, "probe", False):
            report["probe"] = {
                "source": getattr(args, "source", "listed"),
                "reports": probe_reports,
            }
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return 0


def _archive_check_results(args, providers, results) -> None:
    """把 check 探测结果追加到本地归档（供 trend 跨次聚合）。

    每条 provider 记录：ts / provider / model / status / latency / ttft / error_category。
    失败不阻断探测：IO 或数据异常全部吞掉。
    """
    try:
        from cc_pulse.archive import append_records, archive_path

        path = archive_path(getattr(args, "archive", None))
        now = int(time.time())
        records = []
        for r in results:
            ok = r.get("overall_ok")
            bt = r.get("best_tier")
            attempt = None
            if ok and bt:
                attempt = next((a for a in r["attempts"] if a["tier"] == bt), None)
            if attempt is None and r["attempts"]:
                attempt = r["attempts"][0]
            record = {
                "ts": now,
                "command": "check",
                "provider": r.get("name", "?"),
                "model": (attempt or {}).get("model", "?") or "?",
                "status": "ok" if ok else "fail",
                "latency": (attempt or {}).get("elapsed"),
                # ttft 字段有意省略：check 路径不跑流式探测，添 null 字段误导
                "error_category": (attempt or {}).get("error_category"),
            }
            records.append(record)
        append_records(path, records, rotate=True)
    except Exception as e:
        sys.stderr.write(f"警告: check 结果归档失败: {e}\n")


def _archive_inspect_results(args, reports) -> None:
    try:
        from cc_pulse.archive import append_records, archive_path

        records = []
        now = int(time.time())
        for report in reports:
            if report.get("command") != "inspect":
                continue
            text = report.get("text") or {}
            stream = report.get("streaming") or {}
            verdict = report["summary"]["verdict"]
            records.append(
                {
                    "ts": now,
                    "command": "inspect",
                    "provider": report["provider"],
                    "model": report["model"],
                    "status": "ok" if verdict in ("healthy", "skipped") else "fail",
                    "latency": text.get("elapsed_seconds"),
                    "ttft": stream.get("ttft_seconds"),
                    "error_category": text.get("error_category"),
                }
            )
        if records:
            append_records(
                archive_path(getattr(args, "archive", None)), records, rotate=True
            )
    except Exception as e:
        sys.stderr.write(f"警告: inspect 结果归档失败: {e}\n")


def run_health_check(args, providers, say) -> int:
    """对每个供应商按档位回退顺序进行真实问题探测。

    进度策略：
      - 每个档位尝试结束立刻打印一行（on_attempt）
      - 每个供应商全部档位结束后再打印汇总行
      - say() 默认 flush，配合启动器 -u，避免管道块缓冲导致「全部结束才显示」
    """
    if getattr(args, "current_only", False):
        scope = "仅当前激活"
    elif getattr(args, "failover_only", False):
        scope = "故障转移队列"
    else:
        scope = "全部"
    _stealth = getattr(args, "stealth", False)
    _workers = min(args.workers, STEALTH_MAX_WORKERS) if _stealth else args.workers
    source_label = getattr(args, "_config_source_label", None) or args.db
    say(f"从 {source_label} 加载 {len(providers)} 个供应商 ({scope})")
    _mode = f"  隐身: 开(并发≤{STEALTH_MAX_WORKERS}+随机延迟)" if _stealth else ""
    say(f"并发: {_workers}  超时: {args.timeout}s{_mode}")
    say(f"探测问题: 问题池随机抽取（{len(PROBE_PROMPTS)} 条，答案宽松匹配）")
    say(f"档位回退: {' → '.join(TIER_ORDER)}  认证: 按配置  路径: 不去重")
    say("进度: 每档完成立即显示，供应商完成显示汇总\n")

    results = []
    health_started = time.perf_counter()
    _notes_map = {
        p.name: (p.notes or "").strip() for p in providers
    }  # 供应商名→运营备注
    _mt = getattr(args, "probe_max_tokens", PROBE_MAX_TOKENS)
    _dt = not getattr(args, "probe_enable_thinking", False)
    _ua = getattr(args, "user_agent", None)
    _sv = getattr(args, "stainless_version", None)

    def _on_attempt(p: Provider, r: dict) -> None:
        # 档位级增量：多线程下可能交错，但每行原子且带供应商名
        st = r.get("status", 0)
        if st == 200 and r.get("correct"):
            say(
                f"  · {p.name[:22]:22} {r['tier']:6} [ok] {r.get('elapsed', 0)}s "
                f'回答:"{r.get("answer", "")}"'
            )
        elif st == 200:
            say(
                f"  · {p.name[:22]:22} {r['tier']:6} [答案不符] {r.get('elapsed', 0)}s "
                f'"{r.get("answer", "")}"'
            )
        else:
            err = (r.get("error") or "")[:40]
            say(
                f"  · {p.name[:22]:22} {r['tier']:6} [{st}] {r.get('elapsed', 0)}s {err}"
            )

    output_stream = _output_stream.get()
    history_since = getattr(args, "history_since", "24h") or "24h"
    with_history = (
        getattr(args, "with_history", False)
        and not getattr(args, "no_db", False)
        and Path(args.db).exists()
    )
    history_stats = None
    history_error = None

    def _probe_in_parent_context(p: Provider) -> dict:
        # ThreadPoolExecutor 不会自动复制上下文（只有 ProcessPoolExecutor 会），
        # 这里显式把父线程的输出流传给 worker，否则 _on_attempt 的 say() 会落到 stdout。
        token = _output_stream.set(output_stream)
        try:
            return probe(
                p,
                args.timeout,
                args.skip_tls_verify,
                _mt,
                _dt,
                _ua,
                _on_attempt,
                stainless_version=_sv,
                stealth=_stealth,
                max_retries=getattr(args, "retry", 0),
            )
        finally:
            _output_stream.reset(token)

    with ThreadPoolExecutor(max_workers=_workers) as ex:
        futs = {
            ex.submit(copy_context().run, _probe_in_parent_context, p): p
            for p in providers
        }
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                r = fut.result()
            except Exception as exc:
                p = futs[fut]
                r = {
                    "name": p.name,
                    "type": p.app_type,
                    "base_url": _sanitize_url_for_display(p.base_url, p.api_key),
                    "auth_mode": p.auth_mode,
                    "overall_ok": False,
                    "best_tier": None,
                    "attempts": [
                        {
                            "tier": "?",
                            "model": "?",
                            "status": 0,
                            "elapsed": 0,
                            "error": _sanitize_display(
                                f"内部异常: {type(exc).__name__}: {exc}", p.api_key
                            ),
                            "error_category": ErrorCategory.UNKNOWN.value,
                        }
                    ],
                }
            results.append(r)
            icon = "✅" if r["overall_ok"] else "❌"
            if r["overall_ok"]:
                bt = r["best_tier"]
                # 找到成功那档的答案
                ans = next((a["answer"] for a in r["attempts"] if a["tier"] == bt), "")
                say(
                    f'[{i:>2}/{len(providers)}] {icon} {r["name"][:24]:24} ✓{bt} 回答:"{ans}"'
                )
            else:
                # 列出每个失败档位的简短结果
                fails = " | ".join(
                    f"{a['tier']}:{a['status']}({a['error'][:30]})"
                    for a in r["attempts"]
                )
                _nt = _notes_map.get(r["name"], "")
                _sfx = f"  notes:{_nt[:40]}" if _nt else ""
                say(
                    f"[{i:>2}/{len(providers)}] {icon} {r['name'][:24]:24} {fails}{_sfx}"
                )
            if with_history:
                if history_stats is None and history_error is None:
                    try:
                        history_stats = query_stats(
                            args.db, since_ts=_history_cutoff(history_since)
                        )
                    except Exception as exc:
                        history_error = (
                            f"  history: 读取失败 ({type(exc).__name__}: {exc})"
                        )
                if history_error is not None:
                    say(history_error)
                else:
                    say(
                        _format_history_summary(
                            select_provider_history(history_stats, r["name"]),
                            history_since,
                        )
                    )
    ok = [r for r in results if r["overall_ok"]]
    fail = [r for r in results if not r["overall_ok"]]
    ratio = len(ok) / len(results) if results else 0.0
    alert_threshold = getattr(args, "alert_threshold", None)
    alert_triggered = bool(
        alert_threshold is not None and results and ratio < alert_threshold
    )
    say(f"\n{'=' * 60}")
    say(
        f"完成: ✅ {len(ok)} 可用(能正确回答)  ❌ {len(fail)} 不可用  共 {len(results)} 个"
    )
    say(f"{'=' * 60}")

    if fail:
        say("\n不可用详情（每档尝试结果）:")
        for r in fail:
            _nt = _notes_map.get(r["name"], "")
            say(f"  ❌ {r['name'][:24]:24} {r['base_url']}  [auth:{r['auth_mode']}]")
            if _nt:
                say(f"      notes: {_nt[:60]}")
            for a in r["attempts"]:
                say(
                    f"      {a['tier']:8} {a['model']:28} [{a['status']}] {a['elapsed']}s"
                )
                if a["error"]:
                    say(f"               → {a['error']}")
                elif a["status"] == 200 and a.get("correct") is False:
                    say(
                        f'               → 答案不符，实际回答:"{a.get("answer", "")[:80]}"'
                    )

    if ok:
        say("\n可用详情:")
        for r in ok:
            bt = r["best_tier"]
            a = next(x for x in r["attempts"] if x["tier"] == bt)
            say(
                f'  ✅ {r["name"][:24]:24} 档位:{bt:8} {a["model"]:28} {a["elapsed"]}s 回答:"{a["answer"]}"'
            )

    # 健康供应商推荐：只读不改库，输出可消费的切换提示
    if ok and fail:
        say("\n💡 推荐切换到健康供应商（只读提示，不会自动改库）:")
        rec = min(
            ok,
            key=lambda x: next(
                a["elapsed"] for a in x["attempts"] if a["tier"] == x["best_tier"]
            ),
        )
        rec_a = next(a for a in rec["attempts"] if a["tier"] == rec["best_tier"])
        say(
            f"  首选: {rec['name']}（{rec['best_tier']} 档位 {rec_a['model']}，{rec_a['elapsed']}s）"
        )
        say(f"  → 在 cc-switch 切换到「{rec['name']}」即可")

    # JSON 模式：最后输出结构化报告到 stdout
    if getattr(args, "json", False):
        # 结果按 providers 的输入顺序（sort_index）稳定排序，
        # 避免 as_completed 的完成序导致 JSON 每次不同；type 纳入 key，
        # 防止 --type all 下同名供应商互相覆盖。
        order = {(p.app_type, p.name): i for i, p in enumerate(providers)}
        results_sorted = sorted(
            results,
            key=lambda r: order.get((r.get("type"), r.get("name")), 1_000_000),
        )
        summary_obj = {
            "total": len(results),
            "available": len(ok),
            "unavailable": len(fail),
            "available_ratio": round(ratio, 4) if results else 0,
        }
        if alert_threshold is not None:
            summary_obj["alert_threshold"] = alert_threshold
            summary_obj["alert_triggered"] = alert_triggered
        json_report = {
            "schema_version": 2,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "db_path": source_label,
            "scope": (
                "current"
                if getattr(args, "current_only", False)
                else "failover"
                if getattr(args, "failover_only", False)
                else "all"
            ),
            "type": getattr(args, "type", "claude"),
            "probe_question": "randomized",
            "probe_pool_size": len(PROBE_PROMPTS),
            "stealth": _stealth,
            "tier_order": TIER_ORDER,
            "elapsed_seconds": round(time.perf_counter() - health_started, 2),
            "summary": summary_obj,
            "providers": results_sorted,
        }
        print(json.dumps(json_report, ensure_ascii=False, indent=2), flush=True)

    # 归档：每次 check 探测结果追加一行 JSONL（供 trend 跨次聚合），失败不阻断
    _archive_check_results(args, providers, results)

    # 告警阈值：可用率低于阈值时输出告警并触发非零退出码（cron 可据此触发）
    if alert_triggered:
        say(
            f"⚠ 告警: 可用率 {ratio * 100:.0f}% 低于阈值 {alert_threshold * 100:.0f}%",
        )
    if results and not ok:
        return 3
    if fail or alert_triggered:
        return 1
    return 0


def resolve_inspect_target(args, providers, say) -> tuple:
    """解析 inspect 子命令的目标 (Provider, model_id, error_message)。

    返回 (provider, model_id, None) 成功；或 (None, None, error_message) 失败。
    不做实际探测，只做"目标是否可识别"的判断。
    """
    name = args.provider
    model = args.model

    # 1. 找到供应商
    p = next((x for x in providers if x.name == name), None)
    if p is None:
        return None, None, f"未找到供应商: {name!r}（当前 type={args.type}）"

    # 2. 按 source 处理模型
    if args.source == "configured":
        # 精确匹配 raw_model 或 stripped model
        for t in p.tiers:
            if t.raw_model == model or t.model == model:
                # 默认用 stripped model（与 check 子命令一致，上游可能拒带 [1M] 后缀）；
                # --keep-suffix 时保留原始 raw_model
                return p, (t.raw_model if args.keep_suffix else t.model), None
        available = [t.raw_model for t in p.tiers] or ["(无档位)"]
        return (
            None,
            None,
            (f"供应商 {name!r} 未配置模型 {model!r}；可用档位: {', '.join(available)}"),
        )

    if args.source == "manual":
        if not model:
            return None, None, "inspect --source manual 需要 --model"
        # 强制使用用户提供的字面值；--keep-suffix 决定是否去后缀
        raw = model
        clean = raw if args.keep_suffix else re.sub(r"\[.*?\]$", "", raw)
        return p, clean, None

    if args.source == "listed":
        # 调一次 /v1/models，找到则复用供应商
        r = fetch_models(
            p,
            args.timeout,
            args.skip_tls_verify,
            user_agent=getattr(args, "user_agent", None),
            max_retries=getattr(args, "retry", 0),
        )
        if r["status"] != 200:
            return (
                None,
                None,
                f"拉取 /v1/models 失败: [{r['status']}] {r['error'][:80]}",
            )
        if model not in r["models"]:
            preview = ", ".join(r["models"][:10])
            return (
                None,
                None,
                (f"供应商 {name!r} /v1/models 中未列出 {model!r}；前 10 个: {preview}"),
            )
        raw = model
        clean = raw if args.keep_suffix else re.sub(r"\[.*?\]$", "", raw)
        return p, clean, None

    return None, None, f"未知 source: {args.source}"


_INSPECT_INCLUDE_DIMENSIONS = {
    "text",
    "streaming",
    "model-consistency",
    "protocol",
    "error-classification",
    "metadata",
    "context",
    "thinking",
    "tools",
    "vision",
    "cache-replay",
}


def _parse_include(raw: str | None, default: str) -> set[str]:
    """解析 --include；None/空 → default。"""
    src = default if raw is None else raw
    out = {x.strip() for x in src.split(",") if x.strip()}
    return out or {x.strip() for x in default.split(",") if x.strip()}


def _resolve_inspect_include(args, default: str) -> set[str]:
    """解析 inspect 维度；未知维度直接报参数错误。"""
    include = _parse_include(getattr(args, "include", None), default)
    unknown = sorted(include - _INSPECT_INCLUDE_DIMENSIONS)
    if unknown:
        allowed = ", ".join(sorted(_INSPECT_INCLUDE_DIMENSIONS))
        raise ValueError(
            f"未知 --include 维度: {', '.join(unknown)}；可用维度: {allowed}"
        )
    if getattr(args, "auth_full", False):
        include |= {"cache-replay"}
    return include


def _is_human_output(args) -> bool:
    """--format 显式指定时优先，否则使用 --human。"""
    output_format = getattr(args, "output_format", None)
    if output_format is not None:
        return output_format == "human"
    return bool(getattr(args, "human", False))


def _parse_compare_targets(spec: str) -> list[tuple[str, str]]:
    """解析 --compare 规格字符串 → [(provider, model), ...]。

    格式：逗号分隔的 'provider/model' 对。
    provider 名或 model 名本身含 / 时，最后一个 / 之后是 model，之前是 provider。
    """
    out = []
    for raw in (spec or "").split(","):
        part = raw.strip()
        if not part:
            continue
        if "/" not in part:
            raise ValueError(f"--compare 项缺少 '/'：{part!r}（应为 provider/model）")
        provider, model = part.rsplit("/", 1)
        provider, model = provider.strip(), model.strip()
        if not provider or not model:
            raise ValueError(f"--compare 项 provider 或 model 为空：{part!r}")
        out.append((provider, model))
    if len(out) < 2:
        raise ValueError("--compare 至少需要 2 个 'provider/model' 目标")
    return out


def _run_inspect_compare(args, providers, say) -> int:
    """--compare: 对多个 (provider, model) 跑同一组维度，输出对齐对比报告。"""
    try:
        targets = _parse_compare_targets(args.compare)
    except ValueError as e:
        say(str(e))
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "command": "inspect-compare",
                    "error": str(e),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    # 对比默认 text+streaming；只有用户显式 --include 才扩维度
    include = _resolve_inspect_include(args, _COMPARE_DEFAULT_INCLUDE)
    _mt = getattr(args, "probe_max_tokens", PROBE_MAX_TOKENS)
    _dt = not getattr(args, "probe_enable_thinking", False)
    _ua = getattr(args, "user_agent", None)
    human = _is_human_output(args)
    delay = float(getattr(args, "probe_delay", 3.0) or 0)

    say(f"对比模式: {len(targets)} 个目标 · include={','.join(sorted(include))}")
    results = []
    for i, (pname, mid) in enumerate(targets, 1):
        say(f"\n[{i}/{len(targets)}] {pname} / {mid}")
        single = argparse.Namespace(**vars(args))
        single.provider = pname
        single.model = mid
        single.source = "manual"  # 对比跨供应商，不走 configured 校验
        single.all_models = False
        single.models = None
        single.compare = None
        p, model_id, err = resolve_inspect_target(single, providers, say)
        if p is None:
            say(f"  跳过: {err}")
            results.append(
                {
                    "provider": pname,
                    "model": mid,
                    "error": err,
                    "text": {
                        "status": "error",
                        "elapsed_seconds": 0,
                        "answer": "",
                        "correct": False,
                        "http_status": 0,
                        "error_category": "resolve_failed",
                        "error": err,
                    },
                    "streaming": {"status": "not_run"},
                    "summary": {"verdict": "unavailable"},
                }
            )
            continue
        inspect_p = rebuild_provider_for_inspect(p, model_id)
        report = _inspect_one_model(inspect_p, model_id, args, include, _mt, _dt, _ua)
        report["model_source"] = "manual"
        results.append(report)
        if i < len(targets) and delay > 0:
            time.sleep(delay)

    # 汇总对比表
    rows = []
    for r in results:
        t = r.get("text") or {}
        s = r.get("streaming") or {}
        rows.append(
            {
                "provider": r.get("provider"),
                "model": r.get("model"),
                "verdict": (r.get("summary") or {}).get("verdict", "error"),
                "text_status": t.get("status"),
                "text_elapsed": t.get("elapsed_seconds"),
                "answer": (t.get("answer") or "")[:40],
                "correct": t.get("correct"),
                "streaming_status": s.get("status"),
                "ttft": s.get("ttft_seconds"),
                "stream_elapsed": s.get("elapsed_seconds"),
                "error_category": t.get("error_category") or s.get("error_category"),
            }
        )

    out = {
        "schema_version": 1,
        "command": "inspect-compare",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "targets": [{"provider": p, "model": m} for p, m in targets],
        "include": sorted(include),
        "comparison": rows,
        "reports": results,
    }

    if human:
        say(_format_compare_human(rows))
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)

    _archive_inspect_results(args, results)
    # 退出码：全 healthy → 0；部分 → 1；全失败 → 3
    ok = sum(1 for r in rows if r["verdict"] in ("healthy", "skipped"))
    if ok == len(rows):
        return 0
    if ok > 0:
        return 1
    return 3


def _format_compare_human(rows: list) -> str:
    """对比报告人类可读表格。"""
    lines = ["=" * 72, "  对比报告", "=" * 72]
    hdr = f"{'#':>2}  {'provider':<18} {'model':<28} {'verdict':<12} {'text':>5} {'ttft':>6} {'ans'}"
    lines.append(hdr)
    lines.append("-" * 72)
    for i, r in enumerate(rows, 1):
        ttft = f"{r['ttft']:.2f}" if isinstance(r.get("ttft"), (int, float)) else "-"
        te = (
            f"{r['text_elapsed']:.2f}"
            if isinstance(r.get("text_elapsed"), (int, float))
            else "-"
        )
        ans = (r.get("answer") or "")[:20]
        lines.append(
            f"{i:>2}  {(r.get('provider') or '?'):<18} "
            f"{(r.get('model') or '?'):<28} "
            f"{(r.get('verdict') or '?'):<12} "
            f"{te:>5} {ttft:>6} {ans}"
        )
    lines.append("=" * 72)
    return "\n".join(lines)


def run_inspect(args, providers, say) -> int:
    """单一模型深度检测（7 维度：text/streaming/metadata/context/thinking/tools/vision）。"""
    # --format 显式指定时优先；未指定时才使用 --human。
    if getattr(args, "output_format", None) is None:
        args.output_format = "human" if getattr(args, "human", False) else "json"
    try:
        _resolve_inspect_include(args, _INSPECT_DEFAULT_INCLUDE)
    except ValueError as exc:
        say(str(exc))
        print(
            json.dumps(
                {"schema_version": 1, "command": "inspect", "error": str(exc)},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    if getattr(args, "compare", None):
        return _run_inspect_compare(args, providers, say)
    if (
        args.source == "manual"
        and not getattr(args, "model", None)
        and not (getattr(args, "all_models", False) or getattr(args, "models", None))
    ):
        err = "inspect --source manual 需要 --model"
        say(err)
        print(
            json.dumps(
                {"schema_version": 1, "command": "inspect", "error": err},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    if not getattr(args, "provider", None):
        say("inspect 需要 --provider，或改用 --compare 'A/m1,B/m2'")
        if (
            not _is_human_output(args)
            and getattr(args, "output_format", None) != "card"
        ):
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "command": "inspect",
                        "error": "missing --provider",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 2
    if getattr(args, "all_models", False) or getattr(args, "models", None):
        return _run_inspect_all(args, providers, say)
    p, model_id, err = resolve_inspect_target(args, providers, say)
    if p is None:
        say(err)
        if (
            not _is_human_output(args)
            and getattr(args, "output_format", None) != "card"
        ):
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "command": "inspect",
                        "error": err,
                        "provider": getattr(args, "provider", None),
                        "model": getattr(args, "model", None),
                        "source": getattr(args, "source", None),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 2

    inspect_p = rebuild_provider_for_inspect(p, model_id)
    include = _resolve_inspect_include(args, _INSPECT_DEFAULT_INCLUDE)
    _mt = getattr(args, "probe_max_tokens", PROBE_MAX_TOKENS)
    _dt = not getattr(args, "probe_enable_thinking", False)
    _ua = getattr(args, "user_agent", None) or p.custom_user_agent

    if getattr(args, "with_metadata", False):
        say("提示: --with-metadata 已废弃，metadata 默认包含在 --include 中")

    report = _inspect_one_model(
        inspect_p,
        model_id,
        args,
        include,
        _mt,
        _dt,
        _ua,
        orig_provider=p,
    )
    verdict = (report.get("summary") or {}).get("verdict", "unavailable")

    if (
        getattr(args, "with_history", False)
        and not getattr(args, "no_db", False)
        and Path(args.db).exists()
    ):
        try:
            since = getattr(args, "history_since", "24h") or "24h"
            report["history"] = summarize_provider_history(
                args.db, inspect_p.name, since_ts=parse_since(since)
            )
            report["history_since"] = since
        except Exception as e:
            report["history"] = {"error": f"{type(e).__name__}: {e}"}
    if getattr(args, "output_format", None) == "card":
        print(format_inspect_card(report), flush=True)
    elif _is_human_output(args):
        text = format_inspect_human(report)
        if report.get("history") and not report["history"].get("error"):
            h = report["history"]
            since = report.get("history_since", "24h")
            rate = f"{h.get('success_rate', 0) * 100:.0f}%"
            text += (
                f"\n  history({since}): 请求{h.get('total')} 成功{rate} "
                f"失败{h.get('fail')} 主因={h.get('top_fail_category') or '-'} "
                f"路由≠{h.get('mismatch_rate', 0) * 100:.0f}%"
            )
        elif report.get("history", {}).get("error"):
            text += f"\n  history: {report['history']['error']}"
        say(text)
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)

    _archive_inspect_results(args, (report,))
    return 0 if verdict in ("healthy", "skipped") else 1


def _run_inspect_all(args, providers, say) -> int:
    """--all-models / --models: 对一 provider 下多个模型逐个跑 inspect。"""
    name = args.provider
    p = next((x for x in providers if x.name == name), None)
    if p is None:
        say(f"未找到供应商: {name!r}（当前 type={args.type}）")
        return 2

    configured = [t.model for t in p.tiers]
    listed = []

    # --models 优先：用户直接指定模型 ID 列表
    if getattr(args, "models", None):
        models = [m.strip() for m in args.models.split(",") if m.strip()]
        models = list(dict.fromkeys(models))  # 去重保序
        say(f"批量 inspect: {name} · {len(models)} 个模型 (用户指定)")
    else:
        src = getattr(args, "source", "configured")
        if src in ("listed", "both"):
            _ua = getattr(args, "user_agent", None)
            r = fetch_models(
                p,
                args.timeout,
                args.skip_tls_verify,
                user_agent=_ua,
                max_retries=getattr(args, "retry", 0),
            )
            if r["status"] == 200:
                listed = r["models"]
            else:
                say(
                    f"拉 /v1/models 失败: [{r['status']}] {r['error'][:80]}；用 configured 降级"
                )
        if src == "configured":
            models = list(dict.fromkeys(configured))
        elif src == "listed":
            models = listed or list(dict.fromkeys(configured))
        else:  # both
            models = list(dict.fromkeys(configured + listed))
        say(f"批量 inspect: {name} · {len(models)} 个模型 (source={src})")

    if not models:
        say(f"供应商 {name!r} 无可用模型")
        return 2

    delay = float(getattr(args, "probe_delay", 3.0) or 0)
    max_retries = int(getattr(args, "max_retries", 1) or 0)
    human = _is_human_output(args)
    say(
        f"模型间延迟 {delay}s · 429 重试 {max_retries} 次 · 输出={'human' if human else 'json'}\n"
    )

    include = _resolve_inspect_include(args, _INSPECT_DEFAULT_INCLUDE)
    _mt = getattr(args, "probe_max_tokens", PROBE_MAX_TOKENS)
    _dt = not getattr(args, "probe_enable_thinking", False)
    _ua = getattr(args, "user_agent", None)

    fail_count = 0
    reports = []
    for i, m in enumerate(models, 1):
        say(f"\n{'=' * 60}")
        say(f"[{i}/{len(models)}] {m}")
        say(f"{'=' * 60}")

        single_args = argparse.Namespace(**vars(args))
        single_args.model = m
        single_args.all_models = False
        single_args.source = "manual"  # 批量不走 configured 校验
        p_single, model_id, err = resolve_inspect_target(single_args, providers, say)
        if p_single is None:
            say(f"错误: {err}")
            fail_count += 1
            reports.append(
                {
                    "provider": name,
                    "model": m,
                    "error": err,
                    "summary": {"verdict": "unavailable"},
                }
            )
            if i < len(models) and delay > 0:
                time.sleep(delay)
            continue

        inspect_p = rebuild_provider_for_inspect(p_single, model_id)
        # 429 重试
        attempt = 0
        while True:
            report = _inspect_one_model(
                inspect_p, model_id, args, include, _mt, _dt, _ua
            )
            report["model_source"] = getattr(args, "source", "manual")
            rate_hit = any(
                _is_rate_limited(report.get(k))
                for k in ("text", "streaming", "metadata", "tools", "vision")
            )
            if rate_hit and attempt < max_retries:
                attempt += 1
                wait = delay * attempt if delay > 0 else 3.0 * attempt
                say(f"  ⚠ 429 rate_limit，{wait:.1f}s 后重试 ({attempt}/{max_retries})")
                time.sleep(wait)
                continue
            break
        # 把限速重试次数写进 report，便于运维事后追溯
        report["rate_limit_retries"] = attempt
        if attempt > 0:
            report.setdefault("summary", {})["rate_limited"] = True

        reports.append(report)
        if human:
            say(format_inspect_human(report))
        else:
            # 流式 JSON：每个模型一行 NDJSON，便于实时消费
            print(json.dumps(report, ensure_ascii=False), flush=True)

        if report.get("summary", {}).get("verdict") not in ("healthy", "skipped"):
            fail_count += 1

        if i < len(models) and delay > 0:
            time.sleep(delay)

    say(f"\n{'=' * 60}")
    say(f"批量检测完成: {len(models)} 个模型, {fail_count} 个失败")
    say(f"{'=' * 60}")
    # human 模式末尾再打一张汇总表
    if human and reports:
        say("\n" + f"{'#':>3}  {'模型':<42}  verdict")
        say("-" * 60)
        for i, r in enumerate(reports, 1):
            v = (r.get("summary") or {}).get("verdict", "error")
            m = r.get("model", "?")
            say(f"{i:>3}  {m[:40]:<42}  {v}")
    _archive_inspect_results(args, reports)
    # 退出码粒度：0 全成功 / 1 部分失败 / 3 全部失败（仅批量模式）
    if fail_count == 0:
        return 0
    if fail_count < len(models):
        return 1  # 部分失败
    return 3  # 全部失败


def format_inspect_human(r: dict) -> str:
    """把 inspect 报告格式化为人类可读文本。"""
    lines = []
    lines.append("=" * 60)
    lines.append(f"  Provider:  {r['provider']}")
    lines.append(f"  Model:     {r['model']} ({r['model_source']})")
    lines.append(
        f"  Protocol:  {r['protocol']['detected']} · {r['protocol']['confidence']}"
    )
    bo = r.get("backend_origin") or {}
    if bo.get("label"):
        sigs_s = ", ".join(bo.get("signals") or [])
        lines.append(f"  Backend:   {bo['label']}" + (f" ({sigs_s})" if sigs_s else ""))
    if r.get("custom_user_agent"):
        lines.append(f"  UA:        {r['custom_user_agent']}")
    if r.get("notes"):
        lines.append(f"  Notes:     {r['notes']}")
    lines.append("=" * 60)
    lines.append("")

    # [1] 文本 + usage
    if r.get("text"):
        t = r["text"]
        if t["status"] == "pass":
            lines.append("[1/8] 文本探测")
            lines.append(f"  状态：✅ pass · {t['elapsed_seconds']}s")
            lines.append(f'  答案："{t["answer"]}" · 正确')
        elif t["status"] == "fail":
            lines.append("[1/8] 文本探测")
            lines.append(f"  状态：⚠ fail · {t['elapsed_seconds']}s")
            lines.append(f'  答案："{t["answer"]}" · 不正确')
        else:
            lines.append("[1/8] 文本探测")
            lines.append(
                f"  状态：❌ error · {t['elapsed_seconds']}s · [{t['error_category']}]"
            )
            if t["error"]:
                lines.append(f"  错误：{t['error']}")
    else:
        lines.append("[1/8] 文本探测 · skipped")
    u = r.get("usage") or {}
    if u.get("present"):
        lines.append(
            f"  usage：in={u.get('input_tokens')} out={u.get('output_tokens')}"
        )
    else:
        lines.append("  usage：未返回 / 未解析")

    # [2] 流式
    lines.append("")
    s = r.get("streaming") or {}
    if s.get("status") in ("pass", "fail", "error"):
        ttft = s.get("ttft_seconds")
        ttft_str = f"TTFT {ttft}s" if ttft is not None else "无首 token"
        lines.append("[2/8] 流式探测")
        if s["status"] == "pass":
            lines.append(f"  状态：✅ pass · {ttft_str} · 总 {s['elapsed_seconds']}s")
        elif s["status"] == "fail":
            lines.append(f"  状态：⚠ fail · {ttft_str} · 总 {s['elapsed_seconds']}s")
        else:
            lines.append(f"  状态：❌ error · [{s.get('error_category')}]")
            if s.get("error"):
                lines.append(f"  错误：{s['error']}")
        if s.get("content_type"):
            lines.append(f"  Content-Type: {s['content_type']}")
        if s.get("response_model"):
            lines.append(f"  响应模型: {s['response_model']}")
        if s.get("event_count") is not None:
            lines.append(f"  事件数: {s['event_count']}")
    else:
        lines.append(f"[2/8] 流式探测 · {s.get('status', 'not_run')}")

    # [3] 模型路由
    lines.append("")
    m = r.get("model_consistency") or {}
    if m.get("responded"):
        warn = m.get("warning") or ""
        lines.append("[3/8] 模型路由比对")
        lines.append(f"  请求：{m['requested']}")
        lines.append(f"  响应：{m['responded']}")
        lines.append(f"  匹配：{m.get('match')} {warn}")
    else:
        lines.append(f"[3/8] 模型路由比对 · {m.get('match', 'not_run')}")

    # [4] 元数据 / 上下文
    lines.append("")
    md = r.get("metadata") or {}
    ctx = r.get("context") or {}
    if md.get("status") in ("available", "unavailable"):
        lines.append("[4/8] 模型元数据")
        if md["status"] == "available":
            cwin = md.get("declared_context_window")
            mout = md.get("max_output_tokens")
            if cwin:
                lines.append(f"  声明上下文窗口：{cwin:,} tokens（供应商声明，非实测）")
            if mout:
                lines.append(f"  声明最大输出：{mout:,} tokens")
            caps = md.get("capabilities") or {}
            if caps:
                true_caps = [k for k, v in caps.items() if v]
                if true_caps:
                    lines.append(f"  能力：{', '.join(true_caps)}")
        else:
            lines.append(f"  状态：unavailable · [{md.get('error_category')}]")
            if md.get("error"):
                lines.append(f"  错误：{md['error'][:120]}")
    else:
        lines.append(f"[4/8] 模型元数据 · {md.get('status', 'not_run')}")
    if ctx.get("status") and ctx.get("status") != "skipped":
        lines.append(
            f"  上下文冒烟：{ctx.get('status')} · chars≈{ctx.get('approx_input_chars')} · "
            f"{ctx.get('token_estimate', '')}"
        )
        if ctx.get("error"):
            lines.append(f"  冒烟错误：{str(ctx['error'])[:120]}")

    # [5] Thinking
    lines.append("")
    th = r.get("thinking") or {}
    if th.get("status") == "skipped":
        lines.append(f"[5/8] Thinking · {th.get('status', 'not_run')}")
    elif th.get("verdict") or th.get("disabled") or th.get("enabled"):
        lines.append("[5/8] Thinking")
        lines.append(f"  verdict：{th.get('verdict', 'unknown')}")
        d = th.get("disabled") or {}
        e = th.get("enabled") or {}
        if d:
            lines.append(
                f"  disable：{d.get('status')} http={d.get('http_status')} "
                f"answer={d.get('has_answer')} think_sig={d.get('has_thinking_signal')}"
            )
        if e:
            lines.append(
                f"  enable ：{e.get('status')} http={e.get('http_status')} "
                f"answer={e.get('has_answer')} think_sig={e.get('has_thinking_signal')}"
            )
    else:
        lines.append(f"[5/8] Thinking · {th.get('status', 'not_run')}")

    # [6] Tools
    lines.append("")
    tools = r.get("tools") or {}
    if tools.get("status") in ("pass", "fail", "error", "unsupported"):
        lines.append("[6/8] Tool use")
        icon = {"pass": "✅", "fail": "⚠", "error": "❌", "unsupported": "·"}.get(
            tools["status"], "·"
        )
        lines.append(
            f"  状态：{icon} {tools['status']} · support={tools.get('protocol_support')}"
        )
        if tools.get("tool_name_seen"):
            lines.append(f"  tool：{tools['tool_name_seen']}")
        if tools.get("error"):
            lines.append(f"  错误：{str(tools['error'])[:120]}")
    else:
        lines.append(f"[6/8] Tool use · {tools.get('status', 'not_run')}")

    # [7] Vision
    lines.append("")
    vis = r.get("vision") or {}
    if vis.get("status") in ("pass", "fail", "error", "unsupported"):
        lines.append("[7/8] Vision")
        icon = {"pass": "✅", "fail": "⚠", "error": "❌", "unsupported": "·"}.get(
            vis["status"], "·"
        )
        lines.append(f"  状态：{icon} {vis['status']}")
        if vis.get("answer"):
            lines.append(f'  答案："{vis["answer"]}"')
        if vis.get("error"):
            lines.append(f"  错误：{str(vis['error'])[:120]}")
    else:
        lines.append(f"[7/8] Vision · {vis.get('status', 'not_run')}")

    # [8] 保真鉴别（authenticity）
    auth = r.get("authenticity") or {}
    lines.append("")
    lines.append("[8/8] 模型保真鉴别 (authenticity)")
    av = auth.get("verdict", "inconclusive")
    icon = {"clean": "✅", "suspicious": "⚠", "inconclusive": "·"}.get(av, "·")
    lines.append(f"  verdict：{icon} {av}")
    # P0/P1 默认探针
    cp = auth.get("crosspack") or {}
    if cp.get("findings"):
        for f in cp["findings"]:
            lines.append(f"  · 换芯疑似：{f.get('field')} — {f.get('reason')}")
    else:
        lines.append(f"  · 换芯字段：{cp.get('note', '未取得数据')}")
    ts = auth.get("thinking_signature") or {}
    sig = ts.get("has_valid_signature")
    sig_str = {
        True: "有效签名（确为真 Claude 服务端产出）",
        False: "thinking 块无签名，疑似伪造",
        None: "未触发 thinking 块",
    }.get(sig, "未知")
    lines.append(f"  · thinking 签名：{sig_str}")
    uc = auth.get("usage_consistency") or {}
    if uc.get("findings"):
        for f in uc["findings"]:
            lines.append(f"  · 计费疑似：{f.get('check')} - {f.get('reason')}")
    else:
        lines.append(f"  · usage 自洽：{uc.get('note', '未取得数据')}")
    cr = auth.get("cache_replay") or {}
    if cr.get("note") and "未启用" not in cr.get("note", ""):
        lines.append(f"  · 缓存回放：{cr.get('note')}")
    else:
        lines.append("  提示：使用 --auth-full 开启缓存回放深度鉴别")
    ev = auth.get("evidence") or []
    if ev and av == "suspicious":
        lines.append(f"  证据：{'；'.join(ev)}")

    lines.append("")
    lines.append("-" * 60)
    lines.append(f"  总结：{r['summary']['verdict']}")
    lines.append("=" * 60)

    # 推荐操作
    rec = (r.get("summary") or {}).get("recommended_actions") or []
    if rec:
        lines.append("")
        lines.append("  💡 建议操作:")
        for action in rec:
            lines.append(f"    • {action}")

    return "\n".join(lines)


def format_inspect_card(r: dict) -> str:
    """生成 ≤25 行的脱敏 Markdown 战报卡（不含 API Key 与敏感 URL）。"""
    prov = _sanitize_for_terminal(str(r.get("provider") or "unknown"))
    model = _sanitize_for_terminal(str(r.get("model") or "unknown"))
    proto = (r.get("protocol") or {}).get("detected", "unknown")
    bo = r.get("backend_origin") or {}
    bo_label = bo.get("label") or "Unknown"
    bo_sigs = ", ".join(bo.get("signals") or [])
    bo_str = f"{bo_label} ({bo_sigs})" if bo_sigs else bo_label

    t = r.get("text") or {}
    t_str = (
        f"{t.get('status', 'skipped')} ({t.get('elapsed_seconds', '-')}s)"
        if t
        else "skipped"
    )
    s = r.get("streaming") or {}
    ttft = s.get("ttft_seconds")
    s_str = (
        f"{s.get('status', 'not_run')} · TTFT {ttft}s"
        if ttft is not None
        else str(s.get("status", "not_run"))
    )
    tools = r.get("tools") or {}
    tools_str = (
        f"{tools.get('status', 'skipped')} ({tools.get('protocol_support', '-')})"
        if tools.get("status") != "skipped"
        else "skipped"
    )
    th = r.get("thinking") or {}
    th_str = th.get("verdict") or th.get("status", "skipped")
    mc = r.get("model_consistency") or {}
    mc_str = mc.get("match", "not_run")

    auth = r.get("authenticity") or {}
    av = auth.get("verdict", "inconclusive")
    cp = auth.get("crosspack") or {}
    cp_str = "suspicious" if cp.get("suspicious") else "clean"
    ts = auth.get("thinking_signature") or {}
    sig = ts.get("has_valid_signature")
    sig_str = {True: "present", False: "missing", None: "none"}.get(sig, "none")
    uc = auth.get("usage_consistency") or {}
    uc_str = "suspicious" if uc.get("suspicious") else "ok"

    verdict = (r.get("summary") or {}).get("verdict", "unknown")
    lines = [
        f"### CC-Pulse Relay Card — `{prov}` / `{model}`",
        "",
        "| Check | Result |",
        "|---|---|",
        f"| Overall Verdict | **{verdict}** |",
        f"| Protocol / Backend | `{proto}` / `{bo_str}` |",
        f"| Text / Streaming | `{t_str}` / `{s_str}` |",
        f"| Model Routing | `{mc_str}` |",
        f"| Tools / Thinking | `{tools_str}` / `{th_str}` |",
        f"| Authenticity | **{av}** (crosspack=`{cp_str}`, sig=`{sig_str}`, usage=`{uc_str}`) |",
    ]
    ev = auth.get("evidence") or []
    if ev and av == "suspicious":
        lines.append(f"| Alerts | {_sanitize_for_terminal('；'.join(ev))[:120]} |")
    lines.append("")
    lines.append(
        "_Generated by [CC-Pulse](https://github.com/mengyuchun/cc-pulse) (zero-secret sanitized card)_"
    )
    return "\n".join(lines)


# ---------- 辅助摘要（--with-history 可选使用） ----------


def format_history_sidebar(db_path: str, provider_name: str, since: str = "24h") -> str:
    """给 check/inspect 附带的一行历史摘要。"""
    s = summarize_provider_history(
        db_path, provider_name, since_ts=_history_cutoff(since)
    )
    return _format_history_summary(s, since)


def _history_cutoff(since: str) -> int | None:
    try:
        return parse_since(since)
    except ValueError:
        return parse_since("24h")


def _format_history_summary(s: dict | None, since: str) -> str:
    if not s:
        return f"  history({since}): 无记录"
    rate = f"{s['success_rate'] * 100:.0f}%"
    med = (
        f"{s['median_latency_ms']:.0f}ms" if s["median_latency_ms"] is not None else "-"
    )
    mm = f"{s['mismatch_rate'] * 100:.0f}%"
    cat = s.get("top_fail_category") or "-"
    return (
        f"  history({since}): 请求{s['total']} 成功{rate} 失败{s['fail']}"
        f" 主因={cat} 中位延迟={med} 路由≠{mm}"
    )


SUBCOMMANDS = (
    "check",
    "list-models",
    "inspect",
    "env-check",
    "trend",
)


def _collect_value_opts(parser) -> set[str]:
    """从主解析器与全部子解析器收集带值选项（nargs != 0）。

    扫描子命令时带值选项要连它的值一起跳过，否则 `--db list-models` 会把
    选项值误认成子命令。直接从 parser 收集（而非硬编码列表）：子命令专属
    带值选项（--type/--provider 等）前置时同样生效，`cc-pulse --type codex`
    这类省略 check 的写法才能注入成功；新增选项也无需同步维护列表。
    """
    opts: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                opts |= _collect_value_opts(sub)
        elif action.option_strings and action.nargs != 0:
            opts.update(action.option_strings)
    return opts


def _inject_default_command(argv: list[str], value_opts: set[str]) -> list[str]:
    """无子命令时注入 check，兼容文档中的「可省略 check」用法。

    只看 argv[1] 不够：全局选项可以写在子命令前面，
    `--timeout 5 list-models` 的 argv[1] 是选项，但子命令确实存在。
    因此要跳过前导的全局选项（含其值）再判断。

    例：
      prog --failover-only            →  prog check --failover-only
      prog --timeout 5 list-models    →  原样返回（子命令已存在）
      prog                            →  prog check
    """
    if len(argv) <= 1:
        return argv + ["check"]
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in SUBCOMMANDS or tok in ("-h", "--help"):
            return argv  # 子命令已存在，不注入
        if tok in value_opts:
            i += 2  # 跳过选项及其值
            continue
        if tok.startswith("-"):
            i += 1  # 开关型选项或 --opt=value
            continue
        return argv  # 位置参数但不是已知子命令，交给 argparse 报错
    # 全程只有全局选项，没有子命令 → 注入 check
    return [argv[0], "check"] + argv[1:]


def _make_common(suppress_defaults: bool):
    """公共选项。子解析器版用 SUPPRESS 作 default，避免覆盖主解析器已解析的前置值。

    全局选项可写在子命令前（`--timeout 5 check`）或后（`check --timeout 5`）。
    两处都带 default 时，子解析器会用自己的 default 盖掉前置传入的值，
    造成 `--timeout 5 check` 静默失效；子解析器改用 SUPPRESS 后只在显式传参时赋值。
    """

    def dflt(v):
        return argparse.SUPPRESS if suppress_defaults else v

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db", default=dflt(DB_PATH), help=f"cc-switch.db 路径 (默认: {DB_PATH})"
    )
    common.add_argument(
        "--no-db",
        action="store_true",
        default=dflt(False),
        help="不读取 cc-switch.db（仅用独立配置或 --base-url）",
    )
    common.add_argument(
        "--skip-tls-verify",
        action="store_true",
        default=dflt(False),
        help="危险：跳过 TLS 证书验证，仅用于信任的自签名中转站",
    )
    common.add_argument(
        "--timeout", type=int, default=dflt(30), help="单请求超时秒 (默认: 30)"
    )
    common.add_argument("--workers", type=int, default=dflt(6), help="并发数 (默认: 6)")
    common.add_argument(
        "--user-agent",
        default=dflt(None),
        help="覆盖 User-Agent（默认用本机 claude --version 探测的版本）",
    )
    # 注意：--probe-max-tokens / --probe-enable-thinking 故意不放进 common。
    # common 会被主解析器继承，若把这两个加进去，主解析器会跟 list-models 的
    # --probe 撞前缀歧义（--probe could match --probe-max-tokens, --probe-enable-thinking）。
    # 这两个选项只对 check/inspect/list-models 有意义，挂在各子解析器上即可。
    common.add_argument(
        "--stainless-version",
        default=dflt(None),
        help="覆盖 x-stainless-package-version 指纹头（无法从 claude --version 推导 SDK 版本）",
    )
    return common


def _add_standalone_endpoint_args(parser, *, include_model: bool = True) -> None:
    """为 check / list-models / inspect 挂载无 DB 独立单端点参数。"""
    parser.add_argument(
        "--base-url",
        default=None,
        help="独立模式：直接指定供应商 base_url（无需 cc-switch.db）",
    )
    parser.add_argument(
        "--api-key-env",
        default=None,
        help="独立模式：存放 API Key 的环境变量名（如 ANTHROPIC_AUTH_TOKEN；避免明文密钥进命令历史）",
    )
    parser.add_argument(
        "--protocol",
        default=None,
        choices=["anthropic", "openai_chat", "openai_responses"],
        help="独立模式：显式指定协议（anthropic / openai_chat / openai_responses）",
    )
    if include_model:
        parser.add_argument(
            "--model",
            default=None,
            help="独立模式：指定单个模型 ID（配合 --base-url 使用）",
        )


def _build_parser():
    """构造 argparse，公共选项 + 核心子命令：check / list-models / inspect / env-check / trend。"""
    common = _make_common(suppress_defaults=True)  # 子解析器共用
    root_common = _make_common(suppress_defaults=False)  # 主解析器，提供真实默认值

    ap = argparse.ArgumentParser(
        description="CC-Pulse：Claude Code / 编程代理中转站可用性与真实性 CLI 哨兵",
        parents=[root_common],
    )
    sub = ap.add_subparsers(dest="command")

    # check：日常健康检测（默认子命令，也可显式写 check）
    p_check = sub.add_parser(
        "check", parents=[common], help="对供应商进行真实问题探测（默认行为）"
    )
    p_check.add_argument(
        "--type",
        default="claude",
        choices=["claude", "codex", "openclaw", "all"],
        help="检测哪类供应商 (默认: claude)",
    )
    p_check.add_argument(
        "--failover-only",
        action="store_true",
        help="只测故障转移队列里的供应商（含当前激活的）",
    )
    p_check.add_argument(
        "--current-only",
        action="store_true",
        help="只测当前激活的供应商（最窄；与 --failover-only 同时设时本项优先）",
    )
    p_check.add_argument(
        "--provider",
        default=None,
        help="按供应商名过滤（支持单个名、逗号分隔多个名或子串）",
    )
    p_check.add_argument(
        "--select",
        action="store_true",
        help="交互式选择供应商（↑↓ 移动、空格多选、回车确认；非 TTY 自动忽略）",
    )
    p_check.add_argument(
        "--stealth",
        action="store_true",
        help=f"隐身模式：并发降至≤{STEALTH_MAX_WORKERS} 且每档请求前随机延迟，弱化脚本式流量尖峰（较慢；仅 check）",
    )
    p_check.add_argument(
        "--json",
        action="store_true",
        help="输出结构化 JSON 报告到 stdout（人类可读文本保留到 stderr）",
    )
    p_check.add_argument(
        "--with-history",
        action="store_true",
        help="每个供应商探测结果后附加 cc-switch 近 24h 日志摘要",
    )
    p_check.add_argument(
        "--history-since",
        default="24h",
        help="--with-history 时间窗口（默认 24h；如 7d / 30m）",
    )
    p_check.add_argument(
        "--archive",
        default=None,
        help="探测历史归档路径（默认 ~/.cc-pulse/probe_history.jsonl）",
    )
    p_check.add_argument(
        "--retry",
        type=int,
        default=0,
        help="网络层错误重试次数（默认 0 不重试，仅对 URLError/TimeoutError/OSError 生效）",
    )
    # 探测 token 预算：故意挂在 check 子解析器，不放 common（见 common 定义处说明）
    p_check.add_argument(
        "--probe-max-tokens",
        type=int,
        default=PROBE_MAX_TOKENS,
        help=f"探测请求 max_tokens 预算（默认 {PROBE_MAX_TOKENS}，自然值；这是上限非实际消耗）",
    )
    p_check.add_argument(
        "--probe-enable-thinking",
        action="store_true",
        help="允许探测请求走 thinking 模式（默认禁用，避免 DeepSeek 等 thinking 模型耗光 max_tokens）",
    )
    p_check.add_argument(
        "--alert-threshold",
        type=float,
        default=None,
        help="可用率告警阈值（0-1，如 0.8 表示低于 80%% 告警）；触发时返回退出码 1",
    )
    _add_standalone_endpoint_args(p_check, include_model=True)

    # list-models：拉取供应商 /v1/models
    p_lm = sub.add_parser(
        "list-models",
        parents=[common],
        help="拉取每个供应商实际支持的模型列表（GET /v1/models）",
    )
    p_lm.add_argument(
        "--type",
        default="claude",
        choices=["claude", "codex", "openclaw", "all"],
        help="检测哪类供应商 (默认: claude)",
    )
    p_lm.add_argument(
        "--failover-only",
        action="store_true",
        help="只测故障转移队列里的供应商（含当前激活的）",
    )
    p_lm.add_argument(
        "--current-only",
        action="store_true",
        help="只测当前激活的供应商（最窄；与 --failover-only 同时设时本项优先）",
    )
    p_lm.add_argument(
        "--provider",
        default=None,
        help="按供应商名过滤（支持单个名、逗号分隔多个名或子串）",
    )
    p_lm.add_argument("--exact-provider", help="仅查询名称完全匹配的供应商")
    p_lm.add_argument(
        "--configured-only", action="store_true", help="仅列本地配置，不请求供应商"
    )
    p_lm.add_argument(
        "--select",
        action="store_true",
        help="交互式选择供应商（↑↓ 移动、空格多选、回车确认；非 TTY 自动忽略）",
    )
    p_lm.add_argument(
        "--probe",
        action="store_true",
        help="对每个模型发轻量探测（动态算术题），验证是否真能用",
    )
    p_lm.add_argument(
        "--source",
        default="listed",
        choices=["configured", "listed", "both"],
        help="探测哪些模型：configured=配置档位 / listed=GET /v1/models / both=合并（默认 listed）",
    )
    p_lm.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 输出模型目录（含 --probe 探测结果）",
    )
    p_lm.add_argument(
        "--probe-max-tokens",
        type=int,
        default=PROBE_MAX_TOKENS,
        help=f"探测请求 max_tokens 预算（默认 {PROBE_MAX_TOKENS}，自然值；这是上限非实际消耗）",
    )
    p_lm.add_argument(
        "--probe-enable-thinking",
        action="store_true",
        help="允许探测请求走 thinking 模式（默认禁用，避免 DeepSeek 等 thinking 模型耗光 max_tokens）",
    )
    _add_standalone_endpoint_args(p_lm, include_model=True)

    # inspect：单一模型深度检测
    p_inspect = sub.add_parser(
        "inspect", parents=[common], help="对单一 (provider, model) 三元组进行深度诊断"
    )
    p_inspect.add_argument(
        "--provider",
        default=None,
        help="供应商名称（与配置中一致）；--compare / --base-url 时可选",
    )
    p_inspect.add_argument(
        "--select",
        action="store_true",
        help="交互式选择供应商（↑↓ 移动、空格多选、回车确认；非 TTY 自动忽略）",
    )
    p_inspect.add_argument(
        "--model",
        default=None,
        help="模型 ID（精确匹配，可包含 [1M] 等后缀）；--all-models/--models 时忽略",
    )
    p_inspect.add_argument(
        "--all-models",
        action="store_true",
        help="批量检测该供应商的多个模型（配合 --source 决定范围）",
    )
    p_inspect.add_argument(
        "--models",
        default=None,
        help="逗号分隔的模型 ID 列表（自定义组合，如 glm-5-2,deepseek-v4-pro）",
    )
    p_inspect.add_argument(
        "--source",
        default="configured",
        choices=["configured", "listed", "manual"],
        help="模型来源：configured(配置)、"
        "listed(供应商 /v1/models 声明)、manual(强制) (默认: configured)",
    )
    p_inspect.add_argument(
        "--type",
        default="claude",
        choices=["claude", "codex", "openclaw", "all"],
        help="限定供应商类型 (默认: claude)",
    )
    p_inspect.add_argument(
        "--keep-suffix",
        action="store_true",
        help="保留模型 ID 中的 [1M] 等后缀（默认会去后缀）",
    )
    p_inspect.add_argument(
        "--include",
        default=None,
        help="要执行的检查项，逗号分隔；支持：text,streaming,"
        "model-consistency,protocol,error-classification,metadata,context,thinking,tools,vision,cache-replay。"
        "默认全开（不含 context/vision/cache-replay）；--compare 默认仅 text,streaming。"
        "context=主动发送 512k/1m 上下文冒烟；"
        "cache-replay=temp=1 双发高熵开放式 prompt 查缓存回放/钳温（2 次额外请求）",
    )
    p_inspect.add_argument(
        "--auth-full",
        action="store_true",
        help="追加可选保真探针（cache-replay）；不覆盖 --include",
    )
    p_inspect.add_argument(
        "--ttft-timeout",
        type=int,
        default=None,
        help="首个有效流式事件的等待预算（秒）",
    )
    p_inspect.add_argument(
        "--with-metadata",
        action="store_true",
        help=argparse.SUPPRESS,  # 已废弃，metadata 默认包含在 --include 中
    )
    p_inspect.add_argument(
        "--probe-context",
        choices=["512k", "1m"],
        default="512k",
        help="上下文窗口探测档位：512k（默认）或 1m；配合 --include context 使用",
    )
    p_inspect.add_argument(
        "--human",
        action="store_true",
        help="以人类可读格式输出到 stdout（默认 JSON；未指定 --format 时与 --human 等价）",
    )
    p_inspect.add_argument(
        "--format",
        default=None,
        choices=["human", "json", "card"],
        dest="output_format",
        help="输出格式：human / json / card（脱敏 Markdown 战报卡；显式 --format 优先于 --human）",
    )
    p_inspect.add_argument(
        "--compare",
        default=None,
        help="对比模式：逗号分隔的 'provider/model' 列表，"
        "如 'Relay-A/claude-sonnet-4-6,Relay-B/glm-5'。"
        "同一道题逐个打多个目标，输出对齐的对比报告；"
        "此模式不需要 --provider",
    )
    p_inspect.add_argument(
        "--quiet",
        action="store_true",
        help="静默模式：只输出 NDJSON（每模型一行 JSON 到 stdout），关闭所有进度提示；"
        "与 --human 互斥。退出码：0 全成功 / 1 部分失败 / 3 全部失败",
    )
    p_inspect.add_argument(
        "--probe-delay",
        type=float,
        default=3.0,
        help="批量模式模型间延迟秒（默认 3.0，防 429）",
    )
    p_inspect.add_argument(
        "--max-retries",
        type=int,
        default=1,
        help="rate_limit(429) 时重试次数（默认 1）",
    )
    p_inspect.add_argument(
        "--with-history", action="store_true", help="报告中附加该供应商近 24h 日志摘要"
    )
    p_inspect.add_argument(
        "--history-since", default="24h", help="--with-history 时间窗口（默认 24h）"
    )
    p_inspect.add_argument(
        "--archive",
        default=None,
        help="探测历史归档路径（默认 ~/.cc-pulse/probe_history.jsonl）",
    )
    p_inspect.add_argument(
        "--retry",
        type=int,
        default=0,
        help="网络层错误重试次数（默认 0 不重试，仅对 URLError/TimeoutError/OSError 生效）",
    )
    p_inspect.add_argument(
        "--probe-max-tokens",
        type=int,
        default=PROBE_MAX_TOKENS,
        help=f"探测请求 max_tokens 预算（默认 {PROBE_MAX_TOKENS}，自然值；这是上限非实际消耗）",
    )
    p_inspect.add_argument(
        "--probe-enable-thinking",
        action="store_true",
        help="允许探测请求走 thinking 模式（默认禁用，避免 DeepSeek 等 thinking 模型耗光 max_tokens）",
    )
    _add_standalone_endpoint_args(p_inspect, include_model=False)

    p_env = sub.add_parser(
        "env-check",
        parents=[common],
        help="检测环境变量是否覆盖本地/cc-switch 所选供应商（零 Key 零 DB 可运行）",
    )
    p_env.add_argument("--json", action="store_true", help="JSON 输出")

    p_trend = sub.add_parser(
        "trend",
        parents=[common],
        help="读取本地探测归档，按供应商/模型聚合趋势（成功率/延迟分位/错误分类）",
    )
    p_trend.add_argument(
        "--since", default="7d", help="时间窗口：24h / 7d / 30m / 秒数（默认 7d）"
    )
    p_trend.add_argument(
        "--archive",
        default=None,
        help="归档文件路径（默认 ~/.cc-pulse/probe_history.jsonl）",
    )
    p_trend.add_argument("--provider", default=None, help="只统计指定供应商")
    p_trend.add_argument("--model", default=None, help="只统计指定模型")
    p_trend.add_argument(
        "--include-test",
        action="store_true",
        help="包含显式标记 is_test=true 的测试记录（默认排除）",
    )
    p_trend.add_argument("--json", action="store_true", help="JSON 输出")

    # 兜底默认（注入 check 后子解析器会覆盖这些）
    ap.set_defaults(command="check", type="claude", failover_only=False, json=False)
    return ap, common, p_check, p_lm, p_inspect, p_env, p_trend


def _resolve_manual_endpoint_provider(args, say) -> Provider | None:
    """独立模式（--base-url）：仅从环境变量读密钥并构造 Provider，绝不接收明文密钥参数。"""
    base_url = getattr(args, "base_url", None)
    if not base_url:
        return None
    env_name = getattr(args, "api_key_env", None)
    api_key = ""
    if env_name:
        api_key = os.environ.get(env_name, "").strip()
        if not api_key:
            say(f"环境变量 {env_name} 未设置或为空（请先 export {env_name}=...）")
            return None
    else:
        for cand in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
            val = os.environ.get(cand, "").strip()
            if val:
                api_key = val
                break
        if not api_key:
            say(
                "独立模式需要 API Key：请设置 ANTHROPIC_AUTH_TOKEN / OPENAI_API_KEY 或传 --api-key-env ENV_VAR"
            )
            return None

    app_type = getattr(args, "type", "claude")
    if app_type == "all":
        app_type = "claude"
    proto_arg = getattr(args, "protocol", None)
    proto_map = {
        "anthropic": Protocol.ANTHROPIC_MESSAGES,
        "openai_chat": Protocol.OPENAI_CHAT_COMPLETIONS,
        "openai_responses": Protocol.OPENAI_RESPONSES,
    }
    proto = proto_map.get(proto_arg, Protocol.UNKNOWN)
    if proto == Protocol.OPENAI_CHAT_COMPLETIONS and app_type == "claude":
        pass
    elif proto == Protocol.OPENAI_RESPONSES and app_type == "claude":
        app_type = "codex"
    model = (getattr(args, "model", None) or "").strip()
    if not model:
        for m_env in (
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_MODEL",
            "OPENAI_MODEL",
        ):
            v = os.environ.get(m_env, "").strip()
            if v:
                model = v
                break
    if not model:
        model = (
            "gpt-4o"
            if proto in (Protocol.OPENAI_CHAT_COMPLETIONS, Protocol.OPENAI_RESPONSES)
            or app_type == "codex"
            else "claude-sonnet-4-5"
        )
    auth_mode = (
        "authtoken"
        if (env_name == "ANTHROPIC_AUTH_TOKEN" or proto == Protocol.ANTHROPIC_MESSAGES)
        else "bearer"
    )
    if env_name == "ANTHROPIC_API_KEY":
        auth_mode = "apikey"
    return build_manual_provider(
        base_url=base_url,
        api_key=api_key,
        model=model,
        app_type=app_type,
        name=getattr(args, "provider", None) or "manual",
        auth_mode=auth_mode,
        protocol=proto,
    )


def _should_open_interactive_menu(argv: list[str]) -> bool:
    """无参数且在交互终端运行（如双击 .exe）时进入跨平台向导菜单。"""
    if len(argv) > 1:
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, OSError):
        return False


def main(argv: list[str] | None = None):
    ensure_utf8_stdio()
    raw_argv = list(sys.argv if argv is None else argv)
    if argv is None and _should_open_interactive_menu(raw_argv):
        from cc_pulse.interactive import run_interactive_menu

        return run_interactive_menu(lambda sub_argv: main([raw_argv[0], *sub_argv]))

    ap, *_ = _build_parser()
    effective_argv = _inject_default_command(raw_argv, _collect_value_opts(ap))
    args = ap.parse_args(effective_argv[1:])

    if getattr(args, "quiet", False) and (_is_human_output(args)):
        print(
            "--quiet 与 --human 互斥；忽略 --human，强制 JSON",
            file=sys.stderr,
            flush=True,
        )
        args.output_format = "json"
        args.human = False

    output_token = _output_stream.set(
        sys.stderr
        if getattr(args, "json", False)
        or (args.command == "inspect" and not _is_human_output(args))
        else sys.stdout
    )

    tls_token = _ssl_contexts.set({})
    try:
        return _main_with_args(args)
    finally:
        _ssl_contexts.reset(tls_token)
        _output_stream.reset(output_token)


def _main_with_args(args) -> int:
    """执行已解析参数；单独封装以保证输出 ContextVar 始终可恢复。"""
    quiet = getattr(args, "quiet", False)

    def _say_silent(*a, **k):
        pass

    out_say = _say_silent if quiet else say

    if getattr(args, "user_agent", None):
        say(f"User-Agent 已覆盖: {args.user_agent}")

    if args.skip_tls_verify:
        say("警告：已跳过 TLS 证书验证，认证凭据可能遭中间人截获。")

    # trend：读 CC-Pulse 自己的探测归档，不需要 cc-switch db
    if args.command == "trend":
        return run_trend(args, say)

    # --archive 路径安全检查：复用 archive_path() 单一校验源，提前失败给清晰退出码
    if getattr(args, "archive", None):
        from cc_pulse.archive import archive_path as _archive_path

        try:
            _archive_path(args.archive)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

    no_db = bool(getattr(args, "no_db", False))
    db_exists = Path(args.db).exists()
    explicit_db = str(args.db) != str(DB_PATH)

    # env-check：零 Key 零 DB 即可运行（有 DB 读 DB，无 DB 自动读原生配置）
    if args.command == "env-check":
        env_providers = []
        if not no_db and db_exists:
            for t in ("claude", "codex", "openclaw"):
                env_providers.extend(load_providers(args.db, t))
        return run_env_check(args, env_providers, say)

    types = (
        ["claude", "codex", "openclaw"]
        if getattr(args, "type", "claude") == "all"
        else [getattr(args, "type", "claude")]
    )

    # 独立单端点模式（--base-url）优先，不依赖 cc-switch.db
    providers = []
    if getattr(args, "base_url", None):
        manual_p = _resolve_manual_endpoint_provider(args, say)
        if manual_p is None:
            return 2
        providers = [manual_p]
        args._config_source_label = "手动端点 (--base-url)"
        if args.command == "inspect" and not getattr(args, "provider", None):
            args.provider = manual_p.name
            if not getattr(args, "all_models", False) and not getattr(
                args, "models", None
            ):
                args.source = "manual"
    elif not no_db and db_exists:
        for t in types:
            providers.extend(load_providers(args.db, t))
        args._config_source_label = args.db
    elif explicit_db and not no_db:
        say(f"数据库不存在: {args.db}")
        return 2
    else:
        standalone = load_standalone_providers()
        if standalone:
            providers = [p for p in standalone if p.app_type in types]
            args._config_source_label = "独立配置 (~/.claude / ~/.codex / ~/.cc-pulse)"
        else:
            if not db_exists and not no_db:
                say(
                    f"数据库不存在: {args.db}；且未发现 ~/.claude/settings.json、"
                    "~/.codex/config.toml 或 ~/.cc-pulse/providers.toml（可用 --base-url + --api-key-env 直接测活）"
                )
            else:
                say(
                    "未发现可用独立配置（可用 --base-url + --api-key-env 或配置 ~/.cc-pulse/providers.toml）"
                )
            return 2

    if getattr(args, "current_only", False) and providers:
        before = len(providers)
        providers = [p for p in providers if p.is_current]
        say(f"--current-only: {before} → {len(providers)}（只保留当前激活）")
    elif getattr(args, "failover_only", False) and providers:
        before = len(providers)
        providers = [p for p in providers if p.in_failover or p.is_current]
        say(f"--failover-only: {before} → {len(providers)}（只保留队列内+当前激活）")

    # --select: 交互式 TUI 选择供应商（非 TTY 自动降级到 --provider / 全量）
    if (
        getattr(args, "select", False)
        and providers
        and not getattr(args, "compare", None)
    ):
        from cc_pulse.tui import select_providers

        indices = select_providers(providers)
        if indices is None:
            say("--select: 非 TTY 环境，忽略（改用 --provider 或全量检测）")
        elif not indices:
            say("--select: 未选择任何供应商，退出")
            return 2
        else:
            before = len(providers)
            providers = [providers[i] for i in indices]
            say(f"--select: {before} -> {len(providers)}（交互式选择）")
            if args.command == "inspect" and not getattr(args, "provider", None):
                args.provider = providers[0].name

    # --compare 自带多 provider 目标，跳过全局 --provider 过滤以免裁掉对比对象
    if (
        getattr(args, "provider", None)
        and providers
        and not (args.command == "inspect" and getattr(args, "compare", None))
    ):
        prov_arg = str(args.provider).strip()
        sub_list = [s.strip().lower() for s in prov_arg.split(",") if s.strip()]
        if sub_list:
            before = len(providers)
            providers = [
                p for p in providers if any(sub in p.name.lower() for sub in sub_list)
            ]
            say(f"--provider '{prov_arg}': {before} → {len(providers)}（按名称过滤）")

    if args.command == "list-models":
        if getattr(args, "exact_provider", None):
            providers = [p for p in providers if p.name == args.exact_provider]
        if not providers:
            say("没有符合条件的供应商")
            return 2
        return run_list_models(args, providers, say)

    if args.command == "check":
        if not providers:
            say("没有符合条件的供应商")
            return 2
        return run_health_check(args, providers, say)

    if args.command == "inspect":
        return run_inspect(args, providers, out_say)

    say(f"未知子命令: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
