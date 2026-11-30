import { useCallback, useEffect, useState } from 'react';
import { normalizeDoi } from '../components/DoiLink';

const STORAGE_KEY = 'scholarflow_read_papers_v1';
const READ_EVENT = 'scholarflow:paper-read';
interface ReadablePaper {
  title: string;
  doi?: string | null;
  pmid?: string | null;
  pmcid?: string | null;
}

function paperKey(paper: ReadablePaper): string {
  const doi = normalizeDoi(paper.doi).toLowerCase();
  if (doi) return `doi:${doi}`;
  if (paper.pmid) return `pmid:${paper.pmid}`;
  if (paper.pmcid) return `pmcid:${paper.pmcid.toUpperCase()}`;
  return `title:${paper.title.trim().toLowerCase().replace(/\s+/g, ' ')}`;
}

function readStored(): Set<string> {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]');
    return new Set(Array.isArray(value) ? value.filter((key): key is string => typeof key === 'string') : []);
  } catch { return new Set(); }
}

/** Browser-local reading marks only; never changes import/fulltext/index status. */
export function useReadPapers() {
  const [readKeys, setReadKeys] = useState(readStored);
  useEffect(() => {
    const onRead = (event: Event) => {
      const key = (event as CustomEvent<string>).detail;
      if (typeof key === 'string') setReadKeys((previous) => new Set([...previous, key]));
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === STORAGE_KEY) setReadKeys(readStored());
    };
    window.addEventListener(READ_EVENT, onRead);
    window.addEventListener('storage', onStorage);
    return () => {
      window.removeEventListener(READ_EVENT, onRead);
      window.removeEventListener('storage', onStorage);
    };
  }, []);
  const markRead = useCallback((paper: ReadablePaper) => {
    const key = paperKey(paper);
    const next = new Set([...readStored(), ...readKeys, key]);
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify([...next])); } catch { /* keep this tab's mark */ }
    setReadKeys(next);
    window.dispatchEvent(new CustomEvent(READ_EVENT, { detail: key }));
  }, [readKeys]);
  return { isRead: (paper: ReadablePaper) => readKeys.has(paperKey(paper)), markRead };
}
