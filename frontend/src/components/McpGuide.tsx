"use client";

import { useState } from "react";
import { Terminal, Code, Copy, Check, ShieldAlert } from "lucide-react";

import { API_BASE, mcpUrl as getMcpUrl } from "@/lib/api";
import { TOKEN_CLASS, tokenizeCodeLine } from "@/lib/highlightCode";

type ClientKey = "kode" | "claudeCode" | "claude" | "cursor" | "codex" | "antigravity" | "hooks";

interface McpGuideProps {
  dashboardApiKey: string;
  projectId: string;
}

export default function McpGuide({ dashboardApiKey, projectId }: McpGuideProps) {
  const [activeClient, setActiveClient] = useState<ClientKey>("kode");
  const [copied, setCopied] = useState(false);

  const mcpUrl = getMcpUrl();
  const serverOrigin = API_BASE || (typeof window === "undefined" ? "" : window.location.origin);
  const keyForConfig = dashboardApiKey || "zp_live_YOUR_API_KEY_HERE";

  const configs: Record<
    ClientKey,
    { title: string; description: string; fileLocation: string; code: string }
  > = {
    kode: {
      title: "kode CLI (Memory + Code Index)",
      description:
        "Sync temporal memory and per-checkout AST code chunks from kode CLI. Store the key in ~/.kode/.env — never inside config.yaml.",
      fileLocation: "~/.kode/config.yaml + ~/.kode/.env",
      code: `# ~/.kode/config.yaml
remote:
  mode: sync
  url: "${serverOrigin}"
  api_key_env: KODE_REMOTE_API_KEY
  sync_timeout: 3s

# ~/.kode/.env
KODE_REMOTE_API_KEY=${keyForConfig}`,
    },
    claudeCode: {
      title: "Claude Code",
      description:
        "Run this in the repository. It connects that repository only, because one connection serves one project.",
      fileLocation: "Terminal, in the repository",
      code: `claude mcp add --transport http memory-zone "${mcpUrl}" \\
  --header "Authorization: Bearer ${keyForConfig}" \\
  --header "X-Zep-Project-Id: ${projectId}"`,
    },
    claude: {
      title: "Claude Desktop",
      description:
        "Claude Desktop starts MCP servers over stdio, so mcp-remote bridges the HTTP endpoint. Your key and project travel as headers.",
      fileLocation: "~/Library/Application Support/Claude/claude_desktop_config.json",
      code: `{
  "mcpServers": {
    "memory-zone": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote", "${mcpUrl}",
        "--header", "Authorization: Bearer ${keyForConfig}",
        "--header", "X-Zep-Project-Id: ${projectId}"
      ]
    }
  }
}`,
    },
    cursor: {
      title: "Cursor",
      description: "Add an MCP server in ~/.cursor/mcp.json (or Settings -> MCP -> Add Server).",
      fileLocation: "~/.cursor/mcp.json",
      code: `{
  "mcpServers": {
    "memory-zone": {
      "url": "${mcpUrl}",
      "headers": {
        "Authorization": "Bearer ${keyForConfig}",
        "X-Zep-Project-Id": "${projectId}"
      }
    }
  }
}`,
    },
    codex: {
      title: "Codex CLI",
      description:
        "Add this to the config of a trusted repository, or to ~/.codex/config.toml for all of them, and export the key as MZ_API_KEY.",
      fileLocation: ".codex/config.toml",
      code: `[mcp_servers.memory-zone]
url = "${mcpUrl}"
bearer_token_env_var = "MZ_API_KEY"
http_headers = { "X-Zep-Project-Id" = "${projectId}" }

# In the shell that starts codex:
# export MZ_API_KEY=${keyForConfig}`,
    },
    antigravity: {
      title: "Antigravity",
      description:
        "Open Settings -> MCP -> Add Server, point it at the endpoint below, and set your key/project as headers.",
      fileLocation: "Antigravity -> Settings -> MCP",
      code: `{
  "mcpServers": {
    "memory-zone": {
      "url": "${mcpUrl}",
      "headers": {
        "Authorization": "Bearer ${keyForConfig}",
        "X-Zep-Project-Id": "${projectId}"
      }
    }
  }
}`,
    },
    hooks: {
      title: "Hooks (Git + Claude Code Auto-Sync)",
      description:
        "Zero-effort background sync: Git post-commit/post-checkout updates the AST code graph and logs commits; Claude Code SessionStart/Stop injects unified context and saves session summaries.",
      fileLocation: "~/.config/memory-zone/env + .git/hooks + ~/.claude/settings.json",
      code: `# 1. Store credentials (0600) + download zero-dep Python 3 hook script
mkdir -p ~/.config/memory-zone ~/.local/bin && chmod 700 ~/.config/memory-zone
cat > ~/.config/memory-zone/env <<'EOF'
MZ_URL=${serverOrigin}
MZ_API_KEY=${keyForConfig}
MZ_PROJECT_ID=${projectId}
EOF
chmod 600 ~/.config/memory-zone/env
curl -fsSL "${serverOrigin}/hooks/mz_auto_hook.py" -o ~/.local/bin/mz_auto_hook.py
chmod +x ~/.local/bin/mz_auto_hook.py

# 2. Install non-blocking Git post-commit & post-checkout hooks in your repo
python3 ~/.local/bin/mz_auto_hook.py install-git --project-id "${projectId}"

# 3. Optional: add SessionStart + Stop hooks to ~/.claude/settings.json
# "hooks": {
#   "SessionStart": [{"hooks": [{"type": "command", "command": "python3 ~/.local/bin/mz_auto_hook.py claude-session-start"}]}],
#   "Stop": [{"hooks": [{"type": "command", "command": "python3 ~/.local/bin/mz_auto_hook.py claude-stop"}]}]
# }`,
    },
  };

  const active = configs[activeClient];

  const handleCopy = () => {
    navigator.clipboard.writeText(active.code);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line">
        <h2 className="text-sm font-semibold text-ink">Connect clients</h2>
        <p className="text-xs text-muted mt-0.5">
          Sync kode CLI directly or point an MCP client at{" "}
          <code className="font-mono text-ink-2">{mcpUrl}</code>
        </p>
      </div>

      <div className="p-5 space-y-4">
        <div className="flex flex-wrap gap-0.5 p-0.5 bg-panel-2 border border-line rounded-lg w-fit">
          {(Object.keys(configs) as ClientKey[]).map((key) => (
            <button
              key={key}
              type="button"
              onClick={() => setActiveClient(key)}
              className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors cursor-pointer ${
                activeClient === key
                  ? "bg-ink text-canvas"
                  : "text-muted hover:text-ink"
              }`}
            >
              {configs[key].title.split(" (")[0].replace(" CLI", "")}
            </button>
          ))}
        </div>

        <div className="space-y-1.5">
          <h3 className="font-medium text-xs text-ink flex items-center gap-1.5">
            <Terminal className="w-3.5 h-3.5 text-muted" aria-hidden="true" />
            {active.title}
          </h3>
          <p className="text-xs text-muted leading-relaxed">{active.description}</p>
          <div className="inline-flex items-center gap-1.5 bg-panel-2 border border-line px-2 py-1 rounded text-[11px] font-mono text-ink-2">
            <Code className="w-3 h-3 text-muted" aria-hidden="true" />
            {active.fileLocation}
          </div>
        </div>

        <div className="relative">
          <button
            type="button"
            onClick={handleCopy}
            aria-label="Copy MCP configuration"
            className="absolute right-2.5 top-2.5 p-1.5 bg-panel-2 hover:bg-panel-3 rounded-md text-muted hover:text-ink transition-colors cursor-pointer border border-line-strong"
            title="Copy configuration"
          >
            {copied ? (
              <Check className="w-3.5 h-3.5 text-emerald-400" />
            ) : (
              <Copy className="w-3.5 h-3.5" />
            )}
          </button>
          <pre className="bg-canvas border border-line rounded-lg p-4 pr-11 text-xs font-mono overflow-x-auto max-h-[260px] leading-relaxed">
            <code>
              {active.code.split("\n").map((line, i) => {
                const lang =
                  activeClient === "kode"
                    ? "yaml"
                    : activeClient === "codex"
                      ? "toml"
                      : activeClient === "hooks" || activeClient === "claudeCode"
                        ? "sh"
                        : "json";
                const tokens = tokenizeCodeLine(line, lang);
                return (
                  <span key={i} className="block">
                    {tokens.length === 0
                      ? "\u00a0"
                      : tokens.map((tok, ti) => (
                          <span key={ti} className={TOKEN_CLASS[tok.kind]}>
                            {tok.text}
                          </span>
                        ))}
                  </span>
                );
              })}
            </code>
          </pre>
        </div>

        {!dashboardApiKey && (
          <p className="text-xs text-amber-300 bg-amber-500/10 border border-amber-500/25 rounded-lg px-3 py-2">
            Generate a key on the left, then paste it in place of the placeholder above.
          </p>
        )}

        <div className="flex items-start gap-2 text-[11px] text-muted leading-relaxed">
          <ShieldAlert className="w-3.5 h-3.5 text-amber-400 shrink-0 mt-0.5" aria-hidden="true" />
          <p>
            Treat this config like a password — the key rides on every request and reads every
            project. Revoke it on the left if it leaks.
          </p>
        </div>
      </div>
    </div>
  );
}
