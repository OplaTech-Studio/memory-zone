"use client";

import React from "react";
import {
  Waypoints,
  ListTree,
  ScrollText,
  BookOpen,
  FileCode2,
  History,
  Orbit,
  KeyRound,
  FolderCog,
  LogOut,
  X,
} from "lucide-react";
import type { TabKey } from "@/types";
import { projectColor } from "@/lib/projectId";

const SIDEBAR_WIDTH = 224;

export const NAV: { label: string; items: { tab: TabKey; icon: React.ElementType; label: string; hint: string }[] }[] = [
  {
    label: "Memory",
    items: [
      { tab: "graph", icon: Waypoints, label: "Graph", hint: "Explore entities and how they connect" },
      { tab: "memories", icon: ListTree, label: "Facts", hint: "Every extracted relationship, auditable" },
      { tab: "episodes", icon: ScrollText, label: "Episodes", hint: "Raw ingested source logs" },
      { tab: "knowledge", icon: BookOpen, label: "Knowledge Base", hint: "Documents your agents can read" },
      { tab: "sagas", icon: History, label: "Sagas", hint: "Rolling session summaries" },
      { tab: "communities", icon: Orbit, label: "Communities", hint: "Clusters of related entities" },
    ],
  },
  {
    label: "Code",
    items: [
      { tab: "code", icon: FileCode2, label: "Code Index", hint: "Synced repository checkouts and semantic code search" },
    ],
  },
  {
    label: "Workspace",
    items: [
      { tab: "keys", icon: KeyRound, label: "API Keys & Connect", hint: "Connect kode CLI and MCP clients" },
      { tab: "projects", icon: FolderCog, label: "Projects", hint: "Create, rename, flush, delete" },
    ],
  },
];

function Dot({ id, size = 7 }: { id: string; size?: number }) {
  const c = projectColor(id);
  return (
    <span
      aria-hidden="true"
      className="rounded-full shrink-0"
      style={{ width: size, height: size, backgroundColor: c }}
    />
  );
}

interface SidebarProps {
  activeTab: TabKey;
  setActiveTab: (v: TabKey) => void;
  username: string | null;
  handleLogout: () => void;
  mobileOpen?: boolean;
  onCloseMobile?: () => void;
}

export default function Sidebar({
  activeTab,
  setActiveTab,
  username,
  handleLogout,
  mobileOpen = false,
  onCloseMobile,
}: SidebarProps) {
  const select = (tab: TabKey) => {
    setActiveTab(tab);
    onCloseMobile?.();
  };

  const navContent = (
    <div className="flex flex-col h-full bg-panel border-r border-line">
      <div className="h-12 px-4 flex items-center justify-between border-b border-line shrink-0">
        <div className="flex items-center gap-2.5 min-w-0">
          <span
            aria-hidden="true"
            className="size-5 rounded-[5px] bg-ink text-canvas flex items-center justify-center text-[11px] font-mono font-semibold shrink-0"
          >
            M
          </span>
          <span className="text-[13px] font-semibold tracking-tight text-ink truncate">
            Memory Zone
          </span>
        </div>
        {onCloseMobile && (
          <button
            type="button"
            onClick={onCloseMobile}
            aria-label="Close navigation"
            className="lg:hidden p-1 rounded-md text-muted hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        )}
      </div>

      <nav aria-label="Primary" className="flex-1 overflow-y-auto px-2.5 py-3 space-y-5">
        {NAV.map((section) => (
          <div key={section.label} className="space-y-0.5">
            <div className="px-2.5 pb-1.5 text-[11px] font-medium text-muted">
              {section.label}
            </div>
            {section.items.map(({ tab, icon: Icon, label }) => {
              const active = activeTab === tab;
              return (
                <button
                  key={tab}
                  type="button"
                  onClick={() => select(tab)}
                  aria-current={active ? "page" : undefined}
                  className={`relative w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded-lg text-[13px] transition-colors cursor-pointer ${
                    active
                      ? "bg-panel-3 text-ink font-medium"
                      : "text-muted hover:text-ink hover:bg-panel-2"
                  }`}
                >
                  {active && (
                    <span
                      aria-hidden="true"
                      className="absolute left-0 top-1.5 bottom-1.5 w-[2px] rounded-full bg-ink"
                    />
                  )}
                  <Icon className={`w-4 h-4 shrink-0 ${active ? "text-ink" : "text-muted"}`} />
                  <span className="truncate">{label}</span>
                </button>
              );
            })}
          </div>
        ))}
      </nav>

      <div className="p-2.5 border-t border-line flex items-center justify-between gap-2 shrink-0">
        <div className="flex items-center gap-2 min-w-0 px-1.5">
          <span
            aria-hidden="true"
            className="size-6 rounded-full bg-panel-3 border border-line-strong flex items-center justify-center text-[11px] font-medium text-ink-2 shrink-0"
          >
            {username ? username[0].toUpperCase() : "U"}
          </span>
          <span className="text-xs text-ink-2 truncate">{username ?? "User"}</span>
        </div>
        <button
          type="button"
          onClick={handleLogout}
          className="p-1.5 rounded-md text-muted hover:text-red-400 hover:bg-red-500/10 transition-colors cursor-pointer shrink-0"
          title="Sign out"
          aria-label="Sign out"
        >
          <LogOut className="w-3.5 h-3.5" />
        </button>
      </div>
    </div>
  );

  return (
    <>
      <aside
        className="hidden lg:block fixed inset-y-0 left-0 z-30"
        style={{ width: SIDEBAR_WIDTH }}
      >
        {navContent}
      </aside>

      {mobileOpen && (
        <div className="lg:hidden fixed inset-0 z-50 flex">
          <button
            type="button"
            aria-label="Close navigation"
            onClick={onCloseMobile}
            className="fixed inset-0 bg-black/60 cursor-default"
          />
          <aside className="relative z-10 w-60 max-w-[80vw] h-full">
            {navContent}
          </aside>
        </div>
      )}
    </>
  );
}

export { SIDEBAR_WIDTH, Dot };
