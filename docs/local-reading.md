# 轻量本地阅读版

这个分支沿用 ScholarFlow-Bio 的导航、检索、文献库和论文详情。原前端仍在 `frontend/`，新增的轻量 API 在 `local_backend/`；原版服务器入口和 Docker 文件不变。上游项目：[gamstek/ScholarFlow](https://github.com/gamstek/ScholarFlow)。

## 安装和启动（Windows）

安装 **Python 3.12** 和 **Node.js 22**，确认终端能找到 Python 与 `npm`。克隆本分支，在仓库根目录打开 PowerShell：

```powershell
git clone --branch codex/local-reading https://github.com/zhome1226/ScholarFlow.git
cd ScholarFlow
.\scripts\setup-local-reading.ps1
.\scripts\start-local-reading.ps1
```

首次安装会下载依赖并构建前端；不会启动模型、获取论文全文或上传文件。若系统的 Python 不在 PATH，可在安装时用 `-Python 'C:\path\to\python.exe'`。启动后打开 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)，要停止可在终端按 Ctrl+C。若端口已被另一个实例占用，启动脚本会报错，不会终止其他程序。

服务仅监听本机，不是配置了登录和权限控制的团队网站。请以上述脚本启动同源页面和 API，不要另起 Vite 开发代理。此模式不依赖 Docker、PostgreSQL、向量模型或模型 API 密钥。

## 检索与阅读

- 新安装默认空库。可从已接的 Europe PMC 和 PubMed 检索公开题名/摘要、去重、入库，再导出 CSV、RIS 或 JSONL。检索不调用模型；网络错误不是零命中。
- 仅处理自行持有且有权使用的本地 PDF。详情页可以预览、以可读名称另存原件；手动点「处理全文」后，可逐页读正文，搜本篇关键词并跳回 PDF 原页。不联网找全文，也不把正文发给模型。
- 用于内嵌逐页预览的 Poppler 是可选依赖。可把 `pdfinfo` 和 `pdftoppm` 加入 PATH。不具备渲染器时使用支持原生 PDF 的浏览器或另存入口；没有文字层的扫描件标记为待 OCR，本版不运行 OCR。
- 自动获取全文、上传、翻译、模型初筛、向量问答和综述未启用。不会自动运行原站的完整流水线。

### 关联已有本地 PDF

先将对应论文的 DOI 和题名通过检索入库。将授权的 PDF 放在 `local_backend/local_data/pdfs/`，同目录建立 UTF-8 的 `catalog.csv`：

```csv
doi,file,title,bytes,sha256
```

每行填一篇的 DOI、PDF 的文件名（仅文件名，不填路径）、准确题名、字节数和 SHA-256。可用 PowerShell 的 `Get-Item` 与 `Get-FileHash -Algorithm SHA256` 获取字节数及摘要。带逗号的 CSV 字段须加引号。保存后重启本地服务重读清单。重复的 DOI、文件名或哈希，以及题名或大小不符的文件，不予关联。实际读取时还会校验 SHA-256，不符时拒绝读取。

如需初次启动种入自有书目信息，可提供 `local_backend/local_data/seed.jsonl`，每行一个带 `title`、`doi` 的元数据对象。不是全文文件。已初始化的文库请走原入库入口。

本地书目、PDF 清单、文本块和数据库不会随仓库分发。不要将 `local_backend/local_data/`、`local_backend/ui_state/` 或凭据加入 Git。仓库内的公开 Fork 分支不代表授予站外分发、商用或公司部署的许可。
