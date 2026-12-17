"use client";

import { useState, useCallback } from "react";
import { jwtFetch } from "@/lib/api";
import type { ApiKey } from "@/types";

export function useApiKeys(token: string | null, showNotice: (msg: string) => void) {
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([]);
  const [newKeyName, setNewKeyName] = useState("");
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
    } catch (err) {
      console.error("Error loading keys:", err);
    }
  }, [token]);

  const handleGenerateKey = useCallback(async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newKeyName.trim() || !token) return;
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
      }
    } catch (err) {
      console.error("Error generating API key:", err);
    }
  }, [token, newKeyName, fetchApiKeys]);

  const handleRevokeKey = useCallback(async (id: string) => {
    if (!token) return;
    if (!confirm("Are you sure you want to revoke this API Key? Agents using this key will immediately be blocked.")) return;
    try {
      const res = await jwtFetch(`/api-keys/${id}`, token, { method: "DELETE" });
      if (res.ok) {
        showNotice("API Key revoked successfully.");
        fetchApiKeys();
      }
    } catch (err) {
      console.error("Error revoking API key:", err);
    }
  }, [token, fetchApiKeys, showNotice]);

  const handleCopyToClipboard = useCallback((text: string) => {
    navigator.clipboard.writeText(text);
    setCopied(true);
    showNotice("Key copied to clipboard!");
  }, [showNotice]);

  return {
    apiKeys,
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
