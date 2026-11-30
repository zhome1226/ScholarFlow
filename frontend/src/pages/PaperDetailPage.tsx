import { useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  ArrowLeft, FileText, BookOpen, Loader2, ExternalLink,
  FolderOpen, Eye, Download, Play, Search, ChevronLeft, ChevronRight,
} from 'lucide-react';
import { api, type Capabilities } from '../lib/api';
import { useLocalPdfProcessing } from '../hooks/usePapers';
import { DoiLink } from '../components/DoiLink';

interface PaperDetailPageProps {
  paperId: number;
  onBack: () => void;
  capabilities: Capabilities;
}

type ViewMode = 'text' | 'pdf';

export function PaperDetailPage({ paperId, onBack, capabilities }: PaperDetailPageProps) {
  const [preference, setPreference] = useState<{ paperId: number; mode: ViewMode }>();
  const [pdfPosition, setPdfPosition] = useState<{ paperId: number; page: number }>();
  const viewerRef = useRef<HTMLDivElement>(null);
  const { processPaper, busy } = useLocalPdfProcessing();
  const paperQuery = useQuery({
    queryKey: ['paper', paperId],
    queryFn: ({ signal }) => api.getPaper(paperId, signal),
    enabled: capabilities.library,
    retry: false,
  });
  const paper = paperQuery.data;
  const hasPdf = capabilities.pdf && !!(paper?.has_pdf ?? paper?.local_pdf_path);
  const readable = capabilities.process && !!paper &&
    (paper.has_text ?? ['parsed', 'chunked', 'indexed'].includes(paper.status));
  const textQuery = useQuery({
    queryKey: ['paper-text', paperId],
    queryFn: ({ signal }) => api.getPaperText(paperId, signal),
    enabled: readable,
    retry: false,
  });
  const textData = readable ? textQuery.data : undefined;
  const viewMode = preference?.paperId === paperId ? preference.mode : readable || !hasPdf ? 'text' : 'pdf';
  const selectView = (mode: ViewMode) => setPreference({ paperId, mode });
  const pdfPage = pdfPosition?.paperId === paperId ? pdfPosition.page : 1;
  const setPdfPage = (page: number) => setPdfPosition({ paperId, page });
  const openPdfPage = (page: number) => {
    setPdfPage(page);
    selectView('pdf');
    viewerRef.current?.scrollIntoView({ block: 'start' });
  };

  if (paperQuery.isLoading) {
    return (
      <div className="flex items-center justify-center py-20">
        <Loader2 className="w-6 h-6 text-indigo-500 animate-spin" />
      </div>
    );
  }

  if (!paper) {
    return (
      <div className="animate-fade-in">
        <button onClick={onBack} className="flex items-center gap-1.5 text-sm text-gray-500 hover:text-gray-700 mb-4">
          <ArrowLeft className="w-4 h-4" /> 返回文献库
        </button>
        <div className="p-4 rounded-lg bg-red-50 border border-red-200 text-red-700 text-sm">
          {paperQuery.error?.message || '文献加载失败'}
        </div>
      </div>
    );
  }

  const indexed = paper.status === 'indexed';
  const needsOcr = paper.fulltext_state === 'needs_ocr';
  const processError = paper.pipeline_error || (processPaper.variables === paperId ? processPaper.error?.message : '');
  const processing = processPaper.variables === paperId && processPaper.isPending;
  const nativePreview = navigator.pdfViewerEnabled !== false;
  const pages = textData?.pages ?? [];
  const handleProcess = async () => {
    if (busy || !capabilities.process || !hasPdf || indexed || needsOcr) return;
    try {
      const result = await processPaper.mutateAsync(paperId);
      if (result.has_text || ['parsed', 'chunked', 'indexed'].includes(result.status)) selectView('text');
    } catch {
      // The error banner and refreshed paper state report the failed stage.
    }
  };

  return (
    <div className="animate-fade-in min-w-0">
      {/* 顶栏 */}
      <div className="flex flex-wrap items-center justify-between gap-2 mb-6">
        <button
          onClick={onBack}
          className="flex shrink-0 items-center gap-1.5 whitespace-nowrap text-sm text-gray-500 hover:text-gray-700 transition-colors"
        >
          <ArrowLeft className="w-4 h-4" /> 返回文献库
        </button>
        <div className="flex min-w-0 flex-wrap justify-end items-center gap-2">
          {/* 视图切换 */}
          {hasPdf && readable && (
            <div className="flex shrink-0 whitespace-nowrap rounded-lg border border-gray-200 overflow-hidden">
              <button
                onClick={() => selectView('text')}
                className={`flex items-center gap-1 px-2.5 py-1.5 text-xs transition-colors ${
                  viewMode === 'text'
                    ? 'bg-indigo-600 text-white'
                    : 'bg-white text-gray-500 hover:bg-gray-50'
                }`}
              >
                <Eye className="w-3 h-3" />
                全文
              </button>
              <button
                onClick={() => selectView('pdf')}
                className={`flex items-center gap-1 px-2.5 py-1.5 text-xs transition-colors ${
                  viewMode === 'pdf'
                    ? 'bg-indigo-600 text-white'
                    : 'bg-white text-gray-500 hover:bg-gray-50'
                }`}
              >
                <FileText className="w-3 h-3" />
                PDF
              </button>
            </div>
          )}
          <DoiLink doi={paper.doi} label="DOI"
            className="flex items-center gap-1 px-3 py-1.5 rounded-lg border border-gray-200 hover:bg-gray-50 text-xs text-gray-500 transition-colors" />
          {hasPdf && capabilities.process && !indexed && !needsOcr && (
            <button
              type="button"
              onClick={handleProcess}
              disabled={busy}
              className="flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 rounded-lg border border-indigo-200 hover:bg-indigo-50 text-xs text-indigo-600 disabled:opacity-40"
              title="只处理本地 PDF，不联网或调用模型"
            >
              {processing ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
              {processing ? '处理中…' : processError ? '重试全文处理' : '处理全文'}
            </button>
          )}
          {hasPdf && <>
            <a
              href={api.paperPdfUrl(paperId)}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 rounded-lg border border-gray-200 hover:bg-gray-50 text-xs text-gray-500 transition-colors"
            >
              <ExternalLink className="w-3.5 h-3.5" /> 新窗口打开 PDF
            </a>
            <a
              href={api.paperPdfDownloadUrl(paperId)}
              className="flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-medium transition-colors"
            >
              <Download className="w-3.5 h-3.5" /> 下载 PDF
            </a>
          </>}
        </div>
      </div>

      {/* 标题 */}
      <h1 className="text-xl font-semibold text-gray-900 leading-snug mb-3">
        {paper.title}
      </h1>

      {/* 元信息 */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-gray-500 mb-4">
        {paper.year && <span>{paper.year}</span>}
        {paper.journal && <span className="italic">{paper.journal}</span>}
        {paper.doi && <span className="text-gray-400 font-mono">{paper.doi}</span>}
      </div>

      {/* 摘要 */}
      {paper.abstract && (
        <div className="rounded-lg bg-gray-50 border border-gray-200 p-4 mb-4">
          <h3 className="text-xs font-medium text-gray-500 uppercase tracking-wide mb-2">摘要</h3>
          <p className="text-sm text-gray-700 leading-relaxed whitespace-pre-line">
            {paper.abstract}
          </p>
        </div>
      )}

      {(paper.screening || paper.source_run) && (
        <div className="text-xs text-gray-500 space-y-2 mb-4">
          {paper.source_run && <p>来源批次：<span className="font-mono break-all">{paper.source_run}</span></p>}
          {paper.screening && <>
            <p>初筛结论：<span className="font-medium">{{ include: '纳入', exclude: '排除', defer: '待定' }[paper.screening.decision] || '未提供'}</span></p>
            {paper.screening.rationale && <p className="whitespace-pre-line">初筛理由：{paper.screening.rationale}</p>}
            {paper.screening.evidence_quote && <p className="border-l-2 border-gray-200 pl-3 whitespace-pre-wrap">题名/摘要原文引文：{paper.screening.evidence_quote}</p>}
            <p className="text-amber-700">仅题名/摘要初筛，非全文证据；不能据此确认反应或代谢路径。</p>
          </>}
        </div>
      )}

      {/* 本地存储路径 */}
      {(paper.local_pdf_path || paper.local_text_path) && (
        <div className="rounded-lg bg-gray-50 border border-gray-200 p-3 mb-4">
          <div className="flex items-center gap-2 mb-2">
            <FolderOpen className="w-3.5 h-3.5 text-gray-400" />
            <span className="text-xs font-medium text-gray-500 uppercase tracking-wide">
              本地文件
            </span>
          </div>
          <div className="space-y-1 text-xs text-gray-500 font-mono">
            {paper.local_pdf_path && (
              <div>
                <span className="text-gray-400">PDF: </span>
                <span>{paper.local_pdf_path}</span>
              </div>
            )}
            {paper.local_text_path && (
              <div>
                <span className="text-gray-400">文本: </span>
                <span>{paper.local_text_path}</span>
              </div>
            )}
          </div>
        </div>
      )}

      {(needsOcr || processError) && (
        <p role="status" className="rounded-lg bg-amber-50 border border-amber-200 text-amber-800 text-xs p-3 mb-4">
          {needsOcr ? '待 OCR：' : ''}{processError || '当前 PDF 没有可提取的文字，可继续预览原 PDF。'}
        </p>
      )}

      {/* 全文 / PDF 查看器 */}
      <div ref={viewerRef} className="rounded-xl border border-gray-200 bg-white shadow-sm overflow-hidden scroll-mt-4">
        {viewMode === 'pdf' && hasPdf ? (
          capabilities.pdf_page_preview ? (
            <PdfPagePreview paperId={paperId} page={pdfPage} onPageChange={setPdfPage} />
          ) : nativePreview ? (
            <div className="h-[800px]">
              <iframe
                src={api.paperPdfUrl(paperId, pdfPage)}
                className="w-full h-full border-0"
                title="PDF 原文预览"
              />
            </div>
          ) : (
            <p className="text-sm text-gray-500 text-center p-6">当前浏览器不支持内嵌 PDF 预览。可用支持 PDF 预览的浏览器打开此文献，或点击上方下载。</p>
          )
        ) : (
          <div className="p-6">
            <div className="flex items-center gap-2 mb-4 pb-3 border-b border-gray-100">
              <BookOpen className="w-4 h-4 text-indigo-500" />
              <span className="text-xs font-medium text-gray-500 uppercase tracking-wide">
                全文 {textData ? `（${textData.total_chunks} 个文本块）` : ''}
              </span>
            </div>

            {textData?.full_text ? (
              <>
                {indexed && capabilities.text_search && <LocalTextSearch
                  key={paperId}
                  paperId={paperId}
                  hasPdf={hasPdf}
                  hasPageAnchors={pages.length > 0}
                  openPdfPage={hasPdf && capabilities.pdf_page_preview ? openPdfPage : undefined}
                />}
                <p className="text-xs text-gray-500 mb-4">从本地 PDF 提取的文本；引用前请核对原 PDF 中的排版、符号和上下文。</p>
                {pages.length ? pages.map(({ page, text }) => (
                  <section key={page} id={textPageId(paperId, page)} tabIndex={-1} className="border-b border-gray-100 pb-4 mb-4 scroll-mt-4">
                    <h3 className="text-xs font-medium text-gray-600 mb-2">PDF 第 {page} 页</h3>
                    {text ? (
                      <p className="text-sm text-gray-700 leading-[1.85] whitespace-pre-wrap break-words font-serif">{text}</p>
                    ) : <p className="text-xs text-gray-500">此页没有提取到文字，请查看原 PDF。</p>}
                  </section>
                )) : <div className="text-sm text-gray-700 leading-[1.85] whitespace-pre-wrap break-words font-serif">{textData.full_text}</div>}
              </>
            ) : readable && textQuery.isLoading ? (
              <p className="text-sm text-gray-500 py-8 text-center">正在读取本地全文…</p>
            ) : readable && textQuery.isError ? (
              <p role="alert" className="text-sm text-red-600 py-8 text-center">{textQuery.error.message}</p>
            ) : (
              <div className="text-sm text-gray-400 text-center py-8">
                <FileText className="w-8 h-8 mx-auto mb-2 text-gray-300" />
                <p>{hasPdf ? '该文献尚无可读文本' : '该文献未关联本地 PDF'}</p>
                <p className="text-xs mt-1">摘要不会作为全文显示，也不会自动从网站获取 PDF。</p>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

const textPageId = (paperId: number, page: number) => `paper-${paperId}-text-page-${page}`;

function PdfPagePreview({ paperId, page, onPageChange }: { paperId: number; page: number; onPageChange: (page: number) => void }) {
  const manifest = useQuery({
    queryKey: ['paper-pdf-preview', paperId],
    queryFn: ({ signal }) => api.getPaperPdfPreview(paperId, signal),
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
  });
  const count = manifest.data?.page_count;
  if (manifest.isLoading) return <p role="status" className="text-sm text-gray-500 text-center p-6">正在读取 PDF 页数…</p>;
  if (manifest.isError || typeof count !== 'number' || !Number.isSafeInteger(count) || count < 1) return (
    <div role="status" className="text-sm text-gray-600 text-center p-6">
      <p>{manifest.error?.message || '无法读取 PDF 的有效页数。'}</p>
      <button
        type="button"
        onClick={() => void manifest.refetch()}
        disabled={manifest.isFetching}
        className="mt-2 text-indigo-600 hover:underline disabled:opacity-40"
      >重试预览</button>
    </div>
  );
  const current = Math.max(1, Math.min(page, count));
  const pageButton = 'flex items-center gap-1 rounded border border-gray-200 bg-white px-2 py-1 text-gray-700 disabled:opacity-40 hover:enabled:bg-gray-50';
  return (
    <div>
      <div className="flex flex-wrap items-center justify-center gap-2 bg-gray-50 border-b border-gray-200 px-3 py-2 text-xs">
        <button type="button" onClick={() => onPageChange(current - 1)} disabled={current === 1} aria-label="PDF 上一页" className={pageButton}>
          <ChevronLeft className="w-3.5 h-3.5" /> 上一页
        </button>
        <span aria-live="polite" className="text-gray-600 tabular-nums">第 {current} / {count} 页</span>
        <button type="button" onClick={() => onPageChange(current + 1)} disabled={current === count} aria-label="PDF 下一页" className={pageButton}>
          下一页 <ChevronRight className="w-3.5 h-3.5" />
        </button>
      </div>
      <PdfPageImage key={`${paperId}-${current}`} paperId={paperId} page={current} />
    </div>
  );
}

function PdfPageImage({ paperId, page }: { paperId: number; page: number }) {
  const [imageState, setImageState] = useState<'loading' | 'loaded' | 'error'>('loading');
  const [attempt, setAttempt] = useState(0);
  return (
    <div aria-busy={imageState === 'loading'} className="max-h-[800px] overflow-y-auto bg-gray-50">
      {imageState === 'loading' && <p role="status" className="text-sm text-gray-500 text-center p-6">正在加载 PDF 第 {page} 页…</p>}
      {imageState === 'error' && (
        <div role="status" className="text-sm text-gray-600 text-center p-6">
          <p>这一页未能预览。可重试，或使用上方入口打开原 PDF。</p>
          <button
            type="button"
            className="mt-2 text-indigo-600 hover:underline"
            onClick={() => { setImageState('loading'); setAttempt((value) => value + 1); }}
          >重试本页</button>
        </div>
      )}
      <img
        key={attempt}
        src={api.paperPdfPreviewPageUrl(paperId, page)}
        alt={`PDF 第 ${page} 页`}
        className={imageState === 'loaded' ? 'block max-w-full h-auto mx-auto' : 'hidden'}
        onLoad={() => setImageState('loaded')}
        onError={() => setImageState('error')}
      />
    </div>
  );
}

function LocalTextSearch({ paperId, hasPdf, hasPageAnchors, openPdfPage }: {
  paperId: number;
  hasPdf: boolean;
  hasPageAnchors: boolean;
  openPdfPage?: (page: number) => void;
}) {
  const [draft, setDraft] = useState('');
  const [query, setQuery] = useState('');
  const search = useQuery({
    queryKey: ['paper-text-search', paperId, query],
    queryFn: ({ signal }) => api.searchPaperText(paperId, query, signal),
    enabled: !!query,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  return (
    <div className="border-b border-gray-100 pb-3 mb-4">
      <form className="flex items-center gap-2" onSubmit={(event) => {
        event.preventDefault();
        const next = draft.trim();
        if (!next || search.isFetching) return;
        if (next === query) void search.refetch(); else setQuery(next);
      }}>
        <input
          type="search"
          aria-label="本篇全文关键词"
          placeholder="搜索本篇全文关键词"
          maxLength={120}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          className="px-3 py-1.5 rounded-lg border border-gray-200 text-xs flex-1 min-w-0 max-w-64"
        />
        <button type="submit" disabled={!draft.trim() || search.isFetching} className="shrink-0 flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-indigo-50 text-xs text-indigo-600 disabled:opacity-40">
          <Search className="w-3 h-3" />{search.isFetching ? '搜索中…' : '搜索全文'}
        </button>
      </form>
      {search.isError && <p role="alert" className="text-xs text-red-600 mt-2">{search.error.message}</p>}
      {search.data && !search.isError && (
        <div className="text-xs text-gray-600 mt-3" aria-live="polite">
          <p>“{search.data.query}”：{search.data.hits.length ? `本次返回 ${search.data.hits.length} 个文本块` : '未找到匹配文本'}</p>
          <ul className="space-y-2 mt-2">
            {search.data.hits.map((hit) => (
              <li key={`${hit.page}-${hit.chunk_index}`} className="rounded bg-gray-50 p-2">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 mb-1">
                  <span className="font-medium">第 {hit.page} 页</span>
                  {hasPageAnchors && <button type="button" className="text-indigo-600 hover:underline" onClick={() => {
                    const target = document.getElementById(textPageId(paperId, hit.page));
                    target?.scrollIntoView();
                    target?.focus({ preventScroll: true });
                  }}>定位到文本</button>}
                  {hasPdf && (openPdfPage ? (
                    <button type="button" className="text-indigo-600 hover:underline" onClick={() => openPdfPage(hit.page)}>打开 PDF 原页</button>
                  ) : (
                    <a href={api.paperPdfUrl(paperId, hit.page)} target="_blank" rel="noopener noreferrer" className="text-indigo-600 hover:underline">打开 PDF 原页</a>
                  ))}
                </div>
                <p className="whitespace-pre-wrap break-words line-clamp-3">{hit.text}</p>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
