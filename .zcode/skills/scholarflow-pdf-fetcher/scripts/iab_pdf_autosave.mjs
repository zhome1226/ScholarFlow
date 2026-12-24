// Fast deterministic ScienceDirect PDF saver for ZCode IAB / connected Chrome-Edge extension.
// Supports writing directly to a ScholarFlow bridge attempt's exact `deliveryPath` (atomic rename).
// Never bypasses CAPTCHA, login walls, or paywalls — throws with structured `err.stage` matching bridge REASONS.

import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import crypto from "node:crypto";

const PDF_HOST = "pdf.sciencedirectassets.com";
const ARTICLE_HOSTS = ["www.sciencedirect.com", "sciencedirect.com"];

function trustedHost(url, hosts) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && hosts.includes(parsed.host);
  } catch {
    return false;
  }
}

function stamp() {
  return new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
}

function piiFromUrl(url) {
  if (!url) return null;
  const m = url.match(/\/pii\/([A-Z0-9]+)/i);
  return m ? m[1].toUpperCase() : null;
}

function stageError(stage, message, detail = null) {
  const err = new Error(message);
  err.stage = stage;
  if (detail) err.detail = detail;
  return err;
}

async function collectTabFacts(browser) {
  const [controlled, user] = await Promise.all([
    browser.tabs.list(),
    browser.user?.openTabs ? browser.user.openTabs().catch(() => []) : Promise.resolve([]),
  ]);
  return { controlled: controlled || [], user: user || [] };
}

async function bindTab(browser, info, facts) {
  const isControlled = facts.controlled.some((t) => t.id === info.id);
  if (isControlled) return browser.tabs.get(info.id);
  return browser.user.claimTab(info);
}

// Dismiss only the known "Other users also viewed these articles" recommendation modal via its unique close button.
async function dismissRecommendationModal(tab, log) {
  const blockingExpr = () => {
    const modals = [...document.querySelectorAll(".js-react-modal")];
    for (const m of modals) {
      const visible = !!(m.offsetWidth || m.offsetHeight || m.getClientRects().length);
      if (!visible) continue;
      const heading = [...m.querySelectorAll("h1,h2,h3,h4")]
        .map((h) => (h.textContent || "").trim())
        .join(" ");
      if (heading.includes("Other users also viewed")) return heading;
    }
    return null;
  };

  let heading = await tab.playwright.evaluate(blockingExpr);
  if (!heading) {
    await tab.playwright.waitForTimeout(700);
    heading = await tab.playwright.evaluate(blockingExpr);
  }
  if (!heading) return { dismissed: false, reason: "no_recommendation_modal" };

  const closeBtn = tab.playwright.getByRole("button", { name: "close window" });
  const n = await closeBtn.count();
  if (n !== 1) {
    throw stageError("unknown_prompt", `推荐弹窗存在但 close window 按钮数为 ${n}，已停止`);
  }
  await closeBtn.click();
  await tab.playwright.waitForTimeout(600);

  if (await tab.playwright.evaluate(blockingExpr)) {
    throw stageError("unknown_prompt", "已点击 close window，但推荐弹窗仍未消失");
  }
  log("已关闭推荐弹窗");
  return { dismissed: true };
}

