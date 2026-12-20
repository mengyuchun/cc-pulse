"""环境变量覆盖检测（env-check）：探测 env 是否会静默覆盖 cc-switch 所选供应商。"""

import json
import os
import re
from pathlib import Path
from typing import Any

from cc_pulse.output import _pad
from cc_pulse.probe import TIER_ENV_KEYS, TIER_ORDER, ModelTier, Provider

# env 变量 → (tool, 配置取值类别)
# 取值类别: base_url=供应商 base_url；token=供应商 api_key；tier:xxx=对应档位模型
_ENV_VARS: list[tuple[str, str, str]] = [
    ("ANTHROPIC_BASE_URL", "claude", "base_url"),
    ("ANTHROPIC_AUTH_TOKEN", "claude", "token"),
    ("ANTHROPIC_API_KEY", "claude", "token"),
    ("ANTHROPIC_MODEL", "claude", "tier:default"),
    ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "claude", "tier:haiku"),
    ("ANTHROPIC_DEFAULT_SONNET_MODEL", "claude", "tier:sonnet"),
    ("ANTHROPIC_DEFAULT_OPUS_MODEL", "claude", "tier:opus"),
    ("ANTHROPIC_DEFAULT_FABLE_MODEL", "claude", "tier:fable"),
    ("OPENAI_BASE_URL", "codex", "base_url"),
    ("OPENAI_API_KEY", "codex", "token"),
    ("OPENAI_MODEL", "codex", "tier:default"),
    ("OPENAI_BASE_URL", "openclaw", "base_url"),
    ("OPENAI_API_KEY", "openclaw", "token"),
]

_SECRET_ENV = {"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"}


def _mask(value: str) -> str:
    """密钥掩码：绝不打印完整明文；短密钥（≤10 位）最多保留前 2 位。"""
    if not value:
        return ""
    if len(value) <= 6:
        return "***"
    if len(value) <= 10:
        return value[:2] + "***"
    return value[:6] + "***"


def _current_provider(providers: list, tool: str) -> Any:
    for p in providers:
        if getattr(p, "app_type", None) == tool and getattr(p, "is_current", False):
            return p
    return None


def _tier_model(provider: Any, tier: str) -> str:
    for t in getattr(provider, "tiers", []):
        if getattr(t, "tier", None) == tier:
            return getattr(t, "model", None) or getattr(t, "raw_model", None) or ""
    return ""


def _config_value(provider: Any, kind: str) -> str:
    """从供应商对象取 env 变量对应的配置值（原始值，未掩码）。"""
    if kind == "base_url":
        return getattr(provider, "base_url", "") or ""
    if kind == "token":
        return getattr(provider, "api_key", "") or ""
    if kind.startswith("tier:"):
        return _tier_model(provider, kind.split(":", 1)[1])
    return ""


# severity -> 中文标签（用于人类表格第二行的前缀）
_SEVERITY_LABEL = {"conflict": "冲突", "override": "生效中", "info": "一致"}


def _truncate(value: str, width: int = 22) -> str:
    """值超宽时截断到 width-1 字符并加省略号，避免长 URL 撑破列宽。"""
    if len(value) <= width:
        return value
    return value[: width - 1] + "…"


def env_check_findings(providers: list, environ: dict | None = None) -> list[dict]:
    """对比环境变量与 current provider 配置，产出 findings。

    severity:
      conflict  env 已设置且与 current provider 配置不一致 → 会静默覆盖
      override  env 已设置但无 current provider 可核对 → 环境变量生效中
      info      env 已设置且与 current provider 配置一致
    未设置的变量不产生 finding。
    """
    environ = os.environ if environ is None else environ
    findings: list[dict] = []
    for env_var, tool, kind in _ENV_VARS:
        if env_var not in environ:
            continue
        env_value = environ[env_var]
        secret = env_var in _SECRET_ENV
        current = _current_provider(providers, tool)
        if current is None:
            findings.append(
                {
                    "tool": tool,
                    "env_var": env_var,
                    "env_value": _mask(env_value) if secret else env_value,
                    "config_value": "",
                    "impact": f"{tool} 无 current provider，{env_var} 环境变量生效中",
                    "severity": "override",
                }
            )
            continue
        raw_config = _config_value(current, kind)
        masked_env = _mask(env_value) if secret else env_value
        masked_cfg = _mask(raw_config) if secret else raw_config
        if raw_config and env_value == raw_config:
            severity, impact = "info", f"与 current provider {current.name} 配置一致"
        else:
            severity, impact = (
                "conflict",
                f"环境变量将覆盖 current provider {current.name} 的配置",
            )
        findings.append(
            {
                "tool": tool,
                "provider": current.name,
                "env_var": env_var,
                "env_value": masked_env,
                "config_value": masked_cfg,
                "impact": impact,
                "severity": severity,
            }
        )
    return findings


def _load_toml_minimal(path: Path) -> dict[str, Any]:
    """加载 TOML（3.11+ 用 tomllib，3.10 用纯标准库安全子集解析器）。"""
    raw = path.read_text(encoding="utf-8", errors="replace")
    try:
        import tomllib

        return tomllib.loads(raw)
    except ImportError:
        pass
    root: dict[str, Any] = {}
    cur = root
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m_sec = re.match(r"^\[([^\]]+)\]\s*(?:#.*)?$", stripped)
        if m_sec:
            cur = root
            for part in m_sec.group(1).split("."):
                part = part.strip().strip('"').strip("'")
                cur = cur.setdefault(part, {})
            continue
        m_kv = re.match(r"^([A-Za-z0-9_.-]+)\s*=\s*(.+)$", stripped)
        if m_kv:
            k, v = m_kv.group(1), m_kv.group(2).strip()
            # 去掉未引号内联注释并解引号
            if (v.startswith('"') and '"' in v[1:]) or (
                v.startswith("'") and "'" in v[1:]
            ):
                q = v[0]
                end = v.find(q, 1)
                cur[k] = v[1:end]
            else:
                v = re.sub(r"\s+#.*$", "", v).strip()
                if v.lower() == "true":
                    cur[k] = True
                elif v.lower() == "false":
                    cur[k] = False
                else:
                    cur[k] = v
    return root


