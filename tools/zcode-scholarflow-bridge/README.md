# ScholarFlow × ZCode 文献下载 Skill

在 ZCode 桌面端用 [scholarflow-pdf-fetcher](skills/scholarflow-pdf-fetcher/SKILL.md) 领取本机队列中的论文。插件优先使用已配置的出版社 API 或 Unpaywall；需要浏览器时，使用已授权的 ZCode 浏览器会话。ScienceDirect 有专用脚本，其他站点由浏览器工具辅助操作。遇到登录、真人验证、付费或访问权限不明时暂停。

这是可选插件。网页版没有派单按钮，启动 ScholarFlow 不会自动下载。核验通过的 PDF 暂存在本机，需另行导出和关联。

## 准备插件（Windows）

在仓库根目录打开 PowerShell。需要 Python 3.12 和已安装的 ZCode 桌面端。若已按[根目录说明](../../README.md)成功启动过本分支，可跳过前两行。

```powershell
python -m venv .\local_backend\.venv
& .\local_backend\.venv\Scripts\python.exe -m pip install -e .\local_backend
$Python = (Resolve-Path .\local_backend\.venv\Scripts\python.exe).Path
$Plugin = (Resolve-Path .\tools\zcode-scholarflow-bridge).Path
$Market = Join-Path $env:USERPROFILE '.scholarflow\zcode-pdf\market-0.3.1'
& $Python "$Plugin\prepare_plugin.py" $Market
```

脚本把运行文件复制到仓库外的新目录，用当前虚拟环境的解释器生成本机配置，不会安装插件或覆盖已有目录。保留仓库和虚拟环境，插件核验时会调用本分支的 PDF 解析器。移动仓库后请用新目录重新生成并更新插件来源。

1. 在 ZCode 专用工作区打开插件市场，添加本地来源，选择上一步输出的目录（含 `marketplace.json`）。
2. 仅对该工作区安装并启用 `scholarflow-pdf-pilot@scholarflow-local-pilot`，再打开新会话。浏览器路线需要 ZCode 的 `control-browser` 和桌面内置浏览器。
3. 可选：在启动 ZCode 前配置需要的环境变量：`UNPAYWALL_EMAIL`、`ELSEVIER_API_KEY`、`ELSEVIER_INSTTOKEN`、`WILEY_TDM_CLIENT_TOKEN` 或 `SPRINGER_API_KEY`。没有配置时跳过 API。只处理有权获取的文章，不把密钥写入仓库或聊天。

## 领取和导出一篇

在同一个 PowerShell 窗口运行，输入准确的 DOI 和完整题名：

```powershell
$Doi = Read-Host 'DOI'
$Title = Read-Host '完整题名'
$Job = & $Python "$Plugin\bridge.py" enqueue $Doi $Title | ConvertFrom-Json
$Job
```

在 ZCode 新会话中发送：

> 使用 scholarflow-pdf-fetcher 只领取一篇。遇到登录或真人验证就暂停；以接收端 verified 为准，报告状态、页数和 SHA-256。

也可明确要求「待命监听」。此模式每次只处理一篇，核验成功后再等下一篇；连续空闲约 10 分钟或遇到阻碍时结束。

```powershell
& $Python "$Plugin\bridge.py" status $Job.job_id
# 仅在 verified 后导出；不会覆盖已有文件
& $Python "$Plugin\bridge.py" export $Job.job_id "$($Job.job_id).pdf"
```

- `verified`：文件不超过 25 MiB，结构检查通过，可解析至少两页，首页 DOI 和题名匹配。它不代表已入库。需要在网页阅读时，按[关联已有 PDF](../../README.md#关联已有-pdf可选)操作。
- `pending_identity` / `invalid_pdf`：身份待核或文件无效，不能作为已核验 PDF 导出。单页文章、扫描件和部分版式可能需要人工核对。
- `paused` / `needs_reconcile`：用 `bridge.py list` 查看任务。取消时先执行 `bridge.py cancel <job_id>`；只有确认原任务已停止且状态为 `cancelled_unconfirmed` 后，才执行 `bridge.py confirm_stopped <job_id>`。

默认队列、回执和暂存文件位于用户目录的 `.scholarflow/zcode-pdf/state/`，不会自动清理。自定义时为终端与 ZCode 设置同一个绝对路径 `SCHOLARFLOW_BRIDGE_STATE`。不要将队列、PDF、凭据或生成的本机配置提交到 Git。

## 离线检查

安装测试依赖后，再运行不联网的合成 PDF 测试与脚本语法检查：

```powershell
& $Python -m pip install -e '.\local_backend[test]'
& $Python -m pytest -q "$Plugin\test_bridge.py"
node --check "$Plugin\skills\scholarflow-pdf-fetcher\scripts\iab_pdf_autosave.mjs"
```
