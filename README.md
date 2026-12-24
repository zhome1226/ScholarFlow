# ScholarFlow-Bio

沿用 [ScholarFlow 原版](https://github.com/gamstek/ScholarFlow)的检索、文献库和论文详情界面，默认使用轻量本地后端。支持公开文献检索、入库、导出和已有 PDF 阅读。

## 只用 ZCode 下载论文

用 ZCode 打开仓库根目录，新建会话后说「下载 DOI 10.1038/s41586-020-2649-2，保存到桌面」或「按 papers.xlsx 逐篇下载并记录结果」。需要 Python 3.12+；首次运行自动准备独立环境，网页下载需要 ZCode 浏览器。无需执行下面的网页启动步骤。

[独立 Skill 目录](.zcode/skills/scholarflow-pdf-fetcher) · [使用说明、迁移到其他项目和可选队列](tools/zcode-scholarflow-bridge/README.md)

## 启动网页（Windows）

先安装 **Python 3.12** 和 **Node.js 22**，确保终端能找到 Python 和 `npm`。普通克隆后，双击根目录的 `start.bat`，也可在 PowerShell 运行：

```powershell
git clone https://github.com/zhome1226/ScholarFlow.git
cd ScholarFlow
.\start.bat
```

首次启动会安装项目依赖、构建页面；没有变化时再次启动会复用已安装的环境。启动后打开 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)，在终端按 Ctrl+C 停止。如端口已被占用，可运行 `.\start.bat --port 18765` 并打开对应地址。启动器不会终止其他程序。

无需 Docker、PostgreSQL、模型服务或 API 密钥。服务只监听本机，不是多人访问的服务器。此前已克隆本 Fork 且仍在 `master` 的用户，需要先 `git fetch origin`，再切到新版 `codex/local-reading`；新克隆无需指定分支。

## 检索和阅读

- 首次启动是空文库。从 Europe PMC、PubMed 检索公开题名和摘要，去重、入库，导出 CSV、RIS 或 JSONL。检索不调用模型。
- 有权使用的本地 PDF 可在论文详情预览、另存。点击「处理全文」才为这一篇提取文字，之后可以按页阅读、搜索本篇关键词并定位原页。
- 可选安装 Poppler（将 `pdfinfo` 和 `pdftoppm` 加入 PATH）以在详情页逐页预览。无 Poppler 时可用浏览器自身的 PDF 阅读或另存；扫描件不会自动 OCR。
- 网页不自动下载全文，不启用模型初筛、翻译、问答或综述。

### 关联已有 PDF（可选）

先用 DOI 和题名将对应论文入库。把有权使用的 PDF 放到 `local_backend/local_data/pdfs/`，在同一目录建 UTF-8 的 `catalog.csv`：

```csv
doi,file,title,bytes,sha256
```

每行填写 DOI、PDF 文件名（不含路径）、准确题名、字节数和 SHA-256。可以用 PowerShell 的 `Get-Item` 和 `Get-FileHash -Algorithm SHA256` 查看大小及哈希。字段包含逗号时用双引号包起来。保存后重新启动；题名或大小不符、重复记录不关联，实际读取时再校验 SHA-256。

如需首次启动导入自有书目，可放入 `local_backend/local_data/seed.jsonl`，每行是至少包含 `title` 和 `doi` 的元数据对象。不要提交本机的 PDF、书目、数据库、索引或凭据。

原版 Docker 使用方式仍可在 [原版分支](https://github.com/zhome1226/ScholarFlow/tree/master)查看。
