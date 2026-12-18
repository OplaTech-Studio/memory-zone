// Self-check: node --experimental-strip-types src/lib/codeFolderFilter.check.ts
import assert from "node:assert";
import {
  deriveFolderTreeId,
  isSecretCodePath,
  normalizePickedCodePath,
  shouldIndexSourcePath,
} from "./codeFolderFilter.ts";

assert.equal(normalizePickedCodePath("kode/internal/agent/loop.go"), "internal/agent/loop.go");
assert.equal(normalizePickedCodePath("main.go"), "main.go");

assert.equal(isSecretCodePath(".env"), true);
assert.equal(isSecretCodePath("config/.env.production"), true);
assert.equal(isSecretCodePath("keys/id_ed25519"), true);
assert.equal(isSecretCodePath("certs/tls.pem"), true);
assert.equal(isSecretCodePath("src/env_loader.go"), false);

assert.deepEqual(shouldIndexSourcePath("internal/agent/loop.go", 1200), { ok: true });
assert.equal(shouldIndexSourcePath("node_modules/pkg/index.js", 100).ok, false);
assert.equal(shouldIndexSourcePath(".git/config", 100).ok, false);
assert.equal(shouldIndexSourcePath("package-lock.json", 100).ok, false);
assert.equal(shouldIndexSourcePath(".env.local", 100).ok, false);
assert.equal(shouldIndexSourcePath("logo.png", 100).ok, false);
assert.equal(shouldIndexSourcePath("huge.ts", 600 * 1024).ok, false);

const id1 = deriveFolderTreeId("acme-kode", "kode");
const id2 = deriveFolderTreeId("acme-kode", "kode");
const id3 = deriveFolderTreeId("acme-kode", "kode-worktree-2");
assert.match(id1, /^[a-f0-9]{32}$/);
assert.equal(id1, id2);
assert.notEqual(id1, id3);

console.log("codeFolderFilter.check.ts OK");
