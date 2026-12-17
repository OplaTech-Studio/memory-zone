"use client";

import React from "react";
import { Plus, Trash2 } from "lucide-react";

import type { ApiKey } from "@/types";

interface ApiKeysPanelProps {
  newKeyName: string;
  setNewKeyName: (v: string) => void;
  handleGenerateKey: (e: React.FormEvent) => Promise<void>;
  apiKeys: ApiKey[];
  handleRevokeKey: (id: string) => Promise<void>;
}

export default function ApiKeysPanel({
  newKeyName,
  setNewKeyName,
  handleGenerateKey,
  apiKeys,
  handleRevokeKey,
}: ApiKeysPanelProps) {
  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line">
        <h2 className="text-sm font-semibold text-ink">API keys</h2>
        <p className="text-xs text-muted mt-0.5">
          Bearer tokens your agents use to reach the memory API. Shown once at creation.
        </p>
      </div>

      <div className="p-5 space-y-4">
        <form onSubmit={handleGenerateKey} className="flex gap-2">
          <input
            type="text"
            aria-label="API key description"
            value={newKeyName}
            onChange={(e) => setNewKeyName(e.target.value)}
            placeholder="Description (e.g. kode CLI)"
            className="flex-1 bg-panel-2 border border-line rounded-lg px-3 py-1.5 text-xs text-ink focus:border-line-strong transition-colors"
          />
          <button
            type="submit"
            className="btn-accent flex items-center gap-1 text-xs px-3.5 py-1.5 cursor-pointer shrink-0"
          >
            <Plus className="w-3.5 h-3.5" />
            Generate
          </button>
        </form>

        {apiKeys.length > 0 ? (
          <ul className="border border-line rounded-lg divide-y divide-line">
            {apiKeys.map((k) => (
              <li key={k.id} className="flex items-center justify-between gap-4 px-3.5 py-2.5">
                <div className="min-w-0">
                  <span className="text-xs font-medium text-ink block truncate">{k.name}</span>
                  <span className="text-[11px] text-muted">
                    <code className="font-mono text-ink-2">{k.prefix}</code>
                    {" · created "}
                    {new Date(k.created_at).toLocaleDateString()}
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => handleRevokeKey(k.id)}
                  aria-label={`Revoke API key ${k.name}`}
                  className="p-1.5 text-muted hover:text-red-400 hover:bg-red-500/10 rounded-md transition-colors cursor-pointer shrink-0"
                  title="Revoke key"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <div className="text-center py-8 text-xs text-muted border border-dashed border-line rounded-lg">
            No API keys yet.
          </div>
        )}
      </div>
    </div>
  );
}
