"use client";

import React from "react";
import { ChevronRight, FileText, Folder, Loader2, RotateCw, Trash2 } from "lucide-react";
import { crumbs, listFolder } from "@/lib/docTree";
import type { KbDocument } from "./KnowledgeBase";

function formatBytes(chars: number): string {
  if (chars < 1000) return `${chars} chars`;
  return `${(chars / 1000).toFixed(chars < 10_000 ? 1 : 0)}k chars`;
}

function formatWhen(iso: string | null): string {
  if (!iso) return "—";
  // The backend serialises naive UTC, so a missing Z would be read as local time and every
  // document would appear to have been uploaded hours from now.
  const d = new Date(iso.endsWith("Z") ? iso : `${iso}Z`);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

export default function DocumentTree({
  documents,
  folder,
  onNavigate,
  onOpen,
  onDelete,
  onRetry,
  retrying,
}: {
  documents: KbDocument[];
  folder: string;
  onNavigate: (path: string) => void;
  onOpen: (docId: string) => void;
  onDelete: (doc: KbDocument) => void;
  onRetry: (doc: KbDocument) => void;
  retrying: string | null;
}) {
  const nodes = listFolder(documents, folder);
  const trail = crumbs(folder);

  return (
    <div>
      <nav aria-label="Document folders" className="px-5 py-2.5 border-b border-line flex items-center gap-1 text-xs flex-wrap">
        <button
          type="button"
          onClick={() => onNavigate("")}
          className={`font-medium rounded-md px-1.5 py-0.5 transition-colors ${
            folder
              ? "text-muted hover:text-ink hover:bg-panel-3 cursor-pointer"
              : "text-ink cursor-default"
          }`}
        >
          All documents
        </button>
        {trail.map((c, i) => (
          <React.Fragment key={c.path}>
            <ChevronRight className="w-3 h-3 text-faint shrink-0" aria-hidden="true" />
            <button
              type="button"
              onClick={() => onNavigate(c.path)}
              className={`font-medium rounded-md px-1.5 py-0.5 transition-colors ${
                i === trail.length - 1
                  ? "text-ink cursor-default"
                  : "text-muted hover:text-ink hover:bg-panel-3 cursor-pointer"
              }`}
            >
              {c.name}
            </button>
          </React.Fragment>
        ))}
      </nav>

      {nodes.length === 0 ? (
        <div className="px-5 py-12 text-center">
          <Folder className="w-6 h-6 text-faint mx-auto mb-2" aria-hidden="true" />
          <p className="text-xs text-muted">This folder is empty.</p>
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead>
              <tr className="text-left text-muted border-b border-line bg-panel-2/40">
                <th className="px-5 py-2.5 font-medium">Name</th>
                <th className="px-4 py-2.5 font-medium">Size</th>
                <th className="px-4 py-2.5 font-medium">Chunks</th>
                <th className="px-4 py-2.5 font-medium">Status</th>
                <th className="px-4 py-2.5 font-medium">Uploaded by</th>
                <th className="px-4 py-2.5 font-medium">Updated</th>
                <th className="px-5 py-2.5 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {nodes.map((node) =>
                node.kind === "folder" ? (
                  <tr
                    key={`d:${node.path}`}
                    className="hover:bg-panel-2/70 transition-colors"
                  >
                    <td className="px-5 py-2.5">
                      <button
                        type="button"
                        onClick={() => onNavigate(node.path)}
                        className="w-full flex items-center gap-2 font-medium text-ink text-left hover:underline cursor-pointer rounded"
                      >
                        <Folder className="w-4 h-4 text-ink-2 shrink-0" aria-hidden="true" />
                        <span className="truncate">{node.name}</span>
                      </button>
                    </td>
                    <td className="px-4 py-2.5 text-muted">—</td>
                    <td className="px-4 py-2.5 text-muted">—</td>
                    <td className="px-4 py-2.5">
                      {node.failed > 0 && (
                        <span className="inline-block bg-red-500/10 text-red-400 border border-red-500/25 rounded px-1.5 py-0.5 font-medium mr-1">
                          {node.failed} failed
                        </span>
                      )}
                      {node.pending > 0 ? (
                        <span className="inline-flex items-center gap-1 text-amber-400">
                          <Loader2 className="w-3 h-3 animate-spin motion-reduce:animate-none" />
                          {node.pending} pending
                        </span>
                      ) : (
                        node.failed === 0 && (
                          <span className="text-muted">
                            {node.files} file{node.files === 1 ? "" : "s"}
                          </span>
                        )
                      )}
                    </td>
                    <td className="px-4 py-2.5 text-muted">—</td>
                    <td className="px-4 py-2.5 text-muted">—</td>
                    <td className="px-5 py-2.5" />
                  </tr>
                ) : (
                  <tr
                    key={`f:${node.doc.doc_id}`}
                    className="hover:bg-panel-2/70 transition-colors"
                  >
                    <td className="px-5 py-2.5">
                      <button
                        type="button"
                        onClick={() => onOpen(node.doc.doc_id)}
                        className="w-full flex items-center gap-2 text-left cursor-pointer group rounded"
                      >
                        <FileText className="w-4 h-4 text-muted shrink-0" aria-hidden="true" />
                        <span className="min-w-0">
                          <span className="block font-medium text-ink group-hover:underline truncate">
                            {node.name}
                          </span>
                          {node.doc.title !== node.doc.filename && node.doc.title !== node.name && (
                            <span className="block text-[11px] text-muted truncate">
                              {node.doc.title}
                            </span>
                          )}
                        </span>
                      </button>
                    </td>
                    <td className="px-4 py-2.5 text-muted tabular-nums">{formatBytes(node.doc.chars)}</td>
                    <td className="px-4 py-2.5 text-muted tabular-nums">{node.doc.chunks}</td>
                    <td className="px-4 py-2.5">
                      {node.doc.failed > 0 && (
                        <span className="inline-block bg-red-500/10 text-red-400 border border-red-500/25 rounded px-1.5 py-0.5 font-medium mr-1">
                          {node.doc.failed} failed
                        </span>
                      )}
                      {node.doc.pending > 0 ? (
                        <span className="inline-flex items-center gap-1 text-amber-400">
                          <Loader2 className="w-3 h-3 animate-spin motion-reduce:animate-none" />
                          {node.doc.pending} pending
                        </span>
                      ) : (
                        node.doc.failed === 0 && <span className="text-emerald-400">In memory</span>
                      )}
                    </td>
                    <td className="px-4 py-2.5 text-muted">{node.doc.uploaded_by}</td>
                    <td className="px-4 py-2.5 text-muted whitespace-nowrap">{formatWhen(node.doc.updated_at)}</td>
                    <td className="px-5 py-2.5 text-right whitespace-nowrap">
                      {node.doc.failed > 0 && (
                        <button
                          type="button"
                          disabled={retrying === node.doc.doc_id}
                          onClick={() => onRetry(node.doc)}
                          title="Re-ingest this document from the text already stored — no re-upload needed"
                          aria-label={`Retry ingesting ${node.name}`}
                          className="p-1.5 mr-0.5 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-wait"
                        >
                          <RotateCw
                            className={`w-3.5 h-3.5 ${retrying === node.doc.doc_id ? "animate-spin motion-reduce:animate-none" : ""}`}
                          />
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => onDelete(node.doc)}
                        title="Delete document and everything extracted from it"
                        aria-label={`Delete ${node.name}`}
                        className="p-1.5 hover:bg-red-500/10 rounded-md text-muted hover:text-red-400 transition-colors cursor-pointer"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </td>
                  </tr>
                ),
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
