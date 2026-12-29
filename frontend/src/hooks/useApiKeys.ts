"use client";

import { useState, useCallback } from "react";
import { NO_CONNECTION, jwtFetch } from "@/lib/api";
import type { ApiKey } from "@/types";

export function useApiKeys(token: string | null, showNotice: (msg: string) => void) {
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([]);
  const [loadFailed, setLoadFailed] = useState(false);
  const [newKeyName, setNewKeyName] = useState("");
  const [creating, setCreating] = useState(false);
  const [oneTimeSecret, setOneTimeSecret] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const fetchApiKeys = useCallback(async () => {
    if (!token) return;
    try {
      const res = await jwtFetch("/api-keys", token);
      if (res.ok) {
        const data = await res.json();
        setApiKeys(data || []);
      }
      setLoadFailed(!res.ok);
    } catch (err) {
      setLoadFailed(true);
      console.error("Error loading keys:", err);
    }
  }, [token]);

  const handleGenerateKey = useCallback(async (e: React.FormEvent) => {
    e.preventDefault();
    // A second click would make a second key, whose secret nobody ever sees.
    if (!newKeyName.trim() || !token || creating) return;
    setCreating(true);
    try {
      const res = await jwtFetch("/api-keys", token, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: newKeyName }),
      });
      if (res.ok) {
        const data = await res.json();
        setNewKeyName("");
        setOneTimeSecret(data.raw_key);
        setCopied(false);
        fetchApiKeys();
      } else {
        showNotice("Could not create the key. Try again.");
      }
    } catch {
      showNotice(NO_CONNECTION);
    } finally {
      setCreating(false);
    }
  }, [token, newKeyName, creating, fetchApiKeys, showNotice]);

  /** Returns whether the key is revoked. */
  const handleRevokeKey = useCallback(async (id: string): Promise<boolean> => {
    try {
      const res = await jwtFetch(`/api-keys/${id}`, token, { method: "DELETE" });
      const gone = res.ok || res.status === 404; // 404: revoked before, in another tab
      showNotice(gone ? "Key revoked." : "Could not revoke the key. Try again.");
      if (gone) await fetchApiKeys();
      return gone;
    } catch {
      showNotice(NO_CONNECTION);
      return false;
    }
  }, [token, fetchApiKeys, showNotice]);

  const handleCopyToClipboard = useCallback(async (text: string) => {
    try {
      // Absent on a page served over plain http, and the key is shown only this once.
      await navigator.clipboard.writeText(text);
      setCopied(true);
      showNotice("Key copied.");
    } catch {
      showNotice("Could not copy the key. Select it and copy it by hand.");
    }
  }, [showNotice]);

  return {
    apiKeys,
    creating,
    loadFailed,
    newKeyName,
    setNewKeyName,
    oneTimeSecret,
    setOneTimeSecret,
    copied,
    setCopied,
    fetchApiKeys,
    handleGenerateKey,
    handleRevokeKey,
    handleCopyToClipboard,
  };
}
