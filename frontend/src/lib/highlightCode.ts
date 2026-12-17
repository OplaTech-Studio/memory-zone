export type TokenKind =
  | "plain"
  | "comment"
  | "string"
  | "keyword"
  | "type"
  | "number"
  | "call";

export interface HighlightToken {
  text: string;
  kind: TokenKind;
}

const KEYWORDS: Record<string, Set<string>> = {
  go: new Set([
    "break", "case", "chan", "const", "continue", "default", "defer", "else",
    "fallthrough", "false", "for", "func", "go", "goto", "if", "import",
    "interface", "iota", "map", "nil", "package", "range", "return", "select",
    "struct", "switch", "true", "type", "var",
  ]),
  js: new Set([
    "as", "async", "await", "break", "case", "catch", "class", "const",
    "continue", "default", "delete", "do", "else", "enum", "export", "extends",
    "false", "finally", "for", "from", "function", "if", "implements", "import",
    "in", "instanceof", "interface", "let", "new", "null", "of", "private",
    "protected", "public", "readonly", "return", "static", "super", "switch",
    "this", "throw", "true", "try", "type", "typeof", "undefined", "var",
    "void", "while", "yield",
  ]),
  py: new Set([
    "and", "as", "assert", "async", "await", "break", "class", "continue",
    "def", "del", "elif", "else", "except", "False", "finally", "for", "from",
    "global", "if", "import", "in", "is", "lambda", "None", "nonlocal", "not",
    "or", "pass", "raise", "return", "True", "try", "while", "with", "yield",
  ]),
  rust: new Set([
    "as", "async", "await", "break", "const", "continue", "crate", "dyn",
    "else", "enum", "extern", "false", "fn", "for", "if", "impl", "in", "let",
    "loop", "match", "mod", "move", "mut", "pub", "ref", "return", "self",
    "Self", "static", "struct", "super", "trait", "true", "type", "unsafe",
    "use", "where", "while",
  ]),
  sh: new Set([
    "case", "do", "done", "elif", "else", "esac", "export", "fi", "for",
    "function", "if", "in", "local", "return", "set", "then", "until", "while",
  ]),
  sql: new Set([
    "select", "from", "where", "insert", "into", "values", "update", "set",
    "delete", "create", "table", "index", "join", "left", "right", "inner",
    "outer", "on", "and", "or", "not", "null", "order", "by", "group", "having",
    "limit", "offset", "as", "distinct", "in", "is", "case", "when", "then",
    "else", "end", "primary", "key", "foreign", "references", "return", "match",
  ]),
  data: new Set(["true", "false", "null"]),
};

const BUILTIN_TYPES: Record<string, Set<string>> = {
  go: new Set([
    "any", "bool", "byte", "comparable", "error", "float32", "float64", "int",
    "int8", "int16", "int32", "int64", "rune", "string", "uint", "uint8",
    "uint16", "uint32", "uint64", "uintptr",
  ]),
  js: new Set([
    "string", "number", "boolean", "unknown", "never", "any", "object",
    "Promise", "Record", "Array", "Map", "Set", "Partial", "Required",
  ]),
  py: new Set([
    "int", "float", "str", "bool", "bytes", "list", "dict", "set", "tuple",
    "Any", "Optional", "Union", "Callable", "Iterator", "Sequence",
  ]),
  rust: new Set([
    "bool", "char", "str", "String", "usize", "isize", "u8", "u16", "u32",
    "u64", "i8", "i16", "i32", "i64", "f32", "f64", "Vec", "Option", "Result",
  ]),
};

type LangFamily = "go" | "js" | "py" | "rust" | "sh" | "sql" | "data" | "plain";

export function detectLang(pathOrLang: string): LangFamily {
  const s = pathOrLang.trim().toLowerCase();
  const ext = s.includes(".") ? s.slice(s.lastIndexOf(".") + 1) : s;
  switch (ext) {
    case "go":
    case "golang":
      return "go";
    case "ts":
    case "tsx":
    case "js":
    case "jsx":
    case "mjs":
    case "cjs":
    case "typescript":
    case "javascript":
      return "js";
    case "py":
    case "python":
      return "py";
    case "rs":
    case "rust":
      return "rust";
    case "sh":
    case "bash":
    case "zsh":
    case "shell":
      return "sh";
    case "sql":
    case "cypher":
      return "sql";
    case "json":
    case "yaml":
    case "yml":
    case "toml":
      return "data";
    default:
      return "plain";
  }
}

