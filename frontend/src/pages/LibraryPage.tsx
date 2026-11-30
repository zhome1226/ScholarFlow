import { Fragment, useState, useRef, useEffect, useCallback } from 'react';
import { useLocalPdfProcessing, usePapers } from '../hooks/usePapers';
import { api } from '../lib/api';
import { Database, FileText, CheckCircle2, Clock, RefreshCw, BookOpen, FolderOpen, Play, Loader2, AlertCircle, XCircle, Upload, Eye, Trash2, CheckSquare, Square } from 'lucide-react';
import { PageHeader } from '../components/PageHeader';
import { EmptyState } from '../components/EmptyState';
import { DoiLink } from '../components/DoiLink';
import type { Paper } from '../lib/api';
import type { Capabilities } from '../lib/api';
import { useReadPapers } from '../hooks/useReadPapers';

const STATUS_CONFIG: Record<string, { label: string; cls: string }> = {
  indexed:        { label: '已索引',   cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' },
  chunked:        { label: '已切块',   cls: 'bg-blue-50 text-blue-700 border-blue-200' },
  parsed:         { label: '已解析',   cls: 'bg-indigo-50 text-indigo-700 border-indigo-200' },
  pdf_downloaded: { label: '本地 PDF', cls: 'bg-amber-50 text-amber-700 border-amber-200' },
  metadata_only:  { label: '仅元数据', cls: 'bg-gray-50 text-gray-600 border-gray-200' },
};

const STEP_LABELS: Record<string, string> = {
  downloading_pdf:  '下载 PDF',
  parsing_pdf:      '解析 PDF',
  building_chunks:  '切块',
  building_index:   '构建索引',
  indexing:         '构建索引',
  done:             '完成',
  failed:           '失败',
};

const POLL_INTERVAL = 2000;       // 轮询间隔 2s
const MAX_POLL_ROUNDS = 60;       // 最大轮询次数（2 分钟）
const PAGE_SIZE = 50;
const hasLocalPdf = (paper: Paper) => paper.has_pdf ?? !!paper.local_pdf_path;
const isActiveStep = (step?: string | null) => !!step && step in STEP_LABELS && step !== 'done' && step !== 'failed';

interface LibraryPageProps {
  onSelectPaper: (paperId: number) => void;
  capabilities: Capabilities;
}

export function LibraryPage({ onSelectPaper, capabilities }: LibraryPageProps) {
  const [offset, setOffset] = useState(0);
  const { papers, stats, deletePaper } = usePapers(PAGE_SIZE, offset, capabilities.library);
  const { processPaper, busy: processBusy } = useLocalPdfProcessing();
  const { isRead, markRead } = useReadPapers();
  const [operationError, setOperationError] = useState('');
  const [processingIds, setProcessingIds] = useState<Set<number>>(new Set());
  const [expandedErrors, setExpandedErrors] = useState<Set<number>>(new Set());
  const [expandedSource, setExpandedSource] = useState<Set<number>>(new Set());
  const [uploadingId, setUploadingId] = useState<number | null>(null);
  const [standaloneUploading, setStandaloneUploading] = useState(false);
  const [selectedPaperIds, setSelectedPaperIds] = useState<Set<number>>(new Set());
  const [batchProcessing, setBatchProcessing] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const standaloneFileInputRef = useRef<HTMLInputElement>(null);
  const pollTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const pollCountRef = useRef<number>(0);
  const papersRef = useRef(papers);
  papersRef.current = papers;  // 始终保持最新引用

  const paperList = papers.data?.papers || [];
  const total = papers.data?.total ?? stats.data?.papers_total ?? paperList.length;
  const statData = stats.data;
  const isFetching = papers.isFetching || stats.isFetching;

  const indexedCount = statData?.paper_status?.find((s) => s.status === 'indexed')?.count || 0;
  const metadataOnlyCount = statData?.paper_status?.find((s) => s.status === 'metadata_only')?.count || 0;
  const batchEnabled = capabilities.process && capabilities.process_batch === true;
  const canProcessPaper = (paper: Paper) => capabilities.process && hasLocalPdf(paper) &&
    paper.fulltext_state !== 'needs_ocr' && paper.status !== 'indexed' &&
    !processingIds.has(paper.id) && !isActiveStep(paper.pipeline_step);
  const processablePapers = paperList.filter(canProcessPaper);

  useEffect(() => { setSelectedPaperIds(new Set()); }, [offset]);
  useEffect(() => {
    if (papers.data && !papers.isFetching && offset > 0 && offset >= total) {
      setOffset(total ? Math.floor((total - 1) / PAGE_SIZE) * PAGE_SIZE : 0);
    }
  }, [offset, total, papers.data, papers.isFetching]);

  // 全局单一轮询：检查 processingIds 中所有论文的状态
  const startPolling = useCallback(() => {
    if (pollTimerRef.current) return; // 已在轮询

    pollCountRef.current = 0;
    pollTimerRef.current = setInterval(async () => {
      pollCountRef.current += 1;
      await papersRef.current.refetch();

      // 检查是否所有 processingIds 的论文都已完成或失败
      const currentPapers = papersRef.current.data?.papers || [];
      setProcessingIds((prev) => {
        if (prev.size === 0) return prev;

        const stillProcessing = new Set<number>();
        for (const id of prev) {
          const p = currentPapers.find((pp) => pp.id === id);
          if (p && isActiveStep(p.pipeline_step)) {
            stillProcessing.add(id);
          }
        }

        // 全部完成或超时则停止轮询
        if (stillProcessing.size === 0 || pollCountRef.current >= MAX_POLL_ROUNDS) {
          if (pollTimerRef.current) {
            clearInterval(pollTimerRef.current);
            pollTimerRef.current = null;
          }
          return new Set<number>(); // 清空
        }
        return stillProcessing;
      });
    }, POLL_INTERVAL);
  }, []);  // 不再依赖 papers，通过 papersRef 读取最新值

  // 组件卸载时清理轮询
  useEffect(() => {
    return () => {
      if (pollTimerRef.current) {
        clearInterval(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, []);

  const handleProcess = async (paper: Paper) => {
    if (processBusy || !canProcessPaper(paper)) return;
    const paperId = paper.id;
    setOperationError('');
    setProcessingIds((prev) => new Set(prev).add(paperId));
    try {
      const result = await processPaper.mutateAsync(paperId);
      if (result.pipeline_error) setOperationError(result.pipeline_error);
    } catch (err) {
      setOperationError(err instanceof Error ? err.message : '本地全文处理未完成。');
    } finally {
      setProcessingIds((prev) => {
        const next = new Set(prev);
        next.delete(paperId);
        return next;
      });
    }
  };

  const toggleError = (paperId: number) => {
    setExpandedErrors((prev) => {
      const next = new Set(prev);
      if (next.has(paperId)) {
        next.delete(paperId);
      } else {
        next.add(paperId);
      }
      return next;
    });
  };

  const toggleSource = (paperId: number) => {
    setExpandedSource((prev) => {
      const next = new Set(prev);
      if (next.has(paperId)) {
        next.delete(paperId);
      } else {
        next.add(paperId);
      }
      return next;
    });
  };

  const handleDelete = async (paper: Paper) => {
    if (!capabilities.delete) { setOperationError('删除未启用，文献和PDF均已保留。'); return; }
    if (!confirm(`确定要删除文献「${paper.title.slice(0, 50)}${paper.title.length > 50 ? '...' : ''}」吗？\n\n此操作将同时删除本地 PDF 文件，不可恢复。`)) {
      return;
    }
    try {
      await deletePaper.mutateAsync(paper.id);
    } catch {
      // 错误由 react-query 处理
    }
  };

  const handleUploadClick = (paperId: number) => {
    if (!capabilities.upload_pdf) return;
    setUploadingId(paperId);
    fileInputRef.current?.click();
  };

  const handleFileSelected = async (e: React.ChangeEvent<HTMLInputElement>) => {
    if (!capabilities.upload_pdf) return;
    const file = e.target.files?.[0];
    if (!file || !uploadingId) return;

    try {
      await api.uploadPdf(uploadingId, file);
      setProcessingIds((prev) => new Set(prev).add(uploadingId));
      startPolling();
    } catch {
      // 错误由 refetch 后的状态显示
    } finally {
      setUploadingId(null);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };

  const handleStandaloneUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    if (!capabilities.upload_pdf) return;
    const file = e.target.files?.[0];
    if (!file) return;

    setStandaloneUploading(true);
    try {
      const result = await api.uploadStandalonePdf(file);
      setProcessingIds((prev) => new Set(prev).add(result.paper_id));
      startPolling();
    } catch {
      // 错误由 refetch 后的状态显示
    } finally {
      setStandaloneUploading(false);
      if (standaloneFileInputRef.current) standaloneFileInputRef.current.value = '';
    }
  };

  // ---- 多选功能 ----
  const toggleSelectPaper = (paperId: number) => {
    if (!batchEnabled || !processablePapers.some((p) => p.id === paperId)) return;
    setSelectedPaperIds((prev) => {
      const next = new Set(prev);
      if (next.has(paperId)) next.delete(paperId); else next.add(paperId);
      return next;
    });
  };

  const toggleSelectAllPapers = () => {
    if (!batchEnabled) return;
    if (processablePapers.length === 0) return;

    const allSelected = processablePapers.every((p) => selectedPaperIds.has(p.id));
    if (allSelected) {
      setSelectedPaperIds(new Set());
    } else {
      setSelectedPaperIds(new Set(processablePapers.map((p) => p.id)));
    }
  };

  const handleBatchProcess = async () => {
    if (!batchEnabled || processBusy) return;
    if (selectedPaperIds.size === 0) return;
    setBatchProcessing(true);

    try {
      // 过滤掉已索引或正在处理的
      const idsToProcess = [...selectedPaperIds].filter((id) => {
        return processablePapers.some((p) => p.id === id);
      });

      if (idsToProcess.length === 0) {
        setSelectedPaperIds(new Set());
        return;
      }

      const batchResult = await api.processPapersBatch(idsToProcess);

      // 将触发成功的加入 processingIds 并启动轮询
      const triggeredIds = batchResult.results
        .filter((r) => r.success)
        .map((r) => r.paper_id);
      if (triggeredIds.length > 0) {
        setProcessingIds((prev) => {
          const next = new Set(prev);
          triggeredIds.forEach((id) => next.add(id));
          return next;
        });
        startPolling();
      }

      setSelectedPaperIds(new Set());

      if (batchResult.not_found > 0 || batchResult.triggered < batchResult.total) {
        // 部分失败，静默处理；状态会在 refetch 后通过 UI 体现
      }
    } catch {
      // 错误由 refetch 后的状态显示
    } finally {
      setBatchProcessing(false);
    }
  };

  return (
    <div className="animate-fade-in min-w-0">
      <div className="[&>div]:flex-wrap [&>div]:gap-2">
      <PageHeader
        title="文献库"
        subtitle="已入库的文献列表与处理状态"
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {batchEnabled && selectedPaperIds.size > 0 && (
              <button
                onClick={handleBatchProcess}
                disabled={processBusy || batchProcessing}
                className="flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-700 disabled:opacity-40 text-white text-xs font-medium transition-colors"
              >
                {batchProcessing ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Play className="w-3.5 h-3.5" />
                )}
                {batchProcessing ? '处理中...' : `一键处理 (${selectedPaperIds.size})`}
              </button>
            )}
            <button
              onClick={() => standaloneFileInputRef.current?.click()}
              disabled={!capabilities.upload_pdf || standaloneUploading}
              title={!capabilities.upload_pdf ? 'PDF 上传未启用' : '上传 PDF'}
              className="flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-700 disabled:opacity-40 disabled:cursor-not-allowed text-white text-xs font-medium transition-colors"
            >
              {standaloneUploading ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Upload className="w-3.5 h-3.5" />}
              上传 PDF
            </button>
            <button
              onClick={() => { if (capabilities.library) { setOperationError(''); void papers.refetch(); void stats.refetch(); } }}
              disabled={!capabilities.library || isFetching}
              className="flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 rounded-lg border border-gray-300 bg-white hover:bg-gray-50 text-xs text-gray-600 transition-colors"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isFetching ? 'animate-spin' : ''}`} />
              刷新
            </button>
            {(['csv', 'ris', 'jsonl'] as const).map((format) => capabilities.export ? (
              <a key={format} href={api.exportUrl(format)} className="px-2 py-1.5 rounded-lg border border-gray-300 bg-white hover:bg-gray-50 text-xs text-gray-600" title="导出全部元数据文库，不含PDF">{format.toUpperCase()}</a>
            ) : <button key={format} disabled title="文库导出尚未启用" className="px-2 py-1.5 text-xs text-gray-300">{format.toUpperCase()}</button>)}
          </div>
        }
      />
      </div>

      <p className="text-[11px] text-gray-400 mb-4">入库不会自动下载或索引。有关联本地 PDF 的文献可单篇处理；已读标记仅保存在当前浏览器。</p>
      {(operationError || papers.isError || stats.isError) && <p role="alert" className="text-xs text-red-600 mb-4">{operationError || (papers.isError ? '文库读取失败，请刷新重试。' : '文库统计读取失败，请刷新重试。')}</p>}

      {/* 统计卡片 */}
      {statData && (
        <div className="grid grid-cols-1 min-[500px]:grid-cols-2 min-[900px]:grid-cols-4 gap-3 mb-6">
          <StatCard icon={Database} label="文献总数" value={statData.papers_total} color="indigo" />
          <StatCard icon={FileText} label="文本块" value={statData.chunks_total} color="blue" />
          <StatCard icon={CheckCircle2} label="已索引" value={indexedCount} color="emerald" />
          <StatCard icon={Clock} label="仅元数据" value={metadataOnlyCount} color="amber" />
        </div>
      )}

      {/* 文献表格 */}
      {papers.isLoading && capabilities.library ? <p className="text-sm text-gray-400 py-8">正在读取文库…</p> : paperList.length === 0 && !papers.isError ? (
        <EmptyState
          icon={BookOpen}
          title="文献库为空"
          hint="请先使用「文献检索」搜索并入库文献"
        />
      ) : (
        <div className="rounded-xl border border-gray-200 bg-white overflow-x-auto" role="region" aria-label="文献列表" tabIndex={0}>
          <table className="w-full min-w-[720px] text-sm table-fixed">
            <caption className="sr-only">已入库文献及处理状态</caption>
            <thead>
              <tr className="bg-gray-50 border-b border-gray-200">
                <th scope="col" className="text-center px-3 py-2.5 font-medium text-gray-500 text-xs w-10">
                  <button
                    onClick={toggleSelectAllPapers}
                    disabled={!batchEnabled || !processablePapers.length}
                    className="text-gray-400 hover:text-indigo-500 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                    title={batchEnabled ? '全选本页可处理文献' : '批量处理未启用，可单篇处理'}
                    aria-label="全选本页可处理文献"
                  >
                    {processablePapers.length > 0 && processablePapers.every((p) => selectedPaperIds.has(p.id)) ? (
                      <CheckSquare className="w-3.5 h-3.5 text-indigo-500" />
                    ) : (
                      <Square className="w-3.5 h-3.5" />
                    )}
                  </button>
                </th>
                <th scope="col" className="text-left px-4 py-2.5 font-medium text-gray-500 text-xs w-12">序号</th>
                <th scope="col" className="text-left px-4 py-2.5 font-medium text-gray-500 text-xs">标题</th>
                <th scope="col" className="text-left px-4 py-2.5 font-medium text-gray-500 text-xs w-16">年份</th>
                <th scope="col" className="text-left px-4 py-2.5 font-medium text-gray-500 text-xs w-24">状态</th>
                <th scope="col" className="text-left px-4 py-2.5 font-medium text-gray-500 text-xs w-20">本地文件</th>
                <th scope="col" className="text-right px-4 py-2.5 font-medium text-gray-500 text-xs w-16">评分</th>
                <th scope="col" className="text-center px-4 py-2.5 font-medium text-gray-500 text-xs w-36">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {paperList.map((paper, idx) => {
                const statusInfo = STATUS_CONFIG[paper.status] || STATUS_CONFIG.metadata_only;
                const hasPdf = hasLocalPdf(paper);
                const isIndexed = paper.status === 'indexed';
                const isProcessing = processingIds.has(paper.id) || isActiveStep(paper.pipeline_step);
                const needsOcr = paper.fulltext_state === 'needs_ocr';
                const hasError = !!paper.pipeline_error;
                const stepLabel = paper.pipeline_step ? STEP_LABELS[paper.pipeline_step] || paper.pipeline_step : null;
                const isErrorExpanded = expandedErrors.has(paper.id);
                return (
                  <Fragment key={paper.id}>
                    <tr className={`hover:bg-gray-50 transition-colors group ${isRead(paper) ? 'opacity-65' : ''}`}>
                      <td className="text-center px-3 py-2.5">
                        {!isIndexed && !isProcessing && (
                          <button
                            onClick={() => toggleSelectPaper(paper.id)}
                            disabled={!batchEnabled || !canProcessPaper(paper)}
                            className="text-gray-400 hover:text-indigo-500 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                            title={!batchEnabled ? '批量处理未启用' : selectedPaperIds.has(paper.id) ? '取消选择' : '选择'}
                          >
                            {selectedPaperIds.has(paper.id) ? (
                              <CheckSquare className="w-3.5 h-3.5 text-indigo-500" />
                            ) : (
                              <Square className="w-3.5 h-3.5" />
                            )}
                          </button>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-gray-400 text-xs tabular-nums">
                        {offset + idx + 1}
                      </td>
                      <td className="px-4 py-2.5 max-w-md">
                        <button
                          onClick={() => { markRead(paper); onSelectPaper(paper.id); }}
                          className="text-left w-full cursor-pointer"
                        >
                          <div className={`truncate text-xs group-hover:text-indigo-600 leading-relaxed transition-colors ${isRead(paper) ? 'text-gray-500' : 'text-gray-800'}`} title={paper.title}>
                            {paper.title}{isRead(paper) ? ' · 已读' : ''}
                          </div>
                          {paper.journal && (
                            <div className="text-[10px] text-gray-400 italic mt-0.5 truncate">
                              {paper.journal}
                            </div>
                          )}
                        </button>
                        {paper.doi && <div className="mt-0.5 text-[10px]" title={paper.doi}><DoiLink doi={paper.doi} onOpen={() => markRead(paper)} /></div>}
                      </td>
                      <td className="px-4 py-2.5 text-gray-500 text-xs tabular-nums">
                        {paper.year || '—'}
                      </td>
                      <td className="px-4 py-2.5">
                        <div className="flex flex-col gap-1">
                          <span className={`text-[10px] px-2 py-0.5 rounded-full font-medium border ${statusInfo.cls}`}>
                            {statusInfo.label}
                          </span>
                          {isProcessing && stepLabel && (
                            <span className="text-[10px] text-indigo-500 flex items-center gap-0.5">
                              <Loader2 className="w-2.5 h-2.5 animate-spin" />
                              {stepLabel}
                            </span>
                          )}
                          {(hasError || needsOcr) && !isProcessing && (
                            <span className="text-[10px] text-red-500 flex items-center gap-0.5">
                              <AlertCircle className="w-2.5 h-2.5" />
                              {needsOcr ? '待 OCR' : '处理失败'}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="px-4 py-2.5">
                        {hasPdf ? (
                          <span className="flex items-center gap-1 text-[10px] text-gray-500">
                            <FolderOpen className="w-3 h-3 text-emerald-500 shrink-0" />
                            <span className="truncate max-w-[80px]" title={paper.local_pdf_path || '已关联 PDF'}>
                              {paper.local_pdf_path?.split(/[\\/]/).pop() || 'PDF'}
                            </span>
                          </span>
                        ) : (
                          <span className="text-[10px] text-gray-300">—</span>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-right text-xs text-gray-500 tabular-nums">
                        {paper.score_available === true && Number.isFinite(paper.domain_score) ? paper.domain_score.toFixed(2) : '未评分'}
                      </td>
                      <td className="px-4 py-2.5 text-center">
                        {isProcessing ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin text-indigo-500 mx-auto" />
                        ) : isIndexed ? (
                          <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 mx-auto" />
                        ) : (
                          <div className="flex items-center justify-center gap-1">
                            {!hasPdf && (
                              <button
                                onClick={() => handleUploadClick(paper.id)}
                                disabled={!capabilities.upload_pdf}
                                className="p-1 rounded-md text-gray-400 hover:text-blue-600 hover:bg-blue-50 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                                title={capabilities.upload_pdf ? '手动上传 PDF 文件' : 'PDF上传尚未接入'}
                              >
                                <Upload className="w-3.5 h-3.5" />
                              </button>
                            )}
                            {canProcessPaper(paper) && <button
                              onClick={() => void handleProcess(paper)}
                              disabled={processBusy}
                              className="inline-flex items-center gap-1 px-2 py-1 rounded-md bg-indigo-50 hover:bg-indigo-100 text-indigo-600 text-[10px] font-medium transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                              title="只处理已关联的本地 PDF，不会联网或调用模型"
                            >
                              <Play className="w-3 h-3" />
                              {hasError ? '重试' : '处理全文'}
                            </button>}
                            {hasError && (
                              <button
                                onClick={() => toggleError(paper.id)}
                                className="p-1 rounded-md text-red-400 hover:text-red-600 hover:bg-red-50 transition-colors"
                                title="查看错误详情"
                              >
                                <AlertCircle className="w-3 h-3" />
                              </button>
                            )}
                          </div>
                        )}
                        <div className="flex items-center justify-center gap-0.5 mt-1">
                          <button
                            onClick={() => toggleSource(paper.id)}
                            className="p-1 rounded-md text-gray-400 hover:text-gray-600 hover:bg-gray-100 transition-colors"
                            title="查看源数据"
                          >
                            <Eye className="w-3 h-3" />
                          </button>
                          <button
                            onClick={() => handleDelete(paper)}
                            disabled={!capabilities.delete}
                            className="p-1 rounded-md text-gray-400 hover:text-red-600 hover:bg-red-50 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                            title={capabilities.delete ? '删除文献' : '删除未启用，保留全部文献和PDF'}
                          >
                            <Trash2 className="w-3 h-3" />
                          </button>
                        </div>
                      </td>
                    </tr>
                    {hasError && isErrorExpanded && (
                      <tr className="bg-red-50/50">
                        <td colSpan={8} className="px-4 py-3">
                          <div className="flex items-start gap-2">
                            <XCircle className="w-4 h-4 text-red-500 shrink-0 mt-0.5" />
                            <div className="flex-1 min-w-0">
                              <div className="text-[11px] font-medium text-red-700 mb-0.5">
                                {needsOcr ? '待 OCR' : `处理未完成${stepLabel ? `（${stepLabel}）` : ''}`}
                              </div>
                              <div className="text-[11px] text-red-600 break-all">
                                {paper.pipeline_error}
                              </div>
                            </div>
                            <button
                              onClick={() => toggleError(paper.id)}
                              className="text-[10px] text-gray-400 hover:text-gray-600 shrink-0"
                            >
                              收起
                            </button>
                          </div>
                        </td>
                      </tr>
                    )}
                    {expandedSource.has(paper.id) && (
                      <tr className="bg-gray-50/70">
                        <td colSpan={8} className="px-4 py-3">
                          <SourceDataView paper={paper} onClose={() => toggleSource(paper.id)} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* 总数 */}
      {total > 0 && (
        <div className="text-xs text-gray-400 mt-3 flex flex-wrap items-center justify-end gap-3">
          <span>共 {total} 条；本页 {paperList.length ? `${offset + 1}–${Math.min(offset + paperList.length, total)} 条` : '暂无数据'}</span>
          <button onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))} disabled={offset === 0 || isFetching} className="px-2 py-1 rounded border border-gray-200 disabled:opacity-40">上一页</button>
          <span>{Math.floor(offset / PAGE_SIZE) + 1} / {Math.ceil(total / PAGE_SIZE)}</span>
          <button onClick={() => setOffset(offset + PAGE_SIZE)} disabled={offset + PAGE_SIZE >= total || isFetching} className="px-2 py-1 rounded border border-gray-200 disabled:opacity-40">下一页</button>
        </div>
      )}

      {/* 隐藏的文件选择器 */}
      <input
        ref={fileInputRef}
        type="file"
        accept=".pdf"
        disabled={!capabilities.upload_pdf}
        className="hidden"
        onChange={handleFileSelected}
      />
      <input
        ref={standaloneFileInputRef}
        type="file"
        accept=".pdf"
        disabled={!capabilities.upload_pdf}
        className="hidden"
        onChange={handleStandaloneUpload}
      />
    </div>
  );
}

function SourceDataView({ paper, onClose }: { paper: Paper; onClose: () => void }) {
  const authors = (() => {
    try {
      if (paper.authors_json) {
        const parsed = JSON.parse(paper.authors_json);
        if (Array.isArray(parsed)) return parsed.join(', ');
      }
    } catch { /* ignore */ }
    return null;
  })();

  const fields: [string, string | number | null | undefined][] = [
    ['数据库 ID', paper.id],
    ['DOI', paper.doi],
    ['PMID', paper.pmid],
    ['PMCID', paper.pmcid],
    ['作者', authors],
    ['期刊', paper.journal],
    ['年份', paper.year],
    ['来源', paper.source],
    ['URL', paper.url],
    ['PDF URL', paper.pdf_url],
    ['许可证', paper.license],
    ['开放获取', paper.is_open_access === 1 ? '是' : '否'],
    ['领域评分', paper.domain_score?.toFixed(4)],
    ['本地 PDF', paper.local_pdf_path],
    ['本地文本', paper.local_text_path],
    ['流水线步骤', paper.pipeline_step],
    ['创建时间', paper.created_at],
    ['更新时间', paper.updated_at],
  ];

  const visibleFields = fields.filter(([, value]) => value !== null && value !== undefined && value !== '');

  return (
    <div>
      <div className="flex items-center justify-between mb-2">
        <span className="text-xs font-medium text-gray-600">源数据</span>
        <button
          onClick={onClose}
          className="text-[10px] text-gray-400 hover:text-gray-600"
        >
          收起
        </button>
      </div>
      <div className="grid grid-cols-2 md:grid-cols-3 gap-x-4 gap-y-1.5">
        {visibleFields.map(([label, value]) => (
          <div key={label} className="flex items-baseline gap-1.5">
            <span className="text-[10px] text-gray-400 shrink-0">{label}:</span>
            {label === 'DOI' ? <span className="min-w-0 text-[11px]"><DoiLink doi={paper.doi} /></span> : (
              <span className="text-[11px] text-gray-700 break-all" title={String(value)}>
                {String(value).length > 80 ? String(value).slice(0, 80) + '...' : String(value)}
              </span>
            )}
          </div>
        ))}
      </div>
      {paper.abstract && (
        <div className="mt-2 pt-2 border-t border-gray-200">
          <span className="text-[10px] text-gray-400">摘要:</span>
          <p className="text-[11px] text-gray-600 mt-0.5 leading-relaxed line-clamp-4">
            {paper.abstract}
          </p>
        </div>
      )}
    </div>
  );
}

function StatCard({
  icon: Icon,
  label,
  value,
  color,
}: {
  icon: typeof Database;
  label: string;
  value: number;
  color: 'indigo' | 'blue' | 'emerald' | 'amber';
}) {
  const colors = {
    indigo:  'bg-indigo-50 text-indigo-600',
    blue:    'bg-blue-50 text-blue-600',
    emerald: 'bg-emerald-50 text-emerald-600',
    amber:   'bg-amber-50 text-amber-600',
  };

  return (
    <div className="flex items-center gap-2 p-2 sm:gap-3 sm:p-3.5 rounded-xl border border-gray-200 bg-white">
      <div className={`w-6 h-6 sm:w-9 sm:h-9 shrink-0 rounded-lg flex items-center justify-center ${colors[color]}`}>
        <Icon className="w-4.5 h-4.5" strokeWidth={2} />
      </div>
      <div>
        <div className="text-lg font-semibold text-gray-900 leading-tight tabular-nums">
          {value || 0}
        </div>
        <div className="text-[11px] text-gray-400 leading-tight">{label}</div>
      </div>
    </div>
  );
}
