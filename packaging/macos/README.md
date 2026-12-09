# Distil-Tool @VERSION@ · macOS

同一个 ZIP 适用于 Apple 芯片和 Intel Mac，包含 Distil-Tool、已验证的表格数据清洗 Skill 和对应架构的 Python。使用已登录的 Codex。生成和评测 Skill 时需要联网。

Distil-Tool 会先查找本地 Skill 和 skills.sh 上的候选，再按实际覆盖判断复用或生成。查找使用随包 Python，无需另装 Node.js。

## 安装

1. 完整解压 ZIP，双击 `Install.command`。首次启动会从包内解出当前架构的 Python。
2. 打开一个新的 Codex 聊天，输入 `$distil-tool 我要做一个 XX Skill`。清洗已有表格时，附上 CSV 或 Excel 文件并输入 `$tabular-data-cleaning 清洗这份表格，给我清洗副本和异常行清单`。

安装位置默认为 `~/.agents/skills`。也可在解压目录的终端运行 `sh ./Install.command`，或用 `--agents-home` 指定包含 `skills` 的目录。重复安装会识别相同文件。从 0.1.1 升级时，安装器会备份此前发布的原版或移植版 Distil-Tool。 [Codex 本地 Skill 目录](https://developers.openai.com/codex/skills)

## 直接运行 CLI

在解压目录的终端运行以下命令。`--project` 指定实际工作目录。

```sh
./distil-tool --version
./distil-tool run "我要做一个数据清洗 Skill" --project "$PWD"
```

CLI 使用随包 Python。Codex 安装在自定义位置时，可将 `DISTIL_CODEX` 指向目标机器的 Codex CLI 可执行文件。

## Python 来源

两套运行时均为 Python 3.14.10 的独立分发构建，原始归档和许可证随包保留。解出运行时后可在 `python/lib/python3.14/LICENSE.txt` 查看 Python 许可证。 [python-build-standalone 20261110](https://github.com/astral-sh/python-build-standalone/releases/tag/20261110)
