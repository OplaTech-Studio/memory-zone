"use client";

import {
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import {
  AlertCircle,
  ArrowLeft,
  ArrowRight,
  Crosshair,
  GitFork,
  History,
  Loader2,
  Maximize2,
  Minimize2,
  Search,
  X,
} from "lucide-react";

import { jwtFetch } from "@/lib/api";
import { TOKEN_CLASS, tokenizeCodeLine } from "@/lib/highlightCode";
import { isAbortError, latestRequest } from "@/lib/latestRequest";

const ForceGraph2D = lazy(() => import("react-force-graph-2d"));

type GraphMode = "files" | "symbols";

interface RawGraphNode {
  id: string;
  label: string;
  rel_path: string;
  language?: string;
  symbol_name: string;
  symbol_kind: string;
  signature: string;
  start_line: number;
}

interface RawGraphLink {
  source: string;
  target: string;
  kind: "imports" | "calls" | "implements";
  label: string;
  weight: number;
}

interface CheckoutGraphResponse {
  repo_key: string;
  tree_id: string;
  mode: GraphMode;
  nodes: RawGraphNode[];
  links: RawGraphLink[];
  counts: {
    node_count: number;
    edge_count: number;
  };
}

interface SimNode extends RawGraphNode {
  degree: number;
  color: string;
  val: number;
  x?: number;
  y?: number;
}

interface SimLink {
  source: string | SimNode;
  target: string | SimNode;
  kind: "imports" | "calls" | "implements";
  label: string;
  weight: number;
}

interface InspectDefinition {
  chunk_id: string;
  rel_path: string;
  language: string;
  symbol_name: string;
  symbol_kind: string;
  receiver: string;
  signature: string;
  start_line: number;
  end_line: number;
  content: string;
}

interface InspectNeighbor {
  rel_path: string;
  symbol_name: string;
  symbol_kind: string;
  receiver: string;
  signature: string;
  start_line: number;
  end_line: number;
  called_symbol: string;
}

interface RelatedMemoryFact {
  uuid: string;
  name: string;
  fact: string;
  source: string;
  target: string;
  valid_at: string | null;
  invalid_at: string | null;
  expired_at: string | null;
  active: boolean;
}

interface InspectImplNeighbor {
  rel_path: string;
  symbol_name: string;
  symbol_kind: string;
  signature: string;
  start_line: number;
  end_line: number;
}

interface InspectResponse {
  repo_key: string;
  tree_id: string;
  query: string;
  definitions: InspectDefinition[];
  callers: InspectNeighbor[];
  callees: InspectNeighbor[];
  implements?: InspectImplNeighbor[];
  implemented_by?: InspectImplNeighbor[];
  imports: string[];
  imported_by: string[];
  related_facts: RelatedMemoryFact[];
}

interface ForceGraphRef {
  zoomToFit: (ms?: number, padding?: number) => void;
}

interface CodeGraphPanelProps {
  token: string | null;
  repoKey: string;
  treeId: string;
}

const KIND_COLOR: Record<string, string> = {
  file: "#38bdf8",
  func: "#22d3ee",
  method: "#34d399",
  struct: "#fbbf24",
  class: "#fbbf24",
  interface: "#a1a1aa",
  type: "#a1a1aa",
  enum: "#f59e0b",
};

const esc = (s: string) =>
  String(s).replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c] ?? c,
  );

function SnippetBlock({
  content,
  pathOrLang,
  startLine,
}: {
  content: string;
  pathOrLang: string;
  startLine: number;
}) {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const maxDigits = String(startLine + lines.length - 1).length;
  return (
    <pre className="py-2.5 bg-canvas text-[11px] leading-[1.55] font-mono overflow-x-auto max-h-56 border border-line rounded-lg">
      <code>
        {lines.map((line, i) => {
          const tokens = tokenizeCodeLine(line, pathOrLang);
          return (
            <div key={i} className="flex px-3 hover:bg-panel-2/40">
              <span
                aria-hidden="true"
                className="select-none text-faint text-right pr-3 shrink-0 tabular-nums"
                style={{ minWidth: `${maxDigits + 2}ch` }}
              >
                {startLine + i}
              </span>
              <span className="whitespace-pre">
                {tokens.length === 0
                  ? "\u00a0"
                  : tokens.map((tok, ti) => (
                      <span key={ti} className={TOKEN_CLASS[tok.kind]}>
                        {tok.text}
                      </span>
                    ))}
              </span>
            </div>
          );
        })}
      </code>
    </pre>
  );
}

