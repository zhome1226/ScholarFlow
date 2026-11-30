/**
 * api.ts — 类型化 API 调用层
 */

// ============================================================
// 类型定义
// ============================================================

export interface PaperProvenance {
  origins?: Array<{ source: string; native_id: string; query_id: string; [key: string]: unknown }>;
  conflicts?: string[];
  run_id?: string;
  source_run?: string;
  tags?: string[];
  decision?: 'include' | 'exclude' | 'defer';
  reason_code?: string;
  rationale?: string;
  evidence_quote?: string;
  basis?: string;
  screening?: {
    decision: 'include' | 'exclude' | 'defer';
    reason_code?: string;
    rationale?: string;
    evidence_quote?: string;
    basis?: string;
  };
}

export interface LocalFulltext {
  has_pdf?: boolean;
  has_text?: boolean;
  fulltext_state?: string | null;
  pipeline_step?: string | null;
  pipeline_error?: string | null;
  chunks_count?: number;
}

export interface Paper extends PaperProvenance, LocalFulltext {
  id: number;
  title: string;
  doi: string | null;
  pmid: string | null;
  pmcid: string | null;
  year: number | null;
  status: string;
  domain_score: number;
  score_available?: boolean;
  journal: string | null;
  authors_json: string | null;
  abstract?: string | null;
  source?: string | null;
  url?: string | null;
  pdf_url?: string | null;
  license?: string | null;
  is_open_access?: number;
  local_pdf_path?: string | null;
  local_text_path?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface PaperResponse {
  papers: Paper[];
  total?: number;
}

export interface Stat {
  status: string;
  count: number;
}

export interface StatsResponse {
  papers_total: number;
  chunks_total: number;
  paper_status: Stat[];
}

export interface Source {
  source_id: number;
  score: number;
  paper_title: string;
  year: number | null;
  journal: string | null;
  doi: string | null;
  section_title: string | null;
}

// 新版检索结果（search_only 模式）
export interface SearchHit extends PaperProvenance {
  title: string;
  abstract: string | null;
  authors: string[] | null;
  author_affiliations: Array<{ name: string }> | null;
  year: number | null;
  journal: string | null;
  doi: string | null;
  pmid: string | null;
  pmcid: string | null;
  source: string;
  url: string | null;
  pdf_url: string | null;
  license: string | null;
  is_open_access: number;
  citation_count: number | null;
  domain_score: number;
  score_available?: boolean;
  in_library: boolean;
  paper_id: number | null;
  library_status: string | null;
  tags: string[];
}

export interface SearchResult {
  run_id?: string;
  notes?: string[];
  coverage?: Array<{
    source: string;
    total_hits: number | null;
    fetched: number;
    returned: number;
    truncated: boolean;
    status: string;
  }>;
  query: string;
  sources: string[];
  retrieved_count: number;
  deduplicated_count: number;
  keywords: string[] | null;
  domain: string | null;
  sort_by?: string;
  sort_order?: string;
  results: SearchHit[];
  errors: string[];
}

export interface AskResult {
  answer: string;
  sources: Source[];
  model?: string;
}

export interface ReviewResult {
  topic: string;
  review: string;
  sources: Source[];
  evidence_count: number;
  model: string;
}

export interface HealthInfo {
  status: string;
  version: string;
  llm: { provider: string; model: string; status: string };
  embedding: { provider: string; model: string; status?: string };
}

export interface Capabilities {
  search: boolean;
  library: boolean;
  import: boolean;
  export: boolean;
  translate: boolean;
  process: boolean;
  process_batch?: boolean;
  pdf: boolean;
  pdf_page_preview?: boolean;
  text_search?: boolean;
  agent: boolean;
  ask: boolean;
  review: boolean;
  delete: boolean;
  upload_pdf: boolean;
  sources: string[];
  notes?: string[] | string;
}

export const DISABLED_CAPABILITIES: Capabilities = {
  search: false, library: false, import: false, export: false,
  translate: false, process: false, pdf: false, agent: false,
  ask: false, review: false, delete: false, upload_pdf: false, sources: [],
};

export interface ImportResult {
  paper_id: number;
  title: string;
  doi: string | null;
  status: string;
  message: string;
}

export interface ProcessResult extends LocalFulltext {
  paper_id: number;
  title: string;
  status: string;
  message: string;
}

export interface AgentChatResult {
  answer: string;
  tool_calls: Array<{
    tool: string;
    input: string;
    output: string;
  }>;
  session_id: string;
  model: string;
}

export interface AgentSession {
  session_id: string;
  title: string;
  created_at: number;
  message_count: number;
}

export interface AgentSessionDetail {
  session_id: string;
  messages: Array<{
    role: string;
    content: string;
    tool_calls?: AgentChatResult['tool_calls'];
  }>;
}

export interface PaperDetail extends PaperProvenance, LocalFulltext {
  id: number;
  title: string;
  abstract: string | null;
  doi: string | null;
  year: number | null;
  journal: string | null;
  status: string;
  domain_score: number;
  score_available?: boolean;
  local_pdf_path: string | null;
  local_text_path: string | null;
  authors_json: string | null;
}

export interface PaperText {
  paper_id: number;
  paper_title: string;
  total_chunks: number;
  full_text: string;
  pages?: Array<{ page: number; text: string }>;
}

export interface PaperTextHit {
  page: number;
  chunk_index: number;
  text: string;
}

// ============================================================
// 请求封装
// ============================================================

async function post<T>(url: string, body: Record<string, unknown>): Promise<T> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || `请求失败 (${res.status})`);
  return data as T;
}

