# CC-Pulse

[![CI](https://github.com/mengyuchun/cc-pulse/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mengyuchun/cc-pulse/actions/workflows/ci.yml)

[English](README.en.md) · [命令参考](docs/cli-reference.md) · [MIT](LICENSE)

CC-Pulse 用一道随机算术题检查模型能否正确回答，而不只看 HTTP 状态码。它也能排查环境变量覆盖、测量流式响应延迟，并对比不同供应商的结果。

## 快速开始

从 [GitHub Releases](https://github.com/mengyuchun/cc-pulse/releases) 下载 Windows、macOS 或 Linux 版。在终端中无参数运行即可打开菜单，输入密钥时不会回显。Windows 也可以双击 `.exe`。

有 Python 3.10+ 时，可运行 `python cc-pulse.pyz`，或在源码目录执行 `python -m pip install .`。项目只用标准库。以下示例使用安装后的 `cc-pulse`，在源码目录也可换成 `uvx --from . cc-pulse`。

先检查本地配置。`--no-db` 跳过 cc-switch 数据库，这一步不发送网络请求。

```bash
cc-pulse env-check --no-db
```

检查一个端点，再诊断指定模型。把示例地址和模型换成实际值。`MY_RELAY_KEY` 是已设置的环境变量名，不是密钥本身。主动探测可能产生费用。

```bash
cc-pulse check --base-url https://relay.example.com --api-key-env MY_RELAY_KEY
cc-pulse inspect --base-url https://relay.example.com --api-key-env MY_RELAY_KEY   --model claude-sonnet-4-5 --format card
```

`--format card` 输出脱敏的 Markdown 摘要。协议字段、用量和 thinking 签名是否存在只能提供排查线索，不能证明模型身份。

## 命令

| 命令 | 用途 |
|---|---|
| `env-check` | 比较环境变量和本地配置 |
| `check` | 检查供应商可用性，按配置的模型档位回退 |
| `inspect` | 检查文本、流式响应、推理和工具调用，用 `--compare` 对比结果 |
| `list-models` | 列出模型，加 `--probe` 逐个测试 |
| `trend` | 从 `~/.cc-pulse/probe_history.jsonl` 统计成功率与延迟 |

不指定端点时，CC-Pulse 以只读方式打开 `cc-switch.db`。默认数据库不存在或使用 `--no-db` 时，读取 `~/.cc-pulse/providers.toml`、Claude Code 和 Codex 配置。`check` 查找供应商时，如果指定的 `--db` 路径不存在，会退出并返回 2。请求不会自动跟随 HTTP 重定向，以免转发认证头。日志和错误摘要会脱敏。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 检查通过或无需检查 |
| 1 | 部分失败、答案不符或低于 `--alert-threshold` |
| 2 | 配置或参数错误，或 `env-check` 发现冲突 |
| 3 | `check` 或 `inspect` 的所有目标均不可用 |

## 测试

```bash
just test-all
just lint
just lint-docs
just lint-docs-counts
```