export default function CodeGraphPanel({ token, repoKey, treeId }: CodeGraphPanelProps) {
  const [mode, setMode] = useState<GraphMode>("files");
  const [prefixInput, setPrefixInput] = useState("");
  const [appliedPrefix, setAppliedPrefix] = useState("");
  const [graphResp, setGraphResp] = useState<CheckoutGraphResponse | null>(null);
  const [loadingGraph, setLoadingGraph] = useState(false);
  const [graphError, setGraphError] = useState<string | null>(null);

  const [inspectInput, setInspectInput] = useState("");
  const [inspectData, setInspectData] = useState<InspectResponse | null>(null);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState<string | null>(null);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const fgRef = useRef<ForceGraphRef | undefined>(undefined);
  const [canvasSize, setCanvasSize] = useState({ width: 640, height: 560 });
  const [expanded, setExpanded] = useState(false);
  // One in-flight request per kind: a newer click aborts the older one (lib/latestRequest.ts).
  const graphReq = useRef(latestRequest());
  const inspectReq = useRef(latestRequest());
  // Fit once per loaded graph, when its layout has settled. A fixed timer fired before the
  // nodes had spread out, and fitting on every engine stop would undo the user's zoom after a drag.
  const fitPending = useRef(false);

  useEffect(() => {
    const graph = graphReq.current;
    const inspect = inspectReq.current;
    return () => {
      graph.cancel();
      inspect.cancel();
    };
  }, []);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const obs = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (!rect) return;
      const w = Math.floor(rect.width);
      const h = Math.floor(rect.height);
      if (w > 120 && h > 120) {
        setCanvasSize((prev) => (prev.width === w && prev.height === h ? prev : { width: w, height: h }));
      }
    });
    obs.observe(el);
    return () => obs.disconnect();
  }, [expanded]);

  useEffect(() => {
    if (!expanded) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setExpanded(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [expanded]);

  const loadGraph = useCallback(
    async (nextMode: GraphMode, nextPrefix: string) => {
      if (!token) return;
      const signal = graphReq.current.start();
      setLoadingGraph(true);
      setGraphError(null);
      try {
        const params = new URLSearchParams({ mode: nextMode, limit: "220" });
        if (nextPrefix.trim()) params.set("path_prefix", nextPrefix.trim());
        const res = await jwtFetch(
          `/code/${encodeURIComponent(repoKey)}/${encodeURIComponent(treeId)}/graph?${params}`,
          token,
          { signal },
        );
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          if (!signal.aborted) setGraphError(body.detail || `Failed to load code graph (${res.status}).`);
          return;
        }
        const data: CheckoutGraphResponse = await res.json();
        if (signal.aborted) return;
        fitPending.current = true;
        setGraphResp(data);
      } catch (err) {
        if (!isAbortError(err) && !signal.aborted) setGraphError("Could not load checkout code graph.");
      } finally {
        if (!signal.aborted) setLoadingGraph(false);
      }
    },
    [token, repoKey, treeId],
  );

  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(() => {
      if (active) void loadGraph(mode, appliedPrefix);
    }, 0);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [mode, appliedPrefix, loadGraph]);

  const runInspect = useCallback(
    async (symbolOrPath: string) => {
      const clean = symbolOrPath.trim();
      if (!token || !clean) return;
      const signal = inspectReq.current.start();
      setInspectInput(clean);
      setInspectLoading(true);
      setInspectError(null);
      try {
        const res = await jwtFetch("/code/inspect", token, {
          signal,
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            repo_key: repoKey,
            tree_id: treeId,
            symbol: clean,
            include_memory: true,
            limit: 4,
          }),
        });
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          if (!signal.aborted) setInspectError(body.detail || `Inspect failed (${res.status}).`);
          return;
        }
        const data: InspectResponse = await res.json();
        if (!signal.aborted) setInspectData(data);
      } catch (err) {
        if (!isAbortError(err) && !signal.aborted) setInspectError("Could not inspect symbol.");
      } finally {
        if (!signal.aborted) setInspectLoading(false);
      }
    },
    [token, repoKey, treeId],
  );

  const simData = useMemo(() => {
    if (!graphResp) return { nodes: [] as SimNode[], links: [] as SimLink[] };
    const known = new Set(graphResp.nodes.map((n) => n.id));
    const usable = graphResp.links.filter((l) => known.has(l.source) && known.has(l.target));
    const deg = new Map<string, number>();
    for (const n of graphResp.nodes) deg.set(n.id, 0);
    for (const l of usable) {
      deg.set(l.source, (deg.get(l.source) ?? 0) + 1);
      deg.set(l.target, (deg.get(l.target) ?? 0) + 1);
    }
    const nodes: SimNode[] = graphResp.nodes.map((n) => {
      const d = deg.get(n.id) ?? 0;
      return {
        ...n,
        degree: d,
        color: KIND_COLOR[n.symbol_kind] ?? "#e4e4e7",
        val: Math.max(1.5, Math.min(8, 1.5 + Math.sqrt(d) * 1.4)),
      };
    });
    const links: SimLink[] = usable.map((l) => ({ ...l }));
    return { nodes, links };
  }, [graphResp]);

  const handlePrefixSubmit = (e: FormEvent) => {
    e.preventDefault();
    setAppliedPrefix(prefixInput.trim());
  };

  const handleInspectSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (inspectInput.trim()) void runInspect(inspectInput);
  };

  return (
    <>
      {expanded && (
        <button
          type="button"
          className="fixed inset-0 z-40 bg-black/75 backdrop-blur-sm cursor-default"
          onClick={() => setExpanded(false)}
          aria-label="Exit fullscreen graph"
        />
      )}
      <div
        className={
          expanded
            ? "fixed inset-4 z-50 bg-panel border border-line rounded-2xl shadow-2xl p-5 flex flex-col gap-3.5 overflow-hidden"
            : "p-5 space-y-4"
        }
      >
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex bg-panel-2 border border-line rounded-lg p-0.5">
            {(
              [
                ["files", "File dependencies"],
                ["symbols", "Symbol call graph"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => setMode(key)}
                className={`px-3 py-1 rounded-md text-xs font-medium transition-colors cursor-pointer ${
                  mode === key ? "bg-ink text-canvas" : "text-muted hover:text-ink"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          <form onSubmit={handlePrefixSubmit} className="flex items-center gap-1.5">
            <input
              type="text"
              aria-label="Filter code graph by path prefix"
              value={prefixInput}
              onChange={(e) => setPrefixInput(e.target.value)}
              placeholder="Path prefix (e.g. internal/agent)"
              className="h-8 w-52 bg-panel-2 border border-line rounded-lg px-2.5 text-xs font-mono text-ink focus:border-line-strong"
            />
            <button type="submit" className="btn-second h-8 px-2.5 text-xs cursor-pointer">
              Filter
            </button>
          </form>
        </div>

        {graphResp && (
          <div className="flex items-center gap-3 text-[11px] text-muted">
            <span className="tabular-nums">
              <strong className="text-ink font-semibold">{graphResp.counts.node_count}</strong> nodes{" "}
              <span className="text-emerald-400/90">counted</span>
            </span>
            <span className="text-faint">/</span>
            <span className="tabular-nums">
              <strong className="text-ink font-semibold">{graphResp.counts.edge_count}</strong> edges{" "}
              <span className="text-emerald-400/90">counted</span>
            </span>
            <button
              type="button"
              onClick={() => fgRef.current?.zoomToFit(350, 36)}
              title="Fit graph to view"
              aria-label="Fit graph to view"
              className="p-1.5 rounded-md bg-panel-2 border border-line text-muted hover:text-ink cursor-pointer"
            >
              <Crosshair className="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              onClick={() => {
                setExpanded((v) => !v);
                window.setTimeout(() => fgRef.current?.zoomToFit(300, 36), 180);
              }}
              title={expanded ? "Exit fullscreen (Esc)" : "Expand graph to fullscreen"}
              aria-label={expanded ? "Exit fullscreen" : "Expand graph to fullscreen"}
              className="inline-flex items-center gap-1 px-2 py-1 rounded-md bg-panel-2 border border-line text-muted hover:text-ink cursor-pointer"
            >
              {expanded ? (
                <>
                  <Minimize2 className="w-3.5 h-3.5" />
                  <span>Exit</span>
                </>
              ) : (
                <>
                  <Maximize2 className="w-3.5 h-3.5" />
                  <span>Expand</span>
                </>
              )}
            </button>
          </div>
        )}
      </div>

      {/* Direct symbol/file inspector search bar */}
      <form
        onSubmit={handleInspectSubmit}
        className="grid grid-cols-1 sm:grid-cols-[minmax(0,1fr)_auto] gap-2"
      >
        <div className="relative">
          <Search
            aria-hidden="true"
            className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted pointer-events-none"
          />
          <input
            type="search"
            aria-label="Inspect symbol callers, callees, and related memory facts"
            value={inspectInput}
            onChange={(e) => setInspectInput(e.target.value)}
            placeholder="Inspect symbol or file (click any graph node, or type e.g. sync_files)…"
            className="w-full h-8 bg-panel-2 border border-line rounded-lg pl-8 pr-3 text-xs font-mono text-ink focus:border-line-strong"
          />
        </div>
        <button
          type="submit"
          disabled={inspectLoading || !inspectInput.trim()}
          className="btn-accent h-8 px-3.5 text-xs flex items-center justify-center gap-1.5 cursor-pointer disabled:opacity-40"
        >
          {inspectLoading ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />
          ) : (
            <GitFork className="w-3.5 h-3.5" />
          )}
          <span>Inspect</span>
        </button>
      </form>

      {graphError && (
        <div
          role="alert"
          className="flex items-start gap-2 text-xs bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3 py-2"
        >
          <AlertCircle className="w-4 h-4 shrink-0 mt-px" />
          <span>{graphError}</span>
        </div>
      )}

      <div
        className={`grid grid-cols-1 ${
          inspectData || inspectError
            ? expanded
              ? "lg:grid-cols-[minmax(0,1fr)_440px]"
              : "xl:grid-cols-[minmax(0,1fr)_380px]"
            : ""
        } gap-4 ${expanded ? "flex-1 min-h-0 items-stretch" : "items-start"}`}
      >
        {/* 2D Force Graph Canvas */}
        <div
          ref={containerRef}
          aria-busy={loadingGraph}
          className={`relative bg-canvas border border-line rounded-xl overflow-hidden ${
            expanded ? "h-full min-h-[420px]" : "min-h-[560px] h-[calc(100vh-310px)] max-h-[760px]"
          }`}
        >
          {loadingGraph && !graphResp ? (
            <div className="h-full flex items-center justify-center gap-2 text-xs text-muted">
              <Loader2 className="w-4 h-4 animate-spin motion-reduce:animate-none text-ink" />
              Building AST code graph…
            </div>
          ) : simData.nodes.length === 0 ? (
            <div className="h-full flex flex-col items-center justify-center text-xs text-muted px-6 text-center gap-1">
              <span>No structural nodes matched in this checkout.</span>
              <span className="text-[11px] text-faint">
                Sync source files via kode CLI or index a local folder above to populate imports and call edges.
              </span>
            </div>
          ) : (
            <Suspense
              fallback={
                <div className="h-full flex items-center justify-center text-xs text-muted">
                  Loading graph renderer…
                </div>
              }
            >
              <ForceGraph2D
                ref={fgRef as never}
                width={canvasSize.width}
                height={canvasSize.height}
                backgroundColor="#09090b"
                graphData={simData}
                nodeRelSize={4}
                nodeColor={(n) => (n as SimNode).color}
                nodeLabel={(n) => {
                  const sn = n as SimNode;
                  const meta = sn.symbol_name
                    ? `${sn.symbol_kind} ${sn.symbol_name} (${sn.rel_path}:${sn.start_line})`
                    : sn.rel_path;
                  return `<div class="float-tooltip-kap"><div style="font-weight:600;color:#fafafa">${esc(sn.label)}</div><div style="font-family:monospace;font-size:11px;margin-top:2px">${esc(meta)}</div></div>`;
                }}
                linkColor={(l) => {
                  const kind = (l as SimLink).kind;
                  if (kind === "implements") return "rgba(52, 211, 153, 0.48)";
                  if (kind === "calls") return "rgba(34, 211, 238, 0.42)";
                  return "rgba(161, 161, 170, 0.35)";
                }}
                linkWidth={(l) => Math.min(3, 1 + Math.log2((l as SimLink).weight || 1))}
                linkDirectionalArrowLength={4.5}
                linkDirectionalArrowRelPos={1}
                linkLabel={(l) => `<div class="float-tooltip-kap">${esc((l as SimLink).label)}</div>`}
                onEngineStop={() => {
                  if (!fitPending.current) return;
                  fitPending.current = false;
                  fgRef.current?.zoomToFit(400, 36);
                }}
                onNodeClick={(n) => {
                  const sn = n as SimNode;
                  void runInspect(sn.symbol_name || sn.rel_path);
                }}
                nodeCanvasObjectMode={() => "after"}
                nodeCanvasObject={(n, ctx, globalScale) => {
                  if (globalScale < 1.05) return;
                  const sn = n as SimNode;
                  if (sn.x === undefined || sn.y === undefined) return;
                  // 11 px on screen at every zoom level; a floor in graph units grew without bound.
                  const fontSize = 11 / globalScale;
                  ctx.font = `${fontSize}px ui-monospace, SFMono-Regular, Menlo, monospace`;
                  ctx.textAlign = "center";
                  ctx.textBaseline = "top";
                  ctx.fillStyle = "#c4c4cc";
                  ctx.fillText(sn.label, sn.x, sn.y + 6);
                }}
              />
            </Suspense>
          )}

          {/* A refetch keeps the current graph on screen, so say that a new one is coming. */}
          {loadingGraph && graphResp && (
            <div
              role="status"
              className="absolute left-1/2 top-3 -translate-x-1/2 px-3 py-1.5 rounded-full bg-panel/95 border border-line text-[11px] text-ink-2 flex items-center gap-1.5 pointer-events-none"
            >
              <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
              Loading {mode === "files" ? "file dependencies" : "symbol call graph"}…
            </div>
          )}

          {/* Subtle bottom-left legend */}
          <div className="absolute left-3 bottom-3 px-2.5 py-1.5 rounded-lg bg-panel/90 border border-line text-[10px] font-mono text-muted flex items-center gap-3 pointer-events-none">
            <span>IMPORTS (zinc)</span>
            <span className="text-cyan-300">CALLS (cyan)</span>
            <span className="text-emerald-400">IMPLEMENTS (emerald)</span>
            <span>Click node to inspect</span>
          </div>
        </div>

        {/* Symbol & Cross-Linked Memory Inspector */}
        {(inspectData || inspectError) && (
          <aside
            className={`bg-panel-2/60 border border-line rounded-xl overflow-hidden flex flex-col ${
              expanded ? "h-full min-h-0" : "min-h-[560px] max-h-[calc(100vh-310px)]"
            }`}
          >
            <div className="px-3.5 py-2.5 border-b border-line flex items-center justify-between gap-2 bg-panel">
              <div className="min-w-0">
                <span className="text-[11px] font-medium text-muted block">
                  Symbol &amp; Memory Inspector
                </span>
                <span className="font-mono text-xs font-semibold text-ink truncate block">
                  {inspectData?.query ?? inspectInput}
                </span>
              </div>
              <button
                type="button"
                onClick={() => {
                  // Without the cancel, a response still in flight would reopen the inspector.
                  inspectReq.current.cancel();
                  setInspectLoading(false);
                  setInspectData(null);
                  setInspectError(null);
                }}
                aria-label="Close inspector"
                className="p-1 text-muted hover:text-ink rounded cursor-pointer"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>

            <div className="p-3.5 space-y-3.5 overflow-y-auto text-xs">
              {inspectError && (
                <div className="text-red-400 bg-red-500/10 border border-red-500/25 rounded-lg px-2.5 py-2">
                  {inspectError}
                </div>
              )}

              {inspectData && (
                <>
                  {/* Related Temporal Memory Facts (Query-time Cross-Link) */}
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between text-[11px] font-medium text-muted">
                      <span className="inline-flex items-center gap-1">
                        <History className="w-3 h-3" aria-hidden="true" />
                        Linked Memory Facts
                      </span>
                      <span className="tabular-nums">{inspectData.related_facts.length}</span>
                    </div>
                    {inspectData.related_facts.length === 0 ? (
                      <p className="text-[11px] text-faint">
                        No temporal memory facts mention this symbol or file yet.
                      </p>
                    ) : (
                      <ul className="space-y-1.5">
                        {inspectData.related_facts.map((fact) => (
                          <li
                            key={fact.uuid}
                            className="bg-panel border border-line rounded-lg px-2.5 py-2 space-y-1"
                          >
                            <div className="flex items-center justify-between gap-2 text-[10px] font-mono">
                              <span
                                className={
                                  fact.active ? "text-emerald-400" : "text-amber-300"
                                }
                              >
                                {fact.active ? "active" : "historical"}
                              </span>
                              <span className="text-faint truncate">{fact.name}</span>
                            </div>
                            <p className="text-[11px] text-ink-2 leading-relaxed">{fact.fact}</p>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>

                  {/* Implements & Implemented By */}
                  {(inspectData.implements?.length ?? 0) > 0 && (
                    <div className="space-y-1">
                      <span className="text-[11px] font-medium text-muted block">
                        Implements ({inspectData.implements?.length})
                      </span>
                      <div className="flex flex-col gap-1">
                        {inspectData.implements?.map((imp, idx) => (
                          <button
                            key={`impl:${imp.rel_path}:${imp.start_line}:${idx}`}
                            type="button"
                            onClick={() => void runInspect(imp.symbol_name || imp.rel_path)}
                            className="text-left px-2.5 py-1.5 rounded-md bg-panel border border-line hover:border-line-strong font-mono text-[11px] text-ink-2 hover:text-ink transition-colors cursor-pointer flex items-center gap-1.5"
                          >
                            <GitFork className="w-3 h-3 text-emerald-400 shrink-0" />
                            <span className="truncate">
                              {imp.symbol_name}{" "}
                              <span className="text-muted">
                                ({imp.rel_path}:{imp.start_line})
                              </span>
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {(inspectData.implemented_by?.length ?? 0) > 0 && (
                    <div className="space-y-1">
                      <span className="text-[11px] font-medium text-muted block">
                        Implemented by ({inspectData.implemented_by?.length})
                      </span>
                      <div className="flex flex-col gap-1">
                        {inspectData.implemented_by?.map((imp, idx) => (
                          <button
                            key={`implby:${imp.rel_path}:${imp.start_line}:${idx}`}
                            type="button"
                            onClick={() => void runInspect(imp.symbol_name || imp.rel_path)}
                            className="text-left px-2.5 py-1.5 rounded-md bg-panel border border-line hover:border-line-strong font-mono text-[11px] text-ink-2 hover:text-ink transition-colors cursor-pointer flex items-center gap-1.5"
                          >
                            <GitFork className="w-3 h-3 text-emerald-400 shrink-0" />
                            <span className="truncate">
                              {imp.symbol_name}{" "}
                              <span className="text-muted">
                                ({imp.rel_path}:{imp.start_line})
                              </span>
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Callers & Callees */}
                  {inspectData.callers.length > 0 && (
                    <div className="space-y-1">
                      <span className="text-[11px] font-medium text-muted block">
                        Callers ({inspectData.callers.length})
                      </span>
                      <div className="flex flex-col gap-1">
                        {inspectData.callers.map((c, idx) => (
                          <button
                            key={`${c.rel_path}:${c.start_line}:${idx}`}
                            type="button"
                            onClick={() => void runInspect(c.symbol_name || c.rel_path)}
                            className="text-left px-2.5 py-1.5 rounded-md bg-panel border border-line hover:border-line-strong font-mono text-[11px] text-ink-2 hover:text-ink transition-colors cursor-pointer flex items-center gap-1.5"
                          >
                            <ArrowLeft className="w-3 h-3 text-cyan-300 shrink-0" />
                            <span className="truncate">
                              {c.symbol_name || "<top>"}{" "}
                              <span className="text-muted">
                                ({c.rel_path}:{c.start_line})
                              </span>
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {inspectData.callees.length > 0 && (
                    <div className="space-y-1">
                      <span className="text-[11px] font-medium text-muted block">
                        Callees ({inspectData.callees.length})
                      </span>
                      <div className="flex flex-col gap-1">
                        {inspectData.callees.map((c, idx) => (
                          <button
                            key={`${c.rel_path}:${c.start_line}:${idx}`}
                            type="button"
                            onClick={() => void runInspect(c.symbol_name || c.rel_path)}
                            className="text-left px-2.5 py-1.5 rounded-md bg-panel border border-line hover:border-line-strong font-mono text-[11px] text-ink-2 hover:text-ink transition-colors cursor-pointer flex items-center gap-1.5"
                          >
                            <ArrowRight className="w-3 h-3 text-emerald-400 shrink-0" />
                            <span className="truncate">
                              {c.symbol_name || c.called_symbol}{" "}
                              <span className="text-muted">
                                ({c.rel_path}:{c.start_line})
                              </span>
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* File Imports & Imported By */}
                  {(inspectData.imports.length > 0 || inspectData.imported_by.length > 0) && (
                    <div className="space-y-1.5">
                      {inspectData.imports.length > 0 && (
                        <div>
                          <span className="text-[11px] font-medium text-muted block mb-1">
                            Imports ({inspectData.imports.length})
                          </span>
                          <div className="flex flex-wrap gap-1">
                            {inspectData.imports.map((imp) => (
                              <button
                                key={imp}
                                type="button"
                                onClick={() => void runInspect(imp)}
                                className="px-2 py-0.5 rounded bg-panel border border-line hover:border-line-strong font-mono text-[10px] text-ink-2 cursor-pointer"
                              >
                                {imp}
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                      {inspectData.imported_by.length > 0 && (
                        <div>
                          <span className="text-[11px] font-medium text-muted block mb-1">
                            Imported by ({inspectData.imported_by.length})
                          </span>
                          <div className="flex flex-wrap gap-1">
                            {inspectData.imported_by.map((imp) => (
                              <button
                                key={imp}
                                type="button"
                                onClick={() => void runInspect(imp)}
                                className="px-2 py-0.5 rounded bg-panel border border-line hover:border-line-strong font-mono text-[10px] text-ink-2 cursor-pointer"
                              >
                                {imp}
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}

                  {/* Definitions */}
                  {inspectData.definitions.length > 0 && (
                    <div className="space-y-2">
                      <span className="text-[11px] font-medium text-muted block">
                        Definitions ({inspectData.definitions.length})
                      </span>
                      {inspectData.definitions.map((d) => (
                        <div key={d.chunk_id} className="space-y-1">
                          <div className="font-mono text-[11px] text-ink truncate" title={d.signature}>
                            {d.rel_path}:{d.start_line}-{d.end_line}
                          </div>
                          <SnippetBlock
                            content={d.content}
                            pathOrLang={d.rel_path}
                            startLine={d.start_line}
                          />
                        </div>
                      ))}
                    </div>
                  )}
                </>
              )}
            </div>
          </aside>
        )}
      </div>
    </div>
    </>
  );
}