async function get<T>(url: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(url, { signal });
  if (!res.ok) {
    const data = await res.json().catch(() => null);
    throw new Error(typeof data?.detail === 'string' ? data.detail : `请求失败 (${res.status})`);
  }
  return (await res.json()) as T;
}

async function del<T>(url: string): Promise<T> {
  const res = await fetch(url, { method: 'DELETE' });
  if (!res.ok) throw new Error(`请求失败 (${res.status})`);
  return (await res.json()) as T;
}

// ============================================================
// API 函数
// ============================================================

export const api = {
  health: () => get<HealthInfo>('/health'),
  capabilities: () => get<Capabilities>('/capabilities'),
  stats: () => get<StatsResponse>('/stats'),
  papers: (limit = 50, offset = 0) => get<PaperResponse>(`/papers?limit=${limit}&offset=${offset}`),
  exportUrl: (format: 'csv' | 'ris' | 'jsonl') => `/papers/export/${format}`,

  // 新版检索：支持 natural_query
  search: (params: {
    query?: string;
    natural_query?: string;
    sources: string[];
    max_results: number;
    sort_by?: string;
    sort_order?: string;
    author?: string;
    journal?: string;
    preprint_sources?: string[];
    language?: string;
    max_total?: number;
  }) => post<SearchResult>('/search', params),

  // 流式检索：通过 SSE 推送进度
  searchStream: async (
    params: {
      query?: string;
      natural_query?: string;
      sources: string[];
      max_results: number;
      sort_by?: string;
      sort_order?: string;
      author?: string;
      journal?: string;
      preprint_sources?: string[];
      language?: string;
      max_total?: number;
    },
    onProgress: (current: number, total: number, source: string, sourceCount: number) => void,
  ): Promise<SearchResult> => {
    const res = await fetch('/search/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params),
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error((errData as { detail?: string }).detail || `请求失败 (${res.status})`);
    }

    const reader = res.body!.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        if (line.startsWith('data: ')) {
          let data;
          try { data = JSON.parse(line.slice(6)); } catch { continue; }
          if (data.type === 'progress') {
            onProgress(data.current, data.total, data.source, data.source_count ?? 0);
          } else if (data.type === 'result') {
            return data as SearchResult;
          } else if (data.type === 'error') {
            throw new Error(data.detail || data.message || '检索失败');
          }
        }
      }
    }
    throw new Error('SSE stream ended without result');
  },

  // 单篇论文入库
  importPaper: (paper: {
    title: string;
    abstract?: string | null;
    authors?: string[] | null;
    author_affiliations?: Array<{ name: string }> | null;
    year?: number | null;
    journal?: string | null;
    doi?: string | null;
    pmid?: string | null;
    pmcid?: string | null;
    source?: string;
    url?: string | null;
    pdf_url?: string | null;
    license?: string | null;
    is_open_access?: number;
    domain_score?: number;
  } & PaperProvenance) => post<ImportResult>('/papers/import', { ...paper }),

  // 显式处理已关联的本地 PDF
  processPaper: (paperId: number) =>
    post<ProcessResult>(`/papers/${paperId}/process`, {}),

  // 批量入库（metadata）
  importPapersBatch: (papers: Array<{
    title: string;
    abstract?: string | null;
    authors?: string[] | null;
    author_affiliations?: Array<{ name: string }> | null;
    year?: number | null;
    journal?: string | null;
    doi?: string | null;
    pmid?: string | null;
    pmcid?: string | null;
    source?: string;
    url?: string | null;
    pdf_url?: string | null;
    license?: string | null;
    is_open_access?: number;
    domain_score?: number;
  } & PaperProvenance>) => post<{
    total: number;
    success_count: number;
    failed_count: number;
    results: Array<{ success: boolean; paper_id?: number; title?: string; status?: string; error?: string }>;
  }>('/papers/import-batch', { papers }),

  // 批量处理
  processPapersBatch: (paperIds: number[]) => post<{
    total: number;
    triggered: number;
    not_found: number;
    results: Array<{ paper_id: number; success: boolean; title?: string; error?: string }>;
  }>('/papers/process-batch', { paper_ids: paperIds }),

  // 删除文献
  deletePaper: (paperId: number) =>
    del<{ deleted: boolean; paper_id: number; title: string }>(`/papers/${paperId}`),

  // 论文详情
  getPaper: (paperId: number, signal?: AbortSignal) => get<PaperDetail>(`/papers/${paperId}`, signal),

  // 论文全文
  getPaperText: (paperId: number, signal?: AbortSignal) => get<PaperText>(`/papers/${paperId}/text`, signal),
  searchPaperText: (paperId: number, query: string, signal?: AbortSignal) =>
    get<{ paper_id: number; query: string; hits: PaperTextHit[] }>(`/papers/${paperId}/text/search?${new URLSearchParams({ q: query })}`, signal),
  paperPdfUrl: (paperId: number, page?: number) => `/papers/${paperId}/pdf${page ? `#page=${page}` : ''}`,
  paperPdfDownloadUrl: (paperId: number) => `/papers/${paperId}/pdf/download`,
  getPaperPdfPreview: (paperId: number, signal?: AbortSignal) =>
    get<{ page_count: number }>(`/papers/${paperId}/pdf/preview`, signal),
  paperPdfPreviewPageUrl: (paperId: number, page: number) => `/papers/${paperId}/pdf/preview/${page}`,

  // RAG 问答
  ask: (question: string, top_k = 5) =>
    post<AskResult>('/ask', { question, top_k }),

  // 文献综述
  review: (topic: string, top_k = 15) =>
    post<ReviewResult>('/review', { topic, top_k }),

  // Agent 对话
  agentChat: (message: string, sessionId?: string) =>
    post<AgentChatResult>('/agent/chat', { message, session_id: sessionId }),

  // Agent 会话管理
  agentListSessions: () => get<{ sessions: AgentSession[] }>('/agent/sessions'),
  agentGetSession: (sessionId: string) => get<AgentSessionDetail>(`/agent/sessions/${sessionId}`),
  agentDeleteSession: (sessionId: string) => del<{ deleted: boolean }>(`/agent/sessions/${sessionId}`),

  // 翻译
  translate: (text: string) => post<{ translated: string; original: string; note?: string }>('/translate', { text }),

  // 管理工具 — 清除缓存
  clearSessions: () => post<{ cleared: boolean; message: string }>('/admin/clear-sessions', {}),
  clearAll: () => post<{ cleared: boolean; papers: number; message: string; errors?: string[] | null }>('/admin/clear-all', {}),

  // 手动上传 PDF
  uploadPdf: async (paperId: number, file: File): Promise<{ paper_id: number; message: string }> => {
    const formData = new FormData();
    formData.append('file', file);
    const res = await fetch(`/papers/${paperId}/upload-pdf`, {
      method: 'POST',
      body: formData,
    });
    if (!res.ok) throw new Error(`上传失败 (${res.status})`);
    return (await res.json()) as { paper_id: number; message: string };
  },

  // 独立上传 PDF 入库（不需要预先入库）
  uploadStandalonePdf: async (file: File): Promise<{ paper_id: number; title: string; message: string }> => {
    const formData = new FormData();
    formData.append('file', file);
    const res = await fetch('/papers/upload-pdf', {
      method: 'POST',
      body: formData,
    });
    if (!res.ok) throw new Error(`上传失败 (${res.status})`);
    return (await res.json()) as { paper_id: number; title: string; message: string };
  },
};
