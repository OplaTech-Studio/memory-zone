"use client";

import React, { useState } from "react";
import ConfirmDialog from "@/components/ConfirmDialog";
import { formatDate } from "@/lib/formatDate";
import type { ApiKey } from "@/types";

interface ApiKeysPanelProps {
  newKeyName: string;
  setNewKeyName: (v: string) => void;
  handleGenerateKey: (e: React.FormEvent) => Promise<void>;
  creating: boolean;
  apiKeys: ApiKey[];
  /** Returns whether the key is revoked. */
  handleRevokeKey: (id: string) => Promise<boolean>;
  /** The list could not be read, so an empty one does not mean that there are no keys. */
  loadFailed?: boolean;
}

export default function ApiKeysPanel({
  newKeyName,
  setNewKeyName,
  handleGenerateKey,
  creating,
  apiKeys,
  handleRevokeKey,
  loadFailed = false,
}: ApiKeysPanelProps) {
  const [revoking, setRevoking] = useState<ApiKey | null>(null);
  const [busy, setBusy] = useState(false);

  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line">
        <h2 className="text-sm font-semibold text-ink">1. Create a key</h2>
        <p className="text-xs text-muted mt-0.5">
          An agent signs in with a key. It can read and change every project, so treat it like a password.
        </p>
      </div>

      <div className="p-5 space-y-4">
        <form onSubmit={handleGenerateKey} className="flex items-end gap-2">
          <label className="flex-1 min-w-0">
            <span className="block text-[0.6875rem] font-medium text-muted mb-1">What is it for?</span>
            <input
              type="text"
              required
              pattern=".*\S.*"
              title="A few words, so that you recognize the key later"
              value={newKeyName}
              onChange={(e) => setNewKeyName(e.target.value)}
              placeholder="e.g. kode on my laptop"
              className="w-full bg-panel-2 border border-line rounded-lg px-3 py-1.5 text-xs text-ink focus:border-line-strong transition-colors"
            />
          </label>
          <button
            type="submit"
            disabled={creating}
            className="btn-accent text-xs px-3.5 py-[7px] cursor-pointer shrink-0"
          >
            Create key
          </button>
        </form>

        {apiKeys.length > 0 ? (
          <>
            <ul className="border border-line rounded-lg divide-y divide-line">
              {apiKeys.map((k) => (
                <li key={k.id} className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                  <div className="min-w-0">
                    <span className={`text-xs block truncate ${k.name ? "font-medium text-ink" : "text-muted"}`}>
                      {k.name || "No name"}
                    </span>
                    <span className="block text-[0.6875rem] text-muted">
                      <code className="font-mono">{k.prefix}</code>
                      {" · "}
                      <span className="whitespace-nowrap">created {formatDate(k.created_at)}</span>
                    </span>
                  </div>
                  <button
                    type="button"
                    onClick={() => setRevoking(k)}
                    aria-label={`Revoke the key ${k.name || k.prefix}`}
                    className="px-2 py-1 -mr-2 text-xs text-ink-2 hover:text-red-400 hover:bg-red-500/10 rounded-md transition-colors cursor-pointer shrink-0"
                  >
                    Revoke
                  </button>
                </li>
              ))}
            </ul>
            <p className="text-[0.6875rem] text-muted leading-relaxed">
              When you revoke a key, every agent that uses it is cut off within a minute. A lost key cannot be shown
              again: revoke it and create a new one.
            </p>
          </>
        ) : (
          <p className="text-center py-8 px-4 text-xs text-muted border border-dashed border-line rounded-lg">
            {loadFailed
              ? "Could not load the keys. Click Refresh at the top to try again."
              : "No keys yet. Say what the first one is for and create it."}
          </p>
        )}
      </div>

      <ConfirmDialog
        open={revoking !== null}
        onClose={() => setRevoking(null)}
        onConfirm={async () => {
          if (!revoking) return;
          setBusy(true);
          const done = await handleRevokeKey(revoking.id);
          setBusy(false);
          if (done) setRevoking(null); // or the notice says why, and the question stays for another try
        }}
        title={`Revoke the key ${revoking?.name ? `“${revoking.name}”` : revoking?.prefix}?`}
        message={`Every agent that uses ${revoking?.prefix} is cut off within a minute. You cannot take this back.`}
        confirmLabel="Revoke key"
        loading={busy}
      />
    </div>
  );
}
