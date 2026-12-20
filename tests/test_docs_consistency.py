"""文档与代码一致性守卫。

防止 README 漂移：检查维度、关键参数和退出码是否仍与 CLI 契约一致。
CI / pre-commit / `just lint-docs` 均可调用。
退出码 0 = 通过，非 0 = 发现漂移。
"""

import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FORBIDDEN = [
    (re.compile(r"4\s*维度"), "维度数已变，请改用 '7 维度'"),
    (re.compile(r"6\s*维度"), "维度数已变，请改用 '7 维度'"),
    (re.compile(r"\b4[\- ]?dim"), "维度数已变，请改用 '7-dim' / '7 维度'"),
    (re.compile(r"\b6[\- ]?dim"), "维度数已变，请改用 '7-dim' / '7 维度'"),
    (re.compile(r"\bfour[\- ]?dim"), "维度数已变，请改用 '7-dim'"),
    (re.compile(r"\bsix[\- ]?dim"), "维度数已变，请改用 '7-dim'"),
]

DOCS = ["README.md", "README.en.md"]
MAIN_MARKERS = {
    "env-check": "--no-db",
    "--base-url": "--api-key-env",
    "--format card": "--compare",
    "cli-reference.md": "uvx",
}
REF_DOC = "docs/cli-reference.md"
REF_MARKERS = {
    "--quiet": "NDJSON",
    "--compare": "--provider",
    "--probe-context": "512k",
    "--probe-max-tokens": "--probe-enable-thinking",
    "--user-agent": "--stainless-version",
    "--since": "trend",
    "--select": "--provider",
    "probe_history.jsonl": "cc-switch",
    "--alert-threshold": "cron",
    "trim_archive": "5MB",
    "trend_direction": "↑",
    "--auth-full": "cache-replay",
    "--no-db": "--base-url",
    "scripts/ccswitch_logs.py": "run_health_check.ps1",
}


WORKFLOW = "https://github.com/mengyuchun/cc-pulse/actions/workflows/ci.yml"
BADGE = f"[![CI]({WORKFLOW}/badge.svg?branch=main)]({WORKFLOW})"


def _actual_counts() -> dict[str, int]:
    """实际运行测试文件解析用例数（慢，仅 --counts / 环境变量时启用）。"""
    actual = {}
    for fname in sorted(os.listdir(os.path.join(ROOT, "tests"))):
        if (
            not fname.startswith("test_")
            or not fname.endswith(".py")
            or fname == "test_docs_consistency.py"
        ):
            continue
        proc = subprocess.run(
            [sys.executable, os.path.join("tests", fname)],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=False,
        )
        out = proc.stdout + proc.stderr
        n = 0
        for pat in (
            r"PASS: (\d+)",
            r"PS1 PASS: (\d+)",
            r"Ran (\d+) tests",
            r"总计: (\d+) PASS",
        ):
            hit = re.findall(pat, out)
            if hit:
                n = int(hit[-1])
                break
        if proc.returncode or not n:
            sys.exit(f"{fname}: 测试失败或未找到用例数（退出码 {proc.returncode}）")
        actual[fname] = n
    return actual


def _check_exit_codes(name: str, text: str) -> list[str]:
    heading = re.search(r"^## .*?(?:退出码|Exit codes)", text, re.M)
    if heading:
        exit_section = text[heading.start() :]
    elif "退出码" in text:
        exit_section = text[text.find("退出码") :]
    elif "Exit codes" in text:
        exit_section = text[text.find("Exit codes") :]
    else:
        return [f"{name}: 缺少退出码表标题"]
    # 仅截取退出码章节（到下一条分隔线或二级标题为止），避免误匹配后续测试计数表中的数字 4
    end_match = re.search(r"\n(?:---|\#\# )", exit_section[1:])
    if end_match:
        exit_section = exit_section[: end_match.start() + 1]
    failures = []
    for code in ("0", "1", "2", "3"):
        if not re.search(rf"\|\s*{code}\s*\|", exit_section):
            failures.append(f"{name}: 退出码表缺少 {code}")
    if re.search(r"\|\s*4\s*\|", exit_section):
        failures.append(f"{name}: 退出码表不应包含不存在的退出码 4")
    return failures


def check_doc(name: str) -> list[str]:
    path = os.path.join(ROOT, name)
    if not os.path.exists(path):
        return [f"{name}: 文件不存在"]
    with open(path, encoding="utf-8") as f:
        text = f.read()
    failures = []
    for pat, msg in FORBIDDEN:
        if pat.search(text):
            failures.append(f"{name}: {msg}")
    for marker, companion in MAIN_MARKERS.items():
        if marker not in text or companion not in text:
            failures.append(f"{name}: 缺少 {marker} 或配套文案 {companion}")
    if BADGE not in text or re.search(r"tests-\d+%20pass", text):
        failures.append(f"{name}: 请使用 main 分支的 CI 状态徽章，移除固定测试数")
    if "skills/cc-pulse/SKILL.md" in text:
        failures.append(f"{name}: 仍引用已移出的 Skill")
    failures.extend(_check_exit_codes(name, text))
    return failures


def check_ref_doc(name: str) -> list[str]:
    path = os.path.join(ROOT, name)
    if not os.path.exists(path):
        return [f"{name}: 文件不存在"]
    with open(path, encoding="utf-8") as f:
        text = f.read()
    failures = []
    for pat, msg in FORBIDDEN:
        if pat.search(text):
            failures.append(f"{name}: {msg}")
    for marker, companion in REF_MARKERS.items():
        if marker not in text or companion not in text:
            failures.append(f"{name}: 缺少 {marker} 或配套文案 {companion}")
    failures.extend(_check_exit_codes(name, text))
    return failures


def main() -> int:
    failures = [failure for name in DOCS for failure in check_doc(name)]
    failures.extend(check_ref_doc(REF_DOC))
    if failures:
        for failure in failures:
            print(failure)
        print(f"\n✗ 文档漂移：{len(failures)} 处需修正")
        return 1
    if "--counts" in sys.argv or os.environ.get("CC_PULSE_VERIFY_COUNTS"):
        counts = _actual_counts()
        for suite, count in counts.items():
            print(f"{suite}: {count}")
        print(f"共 {sum(counts.values())} 个测试")
    print("文档检查通过：核心参数、CI 徽章、退出码")
    return 0


if __name__ == "__main__":
    sys.exit(main())
