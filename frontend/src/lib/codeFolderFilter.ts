// Client-side path normalisation, secret/build-artefact filtering, and deterministic tree_id
// derivation for indexing a local folder from the browser without kode CLI.

export const MAX_BROWSER_CODE_FILE_BYTES = 512 * 1024;

const IGNORED_DIRS = new Set([
  ".git",
  "node_modules",
  ".next",
  "out",
  "dist",
  "build",
  "target",
  ".venv",
  "venv",
  "__pycache__",
  ".pytest_cache",
  ".mypy_cache",
  ".ruff_cache",
  ".turbo",
  "vendor",
  "coverage",
  ".idea",
  ".vscode",
]);

const SKIPPED_FILENAMES = new Set([
  "package-lock.json",
  "pnpm-lock.yaml",
  "yarn.lock",
  "bun.lockb",
  "cargo.lock",
  "poetry.lock",
  "uv.lock",
  "go.sum",
  ".ds_store",
]);

const ALLOWED_EXTENSIONS = new Set([
  ".go",
  ".ts",
  ".tsx",
  ".mts",
  ".cts",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  ".py",
  ".pyi",
  ".rs",
  ".sh",
  ".bash",
  ".zsh",
  ".sql",
  ".md",
  ".mdx",
  ".yaml",
  ".yml",
  ".toml",
  ".json",
]);

const SECRET_REGEXES: RegExp[] = [
  /^\.env(\..+)?$/i,
  /^\.envrc$/i,
  /^\.env[-_]local$/i,
  /^\.env-sample$/i,
  /^\.environment$/i,
  /^credentials(\..+)?$/i,
  /^\.git-credentials$/i,
  /\.(pem|key|p12|pfx|jks|keystore|secret|secrets)$/i,
  /^id_(rsa|ed25519).*$/i,
  /\.tfstate(\..+)?$/i,
  /\.tfvars$/i,
  /^\.(pgpass|htpasswd|netrc|npmrc|pypirc)$/i,
  /^kubeconfig$/i,
  /^secrets\..+$/i,
];

/** Strip the outer selected folder segment from a browser webkitRelativePath. */
export function normalizePickedCodePath(webkitRelativePath: string, fallbackName = ""): string {
  const raw = (webkitRelativePath || fallbackName).replace(/\\/g, "/").replace(/^\/+/, "").trim();
  if (!raw) return "";
  const parts = raw.split("/").filter(Boolean);
  if (parts.length <= 1) return parts[0] ?? "";
  return parts.slice(1).join("/");
}

export function isSecretCodePath(relPath: string): boolean {
  const base = relPath.split("/").pop()?.toLowerCase() ?? "";
  if (!base) return false;
  return SECRET_REGEXES.some((re) => re.test(base));
}

export function shouldIndexSourcePath(relPath: string, sizeBytes: number): boolean {
  const segments = relPath.split("/");
  const base = (segments.at(-1) ?? "").toLowerCase();
  const ext = base.slice(Math.max(0, base.lastIndexOf(".")));
  return (
    sizeBytes <= MAX_BROWSER_CODE_FILE_BYTES &&
    ALLOWED_EXTENSIONS.has(ext) &&
    !segments.some((seg) => seg === ".." || IGNORED_DIRS.has(seg.toLowerCase())) &&
    !SKIPPED_FILENAMES.has(base) &&
    !isSecretCodePath(relPath) &&
    !base.endsWith(".min.js")
  );
}

/** A folder as people type it ("/src", "./src") as the relative path the server accepts. */
export function cleanPathPrefix(input: string): string {
  return input.trim().replace(/^[./]*\//, "");
}

/**
 * Deterministic 32-char lowercase hex tree_id from (repoKey, folderName).
 * Pure synchronous arithmetic so it works on http://localhost where crypto.subtle is absent.
 */
export function deriveFolderTreeId(repoKey: string, folderName: string): string {
  const input = `browser:${repoKey}:${folderName.trim() || "default"}`;
  const seeds = [0x811c9dc5, 0x9e3779b9, 0x85ebca6b, 0xc2b2ae35];
  for (let i = 0; i < input.length; i++) {
    const code = input.charCodeAt(i);
    for (let s = 0; s < 4; s++) {
      let h = seeds[s]! ^ (code + s * 31);
      h = Math.imul(h, 0x01000193);
      h ^= h >>> 13;
      seeds[s] = h >>> 0;
    }
  }
  return seeds.map((n) => n.toString(16).padStart(8, "0")).join("");
}