async function waitForPdfTab(browser, beforeIds, pii, timeoutMs = 40000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const facts = await collectTabFacts(browser);
    const all = [...facts.controlled, ...facts.user];
    const seen = new Set();
    for (const t of all) {
      if (beforeIds.has(t.id) || seen.has(t.id)) continue;
      seen.add(t.id);
      const u = t.url || "";
      const looksPdf =
        trustedHost(u, [PDF_HOST]) ||
        (trustedHost(u, ARTICLE_HOSTS) && pii && u.includes(pii) &&
          (u.includes("pdfft") || u.includes(".pdf")));
      if (looksPdf) return { info: t, facts };
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  return null;
}

async function waitForPdfDocument(tab, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  let last = null;
  while (Date.now() < deadline) {
    try {
      const s = await tab.playwright.evaluate(() => ({
        href: location.href,
        ctype: document.contentType || "",
        title: document.title || "",
        ready: document.readyState,
      }));
      last = s;
      if (
        (s.ctype || "").toLowerCase().includes("application/pdf") &&
        trustedHost(s.href, [PDF_HOST])
      ) {
        return s;
      }
    } catch (e) {
      last = { error: String(e).slice(0, 160) };
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  throw stageError(
    "no_pdf_received",
    `新标签未落到 PDF 文档（ctype=${last?.ctype || "?"}, host=${last?.href ? new URL(last.href).host : "?"}）`,
    { ctype: last?.ctype, ready: last?.ready }
  );
}

async function fetchPdfBytes(tab, attempts = 3) {
  let lastInfo = null;
  for (let i = 0; i < attempts; i++) {
    const r = await tab.playwright.evaluate(async () => {
      const resp = await fetch(location.href, { credentials: "include" });
      const buf = new Uint8Array(await resp.arrayBuffer());
      let bin = "";
      for (let k = 0; k < buf.length; k += 0x8000) {
        bin += String.fromCharCode.apply(null, buf.subarray(k, k + 0x8000));
      }
      return {
        status: resp.status,
        ctype: resp.headers.get("content-type") || "",
        len: buf.length,
        head: Array.from(buf.slice(0, 5)),
        b64: btoa(bin),
      };
    });
    lastInfo = r;
    const isPdf =
      (r.ctype || "").toLowerCase().includes("pdf") &&
      r.head[0] === 0x25 &&
      r.head[1] === 0x50 &&
      r.head[2] === 0x44 &&
      r.head[3] === 0x46;
    if (isPdf) return r;
    await new Promise((res) => setTimeout(res, 1200));
  }
  throw stageError(
    "no_pdf_received",
    `取回字节不是 PDF（status=${lastInfo?.status}, ctype=${lastInfo?.ctype}）`
  );
}

function writeAtomic(destPath, bytes) {
  const dir = path.dirname(destPath);
  fs.mkdirSync(dir, { recursive: true });
  const tmpPath = path.join(dir, `.tmp_${process.pid}_${Date.now()}.pdf`);
  try {
    fs.writeFileSync(tmpPath, bytes);
    fs.renameSync(tmpPath, destPath);
  } catch (err) {
    try {
      if (fs.existsSync(tmpPath)) fs.unlinkSync(tmpPath);
    } catch (_) {}
    throw stageError("file_not_saved", `PDF 写入失败: ${err.message}`);
  }
}

/**
 * Save a ScienceDirect article PDF via ZCode IAB or connected Chrome/Edge extension.
 *
 * @param {object} opts
 * @param {string} opts.doi                  Target DOI (10.1016/...)
 * @param {string} [opts.expectTitle]        Expected article title for verification
 * @param {string} [opts.deliveryPath]       Exact destination file path (preferred for bridge attempts)
 * @param {string} [opts.outDir]             Fallback directory when deliveryPath is omitted
 * @param {string} [opts.filename]           Fallback filename when deliveryPath is omitted
 * @param {object} opts.browser              Browser handle from agent.browsers.get(...)
 * @param {boolean} [opts.reuseExistingOnly] If true, stop with stage="session_tab_missing" when no tab matches
 * @param {boolean} [opts.keepTab]           Keep opened PDF tab (default true)
 * @param {function} [opts.log]              Optional progress logger
 */
export async function saveScienceDirectPdf(opts) {
  const {
    doi,
    expectTitle = null,
    deliveryPath = null,
    outDir = path.join(os.tmpdir(), "sd_pdf_" + stamp()),
    filename = null,
    browser = null,
    reuseExistingOnly = false,
    keepTab = true,
    log = () => {},
  } = opts || {};

  if (!doi) throw stageError("entry_not_confirmed", "缺少 doi 参数");
  if (!browser) throw stageError("iab_unavailable", "未传入 browser 实例");

  const result = { doi, steps: [] };
  const step = (name, data) => result.steps.push({ name, ...data });

  // 1. Reuse matching tab or open DOI landing page
  const before = await collectTabFacts(browser);
  const allTabs = [...before.controlled, ...before.user];
  const existing = allTabs.find((t) => {
    const u = t.url || "";
    return trustedHost(u, ARTICLE_HOSTS) && (
      u.includes(doi) ||
      (expectTitle && (t.title || "").toLowerCase().includes(expectTitle.toLowerCase().slice(0, 40)))
    );
  });

  let tab;
  if (existing) {
    tab = await bindTab(browser, existing, before);
    log("复用当前会话中的文章页");
  } else if (reuseExistingOnly) {
    throw stageError("session_tab_missing", "当前桌面会话未找到已打开的对应文章标签");
  } else {
    tab = await browser.tabs.new();
    await tab.goto(`https://doi.org/${doi}`);
    await tab.playwright.waitForLoadState({ state: "domcontentloaded" });
    log("已打开 DOI 官方落地页");
  }

  const landing = await tab.playwright.evaluate(() => ({
    href: location.href,
    title: document.title,
    h1: (document.querySelector("h1") || {}).textContent || "",
    bodyText: (document.body?.innerText || "").slice(0, 4000),
  }));

  if (/are you a robot|captcha challenge|confirm you are a human|cloudflare/i.test(landing.bodyText)) {
    throw stageError("human_verification", "停在真人验证页，未做任何绕过");
  }
  if (/sign in to continue|institutional login/i.test(landing.bodyText)) {
    throw stageError("publisher_login", "停在登录/机构认证页，需人工完成登录");
  }

  const pii = piiFromUrl(landing.href);
  if (!trustedHost(landing.href, ARTICLE_HOSTS) || !pii) {
    throw stageError("entry_not_confirmed", "落地页未解析出 ScienceDirect PII，交由上层检查");
  }
  step("article", { pii, h1: landing.h1.trim().slice(0, 140) });

  const checks = {
    titleMatch: expectTitle
      ? landing.h1.toLowerCase().includes(expectTitle.toLowerCase().slice(0, 50))
      : null,
    doiOnPage: landing.bodyText.toLowerCase().includes(doi.toLowerCase()),
    fullTextAccess: /full text access|open access/i.test(landing.bodyText),
  };
  step("checks", checks);

  if (!checks.doiOnPage || !checks.titleMatch) {
    throw stageError("entry_not_confirmed", "无法核对文章页 DOI 和题名");
  }
  if (!checks.fullTextAccess) {
    throw stageError("no_entitlement", "页面未显示全文访问权限（Full text access）");
  }

  // 2. Dismiss known recommendation modal
  step("modal", await dismissRecommendationModal(tab, log));

  // 3. Click unique official View PDF link
  const link = tab.playwright.locator(`a[href*="${pii}/pdfft"]`);
  const linkCount = await link.count();
  if (linkCount !== 1) {
    throw stageError("entry_not_confirmed", `本篇 View PDF 链接不唯一（匹配 ${linkCount} 个）`);
  }

  const beforeClick = await collectTabFacts(browser);
  const beforeIds = new Set([...beforeClick.controlled, ...beforeClick.user].map((t) => t.id));

  await link.click();
  log("已点击 View PDF，等待 PDF 标签页");

  const found = await waitForPdfTab(browser, beforeIds, pii);
  if (!found) {
    throw stageError("no_pdf_received", "点击 View PDF 后未出现目标 PDF 标签页");
  }
  const pdfTab = await bindTab(browser, found.info, found.facts);
  const doc = await waitForPdfDocument(pdfTab);
  step("pdfTab", { contentType: doc.ctype });

  // 4. Fetch bytes & write atomically to exact deliveryPath
  const fetched = await fetchPdfBytes(pdfTab);
  const bytes = Buffer.from(fetched.b64, "base64");
  if (bytes.length !== fetched.len) {
    throw stageError("file_not_saved", "base64 往返字节长度不一致");
  }

  const headOk = bytes.subarray(0, 5).toString("latin1") === "%PDF-";
  const tailOk = bytes.subarray(-1024).toString("latin1").includes("%%EOF");
  if (!headOk || !tailOk) {
    throw stageError("no_pdf_received", `PDF 头尾结构不完整（head=${headOk}, tail=${tailOk}）`);
  }

  const outPath = deliveryPath || path.join(outDir, filename || `${pii}_main.pdf`);
  writeAtomic(outPath, bytes);
  const sha256 = crypto.createHash("sha256").update(bytes).digest("hex");

  if (!keepTab) {
    try { await pdfTab.close(); } catch (_) {}
  }

  return {
    ok: true,
    doi,
    pii,
    outPath,
    bytes: bytes.length,
    sha256,
    steps: result.steps,
  };
}
