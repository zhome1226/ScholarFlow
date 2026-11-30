import { ExternalLink } from 'lucide-react';

export function normalizeDoi(value?: string | null): string {
  const doi = value?.trim().replace(/^(?:doi:\s*|https?:\/\/(?:dx\.)?doi\.org\/)/i, '').trim() ?? '';
  try { return decodeURIComponent(doi); } catch { return doi; }
}

export function DoiLink({ doi, label, className, onOpen }: {
  doi?: string | null;
  label?: string;
  className?: string;
  onOpen?: () => void;
}) {
  const value = normalizeDoi(doi);
  if (!/^10\.\d{4,9}\/\S+$/.test(value)) return value && !label ? <span>{value}</span> : null;
  const path = encodeURIComponent(value).replace(/%2F/g, '/');
  return (
    <a href={`https://doi.org/${path}`} target="_blank" rel="noopener noreferrer" onClick={onOpen}
      className={className ?? 'inline-flex max-w-full items-center gap-1 break-all text-indigo-700 underline underline-offset-2 hover:text-indigo-900'}>
      <ExternalLink aria-hidden="true" className="h-3 w-3 shrink-0" />
      <span>{label ?? value}</span>
    </a>
  );
}
