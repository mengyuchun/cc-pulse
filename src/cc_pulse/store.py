"""CC-Pulse 仓储层：只读 cc-switch SQLite + 日志/统计聚合。

从 check_ccswitch_health.py 拆出；集中 schema 耦合点。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

from cc_pulse.net import ErrorCategory, _sanitize_raw_body
from cc_pulse.output import say
from cc_pulse.probe import (
    TIER_ENV_KEYS,
    TIER_ORDER,
    ModelTier,
    Protocol,
    Provider,
)


def _fmt_ts(ts) -> str:
    if ts is None:
        return "?"
    try:
        t = float(ts)
        if t > 1e17:
            t = t / 1e9  # 纳秒
        elif t > 1e14:
            t = t / 1e6  # 微秒（旧逻辑误当纳秒，显示成 1970）
        elif t > 1e12:
            t = t / 1e3  # 毫秒
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    except (TypeError, ValueError, OverflowError, OSError):
        return str(ts)


def _sanitize_log_text(value, secrets: tuple[str, ...] = ()) -> str:
    """Remove common and known credential forms before reports."""
    text = str(value or "")
    if not text:
        return ""
    for secret in secrets:
        if secret:
            text = _sanitize_raw_body(text, secret)
    text = re.sub(
        r"(?i)(bearer\s+|(?:api[-_]?key|token|secret|password|authorization)\s*[:=]\s*)[^\s,;]+",
        r"\1***",
        text,
    )
    return re.sub(
        r"(?i)\b(?:sk-|rk-|xai-|gh[pousr]_)[A-Za-z0-9_+/=-]{8,}",
        "***",
        text,
    )


def _provider_api_keys(db_path: str, id_map: dict) -> tuple[str, ...]:
    """Best-effort read of provider keys for passive-log redaction."""
    keys = []
    try:
        for app_type in ("claude", "codex", "openclaw"):
            for provider in load_providers(db_path, app_type):
                if getattr(provider, "api_key", None):
                    keys.append(provider.api_key)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        pass
    return tuple(dict.fromkeys(keys))


# --- from check_ccswitch_health.py:160-356 ---
def load_providers(db_path: str, app_type: str) -> list:
    """只读连接 cc-switch.db，加载供应商"""
    conn = _open_ro(db_path)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        # meta/notes 列在部分旧库/测试库中不存在，动态检测以兼容
        cols = [r[1] for r in cur.execute("PRAGMA table_info(providers)")]
        has_meta = "meta" in cols
        has_notes = "notes" in cols
        extra_cols = []
        if has_meta:
            extra_cols.append("meta")
        if has_notes:
            extra_cols.append("notes")
        sel = (
            "SELECT name, app_type, settings_config"
            + (", " + ", ".join(extra_cols) if extra_cols else "")
            + ", is_current, in_failover_queue "
            "FROM providers WHERE app_type=? ORDER BY sort_index"
        )
        cur.execute(sel, (app_type,))
        providers = []
        for row in cur.fetchall():
            try:
                cfg = json.loads(row["settings_config"])
                api_format = None
                custom_ua = None
                if has_meta and row["meta"]:
                    try:
                        meta_obj = json.loads(row["meta"]) or {}
                        api_format = meta_obj.get("apiFormat")
                        custom_ua = meta_obj.get("customUserAgent")
                    except (json.JSONDecodeError, TypeError):
                        pass
                notes = (row["notes"] if has_notes and row["notes"] else "") or ""
                providers.extend(
                    parse_provider(
                        row["name"],
                        row["app_type"],
                        cfg,
                        bool(row["is_current"]),
                        bool(row["in_failover_queue"]),
                        api_format,
                        custom_ua,
                        notes,
                    )
                )
            except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as e:
                say(f"  跳过 [{row['name']}]: {e}")
        return providers
    finally:
        conn.close()


def parse_provider(
    name,
    app_type,
    cfg,
    is_current,
    in_failover,
    api_format=None,
    custom_user_agent=None,
    notes="",
) -> list:
    """解析单个供应商的 settings_config，返回 Provider 列表

    api_format: cc-switch meta.apiFormat 字段（anthropic / openai_chat / openai_responses），
    是供应商实际的 API 协议配置，优先于 base_url 后缀与 app_type 默认推断。
    """
    out = []
    if app_type == "claude":
        env = cfg.get("env", {})
        base = env.get("ANTHROPIC_BASE_URL", "")
        # 认证头按配置走：优先 AUTH_TOKEN（中转站），其次 API_KEY（官方）
        token = env.get("ANTHROPIC_AUTH_TOKEN", "")
        auth_mode = "authtoken"
        if not token:
            token = env.get("ANTHROPIC_API_KEY", "")
            auth_mode = "apikey"
        if not token or not base:
            missing = []
            if not base:
                missing.append("ANTHROPIC_BASE_URL")
            if not token:
                missing.append("ANTHROPIC_AUTH_TOKEN/API_KEY")
            say(f"  跳过 [{name}]: 缺少 {', '.join(missing)}")
            return out
        # 收集所有档位模型（不去重，保留配置顺序）
        tiers = []
        for tier in TIER_ORDER:
            v = env.get(TIER_ENV_KEYS[tier], "")
            if v:
                clean = re.sub(r"\[.*?\]$", "", v)  # 去 [1M] 后缀
                tiers.append(ModelTier(tier, clean, v))
        if not tiers:
            say(f"  跳过 [{name}]: 未配置任何档位模型 (ANTHROPIC_*_MODEL)")
            return out
        # 协议推断优先级：meta.apiFormat 配置 > base_url 显式后缀 > app_type 默认
        # 修复：L站4w次 等配了 apiFormat=openai_chat 却被默认当 Anthropic Messages 发 403
        base_stripped = base.rstrip("/")
        proto = Protocol.UNKNOWN
        _API_FORMAT_TO_PROTO = {
            "anthropic": Protocol.ANTHROPIC_MESSAGES,
            "openai_chat": Protocol.OPENAI_CHAT_COMPLETIONS,
            "openai_responses": Protocol.OPENAI_RESPONSES,
        }
        if api_format and api_format in _API_FORMAT_TO_PROTO:
            proto = _API_FORMAT_TO_PROTO[api_format]
        elif "/chat/completions" in base_stripped:
            proto = Protocol.OPENAI_CHAT_COMPLETIONS
        elif (
            base_stripped.endswith("/v1/responses") or "/v1/responses" in base_stripped
        ):
            proto = Protocol.OPENAI_RESPONSES
        elif base_stripped.endswith("/v1/messages") or "/v1/messages" in base_stripped:
            proto = Protocol.ANTHROPIC_MESSAGES
        else:
            # 无显式后缀时，按 cc-switch 配置的 app_type 默认推断
            # 注意：不再完全信任 is_openrouter（旧粗粒度标志仍保留向后兼容）
            proto = {
                "claude": Protocol.ANTHROPIC_MESSAGES,
                "codex": Protocol.OPENAI_RESPONSES,
                "openclaw": Protocol.OPENAI_CHAT_COMPLETIONS,
            }.get(app_type, Protocol.UNKNOWN)
        # 向后兼容：is_openrouter 仍由 URL 子串判断（旧调用方依赖），protocol 才是权威
        is_or_compat = "/chat/completions" in base_stripped
        # protocol_source：apiFormat 显式配置 / base_url 后缀 / app_type 默认
        p_source = (
            "api_format"
            if api_format and api_format in _API_FORMAT_TO_PROTO
            else "url_suffix"
            if "/chat/completions" in base_stripped
            or "/v1/responses" in base_stripped
            or "/v1/messages" in base_stripped
            else ""
        )
        out.append(
            Provider(
                name,
                "claude",
                base,
                token,
                auth_mode,
                tiers,
                is_current,
                in_failover,
                is_or_compat,
                protocol=proto,
                protocol_source=p_source,
                custom_user_agent=custom_user_agent,
                notes=notes,
            )
        )
    elif app_type == "codex":
        auth = cfg.get("auth", {})
        token = auth.get("OPENAI_API_KEY", "")
        config_str = cfg.get("config", "")
        m = re.search(r"""base_url\s*=\s*["']([^"']+)["']""", config_str)
        base = m.group(1) if m else ""
        mm = re.search(
            r"""^\s*model\s*=\s*["']([^"']+)["']""", config_str, re.MULTILINE
        )
        model = mm.group(1) if mm else "gpt-5"
        if token and base:
            out.append(
                Provider(
                    name,
                    "codex",
                    base,
                    token,
                    "bearer",
                    [ModelTier("default", model, model)],
                    is_current,
                    in_failover,
                    protocol=Protocol.OPENAI_RESPONSES,
                    protocol_source="app_type",
                    custom_user_agent=custom_user_agent,
                    notes=notes,
                )
            )
        else:
            missing = []
            if not base:
                missing.append("base_url (config TOML)")
            if not token:
                missing.append("OPENAI_API_KEY")
            say(f"  跳过 [{name}]: 缺少 {', '.join(missing)}")
    elif app_type == "openclaw":
        token = cfg.get("apiKey", "")
        base = cfg.get("baseUrl", "")
        tiers = [
            ModelTier(m.get("name", "default"), m["id"], m["id"])
            for m in cfg.get("models", [])
            if isinstance(m, dict) and m.get("id")
        ]
        if token and base and tiers:
            # 协议推断：base_url 显式后缀 > app_type 默认
            base_stripped = base.rstrip("/")
            if "/chat/completions" in base_stripped:
                proto = Protocol.OPENAI_CHAT_COMPLETIONS
                p_source = "url_suffix"
            else:
                proto = Protocol.OPENAI_CHAT_COMPLETIONS
                p_source = "app_type"
            out.append(
                Provider(
                    name,
                    "openclaw",
                    base,
                    token,
                    "bearer",
                    tiers,
                    is_current,
                    in_failover,
                    protocol=proto,
                    protocol_source=p_source,
                    custom_user_agent=custom_user_agent,
                    notes=notes,
                )
            )
        else:
            missing = []
            if not base:
                missing.append("baseUrl")
            if not token:
                missing.append("apiKey")
            if not tiers:
                missing.append("models")
            say(f"  跳过 [{name}]: 缺少 {', '.join(missing)}")
    return out


# --- from check_ccswitch_health.py:1578-1934 ---
def load_provider_id_map(db_path: str) -> dict:
    """provider_id(uuid) -> name；只读。"""
    conn = _open_ro(db_path)
    try:
        out = {}
        for pid, name in conn.execute("SELECT id, name FROM providers"):
            if pid:
                out[pid] = name or pid
        return out
    finally:
        conn.close()


def resolve_provider_name(pid: str | None, id_map: dict) -> str:
    if not pid:
        return "?"
    if pid in id_map:
        return id_map[pid]
    return f"deleted:{str(pid)[:8]}"


def classify_log_error(status_code: int | None, error_message: str | None) -> str:
    """把 proxy_request_logs 的 status/error_message 映射到 ErrorCategory 字符串。"""
    msg = error_message or ""
    low = msg.lower()
    st = int(status_code or 0)

    # 关键词优先（比纯 status 更准）
    if any(
        k in low
        for k in (
            "invalid api",
            "missing api",
            "authentication",
            "unauthorized",
            "forbidden",
        )
    ):
        return ErrorCategory.AUTH.value
    if any(k in msg for k in ("余额", "预扣", "额度")) or "insufficient" in low:
        return ErrorCategory.AUTH.value  # 额度/鉴权类，归 authentication
    if (
        any(k in low for k in ("rate limit", "rate_limit", "too many", "429"))
        or st == 429
    ):
        return ErrorCategory.RATE_LIMIT.value
    if (
        any(
            k in low
            for k in (
                "model_not",
                "no available channel",
                "unknown model",
                "model does not exist",
            )
        )
        or st == 404
    ):
        return ErrorCategory.MODEL_NOT_FOUND.value
    if any(k in low for k in ("timeout", "首包超时", "ttft")):
        return ErrorCategory.TTFT_TIMEOUT.value
    if any(k in low for k in ("connect", "连接", "tls", "certificate")) or st in (
        502,
        522,
        524,
    ):
        return ErrorCategory.NETWORK.value
    if any(
        k in low
        for k in ("schema", "invalid request", "maximum prompt", "too large", "413")
    ) or st in (400, 413, 422):
        return ErrorCategory.PROTOCOL_INCOMPATIBLE.value
    if st in (401, 403, 402):
        return ErrorCategory.AUTH.value
    if st >= 500:
        return ErrorCategory.SERVER.value
    if st and st != 200:
        # 兜底：1xx/3xx 等罕见 status → protocol_incompatible（语义最接近的现有类别）
        return ErrorCategory.PROTOCOL_INCOMPATIBLE.value
    if msg.strip():
        return ErrorCategory.UNKNOWN.value
    return ErrorCategory.NONE.value


def _open_ro(db_path: str):
    import urllib.parse

    quoted = urllib.parse.quote(str(db_path), safe="/:\\")
    return sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=2.0)


def build_manual_provider(
    *,
    base_url: str,
    api_key: str,
    model: str = "",
    app_type: str = "claude",
    name: str = "manual",
    auth_mode: str | None = None,
    protocol: Protocol = Protocol.UNKNOWN,
) -> Provider:
    """无 cc-switch.db 时由 --base-url / --api-key-env 构造单供应商实例。"""
    resolved_auth = auth_mode or (
        "bearer" if app_type in ("codex", "openclaw") else "authtoken"
    )
    clean_model = re.sub(r"\[.*?\]$", "", model or "").strip()
    tiers = [ModelTier("default", clean_model, model)] if clean_model else []
    base_stripped = base_url.rstrip("/")
    is_or = "/chat/completions" in base_stripped
    proto = protocol
    p_source = "cli_arg" if proto != Protocol.UNKNOWN else ""
    if proto == Protocol.UNKNOWN:
        if "/chat/completions" in base_stripped:
            proto = Protocol.OPENAI_CHAT_COMPLETIONS
            p_source = "url_suffix"
        elif base_stripped.endswith("/responses") or "/v1/responses" in base_stripped:
            proto = Protocol.OPENAI_RESPONSES
            p_source = "url_suffix"
        elif app_type == "codex":
            proto = Protocol.OPENAI_RESPONSES
            p_source = "app_type"
        elif app_type == "openclaw":
            proto = Protocol.OPENAI_CHAT_COMPLETIONS
            p_source = "app_type"
    return Provider(
        name=name,
        app_type=app_type,
        base_url=base_url,
        api_key=api_key,
        auth_mode=resolved_auth,
        tiers=tiers,
        is_current=True,
        in_failover=True,
        is_openrouter=is_or,
        protocol=proto,
        protocol_source=p_source,
    )


def load_standalone_providers(home_dir: Path | None = None) -> list[Provider]:
    """探测只使用完整配置；原生 Claude 配置沿用数据库的协议推断。"""
    from cc_pulse.env import _codex_provider, _pulse_providers, _read_config

    home = Path.home() if home_dir is None else Path(home_dir)
    out = []
    for config in _pulse_providers(home):
        if not (config.base_url and config.api_key and config.tiers):
            continue
        provider = build_manual_provider(
            base_url=config.base_url,
            api_key=config.api_key,
            name=config.name,
            app_type=config.app_type,
            auth_mode=config.auth_mode,
        )
        tiers = [
            ModelTier(t.tier, re.sub(r"\[.*?\]$", "", t.model), t.raw_model)
            for t in config.tiers
        ]
        out.append(
            replace(
                provider,
                tiers=tiers,
                is_current=config.is_current,
                in_failover=config.in_failover,
            )
        )

    cfg = _read_config(home / ".claude/settings.json")
    if isinstance(cfg.get("env"), dict):
        try:
            out.extend(parse_provider("claude-settings", "claude", cfg, True, True))
        except (TypeError, ValueError, AttributeError):
            say("跳过 [claude-settings]: 配置格式无效")

    codex = _codex_provider(home)
    if codex and codex.base_url and codex.api_key and codex.tiers:
        out.append(
            build_manual_provider(
                base_url=codex.base_url,
                api_key=codex.api_key,
                name=codex.name,
                app_type=codex.app_type,
                auth_mode=codex.auth_mode,
                model=codex.tiers[0].raw_model,
            )
        )
    return out


def _table_exists(conn, name: str) -> bool:
    r = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return r is not None


def query_proxy_logs(
    db_path: str,
    *,
    since_ts: int | None = None,
    limit: int = 20,
    fails_only: bool = False,
    provider_substr: str | None = None,
) -> list:
    """查询 proxy_request_logs，返回 dict 列表（已解析供应商名与 error_category）。"""
    id_map = load_provider_id_map(db_path)
    secrets = _provider_api_keys(db_path, id_map)
    name_pids = None
    if provider_substr:
        sub = provider_substr.lower()
        name_pids = {pid for pid, n in id_map.items() if sub in (n or "").lower()}

    conn = _open_ro(db_path)
    try:
        if not _table_exists(conn, "proxy_request_logs"):
            return []
        where = []
        args: list = []
        if since_ts is not None:
            where.append("created_at >= ?")
            args.append(since_ts)
        if fails_only:
            where.append(
                "(status_code IS NULL OR status_code != 200 "
                "OR (error_message IS NOT NULL AND error_message != ''))"
            )
        if name_pids is not None:
            if not name_pids:
                return []
            placeholders = ",".join("?" * len(name_pids))
            where.append(f"provider_id IN ({placeholders})")
            args.extend(name_pids)
        sql = "SELECT * FROM proxy_request_logs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(int(limit))
        cols = [c[1] for c in conn.execute("PRAGMA table_info(proxy_request_logs)")]
        rows = []
        for row in conn.execute(sql, args):
            d = dict(zip(cols, row))
            d["error_message"] = _sanitize_log_text(d.get("error_message"), secrets)
            d["provider_name"] = resolve_provider_name(d.get("provider_id"), id_map)
            d["error_category"] = classify_log_error(
                d.get("status_code"), d.get("error_message")
            )
            d["routing_mismatch"] = bool(
                d.get("request_model")
                and d.get("model")
                and d.get("request_model") != d.get("model")
            )
            d["created_at_fmt"] = _fmt_ts(d.get("created_at"))
            rows.append(d)
        return rows
    finally:
        conn.close()


def query_stats(
    db_path: str,
    *,
    since_ts: int | None = None,
    provider_id: str | None = None,
    id_map: dict | None = None,
) -> list:
    """按供应商汇总：请求数、成功、失败、主失败因、中位延迟近似、路由不一致率。

    无 since_ts 时默认拉最近 30 天，防止大库全表扫描 OOM。
    """
    if since_ts is None:
        since_ts = int(time.time()) - 30 * 86400
    if id_map is None:
        id_map = load_provider_id_map(db_path)
    conn = _open_ro(db_path)
    try:
        if not _table_exists(conn, "proxy_request_logs"):
            return []
        where = "WHERE created_at >= ?"
        args: list = [since_ts]
        available = {
            c[1] for c in conn.execute("PRAGMA table_info(proxy_request_logs)")
        }
        fields = (
            "provider_id",
            "status_code",
            "error_message",
            "total_cost_usd",
            "input_tokens",
            "output_tokens",
            "request_model",
            "model",
            "latency_ms",
        )
        projection = ", ".join(
            field if field in available else "NULL" for field in fields
        )
        if provider_id is None:
            sql = f"SELECT {projection} FROM proxy_request_logs {where}"
        else:
            if "provider_id" not in available:
                return []
            # 保留原窗口的扫描顺序，避免不同索引改变并列失败类别的取舍。
            sql = (
                f"SELECT {projection} FROM "
                f"(SELECT * FROM proxy_request_logs {where} LIMIT -1) "
                "WHERE provider_id = ?"
            )
            args.append(provider_id)
        buckets: dict[str, dict] = {}
        for (
            pid,
            st,
            err,
            cost_raw,
            input_tokens,
            output_tokens,
            requested,
            model,
            lat,
        ) in conn.execute(sql, args):
            pid = pid or "?"
            b = buckets.get(pid)
            if b is None:
                b = {
                    "provider_id": pid,
                    "provider_name": resolve_provider_name(pid, id_map),
                    "total": 0,
                    "ok": 0,
                    "fail": 0,
                    "mismatch": 0,
                    "latencies": [],
                    "fail_cats": {},
                    "status_counts": {},
                    "cost_usd": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                }
                buckets[pid] = b
            b["total"] += 1
            is_fail = st is None or st != 200 or (err is not None and err != "")
            if is_fail:
                b["fail"] += 1
                cat = classify_log_error(st, err)
                b["fail_cats"][cat] = b["fail_cats"].get(cat, 0) + 1
                key = str(st)
                b["status_counts"][key] = b["status_counts"].get(key, 0) + 1
            else:
                b["ok"] += 1
            # 成本聚合（total_cost_usd 是 TEXT，可能为空/非数字）
            if cost_raw:
                try:
                    b["cost_usd"] += float(cost_raw)
                except (TypeError, ValueError):
                    pass
            # token 用量聚合
            for tk, tv in (
                ("input_tokens", input_tokens),
                ("output_tokens", output_tokens),
            ):
                if isinstance(tv, (int, float)) and tv >= 0:
                    b[tk] += int(tv)
            if requested and model and requested != model:
                b["mismatch"] += 1
            if isinstance(lat, (int, float)) and lat >= 0:
                b["latencies"].append(lat)
        out = []
        for b in buckets.values():
            lats = sorted(b["latencies"])
            med = lats[len(lats) // 2] if lats else None
            top_cat = None
            if b["fail_cats"]:
                top_cat = max(b["fail_cats"].items(), key=lambda x: x[1])[0]
            total = b["total"] or 1
            out.append(
                {
                    "provider_id": b["provider_id"],
                    "provider_name": b["provider_name"],
                    "is_deleted": b["provider_name"].startswith("deleted:"),
                    "total": b["total"],
                    "ok": b["ok"],
                    "fail": b["fail"],
                    "success_rate": round(b["ok"] / total, 4),
                    "mismatch": b["mismatch"],
                    "mismatch_rate": round(b["mismatch"] / total, 4),
                    "median_latency_ms": med,
                    "top_fail_category": top_cat,
                    "fail_categories": b["fail_cats"],
                    "status_counts": b["status_counts"],
                    "cost_usd": round(b["cost_usd"], 4),
                    "input_tokens": b["input_tokens"],
                    "output_tokens": b["output_tokens"],
                }
            )
        out.sort(key=lambda x: (-x["fail"], -x["total"]))
        return out
    finally:
        conn.close()


def query_routing(
    db_path: str, *, since_ts: int | None = None, limit: int = 20
) -> list:
    """静默路由排行：request_model -> model。"""
    conn = _open_ro(db_path)
    try:
        if not _table_exists(conn, "proxy_request_logs"):
            return []
        where = "WHERE request_model IS NOT NULL AND model IS NOT NULL AND request_model != model"
        args: list = []
        if since_ts is not None:
            where += " AND created_at >= ?"
            args.append(since_ts)
        sql = f"""
            SELECT request_model, model, COUNT(*) AS n
            FROM proxy_request_logs
            {where}
            GROUP BY request_model, model
            ORDER BY n DESC
            LIMIT ?
        """
        args.append(int(limit))
        return [
            {"request_model": a, "actual_model": b, "count": n}
            for a, b, n in conn.execute(sql, args)
        ]
    finally:
        conn.close()


def query_provider_health(db_path: str) -> list:
    """读 cc-switch 的 provider_health 表（被动流量健康度，非主动探测）。

    返回每供应商：name / is_healthy / consecutive_failures / last_error / last_success_at。
    """
    id_map = load_provider_id_map(db_path)
    secrets = _provider_api_keys(db_path, id_map)
    conn = _open_ro(db_path)
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "provider_health"):
            return []
        rows = []
        for r in conn.execute(
            "SELECT provider_id, app_type, is_healthy, consecutive_failures, "
            "last_success_at, last_failure_at, last_error, updated_at "
            "FROM provider_health"
        ):
            d = dict(r)
            d["last_error"] = _sanitize_log_text(d.get("last_error"), secrets)
            d["provider_name"] = id_map.get(d.get("provider_id")) or d.get(
                "provider_id", "?"
            )
            rows.append(d)
        # 不健康的排前面，再按失败次数降序
        rows.sort(
            key=lambda x: (x.get("is_healthy", 1), -x.get("consecutive_failures", 0))
        )
        return rows
    finally:
        conn.close()


def summarize_provider_history(
    db_path: str, provider_name: str, since_ts: int | None = None
) -> dict | None:
    """单个供应商 24h 摘要，供 check/inspect 挂钩。"""
    id_map = load_provider_id_map(db_path)
    candidates = [pid for pid, name in id_map.items() if name == provider_name]
    if (
        len(candidates) == 1
        and provider_name != "?"
        and not provider_name.startswith("deleted:")
    ):
        rows = query_stats(
            db_path, since_ts=since_ts, provider_id=candidates[0], id_map=id_map
        )
        if rows:
            return rows[0]
    return select_provider_history(
        query_stats(db_path, since_ts=since_ts, id_map=id_map), provider_name
    )


def select_provider_history(stats: list, provider_name: str) -> dict | None:
    for s in stats:
        if s["provider_name"] == provider_name:
            return s
    # 模糊
    low = provider_name.lower()
    for s in stats:
        if low in s["provider_name"].lower():
            return s
    return None


def read_log_file_tail(path: str, lines: int = 50, keyword: str | None = None) -> list:
    """读磁盘日志尾部（P3）。大文件只读末尾约 512KB。"""
    p = Path(path)
    if not p.exists() or not p.is_file():
        return [f"日志文件不存在: {path}"]
    size = p.stat().st_size
    chunk = min(size, 512 * 1024)
    with open(p, "rb") as f:
        if size > chunk:
            f.seek(-chunk, 2)
        data = f.read().decode("utf-8", errors="replace")
    raw_lines = data.splitlines()
    if keyword:
        raw_lines = [ln for ln in raw_lines if keyword.lower() in ln.lower()]
    return raw_lines[-lines:]
