# 可选 MCP 队列模式

只用于明确要求领取已有任务的用户。需要已启用的 scholarflow-pdf-pilot 插件；没有队列工具时，说明可以直接传 DOI 或清单。

1. 默认调用一次 `claim_one`；明确要求待命时改用 `wait_for_job(timeout_seconds=120)`。遇 `queue_empty` 或 `busy_or_reconcile` 即停。待命时连续 5 次 `wait_timeout` 即结束。
2. 保留 `job_id`、`attempt_id`、`doi`、`title`、`delivery_path`。当 `api_keys_configured` 为真时，使用已安装插件清单中的 Python，按与 MCP 相同的状态目录执行插件根目录下的 `bridge.py try-api JOB_ID ATTEMPT_ID`。若 `api_fetched` 为真，以 `job.status` 为准，不再打开浏览器。状态不是 verified 时报告原因并停止。
3. 未配置或未取到 PDF 时，使用[浏览器步骤](browser.md)，脚本位置优先取 `fast_script_path`。遇阻调用 `report_pause(job_id, attempt_id, reason)` 并停止；在用户明确要求继续时沿用同一次尝试和浏览器会话。
4. 文件写完后调用 `receive_pdf(job_id, attempt_id)`，只接受 verified。报告页数、字节、SHA-256 或失败原因。队列结果为本机暂存，不等于已导出或入库。仅待命模式并且 verified 后才继续等下一篇。
