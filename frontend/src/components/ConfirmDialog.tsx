"use client";

import { useEffect } from "react";
import { AlertTriangle, Loader2 } from "lucide-react";

export default function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  message,
  confirmLabel,
  loading,
  variant = "danger",
}: {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  message: string;
  confirmLabel: string;
  loading?: boolean;
  variant?: "danger" | "warning";
}) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !loading) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, loading, onClose]);

  if (!open) return null;
  return (
    <div
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="confirm-dialog-title"
      aria-describedby="confirm-dialog-message"
      className="fixed inset-0 flex items-center justify-center p-4 z-50 animate-fade-in motion-reduce:animate-none"
    >
      <button
        type="button"
        aria-label="Cancel confirmation"
        onClick={() => !loading && onClose()}
        className="fixed inset-0 bg-black/60 cursor-default"
      />
      <div className="relative z-10 bg-panel rounded-xl w-full max-w-sm p-5 shadow-2xl border border-line-strong space-y-3.5">
        <div className="flex items-center gap-2.5">
          <AlertTriangle
            aria-hidden="true"
            className={`w-4 h-4 shrink-0 ${variant === "danger" ? "text-red-400" : "text-amber-400"}`}
          />
          <h2 id="confirm-dialog-title" className="text-sm font-semibold text-ink">
            {title}
          </h2>
        </div>
        <p id="confirm-dialog-message" className="text-xs text-ink-2 leading-relaxed whitespace-pre-line">
          {message}
        </p>
        <div className="flex justify-end gap-2 pt-2">
          <button
            type="button"
            onClick={onClose}
            disabled={loading}
            className="btn-second px-3.5 py-1.5 text-xs cursor-pointer disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={loading}
            className={`px-3.5 py-1.5 text-xs font-medium rounded-lg flex items-center gap-1.5 transition-colors cursor-pointer disabled:opacity-60 ${
              variant === "danger"
                ? "bg-red-600 hover:bg-red-500 text-white"
                : "btn-accent"
            }`}
          >
            {loading ? <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" /> : null}
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
