"use client";

import React from "react";
import { ChevronRight, FileText, Folder, Loader2, Trash2 } from "lucide-react";
import { crumbs, listFolder, readingStatus } from "@/lib/docTree";
import { formatDate } from "@/lib/formatDate";
import type { KbDocument } from "./KnowledgeBase";

interface Reading {
  /** The page still asks for news, so a spinner is true. */
  checking: boolean;
  /** The doc_ids being sent to be read once more. */
  retrying: ReadonlySet<string>;
  onRetry: (doc: KbDocument) => void;
}

/** How far a document has been read, and the way out if a part of it failed. */
export function ReadingStatus({ doc, checking, retrying, onRetry }: Reading & { doc: KbDocument }) {
  const { failed, left } = readingStatus(doc);
  const busy = retrying.has(doc.doc_id);
  if (!failed && !left) return <span className="text-muted whitespace-nowrap">In memory</span>;
  return (
    <div className="space-y-1.5 max-w-72">
      {left && (
        <p className="flex items-start gap-1.5 text-amber-400">
          {checking && (
            <Loader2 aria-hidden="true" className="w-3 h-3 mt-0.5 shrink-0 animate-spin motion-reduce:animate-none" />
          )}
          {left}
        </p>
      )}
      {failed && (
        <>
          <p className="text-red-400">{failed}</p>
          <button
            type="button"
            disabled={busy}
            onClick={() => onRetry(doc)}
            title="Reads the whole document again from the text kept here. You do not need the file."
            className="btn-second text-xs px-2.5 py-1 cursor-pointer disabled:opacity-50 disabled:cursor-wait"
          >
            {busy ? "Starting…" : "Read again"}
          </button>
        </>
      )}
    </div>
  );
}

export default function DocumentTree({
  documents,
  folder,
  onNavigate,
  onOpen,
  onDelete,
  onCheckAgain,
  ...reading
}: Reading & {
  documents: KbDocument[];
  folder: string;
  onNavigate: (path: string) => void;
  onOpen: (docId: string) => void;
  onDelete: (doc: KbDocument) => void;
  onCheckAgain: () => void;
}) {
  const nodes = listFolder(documents, folder);
  const trail = [{ name: "All documents", path: "" }, ...crumbs(folder)];

  return (
    <>
      {folder && (
        <nav aria-label="Folders" className="px-3.5 py-2 border-b border-line flex items-center gap-1 text-xs flex-wrap">
          {trail.map((c, i) => (
            <React.Fragment key={c.path}>
              {i > 0 && <ChevronRight className="w-3 h-3 text-faint shrink-0" aria-hidden="true" />}
              {i === trail.length - 1 ? (
                <span aria-current="page" className="font-medium text-ink px-1.5 py-1">
                  {c.name}
                </span>
              ) : (
                <button
                  type="button"
                  onClick={() => onNavigate(c.path)}
                  className="font-medium rounded-md px-1.5 py-1 text-muted hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer"
                >
                  {c.name}
                </button>
              )}
            </React.Fragment>
          ))}
        </nav>
      )}

      <table className="w-full text-xs">
        <thead>
          <tr className="text-left text-muted border-b border-line bg-panel-2/40">
            <th className="px-5 py-2.5 font-medium">Name</th>
            <th className="px-3 py-2.5 font-medium">Status</th>
            <th className="px-3 py-2.5 font-medium hidden md:table-cell">Updated</th>
            <th className="px-3 py-2.5 font-medium hidden md:table-cell">By</th>
            <th className="px-3 py-2.5">
              <span className="sr-only">Delete</span>
            </th>
          </tr>
        </thead>
        <tbody className="divide-y divide-line">
          {nodes.map((node) =>
            node.kind === "folder" ? (
              <tr key={`d:${node.path}`} className="hover:bg-panel-2/70 transition-colors">
                <td className="px-5 py-2.5">
                  <button
                    type="button"
                    onClick={() => onNavigate(node.path)}
                    className="flex items-center gap-2 font-medium text-ink text-left hover:underline cursor-pointer rounded"
                  >
                    <Folder className="w-4 h-4 text-ink-2 shrink-0" aria-hidden="true" />
                    <span className="break-words min-w-0">{node.name}</span>
                  </button>
                </td>
                <td colSpan={4} className="px-3 py-2.5 text-muted">
                  {node.files} document{node.files === 1 ? "" : "s"}
                  {node.pending > 0 && (
                    <span className="text-amber-400">, {node.pending} not fully read yet</span>
                  )}
                  {node.failed > 0 && (
                    <span className="text-red-400">, {node.failed} with parts that could not be read</span>
                  )}
                </td>
              </tr>
            ) : (
              <tr key={`f:${node.doc.doc_id}`} className="hover:bg-panel-2/70 transition-colors align-top">
                <td className="px-5 py-2.5">
                  <button
                    type="button"
                    onClick={() => onOpen(node.doc.doc_id)}
                    className="flex items-start gap-2 text-left cursor-pointer group rounded"
                  >
                    <FileText className="w-4 h-4 text-muted shrink-0" aria-hidden="true" />
                    <span className="min-w-0 break-words">
                      <span className="block font-medium text-ink group-hover:underline">{node.name}</span>
                      {node.doc.title !== node.doc.filename && node.doc.title !== node.name && (
                        <span className="block text-[0.6875rem] text-muted">{node.doc.title}</span>
                      )}
                    </span>
                  </button>
                </td>
                <td className="px-3 py-2.5">
                  <ReadingStatus doc={node.doc} {...reading} />
                </td>
                <td className="px-3 py-2.5 text-muted whitespace-nowrap hidden md:table-cell">
                  {formatDate(node.doc.updated_at)}
                </td>
                <td className="px-3 py-2.5 text-muted hidden md:table-cell">{node.doc.uploaded_by}</td>
                <td className="px-3 py-1.5 text-right">
                  <button
                    type="button"
                    onClick={() => onDelete(node.doc)}
                    title="Delete this document and its facts"
                    aria-label={`Delete ${node.name}`}
                    className="p-2 hover:bg-red-500/10 rounded-md text-muted hover:text-red-400 transition-colors cursor-pointer"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                </td>
              </tr>
            ),
          )}
        </tbody>
      </table>

      {nodes.some((n) => (n.kind === "folder" ? n : n.doc).pending > 0) && (
        <p className="px-5 py-3 border-t border-line text-xs text-muted leading-relaxed">
          What is left to read is an estimate: all parts minus the finished ones, so a part that got lost
          counts as well. What could not be read is an exact count.
          {!reading.checking && (
            <>
              {" "}
              This list no longer updates by itself.{" "}
              <button
                type="button"
                onClick={onCheckAgain}
                className="font-medium text-ink underline underline-offset-2 cursor-pointer"
              >
                Check again
              </button>
            </>
          )}
        </p>
      )}
    </>
  );
}
