"use client";

import React, { useState } from "react";
import { formatDate } from "@/lib/formatDate";
import type { Project } from "@/types";
import { projectIdFromName, toProjectId } from "@/lib/projectId";
import ConfirmDialog from "./ConfirmDialog";

interface ProjectsPanelProps {
  projects: Project[];
  projectId: string;
  setProjectId: (id: string) => void;
  createProject: (id: string, name: string) => Promise<Project | null>;
  renameProject: (id: string, name: string) => Promise<unknown>;
  flushProject: (id: string) => Promise<unknown>;
  deleteProject: (id: string) => Promise<unknown>;
  showNotice: (msg: string) => void;
  /** The list could not be read, so an empty one does not mean that there are no projects. */
  loadFailed?: boolean;
  /** Loads everything on screen again. */
  refresh: () => void;
}

const inputCls =
  "bg-panel-2 border border-line rounded-lg px-3 py-1.5 text-xs text-ink focus:border-line-strong transition-colors";
const rowActionCls =
  "px-2 py-1 rounded-md text-xs text-ink-2 hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer";
const rowDangerCls =
  "px-2 py-1 rounded-md text-xs text-ink-2 hover:text-red-400 hover:bg-red-500/10 transition-colors cursor-pointer";

export default function ProjectsPanel(props: ProjectsPanelProps) {
  const [newName, setNewName] = useState("");
  const [newId, setNewId] = useState("");
  const [idTouched, setIdTouched] = useState(false);
  const [editing, setEditing] = useState<{ id: string; name: string } | null>(null);
  const [confirm, setConfirm] = useState<{ kind: "clear" | "delete"; project: Project } | null>(null);
  const [busy, setBusy] = useState(false);

  const derivedId = idTouched ? newId : projectIdFromName(newName);
  // A name in letters that an id cannot have: the field below has to be filled in by hand.
  const needsId = newName.trim() !== "" && !derivedId;
  // The server answers a taken id with the project that has it, which would look like a new one.
  const taken = props.projects.find((p) => p.id === derivedId);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!derivedId || taken || busy) return;
    setBusy(true);
    const created = await props.createProject(derivedId, newName.trim());
    setBusy(false);
    if (created) {
      props.showNotice(`Project "${created.name}" created and opened.`);
      props.setProjectId(created.id);
      setNewName("");
      setNewId("");
      setIdTouched(false);
    }
  };

  const handleRename = async () => {
    if (!editing || !editing.name.trim() || busy) return;
    setBusy(true);
    const done = await props.renameProject(editing.id, editing.name.trim());
    setBusy(false);
    if (done) setEditing(null);
  };

  const handleConfirm = async () => {
    if (!confirm) return;
    const { kind, project } = confirm;
    setBusy(true);
    const done = await (kind === "clear" ? props.flushProject(project.id) : props.deleteProject(project.id));
    setBusy(false);
    if (!done) return; // the notice says why, and the dialog stays for another try
    setConfirm(null);
    if (kind === "clear") {
      props.showNotice(`Memory of "${project.name}" cleared.`);
      if (project.id === props.projectId) props.refresh(); // what is on screen is gone
      return;
    }
    props.showNotice(`Project "${project.name}" deleted.`);
    if (project.id === props.projectId) {
      props.setProjectId(props.projects.find((p) => p.id !== project.id)?.id ?? "");
    }
  };

  return (
    <div className="space-y-5">
      <form onSubmit={handleCreate} className="bg-panel border border-line rounded-xl p-5 space-y-3.5">
        <h2 className="text-sm font-semibold text-ink">New project</h2>
        <div className="flex flex-wrap gap-2.5 items-start">
          <div className="flex-1 min-w-[200px]">
            <label htmlFor="new-project-name" className="block text-[0.6875rem] font-medium text-muted mb-1">
              Name
            </label>
            <input
              id="new-project-name"
              required
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="e.g. Blog Backend"
              className={`${inputCls} w-full`}
            />
          </div>
          <div className="flex-1 min-w-[180px]">
            <label htmlFor="new-project-id" className="block text-[0.6875rem] font-medium text-muted mb-1">
              Id
            </label>
            <input
              id="new-project-id"
              required
              aria-describedby="new-project-id-note"
              value={derivedId}
              onChange={(e) => {
                setIdTouched(true);
                setNewId(toProjectId(e.target.value));
              }}
              placeholder="e.g. blog-backend"
              className={`${inputCls} w-full font-mono`}
            />
            <p id="new-project-id-note" className={`text-[0.6875rem] pt-1 ${taken || needsId ? "text-amber-300" : "text-muted"}`}>
              {taken
                ? `"${taken.name}" already has this id. Choose another one.`
                : needsId
                  ? "This name has no letter from a to z and no digit. Write an id here that has one."
                  : "Agents find the project by this id. It cannot be changed later."}
            </p>
          </div>
          <div className="pt-[20.5px]">
            <button
              type="submit"
              disabled={!!taken || busy}
              className="btn-accent px-3.5 py-[7px] text-xs cursor-pointer disabled:opacity-40"
            >
              Create project
            </button>
          </div>
        </div>
      </form>

      <div className="bg-panel border border-line rounded-xl overflow-hidden">
        {props.projects.length === 0 ? (
          <p className="text-center py-12 px-5 text-xs text-muted">
            {props.loadFailed
              ? "Could not load the projects. Click Refresh at the top to try again."
              : "No projects yet. Name the first one above, or connect an agent: kode creates its own."}
          </p>
        ) : (
          <ul className="divide-y divide-line">
            {props.projects.map((p) => {
              const isEditing = editing?.id === p.id;
              const isCurrent = p.id === props.projectId;
              return (
                <li key={p.id} className="flex flex-wrap items-center gap-x-4 gap-y-1.5 px-5 py-3">
                  <div className="grow basis-52 min-w-0">
                    {isEditing ? (
                      <div className="flex items-center gap-1.5">
                        <input
                          autoFocus
                          aria-label={`New name for ${p.name}`}
                          value={editing.name}
                          onChange={(e) => setEditing({ id: p.id, name: e.target.value })}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") handleRename();
                            if (e.key === "Escape") setEditing(null);
                          }}
                          className={`${inputCls} flex-1 min-w-0 max-w-80 py-1`}
                        />
                        <button
                          type="button"
                          onClick={handleRename}
                          disabled={!editing.name.trim() || busy}
                          className={`${rowActionCls} disabled:opacity-40`}
                        >
                          {busy ? "Saving…" : "Save"}
                        </button>
                        <button type="button" onClick={() => setEditing(null)} className={rowActionCls}>
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <div className="flex items-center gap-2">
                        <span className="text-[0.8125rem] font-semibold text-ink break-words min-w-0">{p.name}</span>
                        {isCurrent && (
                          <span className="text-[0.6875rem] font-medium text-ink-2 bg-panel-3 border border-line-strong px-1.5 py-0.5 rounded shrink-0">
                            Open now
                          </span>
                        )}
                      </div>
                    )}
                    <p className="text-[0.6875rem] text-muted break-words mt-0.5">
                      <span className="font-mono">{p.id}</span>
                      {" · "}
                      <span className="whitespace-nowrap">created {formatDate(p.created_at)}</span>
                    </p>
                  </div>
                  {!isEditing && (
                    <div className="flex items-center gap-0.5 -ml-2 sm:ml-0">
                      {!isCurrent && (
                        <button
                          type="button"
                          onClick={() => props.setProjectId(p.id)}
                          aria-label={`Open ${p.name}`}
                          className={rowActionCls}
                        >
                          Open
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setEditing({ id: p.id, name: p.name })}
                        aria-label={`Rename ${p.name}`}
                        className={rowActionCls}
                      >
                        Rename
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirm({ kind: "clear", project: p })}
                        aria-label={`Clear memory of ${p.name}`}
                        className={rowDangerCls}
                      >
                        Clear memory
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirm({ kind: "delete", project: p })}
                        aria-label={`Delete ${p.name}`}
                        className={rowDangerCls}
                      >
                        Delete
                      </button>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <ConfirmDialog
        open={!!confirm}
        onClose={() => setConfirm(null)}
        onConfirm={handleConfirm}
        title={
          confirm?.kind === "delete"
            ? `Delete ${confirm.project.name}?`
            : `Clear the memory of ${confirm?.project.name}?`
        }
        message={
          confirm?.kind === "delete"
            ? `Deleted: all facts, entities, episodes, summaries and documents, the code index, the usage numbers, and the conversations and plans that kode shares between your machines.

There is no backup. If an agent still sends its code here, the project comes back, empty.`
            : `Deleted: all facts, entities, episodes, summaries and documents.

Kept: the project, its code index, its usage numbers, and the conversations and plans that kode shares between your machines.

There is no backup: kode drops its copies too at the next sync.`
        }
        confirmLabel={confirm?.kind === "delete" ? "Delete project" : "Clear memory"}
        loading={busy}
      />
    </div>
  );
}
