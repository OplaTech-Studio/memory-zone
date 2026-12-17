import assert from "node:assert/strict";
import { detectLang, tokenizeCodeLine } from "./highlightCode.ts";

assert.equal(detectLang("internal/ui/onboard.go"), "go");
assert.equal(detectLang("src/components/CodeIndexView.tsx"), "js");
assert.equal(detectLang("backend/app/services/code_index.py"), "py");
assert.equal(detectLang("Cargo.toml"), "data");
assert.equal(detectLang("README.txt"), "plain");

const samples: [string, string][] = [
  ["cmd/kode/main.go", 'func Run(ctx context.Context, n int) error { return fmt.Errorf("bad %d", 42) } // note'],
  ["app/main.py", 'async def fetch_data(limit: int = 10) -> list[str]: # fetch rows'],
  ["config.yaml", 'mode: sync # remote mode'],
  ["query.sql", "SELECT rel_path FROM code_files WHERE chunk_count > 0 -- active"],
];

for (const [lang, line] of samples) {
  const tokens = tokenizeCodeLine(line, lang);
  assert.equal(tokens.map((t) => t.text).join(""), line, `text mismatch for ${lang}`);
}

const goTokens = tokenizeCodeLine('func Verify(n int) { s := "a\\"b"; return 99 } // ok', "go");
assert.ok(goTokens.some((t) => t.kind === "keyword" && t.text === "func"));
assert.ok(goTokens.some((t) => t.kind === "call" && t.text === "Verify"));
assert.ok(goTokens.some((t) => t.kind === "type" && t.text === "int"));
assert.ok(goTokens.some((t) => t.kind === "string" && t.text === '"a\\"b"'));
assert.ok(goTokens.some((t) => t.kind === "number" && t.text === "99"));
assert.ok(goTokens.some((t) => t.kind === "comment" && t.text === "// ok"));

console.log("highlightCode.check.ts OK");