def _read_config(path: Path) -> dict:
    """可选配置不存在或不可解析时继续读取下一来源。"""
    try:
        if path.suffix == ".toml":
            return _load_toml_minimal(path)
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _pulse_providers(home: Path) -> list[Provider]:
    tables = _read_config(home / ".cc-pulse/providers.toml").get("providers")
    if not isinstance(tables, dict):
        return []
    providers = []
    for name, cfg in tables.items():
        if not isinstance(cfg, dict):
            continue
        base = str(cfg.get("base_url") or "").strip()
        key = str(cfg.get("api_key") or "").strip()
        if not key and cfg.get("api_key_env"):
            key = os.environ.get(str(cfg["api_key_env"]), "").strip()
        app = str(cfg.get("app_type") or cfg.get("type") or "claude").strip()
        tiers = []
        for tier in TIER_ORDER:
            model = str(cfg.get(tier) or "").strip()
            if model:
                tiers.append(ModelTier(tier, model, model))
        model = str(cfg.get("model") or "").strip()
        if not tiers and model:
            tiers.append(ModelTier("default", model, model))
        if base or key or tiers:
            providers.append(
                Provider(
                    name=name,
                    app_type=app,
                    base_url=base,
                    api_key=key,
                    auth_mode=str(cfg.get("auth_mode") or ""),
                    tiers=tiers,
                    is_current=bool(cfg.get("is_current", True)),
                    in_failover=bool(cfg.get("in_failover", True)),
                )
            )
    return providers


def _codex_provider(home: Path) -> Provider | None:
    try:
        cfg = _load_toml_minimal(home / ".codex/config.toml")
    except (OSError, ValueError, TypeError):
        return None
    name = cfg.get("model_provider")
    tables = cfg.get("model_providers")
    table = (
        tables.get(name) if isinstance(tables, dict) and isinstance(name, str) else None
    )
    base = table.get("base_url") if isinstance(table, dict) else None
    base = str(base or cfg.get("base_url") or "").strip()
    model = str(cfg.get("model") or "").strip()
    key = str(
        _read_config(home / ".codex/auth.json").get("OPENAI_API_KEY") or ""
    ).strip()
    if not (base or key or model):
        return None
    return Provider(
        name=str(name or "codex-config"),
        app_type="codex",
        base_url=base,
        api_key=key,
        auth_mode="bearer",
        is_current=True,
        in_failover=True,
        tiers=[ModelTier("default", model, model)] if model else [],
    )


def load_standalone_env_providers(home_dir: Path | None = None) -> list[Provider]:
    """环境对比保留不完整配置和模型后缀。"""
    home = Path.home() if home_dir is None else Path(home_dir)
    providers = _pulse_providers(home)
    env = _read_config(home / ".claude/settings.json").get("env")
    if isinstance(env, dict):
        base = str(env.get("ANTHROPIC_BASE_URL") or "").strip()
        token = env.get("ANTHROPIC_AUTH_TOKEN")
        key = str(token or env.get("ANTHROPIC_API_KEY") or "").strip()
        tiers = []
        for tier in TIER_ORDER:
            model = str(env.get(TIER_ENV_KEYS[tier]) or "").strip()
            if model:
                tiers.append(ModelTier(tier, model, model))
        if base or key or tiers:
            providers.append(
                Provider(
                    "claude-settings",
                    "claude",
                    base,
                    key,
                    "authtoken" if token else "apikey",
                    tiers,
                    is_current=True,
                )
            )
    codex = _codex_provider(home)
    if codex:
        providers.append(codex)
    return providers


def run_env_check(args: Any, providers: list, say: Any) -> int:
    """env-check 子命令入口：人类表格 / JSON 输出，有 conflict 返回 2。"""
    source = "cc-switch"
    if not providers and not getattr(args, "no_standalone", False):
        standalone = load_standalone_env_providers()
        if standalone:
            providers = standalone
            source = "standalone"
    findings = env_check_findings(providers)
    conflicts = sum(1 for f in findings if f["severity"] == "conflict")
    if getattr(args, "json", False):
        report = {
            "schema_version": 1,
            "command": "env-check",
            "config_source": source if providers else "env-only",
            "findings": findings,
            "summary": {"conflicts": conflicts, "findings": len(findings)},
        }
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    else:
        if findings:
            say(
                f"{_pad('tool', 10)} {_pad('env_var', 30)} "
                f"{_pad('当前值', 22)} {_pad('配置值', 22)}"
            )
            say("-" * 100)
            for f in findings:
                say(
                    f"{_pad(f['tool'], 10)} {_pad(f['env_var'], 30)} "
                    f"{_pad(_truncate(f['env_value']), 22)} "
                    f"{_pad(_truncate(f['config_value']), 22)}"
                )
                say(f"  -> {_SEVERITY_LABEL[f['severity']]}：{f['impact']}")
        if conflicts:
            say(f"检测到 {conflicts} 处冲突：环境变量会覆盖当前配置")
        elif findings:
            say("环境变量无冲突：当前环境变量与配置一致")
        else:
            say("环境变量无冲突：未检测到会静默覆盖配置的环境变量")
    return 2 if conflicts else 0