function lineCommentPrefix(lang: LangFamily): string {
  switch (lang) {
    case "go":
    case "js":
    case "rust":
      return "//";
    case "py":
    case "sh":
    case "data":
      return "#";
    case "sql":
      return "--";
    default:
      return "";
  }
}

function isIdentStart(ch: string): boolean {
  const c = ch.charCodeAt(0);
  return (c >= 65 && c <= 90) || (c >= 97 && c <= 122) || c === 95;
}

function isIdentPart(ch: string): boolean {
  const c = ch.charCodeAt(0);
  return isIdentStart(ch) || (c >= 48 && c <= 57);
}

function isDigit(ch: string): boolean {
  const c = ch.charCodeAt(0);
  return c >= 48 && c <= 57;
}

function pushToken(out: HighlightToken[], kind: TokenKind, text: string) {
  if (!text) return;
  const last = out[out.length - 1];
  if (last && last.kind === kind) {
    last.text += text;
  } else {
    out.push({ kind, text });
  }
}

/**
 * Tokenize a single line of source code into semantic highlight spans.
 * Guarantees exact character preservation: tokens.map(t => t.text).join("") === line.
 */
export function tokenizeCodeLine(line: string, pathOrLang: string): HighlightToken[] {
  const lang = detectLang(pathOrLang);
  if (lang === "plain" || line.length === 0 || line.length > 8192) {
    return line ? [{ kind: "plain", text: line }] : [];
  }

  const commentPfx = lineCommentPrefix(lang);
  const kws = KEYWORDS[lang];
  const types = BUILTIN_TYPES[lang];
  const out: HighlightToken[] = [];
  let i = 0;

  while (i < line.length) {
    // Line comment
    if (commentPfx && line.startsWith(commentPfx, i)) {
      pushToken(out, "comment", line.slice(i));
      break;
    }

    // Inline block comment /* ... */
    if ((lang === "go" || lang === "js" || lang === "rust" || lang === "sql") && line.startsWith("/*", i)) {
      const end = line.indexOf("*/", i + 2);
      const stop = end === -1 ? line.length : end + 2;
      pushToken(out, "comment", line.slice(i, stop));
      i = stop;
      continue;
    }

    const ch = line[i];

    // String literals
    if (ch === '"' || ch === "'" || (ch === "`" && (lang === "go" || lang === "js" || lang === "sh"))) {
      let j = i + 1;
      while (j < line.length) {
        if (line[j] === "\\" && ch !== "`" && j + 1 < line.length) {
          j += 2;
          continue;
        }
        if (line[j] === ch) {
          j += 1;
          break;
        }
        j += 1;
      }
      pushToken(out, "string", line.slice(i, j));
      i = j;
      continue;
    }

    // Identifiers, keywords, types, and function calls
    if (isIdentStart(ch)) {
      let j = i + 1;
      while (j < line.length && isIdentPart(line[j])) j += 1;
      const word = line.slice(i, j);
      const lookup = lang === "sql" ? word.toLowerCase() : word;

      if (kws?.has(lookup)) {
        pushToken(out, "keyword", word);
      } else if (types?.has(word)) {
        pushToken(out, "type", word);
      } else if (lang === "data" && line[j] === ":") {
        pushToken(out, "type", word);
      } else if (line[j] === "(") {
        pushToken(out, "call", word);
      } else if (
        (lang === "go" || lang === "js" || lang === "py" || lang === "rust") &&
        word.length > 1 &&
        word[0] >= "A" &&
        word[0] <= "Z" &&
        /[a-z]/.test(word)
      ) {
        pushToken(out, "type", word);
      } else {
        pushToken(out, "plain", word);
      }
      i = j;
      continue;
    }

    // Numbers
    if (isDigit(ch) && (i === 0 || !isIdentPart(line[i - 1]))) {
      let j = i + 1;
      while (j < line.length && /[0-9a-fA-FxXoObB._]/.test(line[j])) j += 1;
      pushToken(out, "number", line.slice(i, j));
      i = j;
      continue;
    }

    pushToken(out, "plain", ch);
    i += 1;
  }

  return out;
}

/** Monochrome-Dark Geist-inspired token classes (restrained, high legibility, no neon). */
export const TOKEN_CLASS: Record<TokenKind, string> = {
  plain: "text-ink-2",
  comment: "text-muted italic",
  string: "text-emerald-400/90",
  keyword: "text-sky-400",
  type: "text-cyan-300/90",
  number: "text-amber-300",
  call: "text-ink font-medium",
};
