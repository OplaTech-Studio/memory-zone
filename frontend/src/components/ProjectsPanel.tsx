"use client";

import React, { useState } from "react";
import { Plus, Pencil, Check, X, Eraser, Trash2, ArrowRight } from "lucide-react";
import type { Project } from "@/types";
import { toProjectId } from "@/lib/projectId";
import { Dot } from "./Sidebar";
import ConfirmDialog from "./ConfirmDialog";

interface ProjectsPanelProps {
  projects: Project[];
  projectId: string;
  setProjectId: (id: string) => void;
  createProject: (id: string, name: string) => Promise<Project | null>;
  renameProject: (id: string, name: string) => Promise<unknown>;
  flushProject: (id: string) => Promise<{ deleted?: { graph_nodes?: Record<string, number> } } | null>;
  deleteProject: (id: string) => Promise<unknown>;
  showNotice: (msg: string) => void;
}

const inputCls =
  "bg-panel-2 border border-line rounded-lg px-3 py-1.5 text-xs text-ink focus:border-line-strong transition-colors";

export default function ProjectsPanel(props: ProjectsPanelProps) {
  const [newName, setNewName] = useState("");
  const [newId, setNewId] = useState("");
  const [idTouched, setIdTouched] = useState(false);
  const [editing, setEditing] = useState<{ id: string; name: string } | null>(null);
  const [confirm, setConfirm] = useState<{ kind: "flush" | "delete"; project: Project } | null>(null);
  const [busy, setBusy] = useState(false);

  const derivedId = idTouched ? newId : toProjectId(newName.trim().toLowerCase()).replace(/^-+|-+$/g, "");

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!derivedId) return;
    const created = await props.createProject(derivedId, newName.trim());
    if (created) {
      props.showNotice(`Project "${created.name}" ready.`);
      props.setProjectId(created.id);
      setNewName("");
      setNewId("");
      setIdTouched(false);
    }
  };

  const handleRename = async () => {
    if (!editing || !editing.name.trim()) return;
    if (await props.renameProject(editing.id, editing.name.trim())) setEditing(null);
  };

  const handleConfirm = async () => {
    if (!confirm) return;
    const { kind, project } = confirm;
    setBusy(true);
    try {
      if (kind === "flush") {
        const body = await props.flushProject(project.id);
        if (body) {
          const total = Object.values(body.deleted?.graph_nodes ?? {}).reduce((a, b) => a + b, 0);
          props.showNotice(`Memory of "${project.name}" flushed — ${total} graph nodes deleted.`);
        }
      } else if (await props.deleteProject(project.id)) {
        props.showNotice(`Project "${project.name}" deleted.`);
        if (project.id === props.projectId) {
          const next = props.projects.find((p) => p.id !== project.id);
          props.setProjectId(next?.id ?? "");
        }
      }
    } finally {
      setBusy(false);
      setConfirm(null);
    }
  };

  return (
    <div className="space-y-5">
      <form onSubmit={handleCreate} className="bg-panel border border-line rounded-xl p-5 space-y-3.5">
        <div>
          <h2 className="text-sm font-semibold text-ink">New project</h2>
          <p className="text-xs text-muted mt-0.5">
            One project per codebase or topic. Agents select it with the{" "}
            <code className="font-mono text-ink-2">X-Zep-Project-Id</code> header.
          </p>
        </div>
        <div className="flex flex-wrap gap-2.5 items-start">
          <div className="flex-1 min-w-[200px]">
            <label htmlFor="new-project-name" className="block text-[11px] font-medium text-muted mb-1">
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
            <label htmlFor="new-project-id" className="block text-[11px] font-medium text-muted mb-1">
              Identifier
            </label>
            <input
              id="new-project-id"
              required
              value={derivedId}
              onChange={(e) => {
                setIdTouched(true);
                setNewId(toProjectId(e.target.value));
              }}
              placeholder="e.g. blog-backend"
              className={`${inputCls} w-full font-mono`}
            />
            <p className="text-[11px] text-muted pt-1">
              Letters, digits, - and _. Fixed after creation.
            </p>
          </div>
          <div className="pt-5">
            <button type="submit" className="btn-accent px-3.5 py-1.5 text-xs flex items-center gap-1.5 cursor-pointer">
              <Plus className="w-3.5 h-3.5" /> Create
            </button>
          </div>
        </div>
      </form>

      <div className="bg-panel border border-line rounded-xl overflow-hidden">
        <div className="px-5 py-3 border-b border-line text-xs font-medium text-muted bg-panel-2/40">
          {props.projects.length} project{props.projects.length === 1 ? "" : "s"}
        </div>
        {props.projects.length === 0 ? (
          <p className="text-center py-12 text-xs text-muted">No projects yet. Create one above.</p>
        ) : (
          <ul className="divide-y divide-line">
            {props.projects.map((p) => {
              const isEditing = editing?.id === p.id;
              const isCurrent = p.id === props.projectId;
              return (
                <li key={p.id} className="flex items-center gap-3 px-5 py-3 hover:bg-panel-2/60 transition-colors">
                  <Dot id={p.id} size={8} />
                  <div className="flex-1 min-w-0">
                    {isEditing ? (
                      <div className="flex items-center gap-1.5">
                        <input
                          autoFocus
                          aria-label={`Rename project ${p.name}`}
                          value={editing.name}
                          onChange={(e) => setEditing({ id: p.id, name: e.target.value })}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") handleRename();
                            if (e.key === "Escape") setEditing(null);
                          }}
                          className={`${inputCls} py-1`}
                        />
                        <button
                          type="button"
                          onClick={handleRename}
                          aria-label="Save project name"
                          className="p-1.5 text-emerald-400 hover:bg-emerald-500/10 rounded-md transition-colors cursor-pointer"
                          title="Save"
                        >
                          <Check className="w-3.5 h-3.5" />
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditing(null)}
                          aria-label="Cancel rename"
                          className="p-1.5 text-muted hover:text-ink hover:bg-panel-3 rounded-md transition-colors cursor-pointer"
                          title="Cancel"
                        >
                          <X className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    ) : (
                      <div className="flex items-center gap-2">
                        <span className="text-xs font-semibold text-ink truncate">{p.name}</span>
                        {isCurrent && (
                          <span className="text-[11px] font-medium text-ink-2 bg-panel-3 border border-line-strong px-1.5 py-0.5 rounded">
                            Active
                          </span>
                        )}
                      </div>
                    )}
                    <div className="text-[11px] text-muted font-mono truncate mt-0.5">
                      {p.id} · created {new Date(p.created_at).toLocaleDateString()}
                    </div>
                  </div>
                  {!isEditing && (
                    <div className="flex items-center gap-0.5 shrink-0">
                      {!isCurrent && (
                        <button
                          type="button"
                          onClick={() => props.setProjectId(p.id)}
                          aria-label={`Switch to project ${p.name}`}
                          className="p-1.5 rounded-md text-muted hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer"
                          title="Open"
                        >
                          <ArrowRight className="w-3.5 h-3.5" />
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setEditing({ id: p.id, name: p.name })}
                        aria-label={`Rename project ${p.name}`}
                        className="p-1.5 rounded-md text-muted hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer"
                        title="Rename"
                      >
                        <Pencil className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirm({ kind: "flush", project: p })}
                        aria-label={`Flush memory for ${p.name}`}
                        className="p-1.5 rounded-md text-muted hover:text-amber-400 hover:bg-amber-500/10 transition-colors cursor-pointer"
                        title="Flush memory (keep project)"
                      >
                        <Eraser className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirm({ kind: "delete", project: p })}
                        aria-label={`Delete project ${p.name}`}
                        className="p-1.5 rounded-md text-muted hover:text-red-400 hover:bg-red-500/10 transition-colors cursor-pointer"
                        title="Delete project"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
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
        title={confirm?.kind === "delete" ? "Delete project" : "Flush project memory"}
        message={
          confirm?.kind === "delete"
            ? `Permanently delete "${confirm.project.name}" (${confirm.project.id}) and all of its memory and documents. This cannot be undone.`
            : `Permanently delete ALL memory of "${confirm?.project.name}" — every episode, entity, fact, community and knowledge-base document. The project itself is kept. This cannot be undone.`
        }
        confirmLabel={confirm?.kind === "delete" ? "Delete" : "Flush memory"}
        loading={busy}
        variant="danger"
      />
    </div>
  );
}
