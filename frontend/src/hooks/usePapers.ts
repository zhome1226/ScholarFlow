import { useCallback } from 'react';
import { useIsMutating, useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api, type PaperResponse, type StatsResponse } from '../lib/api';

export function useRefreshLibrary() {
  const queryClient = useQueryClient();
  return useCallback(() => Promise.all([
    queryClient.invalidateQueries({ queryKey: ['papers'] }),
    queryClient.invalidateQueries({ queryKey: ['stats'] }),
  ]), [queryClient]);
}

/**
 * 文献库数据 hook。
 * 使用 TanStack Query 缓存 papers 和 stats。
 */
export function usePapers(limit = 50, offset = 0, enabled = true) {
  const refresh = useRefreshLibrary();

  const papers = useQuery<PaperResponse>({
    queryKey: ['papers', limit, offset],
    queryFn: () => api.papers(limit, offset),
    enabled,
    staleTime: 30_000,
  });

  const stats = useQuery<StatsResponse>({
    queryKey: ['stats'],
    queryFn: () => api.stats(),
    enabled,
    staleTime: 30_000,
  });

  const deletePaper = useMutation({
    mutationFn: (paperId: number) => api.deletePaper(paperId),
    onSuccess: refresh,
  });

  return { papers, stats, deletePaper };
}

const LOCAL_PROCESS_KEY = ['process-local-pdf'];

export function useLocalPdfProcessing() {
  const queryClient = useQueryClient();
  const refreshLibrary = useRefreshLibrary();
  const busy = useIsMutating({ mutationKey: LOCAL_PROCESS_KEY }) > 0;
  const processPaper = useMutation({
    mutationKey: LOCAL_PROCESS_KEY,
    mutationFn: api.processPaper,
    onSettled: (_result, _error, paperId) => {
      // A failed index can leave successfully extracted pages available to read.
      void refreshLibrary();
      void queryClient.invalidateQueries({ queryKey: ['paper', paperId] });
      void queryClient.invalidateQueries({ queryKey: ['paper-text', paperId] });
      void queryClient.invalidateQueries({ queryKey: ['paper-text-search', paperId] });
    },
  });
  return { processPaper, busy };
}
