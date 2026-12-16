"use client";
import { useState, useRef } from "react";
import { Upload, X, FileText, CheckCircle, AlertTriangle, Eye } from "lucide-react";
import { LoadingSpinner } from "./LoadingSpinner";
import { uploadCsv, previewCsv } from "@/lib/api";
import type { UploadResponse } from "@/lib/types";

interface Props {
  onClose: () => void;
  onUpload: (result: UploadResponse) => void;
}

export function FileUploadModal({ onClose, onUpload }: Props) {
  const [file, setFile] = useState<File | null>(null);
  const [locale, setLocale] = useState<"auto" | "US" | "EU">("auto");
  const [typeOverrides, setTypeOverrides] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<{
    schema: Record<string, string>;
    row_count: number;
    warnings: string[];
    preview_rows: Record<string, unknown>[];
  } | null>(null);
  const [loading, setLoading] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const runPreview = async (targetFile: File, targetLocale: string, overrides?: Record<string, string>) => {
    setPreviewLoading(true);
    try {
      const p = await previewCsv(targetFile, targetLocale, overrides);
      setPreview(p);
    } catch {
      setPreview(null);
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleFile = (f: File) => {
    if (!f.name.toLowerCase().endsWith(".csv")) {
      setError("Only .csv files are supported.");
      return;
    }
    setFile(f);
    setTypeOverrides({});
    setError(null);
    runPreview(f, locale);
  };

  const handleLocaleChange = (nextLocale: "auto" | "US" | "EU") => {
    setLocale(nextLocale);
    if (file) runPreview(file, nextLocale, typeOverrides);
  };

  const handleTypeOverride = (col: string, colType: string) => {
    const next = { ...typeOverrides, [col]: colType };
    setTypeOverrides(next);
    if (file) runPreview(file, locale, next);
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDragging(false);
    const f = e.dataTransfer.files[0];
    if (f) handleFile(f);
  };

  const handleSubmit = async () => {
    if (!file) return;
    setLoading(true);
    setError(null);
    try {
      const result = await uploadCsv(file, locale, Object.keys(typeOverrides).length ? typeOverrides : undefined);
      onUpload(result);
      onClose();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : "Upload failed. Please try again.");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-sm p-4">
      <div className="bg-slate-900 border border-slate-700 rounded-2xl p-6 w-full max-w-lg shadow-2xl max-h-[90vh] overflow-y-auto">
        <div className="flex items-center justify-between mb-5">
          <h2 className="text-white font-semibold text-lg">Upload Your Dataset</h2>
          <button
            onClick={onClose}
            className="text-slate-400 hover:text-white transition-colors"
          >
            <X size={20} />
          </button>
        </div>

        <div
          className={`border-2 border-dashed rounded-xl p-6 text-center cursor-pointer transition-colors ${
            dragging
              ? "border-indigo-500 bg-indigo-950/30"
              : "border-slate-600 hover:border-indigo-500 hover:bg-slate-800/50"
          }`}
          onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
          onDragLeave={() => setDragging(false)}
          onDrop={handleDrop}
          onClick={() => inputRef.current?.click()}
        >
          <input
            ref={inputRef}
            type="file"
            accept=".csv"
            className="hidden"
            onChange={(e) => { const f = e.target.files?.[0]; if (f) handleFile(f); }}
          />
          {file ? (
            <div className="flex items-center justify-center gap-2 text-indigo-400">
              <CheckCircle size={20} />
              <span className="font-medium">{file.name}</span>
              <span className="text-slate-500 text-xs">
                ({(file.size / 1024).toFixed(0)} KB)
              </span>
            </div>
          ) : (
            <>
              <Upload className="mx-auto mb-3 text-slate-500" size={32} />
              <p className="text-slate-300 font-medium text-sm">
                Drag & drop a CSV file here
              </p>
              <p className="text-slate-500 text-xs mt-1">or click to browse</p>
            </>
          )}
        </div>

        {/* Locale selector for currency & date interpretation */}
        <div className="mt-4 flex items-center justify-between gap-3">
          <label className="text-xs font-medium text-slate-300">Date & Number Locale</label>
          <select
            value={locale}
            onChange={(e) => handleLocaleChange(e.target.value as "auto" | "US" | "EU")}
            className="bg-slate-800 border border-slate-700 text-slate-200 text-xs rounded-lg px-2.5 py-1.5 outline-none focus:border-indigo-500"
          >
            <option value="auto">Auto-detect</option>
            <option value="US">US (MM/DD/YYYY & $1,234.56)</option>
            <option value="EU">EU / International (DD/MM/YYYY & 1.234,56)</option>
          </select>
        </div>

        {/* Column type preview & ambiguity/invalid entry warnings */}
        {previewLoading && (
          <div className="mt-4 flex items-center gap-2 text-xs text-slate-400">
            <LoadingSpinner size={14} /> Inspecting column types...
          </div>
        )}

        {preview && !previewLoading && (
          <div className="mt-4 space-y-3 bg-slate-950/60 border border-slate-800 rounded-xl p-3.5">
            <div className="flex items-center justify-between text-xs text-slate-300 font-medium">
              <span className="flex items-center gap-1.5">
                <Eye size={13} className="text-indigo-400" />
                Inferred Schema ({preview.row_count.toLocaleString()} rows)
              </span>
            </div>
            <div className="grid grid-cols-1 gap-1.5 max-h-36 overflow-y-auto pr-1">
              {Object.entries(preview.schema).map(([col, dtype]) => (
                <div key={col} className="flex items-center justify-between text-xs bg-slate-900/70 px-2.5 py-1 rounded">
                  <span className="text-slate-200 font-mono truncate max-w-[180px]">{col}</span>
                  <div className="flex items-center gap-2">
                    <span className="text-indigo-300 text-[11px]">{dtype}</span>
                    <select
                      value={typeOverrides[col] ?? ""}
                      onChange={(e) => e.target.value && handleTypeOverride(col, e.target.value)}
                      className="bg-slate-800 text-slate-300 text-[10px] rounded px-1.5 py-0.5 border border-slate-700"
                    >
                      <option value="">Auto</option>
                      <option value="numeric">Numeric</option>
                      <option value="date">Date</option>
                      <option value="text">Text</option>
                    </select>
                  </div>
                </div>
              ))}
            </div>
            {preview.warnings && preview.warnings.length > 0 && (
              <div className="space-y-1 pt-1">
                {preview.warnings.map((w, idx) => (
                  <p key={idx} className="text-[11px] text-amber-300 flex items-start gap-1.5">
                    <AlertTriangle size={12} className="shrink-0 mt-0.5" />
                    <span>{w}</span>
                  </p>
                ))}
              </div>
            )}
          </div>
        )}

        {error && (
          <p className="text-red-400 text-sm mt-3 flex items-center gap-1.5">
            <X size={14} /> {error}
          </p>
        )}

        <button
          onClick={handleSubmit}
          disabled={!file || loading}
          className="mt-5 w-full flex items-center justify-center gap-2 bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 disabled:cursor-not-allowed text-white font-medium py-2.5 rounded-xl transition-colors"
        >
          {loading ? (
            <><LoadingSpinner size={16} /> Processing...</>
          ) : (
            <><FileText size={16} /> Upload & Query This Dataset</>
          )}
        </button>

        <p className="text-slate-600 text-xs text-center mt-3">
          Max 25 MB. Loaded into an account-isolated database.
        </p>
      </div>
    </div>
  );
}
