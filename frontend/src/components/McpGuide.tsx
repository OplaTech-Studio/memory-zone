"use client";

import { useState } from "react";
import { API_BASE, mcpUrl as getMcpUrl } from "@/lib/api";
import { TOKEN_CLASS, tokenizeCodeLine } from "@/lib/highlightCode";

type ClientKey = "kode" | "claudeCode" | "claude" | "cursor" | "codex" | "antigravity" | "hooks";

const KEY_PLACEHOLDER = "zp_live_YOUR_API_KEY_HERE";

interface McpGuideProps {
  dashboardApiKey: string;
  projectId: string;
}

export default function McpGuide({ dashboardApiKey, projectId }: McpGuideProps) {
  const [activeClient, setActiveClient] = useState<ClientKey>("kode");
  const [copyState, setCopyState] = useState<"copied" | "failed" | null>(null);
  // The page forgets a new key when its window closes, which is when the setup gets copied.
  const [newKey, setNewKey] = useState("");
  if (dashboardApiKey && dashboardApiKey !== newKey) setNewKey(dashboardApiKey);

  const mcpUrl = getMcpUrl();
  const serverOrigin = API_BASE || (typeof window === "undefined" ? "" : window.location.origin);
  const keyForConfig = newKey || KEY_PLACEHOLDER;

  const configs: Record<
    ClientKey,
    { label: string; how: string; place: string; lang: string; code: string; check?: string }
  > = {
    kode: {
      label: "kode",
      how: "Put the first part into config.yaml and the last line into .env, which keeps the key out of the config.",
      place: "~/.kode/config.yaml and ~/.kode/.env",
      lang: "yaml",
      check: "Run /memory in kode to see whether it is connected. kode picks the project of each repository by itself.",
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
      label: "Claude Code",
      how: "Run this in the repository. It connects that repository only, so repeat it in the next one with its own project.",
      place: "Terminal, in the repository",
      lang: "sh",
      check: "Run /mcp in Claude Code to see whether it is connected.",
      code: `claude mcp add --transport http memory-zone "${mcpUrl}" \\
  --header "Authorization: Bearer ${keyForConfig}" \\
  --header "X-Zep-Project-Id: ${projectId}"`,
    },
    claude: {
      label: "Claude Desktop",
      how: "Add this to the file, then restart Claude Desktop. It starts the connection with npx, so Node.js has to be installed.",
      place: "~/Library/Application Support/Claude/claude_desktop_config.json",
      lang: "json",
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
      label: "Cursor",
      how: "Add this to the file, or add a server in Cursor under Settings, MCP, Add Server.",
      place: "~/.cursor/mcp.json",
      lang: "json",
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
      label: "Codex",
      how: "Add this to the file in a repository that Codex trusts, or to ~/.codex/config.toml for all of them. Then run the export line in the shell that starts codex.",
      place: ".codex/config.toml",
      lang: "toml",
      code: `[mcp_servers.memory-zone]
url = "${mcpUrl}"
bearer_token_env_var = "MZ_API_KEY"
http_headers = { "X-Zep-Project-Id" = "${projectId}" }

# In the shell that starts codex:
# export MZ_API_KEY=${keyForConfig}`,
    },
    antigravity: {
      label: "Antigravity",
      how: "Open Settings, MCP, Add Server in Antigravity and paste this.",
      place: "Settings, MCP, Add Server",
      lang: "json",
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
      label: "Hooks",
      how: "Saves every commit and keeps the code index current, without MCP. With part 3, Claude Code also starts with what memory knows and saves its last answer. Run parts 1 and 2 in the repository; part 3 goes into ~/.claude/settings.json.",
      place: "Terminal, in the repository",
      lang: "sh",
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
  const needsProject = activeClient !== "kode";

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(active.code);
      setCopyState("copied");
      setTimeout(() => setCopyState(null), 2000);
    } catch {
      setCopyState("failed"); // browsers offer no clipboard to a page served over plain http
    }
  };

  return (
    <div className="bg-panel border border-line rounded-xl overflow-hidden">
      <div className="px-5 py-4 border-b border-line">
        <h2 className="text-sm font-semibold text-ink">2. Connect an agent</h2>
        <p className="text-xs text-muted mt-0.5">Choose yours, copy its setup and paste it where it belongs.</p>
      </div>

      <div className="p-5 space-y-4">
        <div role="group" aria-label="Agent" className="flex flex-wrap gap-1.5">
          {(Object.keys(configs) as ClientKey[]).map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={activeClient === key}
              onClick={() => {
                setActiveClient(key);
                setCopyState(null);
              }}
              className={`px-2.5 py-1 rounded-lg border text-xs font-medium transition-colors cursor-pointer ${
                activeClient === key
                  ? "bg-ink border-ink text-canvas"
                  : "bg-panel-2 border-line text-ink-2 hover:text-ink hover:border-line-strong"
              }`}
            >
              {configs[key].label}
            </button>
          ))}
        </div>

        <p className="text-xs text-ink-2 leading-relaxed">{active.how}</p>
        {newKey ? (
          <p className="text-xs text-emerald-400">Your new key is already filled in. There is nothing to replace.</p>
        ) : (
          <p className="text-xs text-muted leading-relaxed">
            A key you create in step 1 is filled in here. If you have one already, put it in place of{" "}
            <code className="font-mono text-ink-2">{KEY_PLACEHOLDER}</code>.
          </p>
        )}

        {needsProject && !projectId && (
          <p className="text-xs text-amber-300 bg-amber-500/10 border border-amber-500/25 rounded-lg px-3 py-2">
            No project is chosen. Choose or create one at the top of the page first, or this setup will not work.
          </p>
        )}

        <div className="border border-line rounded-lg overflow-hidden">
          <div className="flex items-center justify-between gap-3 pl-4 pr-2 py-1.5 bg-panel-2 border-b border-line">
            <span className="text-[11px] text-muted break-words min-w-0">{active.place}</span>
            <button
              type="button"
              onClick={handleCopy}
              className="btn-second px-2.5 py-1 text-xs shrink-0 cursor-pointer"
            >
              {copyState === "copied" ? "Copied" : "Copy"}
            </button>
          </div>
          <pre className="bg-canvas p-4 text-xs font-mono overflow-x-auto leading-relaxed">
            <code>
              {active.code.split("\n").map((line, i) => {
                const tokens = tokenizeCodeLine(line, active.lang);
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

        {copyState === "failed" && (
          <p role="alert" className="text-xs text-red-300">
            Could not copy. Select the text above and copy it yourself.
          </p>
        )}

        {(active.check || projectId) && (
          <p className="text-xs text-muted leading-relaxed">
            {active.check} {needsProject && projectId && "This setup is for the project chosen at the top of the page."}
          </p>
        )}

        <p className="text-xs text-muted leading-relaxed pt-4 border-t border-line">
          Any other MCP client works too. Point it at{" "}
          <code className="font-mono text-ink-2 break-words">{mcpUrl}</code> with the headers from the Cursor setup.
        </p>
      </div>
    </div>
  );
}
