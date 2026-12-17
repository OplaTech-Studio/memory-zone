"use client";

import React from "react";
import { ArrowRight } from "lucide-react";

interface LoginProps {
  handleLogin: (e: React.FormEvent) => Promise<void>;
  loginUsername: string;
  setLoginUsername: (v: string) => void;
  loginPassword: string;
  setLoginPassword: (v: string) => void;
  loginError: string | null;
}

const field =
  "w-full bg-panel-2 border border-line rounded-lg px-3 py-2 text-sm text-ink focus:border-line-strong transition-colors";

export default function Login({
  handleLogin,
  loginUsername,
  setLoginUsername,
  loginPassword,
  setLoginPassword,
  loginError,
}: LoginProps) {
  return (
    <main className="min-h-screen flex items-center justify-center p-6 bg-canvas text-ink font-sans">
      <div className="w-full max-w-[360px] space-y-6">
        <div className="space-y-1.5">
          <div className="flex items-center gap-2.5 mb-4">
            <span
              aria-hidden="true"
              className="size-6 rounded-[6px] bg-ink text-canvas flex items-center justify-center text-xs font-mono font-semibold"
            >
              M
            </span>
            <span className="text-sm font-semibold tracking-tight text-ink">Memory Zone</span>
          </div>
          <h1 className="text-xl font-semibold tracking-tight text-ink">Sign in</h1>
          <p className="text-xs text-muted leading-relaxed">
            Inspect project memory graphs, auditable facts, and uploaded documents.
          </p>
        </div>

        <form
          onSubmit={handleLogin}
          className="bg-panel border border-line rounded-xl p-5 space-y-4"
        >
          {loginError && (
            <div
              role="alert"
              className="px-3 py-2 bg-red-500/10 border border-red-500/25 text-red-300 text-xs rounded-lg"
            >
              {loginError}
            </div>
          )}

          <label className="block space-y-1.5">
            <span className="text-xs font-medium text-ink-2">Username</span>
            <input
              type="text"
              required
              value={loginUsername}
              onChange={(e) => setLoginUsername(e.target.value)}
              className={field}
              placeholder="admin"
              autoComplete="username"
            />
          </label>

          <label className="block space-y-1.5">
            <span className="text-xs font-medium text-ink-2">Password</span>
            <input
              type="password"
              required
              value={loginPassword}
              onChange={(e) => setLoginPassword(e.target.value)}
              className={field}
              placeholder="Enter password"
              autoComplete="current-password"
            />
          </label>

          <button
            type="submit"
            className="btn-accent w-full py-2.5 text-sm flex items-center justify-center gap-2 cursor-pointer"
          >
            <span>Sign in</span>
            <ArrowRight className="w-3.5 h-3.5" aria-hidden="true" />
          </button>
        </form>
      </div>
    </main>
  );
}
