"use client";

import { KeyRound, Copy, Check } from "lucide-react";

interface OneTimeSecretModalProps {
  oneTimeSecret: string;
  onClose: () => void;
  onCopy: (text: string) => void;
  copied: boolean;
}

export default function OneTimeSecretModal({
  oneTimeSecret,
  onClose,
  onCopy,
  copied,
}: OneTimeSecretModalProps) {
  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="secret-modal-title"
      className="fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 animate-fade-in motion-reduce:animate-none"
    >
      <div className="bg-panel rounded-xl w-full max-w-lg p-5 shadow-2xl border border-line-strong space-y-4">
        <div className="flex items-center gap-2 pb-3 border-b border-line">
          <KeyRound className="w-4 h-4 text-ink" aria-hidden="true" />
          <h2 id="secret-modal-title" className="text-sm font-semibold text-ink">
            Copy your API key
          </h2>
        </div>

        <p className="text-xs text-muted leading-relaxed">
          Copy this key now. It is stored hashed and{" "}
          <strong className="text-ink font-medium">cannot be displayed again</strong>.
          If lost, revoke it and generate a new key.
        </p>

        <div className="bg-canvas border border-line rounded-lg px-3.5 py-3 flex items-center justify-between gap-3 font-mono text-xs break-all">
          <span className="text-ink select-all">{oneTimeSecret}</span>
          <button
            type="button"
            onClick={() => onCopy(oneTimeSecret)}
            aria-label="Copy API key"
            className="p-1.5 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors shrink-0 cursor-pointer"
            title="Copy API key"
          >
            {copied ? (
              <Check className="w-4 h-4 text-emerald-400" />
            ) : (
              <Copy className="w-4 h-4" />
            )}
          </button>
        </div>

        <div className="flex justify-end pt-1">
          <button
            type="button"
            onClick={onClose}
            className="btn-accent px-4 py-1.5 text-xs cursor-pointer"
          >
            Done
          </button>
        </div>
      </div>
    </div>
  );
}
