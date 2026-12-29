"use client";

import { useState, useCallback, useEffect } from "react";
import { API_BASE, NO_CONNECTION, SESSION_EXPIRED_EVENT, endSession, errorText } from "@/lib/api";

export function useAuth() {
  /** false until the browser was asked for a session: who has one must not see the sign-in form first. */
  const [ready, setReady] = useState(false);
  const [token, setToken] = useState<string | null>(null);
  const [username, setUsername] = useState<string | null>(null);
  const [loginUsername, setLoginUsername] = useState("");
  const [loginPassword, setLoginPassword] = useState("");
  const [loginError, setLoginError] = useState<string | null>(null);

  const handleLogin = useCallback(async (e: React.FormEvent) => {
    e.preventDefault();
    setLoginError(null);
    try {
      const res = await fetch(`${API_BASE}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: loginUsername, password: loginPassword }),
      });
      if (res.ok) {
        const data = await res.json();
        setToken(data.access_token);
        setUsername(data.username);
        localStorage.setItem("username", data.username);
        localStorage.setItem("token", data.access_token); // last: the other tabs read both now
        setLoginPassword("");
      } else {
        const errData = await res.json().catch(() => ({}));
        const why = res.status === 422 // longer than any name or password can be
          ? "Incorrect username or password"
          : "Could not sign in. Try again in a few minutes.";
        setLoginError(errorText(errData.detail, why));
      }
    } catch {
      setLoginError(NO_CONNECTION);
    }
  }, [loginUsername, loginPassword]);

  const forgetSession = useCallback(() => {
    setToken(null);
    setUsername(null);
    localStorage.removeItem("token");
    localStorage.removeItem("username");
  }, []);

  const handleLogout = useCallback(() => {
    if (token) void endSession(token);
    forgetSession();
  }, [forgetSession, token]);

  // Restore an existing session only — every visitor must sign in explicitly. All tabs share it: a
  // sign-out in one must not leave the memory on screen in the others.
  useEffect(() => {
    const read = () => {
      setToken(localStorage.getItem("token"));
      setUsername(localStorage.getItem("username"));
      setReady(true);
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === "token" || e.key === null) read(); // null: everything was cleared
    };
    read();
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, []);

  // The server rejected our JWT: back to the login screen rather than a dashboard that
  // looks alive but cannot act.
  useEffect(() => {
    const onExpired = (e: Event) => {
      // A slow answer to a request of the session before says nothing about this one.
      if ((e as CustomEvent).detail !== token) return;
      forgetSession();
      setLoginError("Your session has expired. Sign in again.");
    };
    window.addEventListener(SESSION_EXPIRED_EVENT, onExpired);
    return () => window.removeEventListener(SESSION_EXPIRED_EVENT, onExpired);
  }, [forgetSession, token]);

  return {
    ready,
    token,
    username,
    loginUsername,
    setLoginUsername,
    loginPassword,
    setLoginPassword,
    loginError,
    handleLogin,
    handleLogout,
  };
}
