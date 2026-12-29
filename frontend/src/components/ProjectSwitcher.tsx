"use client";

import React, { useState } from "react";
import { Check, ChevronsUpDown, Search } from "lucide-react";
import { useLayer } from "@/hooks/useLayer";
import type { Project } from "@/types";
import { finds } from "@/lib/marks";
import { projectIdFromName, shortProjectName } from "@/lib/projectId";

interface ProjectSwitcherProps {
  projects: Project[];
  projectId: string;
  setProjectId: (id: string) => void;
  onCreateProject: (id: string, name: string) => Promise<Project | null>;
  /** The list could not be read, so an empty one does not mean that there are no projects. */
  loadFailed?: boolean;
}

export default function ProjectSwitcher({
  projects,
  projectId,
  setProjectId,
  onCreateProject,
  loadFailed = false,
}: ProjectSwitcherProps) {
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const [newName, setNewName] = useState("");
  const [creating, setCreating] = useState(false);

  const current = projects.find((p) => p.id === projectId);
  const fits = finds(filter);
  const visible = projects.filter((p) => fits(p.name) || fits(p.id));
  const newId = projectIdFromName(newName);
  // The server answers a taken id with the project that has it, which would look like a new one.
  const taken = projects.find((p) => p.id === newId);

  const close = () => {
    setOpen(false);
    setFilter("");
    setNewName("");
  };

  const box = useLayer(open, close);

  const submitNew = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newId || taken || creating) return;
    setCreating(true);
    const created = await onCreateProject(newId, newName.trim());
    setCreating(false);
    if (created) {
      setProjectId(created.id);
      close();
    }
  };

  return (
    <div className="relative min-w-0">
      <button
        type="button"
        onClick={() => (open ? close() : setOpen(true))}
        aria-expanded={open}
        aria-haspopup="dialog"
        title={current ? `${current.name} (${current.id})` : undefined}
        className="flex items-center gap-2 h-8 pl-2.5 pr-2 rounded-lg border border-line bg-panel-2 hover:border-line-strong transition-colors cursor-pointer max-w-full sm:max-w-64"
      >
        {current ? (
          <span className="text-[0.8125rem] font-medium text-ink truncate">{shortProjectName(current.name)}</span>
        ) : (
          <span className="text-[0.8125rem] text-muted truncate">Choose a project</span>
        )}
        <ChevronsUpDown className="w-3.5 h-3.5 text-muted shrink-0" aria-hidden="true" />
      </button>

      {open && (
        <>
          <button
            type="button"
            aria-label="Close project menu"
            className="fixed inset-0 z-40 cursor-default"
            onClick={close}
          />
          <div
            ref={box}
            role="dialog"
            aria-label="Switch project"
            className="absolute left-0 top-10 z-50 w-76 rounded-xl bg-panel border border-line-strong shadow-2xl shadow-black/70 overflow-hidden"
          >
            <div className="relative p-2 border-b border-line">
              <Search
                className="absolute left-4.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted pointer-events-none"
                aria-hidden="true"
              />
              <input
                data-focus
                aria-label="Find a project by name or id"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Find a project…"
                className="w-full bg-panel-2 border border-line rounded-lg pl-8 pr-2.5 py-1.5 text-xs focus:border-line-strong"
              />
            </div>

            <div className="max-h-72 overflow-y-auto p-1">
              {visible.map((p) => {
                const name = shortProjectName(p.name);
                const hasTwin = projects.some((o) => o.id !== p.id && shortProjectName(o.name) === name);
                return (
                  <button
                    key={p.id}
                    type="button"
                    onClick={() => {
                      setProjectId(p.id);
                      close();
                    }}
                    aria-current={p.id === projectId ? "true" : undefined}
                    title={`${p.name} (${p.id})`}
                    className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-panel-3 text-left transition-colors cursor-pointer"
                  >
                    <span className="flex-1 min-w-0">
                      <span className="block text-[0.8125rem] font-medium text-ink truncate">{name}</span>
                      {hasTwin && <span className="block text-[0.6875rem] font-mono text-muted truncate">{p.id}</span>}
                    </span>
                    {p.id === projectId && <Check className="w-3.5 h-3.5 text-ink shrink-0" aria-hidden="true" />}
                  </button>
                );
              })}
              {visible.length === 0 && (
                <p className="px-3 py-4 text-xs text-muted text-center">
                  {loadFailed
                    ? "Could not load the projects. Click Refresh at the top to try again."
                    : projects.length
                      ? `No project matches "${filter.trim()}".`
                      : "No projects yet. Name the first one below."}
                </p>
              )}
            </div>

            <form onSubmit={submitNew} className="p-2 border-t border-line bg-panel-2/40">
              <div className="flex items-center gap-1.5">
                <input
                  aria-label="New project name"
                  aria-describedby="switcher-new-project-note"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  placeholder="New project name"
                  className="flex-1 min-w-0 bg-panel-2 border border-line rounded-lg px-2.5 py-1.5 text-xs focus:border-line-strong"
                />
                <button
                  type="submit"
                  disabled={!newId || !!taken || creating}
                  className="btn-accent px-3 py-1.5 text-xs cursor-pointer disabled:opacity-40"
                >
                  Create
                </button>
              </div>
              {newName.trim() && (
                <p id="switcher-new-project-note" className="text-[0.6875rem] text-muted px-1 pt-1.5 break-words">
                  {!newId ? (
                    "Use at least one letter from a to z or a digit."
                  ) : taken ? (
                    `"${taken.name}" already has the id ${newId}. Choose another name.`
                  ) : (
                    <>
                      Agents will know it as <span className="font-mono text-ink-2">{newId}</span>. This id cannot be
                      changed later.
                    </>
                  )}
                </p>
              )}
            </form>
          </div>
        </>
      )}
    </div>
  );
}
