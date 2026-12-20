import { useRef, useState } from "react";
import { api } from "../lib/api";

interface ImportError {
  row: number;
  key?: string | null;
  error: string;
}

interface ImportResult {
  total_rows: number;
  created: string[];
  updated: string[];
  groups_created?: string[];
  assigned_devices?: number;
  reservations_upserted?: number;
  errors: ImportError[];
}

export default function ExcelImportModal({
  title,
  description,
  templatePath,
  templateFilename,
  uploadPath,
  onClose,
  onImported,
}: {
  title: string;
  description: string;
  templatePath: string;
  templateFilename: string;
  uploadPath: string;
  onClose: () => void;
  onImported: () => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ImportResult | null>(null);

  const downloadTemplate = async () => {
    setDownloading(true);
    setError(null);
    try {
      const res = await api.get(templatePath, { responseType: "blob" });
      const blobUrl = URL.createObjectURL(res.data);
      const a = document.createElement("a");
      a.href = blobUrl;
      a.download = templateFilename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(blobUrl);
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to download template.");
    } finally {
      setDownloading(false);
    }
  };

  const handleUpload = async () => {
    if (!file) return;
    setUploading(true);
    setError(null);
    setResult(null);
    try {
      const formData = new FormData();
      formData.append("file", file);
      const res = await api.post<ImportResult>(uploadPath, formData, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      setResult(res.data);
      onImported();
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Excel import failed.");
    } finally {
      setUploading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/60 p-4">
      <div className="w-full max-w-lg rounded-xl bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 shadow-xl p-5 space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-bold text-navy dark:text-white">{title}</h2>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">{description}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 text-lg leading-none"
          >
            ✕
          </button>
        </div>

        <div className="rounded-lg bg-slate-50 dark:bg-slate-800/60 border border-slate-200 dark:border-slate-700 p-3 flex items-center justify-between gap-3 flex-wrap">
          <div className="text-xs text-slate-600 dark:text-slate-300">
            <p className="font-semibold text-navy dark:text-white">Step 1: Download Reference Template</p>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              Includes formatted headers, sample rows, and an Instructions sheet.
            </p>
          </div>
          <button
            type="button"
            onClick={downloadTemplate}
            disabled={downloading}
            className="px-3 py-1.5 rounded-lg border border-brandblue/40 bg-blue-50 dark:bg-blue-950/40 text-brandblue text-xs font-bold hover:bg-blue-100 disabled:opacity-50"
          >
            {downloading ? "Downloading…" : "↓ Template (.xlsx)"}
          </button>
        </div>

        <div className="rounded-lg border border-dashed border-slate-300 dark:border-slate-600 p-4 text-center space-y-2">
          <p className="text-xs font-semibold text-slate-700 dark:text-slate-200">
            Step 2: Upload Completed Excel File (.xlsx)
          </p>
          <input
            ref={inputRef}
            type="file"
            accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            onChange={(e) => {
              setFile(e.target.files?.[0] || null);
              setResult(null);
              setError(null);
            }}
            className="hidden"
          />
          <button
            type="button"
            onClick={() => inputRef.current?.click()}
            className="px-3.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 text-xs font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800"
          >
            {file ? `Selected: ${file.name}` : "Choose .xlsx file"}
          </button>
        </div>

        {error && (
          <p className="text-xs text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-900/50 rounded-lg px-3 py-2">
            {error}
          </p>
        )}

        {result && (
          <div className="rounded-lg bg-emerald-50 dark:bg-emerald-950/30 border border-emerald-200 dark:border-emerald-900/50 p-3 text-xs space-y-2">
            <p className="font-bold text-emerald-800 dark:text-emerald-300">
              Import completed — {result.total_rows} row(s) processed
            </p>
            <div className="flex flex-wrap gap-3 text-[11px] text-emerald-900 dark:text-emerald-200">
              <span>Created: <strong>{result.created.length}</strong></span>
              <span>Updated: <strong>{result.updated.length}</strong></span>
              {result.groups_created && result.groups_created.length > 0 && (
                <span>Groups created: <strong>{result.groups_created.length}</strong></span>
              )}
              {typeof result.assigned_devices === "number" && (
                <span>Devices assigned: <strong>{result.assigned_devices}</strong></span>
              )}
              {typeof result.reservations_upserted === "number" && (
                <span>Reservations: <strong>{result.reservations_upserted}</strong></span>
              )}
              <span className={result.errors.length ? "text-red-600 dark:text-red-400" : ""}>
                Errors: <strong>{result.errors.length}</strong>
              </span>
            </div>
            {result.errors.length > 0 && (
              <div className="max-h-32 overflow-y-auto rounded bg-white dark:bg-slate-900 border border-red-200 dark:border-red-900/40 p-2 space-y-1 text-[11px] text-red-700 dark:text-red-300">
                {result.errors.map((e, idx) => (
                  <div key={idx}>
                    Row {e.row}{e.key ? ` (${e.key})` : ""}: {e.error}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 pt-2 border-t border-slate-100 dark:border-slate-800">
          <button
            type="button"
            onClick={onClose}
            className="px-3.5 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 text-xs font-semibold text-slate-700 dark:text-slate-200"
          >
            Close
          </button>
          <button
            type="button"
            onClick={handleUpload}
            disabled={!file || uploading}
            className="px-4 py-1.5 rounded-lg bg-brandblue text-white text-xs font-bold hover:opacity-90 disabled:opacity-50"
          >
            {uploading ? "Importing…" : "Upload & Import"}
          </button>
        </div>
      </div>
    </div>
  );
}
