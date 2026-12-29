"use client";

import { useState, useCallback } from "react";
import { NO_CONNECTION, errorText, jwtFetch } from "@/lib/api";
import type { Project } from "@/types";

/** The project list and every change to it. Each mutation re-fetches the list. */
export function useProjects(token: string | null, showNotice: (msg: string) => void) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [listState, setListState] = useState<"loading" | "ready" | "failed">("loading");

  /** Loads the list and returns it, or null when it could not be loaded. */
  const fetchProjects = useCallback(async (): Promise<Project[] | null> => {
    if (!token) return null;
    try {
      const res = await jwtFetch("/projects", token);
      if (res.ok) {
        const data: Project[] = (await res.json()) || [];
        setProjects(data);
        setListState("ready");
        return data;
      }
    } catch (err) {
      console.error("Error loading projects:", err);
    }
    setListState("failed");
    return null;
  }, [token]);

  /** Runs one request; on success re-fetches and returns the body, on failure shows why. */
  const mutate = useCallback(
    async (path: string, init: RequestInit & { headers?: Record<string, string> }, failMsg: string) => {
      try {
        const res = await jwtFetch(path, token, init);
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          showNotice(errorText(body.detail, failMsg));
          return null;
        }
        await fetchProjects();
        return body;
      } catch {
        showNotice(NO_CONNECTION);
        return null;
      }
    },
    [token, fetchProjects, showNotice],
  );

  const createProject = useCallback(
    async (id: string, name: string): Promise<Project | null> =>
      mutate("/projects", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id, name: name || id }),
      }, "Could not create the project. Try again."),
    [mutate],
  );

  const renameProject = useCallback(
    async (id: string, name: string) =>
      mutate(`/projects/${id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      }, "Could not rename the project. Try again."),
    [mutate],
  );

  // The backend wants ?confirm=<id> repeated: the destructive value is in the path, and there
  // is no undo and no backup.
  const flushProject = useCallback(
    async (id: string) =>
      mutate(`/projects/${id}/memory?confirm=${encodeURIComponent(id)}`, { method: "DELETE" },
        "Could not clear the memory of this project. Try again."),
    [mutate],
  );

  const deleteProject = useCallback(
    async (id: string) =>
      mutate(`/projects/${id}?confirm=${encodeURIComponent(id)}`, { method: "DELETE" },
        "Could not delete the project. Try again."),
    [mutate],
  );

  return { projects, listState, fetchProjects, createProject, renameProject, flushProject, deleteProject };
}
