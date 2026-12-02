// Shared by ReportsFeed and ReportDetail: turns the response of
// POST /api/reports/endnote-export into the text of the export toast (decision 0025).
// The backend runs the EndNote repo's importer, which skips papers already in the
// library, so the toast reports imported / already-in-library / failed counts.

export interface EndNoteExportResponse {
  status: 'success' | 'import_failed';
  batch_dir: string;
  total_exported: number;
  with_pdf_count: number;
  citation_only_count: number;
  imported: number;
  duplicates: number;
  failed: number;
  error: string | null;
}

export interface ExportToast {
  message: string;
  sub: string;
  batchDir: string;
  isError: boolean;
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;

export function buildExportToast(data: EndNoteExportResponse): ExportToast {
  if (data.status === 'import_failed') {
    return {
      message: 'EndNote import failed',
      sub: `${data.error ?? 'Unknown error'}. The files are still in the export folder.`,
      batchDir: data.batch_dir,
      isError: true,
    };
  }

  // e.g. "Imported 2 papers into EndNote 21, 1 already in library"
  const parts = [`Imported ${plural(data.imported, 'paper')} into EndNote 21`];
  if (data.duplicates > 0) parts.push(`${data.duplicates} already in library`);
  if (data.failed > 0) parts.push(`${data.failed} failed`);

  const sub =
    data.citation_only_count > 0
      ? `${data.with_pdf_count} with PDF, ${data.citation_only_count} citation-only. Details in export_summary.txt.`
      : 'Details in export_summary.txt.';

  return {
    message: parts.join(', '),
    sub,
    batchDir: data.batch_dir,
    // Only failures are flagged; skipping a paper already in the library is expected.
    isError: data.failed > 0,
  };
}
