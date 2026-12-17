"use client";

import React, { useState } from "react";
import { Check, ChevronsUpDown, Plus, Search } from "lucide-react";
import type { Project } from "@/types";
import { toProjectId } from "@/lib/projectId";
import { Dot } from "./Sidebar";

interface ProjectSwitcherProps {
  projects: Project[];
  projectId: string;
  setProjectId: (id: string) => void;
  onCreateProject: (id: string, name: string) => Promise<Project | null>;
}

const slug = (name: string) => toProjectId(name.trim().toLowerCase()).replace(/^-+|-+$/g, "");

export default function ProjectSwitcher({ projects, projectId, setProjectId, onCreateProject }: ProjectSwitcherProps) {
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const [newName, setNewName] = useState("");

  const current = projects.find((p) => p.id === projectId);
  const q = filter.trim().toLowerCase();
  const visible = q
    ? projects.filter((p) => p.name.toLowerCase().includes(q) || p.id.toLowerCase().includes(q))
    : projects;

  const close = () => {
    setOpen(false);
    setFilter("");
    setNewName("");
  };

  const submitNew = async (e: React.FormEvent) => {
    e.preventDefault();
    const id = slug(newName);
    if (!id) return;
    const created = await onCreateProject(id, newName.trim());
    if (created) {
      setProjectId(created.id);
      close();
    }
  };

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => (open ? close() : setOpen(true))}
        aria-expanded={open}
        aria-haspopup="listbox"
        className="flex items-center gap-2 h-8 pl-2.5 pr-2 rounded-lg border border-line bg-panel-2 hover:border-line-strong transition-colors cursor-pointer max-w-64"
      >
        {current ? (
          <>
            <Dot id={current.id} size={7} />
            <span className="text-[13px] font-medium text-ink truncate">{current.name}</span>
          </>
        ) : (
          <span className="text-[13px] text-muted">Select project</span>
        )}
        <ChevronsUpDown className="w-3.5 h-3.5 text-muted shrink-0" />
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
            role="dialog"
            aria-label="Switch project"
            className="absolute left-0 top-10 z-50 w-76 rounded-xl bg-panel border border-line-strong shadow-2xl shadow-black/70 overflow-hidden"
            onKeyDown={(e) => e.key === "Escape" && close()}
          >
            <div className="relative p-2 border-b border-line">
              <Search className="absolute left-4.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted pointer-events-none" />
              <input
                autoFocus
                aria-label="Filter projects"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Find a project…"
                className="w-full bg-panel-2 border border-line rounded-lg pl-8 pr-2.5 py-1.5 text-xs focus:border-line-strong"
              />
            </div>

            <div className="max-h-72 overflow-y-auto p-1">
              {visible.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  onClick={() => {
                    setProjectId(p.id);
                    close();
                  }}
                  className="w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg hover:bg-panel-3 text-left transition-colors cursor-pointer"
                >
                  <Dot id={p.id} size={7} />
                  <span className="flex-1 min-w-0">
                    <span className="block text-[13px] font-medium text-ink truncate">{p.name}</span>
                    <span className="block text-[11px] font-mono text-muted truncate">{p.id}</span>
                  </span>
                  {p.id === projectId && <Check className="w-3.5 h-3.5 text-ink shrink-0" />}
                </button>
              ))}
              {visible.length === 0 && (
                <p className="px-3 py-4 text-xs text-muted text-center">
                  {projects.length ? "No matching project" : "No projects yet"}
                </p>
              )}
            </div>

            <form onSubmit={submitNew} className="p-2 border-t border-line bg-panel-2/40">
              <div className="flex items-center gap-1.5">
                <input
                  aria-label="New project name"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  placeholder="New project name"
                  className="flex-1 bg-panel-2 border border-line rounded-lg px-2.5 py-1.5 text-xs focus:border-line-strong"
                />
                <button
                  type="submit"
                  disabled={!slug(newName)}
                  className="btn-accent p-1.5 cursor-pointer disabled:opacity-40"
                  title="Create project"
                  aria-label="Create project"
                >
                  <Plus className="w-3.5 h-3.5" />
                </button>
              </div>
              {slug(newName) && (
                <p className="text-[11px] text-muted px-1 pt-1.5 font-mono truncate">id: {slug(newName)}</p>
              )}
            </form>
          </div>
        </>
      )}
    </div>
  );
}
