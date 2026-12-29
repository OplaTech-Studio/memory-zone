"use client";

import { useLayer } from "@/hooks/useLayer";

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
  // Escape does nothing: the key is never shown again, so only "Done" closes this.
  const box = useLayer(true, () => {});

  return (
    <div
      ref={box}
      role="dialog"
      aria-modal="true"
      aria-labelledby="secret-modal-title"
      className="fixed inset-0 bg-black/60 flex items-center justify-center p-4 z-50 animate-fade-in motion-reduce:animate-none"
    >
      <div className="bg-panel rounded-xl w-full max-w-lg p-5 shadow-2xl border border-line-strong space-y-4">
        <h2 id="secret-modal-title" className="text-sm font-semibold text-ink">
          Your new key
        </h2>

        <p className="text-xs text-ink-2 leading-relaxed">
          It is shown only this once. The setup in step 2 already contains it, so copy it only if you need it elsewhere.
        </p>

        <p className="bg-canvas border border-line rounded-lg px-3.5 py-3 font-mono text-xs text-ink break-all select-all">
          {oneTimeSecret}
        </p>

        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="btn-second px-3.5 py-1.5 text-xs cursor-pointer">
            Done
          </button>
          <button
            type="button"
            data-focus
            onClick={() => onCopy(oneTimeSecret)}
            className="btn-accent px-3.5 py-1.5 text-xs cursor-pointer"
          >
            {copied ? "Copied" : "Copy key"}
          </button>
        </div>
      </div>
    </div>
  );
}
