"use client";

import React, { useSyncExternalStore } from "react";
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
import { useLayer } from "@/hooks/useLayer";
import { chooseAppearance, chosenAppearance, onAppearance, type Appearance } from "@/lib/appearance";
import type { TabKey } from "@/types";

const SIDEBAR_WIDTH = 224;

export const NAV: { label: string; items: { tab: TabKey; icon: React.ElementType; label: string; hint: string }[] }[] = [
  {
    label: "Memory",
    items: [
      { tab: "graph", icon: Waypoints, label: "Graph", hint: "What your agents know, drawn as a map" },
      { tab: "memories", icon: ListTree, label: "Facts", hint: "What your agents know, and where it comes from" },
      { tab: "episodes", icon: ScrollText, label: "Episodes", hint: "What agents and people sent, word for word" },
      { tab: "knowledge", icon: BookOpen, label: "Knowledge Base", hint: "Documents your agents learn from" },
      { tab: "sagas", icon: History, label: "Sagas", hint: "A short summary of each session and document" },
      { tab: "communities", icon: Orbit, label: "Communities", hint: "Groups of things that belong together, summed up" },
    ],
  },
  {
    label: "Code",
    items: [
      { tab: "code", icon: FileCode2, label: "Code Index", hint: "Your repositories, searchable by meaning" },
    ],
  },
  {
    label: "Workspace",
    items: [
      { tab: "keys", icon: KeyRound, label: "API Keys & Connect", hint: "Give an agent access to this memory" },
      { tab: "projects", icon: FolderCog, label: "Projects", hint: "One memory for each codebase or topic" },
    ],
  },
];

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
  const appearance = useSyncExternalStore(onAppearance, chosenAppearance, () => "dark");
  const box = useLayer(mobileOpen, () => onCloseMobile?.());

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
            className="size-5 rounded-[5px] bg-ink text-canvas flex items-center justify-center text-[0.6875rem] font-mono font-semibold shrink-0"
          >
            M
          </span>
          <span className="text-[0.8125rem] font-semibold tracking-tight text-ink truncate">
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
            <div className="px-2.5 pb-1.5 text-[0.6875rem] font-medium text-muted">
              {section.label}
            </div>
            {section.items.map(({ tab, icon: Icon, label, hint }) => {
              const active = activeTab === tab;
              return (
                <button
                  key={tab}
                  type="button"
                  onClick={() => select(tab)}
                  aria-current={active ? "page" : undefined}
                  title={hint}
                  className={`relative w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded-lg text-[0.8125rem] transition-colors cursor-pointer ${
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

      <label className="px-4 py-2 border-t border-line flex items-center justify-between gap-2 text-xs text-muted shrink-0">
        Appearance
        <select
          value={appearance}
          onChange={(e) => chooseAppearance(e.target.value as Appearance)}
          className="h-7 bg-panel-2 border border-line rounded-lg px-1.5 text-xs text-ink cursor-pointer"
        >
          <option value="system">System</option>
          <option value="light">Light</option>
          <option value="dark">Dark</option>
        </select>
      </label>

      <div className="p-2.5 border-t border-line flex items-center justify-between gap-2 shrink-0">
        <div className="flex items-center gap-2 min-w-0 px-1.5">
          <span
            aria-hidden="true"
            className="size-6 rounded-full bg-panel-3 border border-line-strong flex items-center justify-center text-[0.6875rem] font-medium text-ink-2 shrink-0"
          >
            {username ? Array.from(username)[0].toUpperCase() : "U"}
          </span>
          <span className="text-xs text-ink-2 truncate">{username ?? "User"}</span>
        </div>
        <button
          type="button"
          onClick={handleLogout}
          className="p-1.5 rounded-md text-muted hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer shrink-0"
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
        <div ref={box} className="lg:hidden fixed inset-0 z-50 flex">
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
