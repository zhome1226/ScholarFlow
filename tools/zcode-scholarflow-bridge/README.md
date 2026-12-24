# ZCode 独立文献下载 Skill

**不需要 ScholarFlow 后端、文库、Node.js 项目或 MCP 队列。** 安装 ZCode 桌面端和 Python 3.12+，确保终端能运行 `python`。在 ZCode 中打开这个分支的仓库根目录，新建会话即可使用 [scholarflow-pdf-fetcher](../../.zcode/skills/scholarflow-pdf-fetcher/SKILL.md)。

只想在别的项目里使用时，把整个 [scholarflow-pdf-fetcher 文件夹](../../.zcode/skills/scholarflow-pdf-fetcher) 复制到目标项目的 `.zcode/skills/` 下，保留 `scripts` 和 `references`。打开目标项目并新建会话。旧版插件已启用时，建议在同一个工作区只保留一个同名 Skill 入口。

## 直接对 ZCode 说

> 用 scholarflow-pdf-fetcher 下载 DOI 10.1038/s41586-020-2649-2，保存到桌面。

> 读取当前目录下的 papers.xlsx，按 DOI 逐篇下载到“论文”文件夹，输出成功、失败和待核的清单。

第一次使用时脚本会联网安装固定版本的 pypdf、openpyxl 和 defusedxml，放在用户目录的 `.scholarflow/zcode-pdf/runtime-v1/`。后续复用，不会修改系统 Python。ZCode 若提示执行脚本或使用浏览器，请在当前会话按需授权。

- **清单格式**：支持首张工作表的 `.xlsx` 或 UTF-8 的 CSV、TSV、TXT。第一行建议用 `DOI`、`题名`（或 `title`）；无表头时第一列 DOI、第二列可选题名，TXT 每行一个 DOI。最多 200 条、8 MiB。公式请先转成值。有效题名 5–500 字符，不确定可留空。
- **题名与下载**：缺题名时只用 DOI 查询 Crossref / DataCite。可选环境变量：`UNPAYWALL_EMAIL`、`ELSEVIER_API_KEY`、`ELSEVIER_INSTTOKEN`、`WILEY_TDM_CLIENT_TOKEN`、`SPRINGER_API_KEY`。未配置或接口未取得文件时，转交 ZCode 已授权的浏览器会话，需要可用的 control-browser。可明确要求仅用 API。不会自动登录、处理验证码或购买文章。
- **结果**：默认保存到用户目录的 Downloads，或指定目录。PDF 最大 25 MiB，能解析至少两页、首页 DOI 和题名匹配才记为 `verified`。同名文件追加编号，不覆盖。单页、扫描件和题名排版差异可能导致 `pending_identity`。每批的 `download-运行编号.csv` 包含原行号、DOI、题名、状态、原因、来源、文件名、页数、字节和 SHA-256。
- **继续**：遇登录、真人验证或不明确的权限提示会暂停。在原会话手动完成后说“继续刚才的下载”，也可要求跳过当前行。进度与暂存文件保存在 `.scholarflow/zcode-pdf/runs/` 下，不自动清理。完整 CLI 说明见 [SKILL.md](../../.zcode/skills/scholarflow-pdf-fetcher/SKILL.md)。下载结果不会自动导入网页。

## 可选：沿用旧的本地队列

仅适合还要使用 `claim_one` / `wait_for_job` 的用户。在仓库根目录运行下面的 PowerShell 命令，生成包含相同 Skill 的本地市场副本。它不依赖阅读后端，不会自动启用插件。

```powershell
$Plugin = (Resolve-Path .\tools\zcode-scholarflow-bridge).Path
$Market = Join-Path $env:USERPROFILE '.scholarflow\zcode-pdf\market-1.0.0'
python "$Plugin\prepare_plugin.py" $Market
```

在 ZCode 专用工作区的插件市场添加上面的本地来源（含 `marketplace.json`），安装并启用 `scholarflow-pdf-pilot@scholarflow-local-pilot`，再开新会话。准备脚本只使用新目录，不覆盖旧配置。

```powershell
$Doi = Read-Host 'DOI'
$Title = Read-Host '完整题名'
$Job = python "$Market\bridge.py" enqueue $Doi $Title | ConvertFrom-Json
# 在 ZCode 中说“领取队列中的一篇”，核验后查看与导出
python "$Market\bridge.py" status $Job.job_id
python "$Market\bridge.py" export $Job.job_id "$($Job.job_id).pdf"
```

此模式沿用旧的 `.scholarflow/zcode-pdf/state/` 或双方一致的 `SCHOLARFLOW_BRIDGE_STATE` 绝对路径。过期任务先查 `bridge.py list`，取消用 `cancel <job_id>`；仅确认原操作已停止且为 `cancelled_unconfirmed` 时执行 `confirm_stopped <job_id>`。不要提交本机生成的配置、队列、文献或凭据。
