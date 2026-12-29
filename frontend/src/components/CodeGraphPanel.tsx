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
  type ReactNode,
} from "react";
import { AlertCircle, Crosshair, Loader2, Maximize2, Minimize2, X } from "lucide-react";

import { useLayer } from "@/hooks/useLayer";
import { useLook } from "@/hooks/useLook";
import { jwtFetch } from "@/lib/api";
import { cleanPathPrefix } from "@/lib/codeFolderFilter";
import { drawNames } from "@/lib/graphNames";
import { TOKEN_CLASS, tokenizeCodeLine } from "@/lib/highlightCode";
import { isAbortError, latestRequest } from "@/lib/latestRequest";

const ForceGraph2D = lazy(() => import("react-force-graph-2d"));

/** How many files or symbols are asked for. That some may be missing is said under the graph. */
const NODE_LIMIT = 220;
/** How many callers, callees and implementations the server returns at most. */
const NEIGHBOR_LIMIT = 25;
const DEFINITION_LIMIT = 4;
const NODE_SIZE = 4;

type GraphMode = "files" | "symbols";
type LinkKind = "imports" | "calls" | "implements";

interface GraphNode {
  id: string;
  label: string;
  rel_path: string;
  symbol_name: string;
  symbol_kind: string;
  start_line: number;
  val?: number;
  x?: number;
  y?: number;
}

/** What is used of the methods of the graph. */
interface GraphHandle {
  zoomToFit: (ms?: number, padding?: number) => void;
  d3Force: (name: "charge") => { strength: (v: number) => { distanceMax: (v: number) => unknown } };
}

interface GraphLink {
  // force-graph replaces the ids with the nodes themselves.
  source: string | GraphNode;
  target: string | GraphNode;
  kind: LinkKind;
  weight: number;
}

interface CodeRef {
  rel_path: string;
  symbol_name?: string;
  called_symbol?: string;
  start_line?: number;
}

interface Inspection {
  query: string;
  definitions: {
    chunk_id: string;
    rel_path: string;
    signature: string;
    start_line: number;
    end_line: number;
    content: string;
  }[];
  callers: CodeRef[];
  callees: CodeRef[];
  implements: CodeRef[];
  implemented_by: CodeRef[];
  imports: string[];
  imported_by: string[];
  related_facts: { uuid: string; fact: string; active: boolean }[];
}

// The colours of the canvas, which cannot use those of the styles.
const COLORS: Record<
  "dark" | "light",
  { kinds: Record<string, string>; other: string; links: Record<LinkKind, string>; name: string; edge: string }
> = {
  dark: {
    kinds: {
      file: "#38bdf8",
      func: "#22d3ee",
      method: "#34d399",
      struct: "#fbbf24",
      class: "#fbbf24",
      interface: "#a1a1aa",
      type: "#a1a1aa",
      enum: "#f59e0b",
    },
    other: "#e4e4e7",
    links: {
      imports: "rgba(161, 161, 170, 0.35)",
      calls: "rgba(34, 211, 238, 0.42)",
      implements: "rgba(52, 211, 153, 0.48)",
    },
    name: "#c4c4cc",
    edge: "rgba(9,9,11,0.8)",
  },
  light: {
    kinds: {
      file: "#0369a1",
      func: "#0e7490",
      method: "#047857",
      struct: "#b45309",
      class: "#b45309",
      interface: "#71717a",
      type: "#71717a",
      enum: "#c2410c",
    },
    other: "#3f3f46",
    links: {
      imports: "rgba(82, 82, 91, 0.45)",
      calls: "rgba(14, 116, 144, 0.55)",
      implements: "rgba(4, 120, 87, 0.6)",
    },
    name: "#27272a",
    edge: "rgba(250,250,250,0.85)",
  },
};

const esc = (s: string) =>
  s.replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c] ?? c,
  );

/** Calls the code API. The message of what it throws says what failed and what to do now. */
export async function codeRequest<T>(
  token: string | null,
  path: string,
  what: string,
  { body, ...init }: { method?: string; body?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  let res: Response;
  try {
    res = await jwtFetch(
      path,
      token,
      body === undefined
        ? init
        : {
            ...init,
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          },
    );
  } catch (err) {
    if (isAbortError(err)) throw err;
    throw new Error("Could not reach the server. Check your connection and try again.");
  }
  if (res.ok) return res.json();
  // A 4xx names what is wrong with the request; a 5xx only says "internal error".
  const detail = res.status < 500 ? (await res.json().catch(() => null))?.detail : null;
  throw new Error(
    `Could not ${what}. ${typeof detail === "string" ? detail : "Try again in a moment."}`,
  );
}

export function ErrorNote({ children }: { children: ReactNode }) {
  return (
    <div
      role="alert"
      className="flex items-start gap-2 text-xs bg-red-500/10 border border-red-500/25 text-red-400 rounded-lg px-3 py-2"
    >
      <AlertCircle className="w-4 h-4 shrink-0" aria-hidden="true" />
      <span className="min-w-0 break-words">{children}</span>
    </div>
  );
}

export function CodeSnippet({
  content,
  path,
  startLine,
}: {
  content: string;
  path: string;
  startLine: number;
}) {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const maxDigits = String(startLine + lines.length - 1).length;
  return (
    <pre className="py-2.5 bg-canvas text-[0.6875rem] leading-[1.6] font-mono overflow-x-auto max-h-72">
      <code>
        {lines.map((line, i) => (
          <div key={i} className="flex px-3 hover:bg-panel-2/40">
            <span
              aria-hidden="true"
              className="select-none text-faint text-right pr-3 shrink-0 tabular-nums"
              style={{ minWidth: `${maxDigits + 2}ch` }}
            >
              {startLine + i}
            </span>
            <span className="whitespace-pre">
              {line === ""
                ? "\u00a0"
                : tokenizeCodeLine(line, path).map((tok, ti) => (
                    <span key={ti} className={TOKEN_CLASS[tok.kind]}>
                      {tok.text}
                    </span>
                  ))}
            </span>
          </div>
        ))}
      </code>
    </pre>
  );
}

function Refs({
  title,
  items,
  limit,
  onOpen,
}: {
  title: string;
  items: CodeRef[];
  limit?: number;
  onOpen: (name: string) => void;
}) {
  if (items.length === 0) return null;
  return (
    <section>
      <h4 className="text-[0.6875rem] font-medium text-muted mb-1">
        {title} ({items.length === limit ? `first ${limit}` : items.length})
      </h4>
      <ul className="space-y-1">
        {items.map((r, i) => {
          const name = r.symbol_name || r.called_symbol;
          const place = r.start_line ? `${r.rel_path}:${r.start_line}` : r.rel_path;
          return (
            <li key={i}>
              <button
                type="button"
                onClick={() => onOpen(r.symbol_name || r.rel_path)}
                className="w-full text-left px-2.5 py-1.5 rounded-md bg-panel border border-line hover:border-line-strong font-mono text-[0.6875rem] text-ink-2 hover:text-ink transition-colors cursor-pointer wrap-anywhere"
              >
                {name ? (
                  <>
                    {name} <span className="text-muted">{place}</span>
                  </>
                ) : (
                  place
                )}
              </button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export default function CodeGraphPanel({
  token,
  repoKey,
  treeId,
}: {
  token: string | null;
  repoKey: string;
  treeId: string;
}) {
  const colors = COLORS[useLook()];
  const nodeColor = (kind: string) => colors.kinds[kind] ?? colors.other;
  const [mode, setMode] = useState<GraphMode>("files");
  const [folderInput, setFolderInput] = useState("");
  const [folder, setFolder] = useState("");
  const [graph, setGraph] = useState<{ nodes: GraphNode[]; links: GraphLink[] } | null>(null);
  const [loadingGraph, setLoadingGraph] = useState(true);
  const [graphError, setGraphError] = useState<string | null>(null);

  const [inspectInput, setInspectInput] = useState("");
  const [inspection, setInspection] = useState<Inspection | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [inspectError, setInspectError] = useState<string | null>(null);

  const containerRef = useRef<HTMLDivElement | null>(null);
  const inspectorRef = useRef<HTMLElement | null>(null);
  const fgRef = useRef<GraphHandle | null>(null);
  const [canvasSize, setCanvasSize] = useState({ width: 640, height: 560 });
  const [expanded, setExpanded] = useState(false);
  // One in-flight request per kind: a newer click aborts the older one (lib/latestRequest.ts).
  const graphReq = useRef(latestRequest());
  const inspectReq = useRef(latestRequest());
  // Fit once per loaded graph, when its layout has settled. A fixed timer fired before the
  // nodes had spread out, and fitting on every engine stop would undo the user's zoom after a drag.
  const fitPending = useRef(false);

  // By default the nodes are so close that their names cover each other. The reach is limited, or
  // parts without a connection would push each other out of sight.
  const attachGraph = useCallback((graph: GraphHandle | null) => {
    fgRef.current = graph;
    graph?.d3Force("charge").strength(-120).distanceMax(200);
  }, []);

  useEffect(() => {
    const inspect = inspectReq.current;
    return () => inspect.cancel();
  }, []);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const obs = new ResizeObserver(([entry]) => {
      const width = Math.floor(entry.contentRect.width);
      const height = Math.floor(entry.contentRect.height);
      if (width > 120 && height > 120) setCanvasSize({ width, height });
    });
    obs.observe(el);
    return () => obs.disconnect();
  }, []);

  // The canvas keeps its old centre when it gets narrower, which leaves the graph outside of it.
  useEffect(() => {
    fgRef.current?.zoomToFit(300, 36);
  }, [canvasSize]);

  const box = useLayer(expanded, () => setExpanded(false));

  // Below 1280 px the details open under the graph, out of sight of the click that asked for them.
  useEffect(() => {
    if (inspection || inspectError) inspectorRef.current?.scrollIntoView({ block: "nearest" });
  }, [inspection, inspectError]);

  const loadGraph = useCallback(async () => {
    const signal = graphReq.current.start();
    setLoadingGraph(true);
    setGraphError(null);
    try {
      const params = new URLSearchParams({ mode, limit: String(NODE_LIMIT), path_prefix: folder });
      const next = await codeRequest<{ nodes: GraphNode[]; links: GraphLink[] }>(
        token,
        `/code/${encodeURIComponent(repoKey)}/${encodeURIComponent(treeId)}/graph?${params}`,
        "load the graph",
        { signal },
      );
      if (signal.aborted) return;
      fitPending.current = true;
      setGraph(next);
    } catch (err) {
      if (signal.aborted) return;
      setGraph(null);
      setGraphError((err as Error).message);
    }
    setLoadingGraph(false);
  }, [token, repoKey, treeId, mode, folder]);

  useEffect(() => {
    const request = graphReq.current;
    const timer = window.setTimeout(() => void loadGraph(), 0);
    return () => {
      window.clearTimeout(timer);
      request.cancel();
    };
  }, [loadGraph]);

  const inspect = async (name: string) => {
    const symbol = name.trim();
    if (!symbol) return;
    const signal = inspectReq.current.start();
    setInspectInput(symbol);
    setInspecting(true);
    setInspectError(null);
    try {
      const next = await codeRequest<Inspection>(token, "/code/inspect", `look up "${symbol}"`, {
        signal,
        body: { repo_key: repoKey, tree_id: treeId, symbol, limit: DEFINITION_LIMIT },
      });
      if (signal.aborted) return;
      setInspection(next);
    } catch (err) {
      if (signal.aborted) return;
      setInspection(null);
      setInspectError((err as Error).message);
    }
    setInspecting(false);
  };

  const closeInspector = () => {
    // Without the cancel, a response still in flight would open it again.
    inspectReq.current.cancel();
    setInspecting(false);
    setInspection(null);
    setInspectError(null);
  };

  const simData = useMemo(() => {
    const nodes = new Map(graph?.nodes.map((n) => [n.id, { ...n, val: 0 }]));
    const links = (graph?.links ?? [])
      .filter((l) => nodes.has(l.source as string) && nodes.has(l.target as string))
      .map((l) => ({ ...l }));
    for (const l of links) {
      nodes.get(l.source as string)!.val++;
      nodes.get(l.target as string)!.val++;
    }
    for (const n of nodes.values()) n.val = Math.min(8, 1.5 + Math.sqrt(n.val) * 1.4);
    return { nodes: [...nodes.values()], links };
  }, [graph]);
  const byWeight = useMemo(() => [...simData.nodes].sort((a, b) => b.val - a.val), [simData]);

  const nodeKinds = [...new Set(simData.nodes.map((n) => n.symbol_kind))];
  const linkKinds = [...new Set(simData.links.map((l) => l.kind))];
  const inspectorOpen = inspection !== null || inspectError !== null;

  return (
    <>
      {expanded && (
        <button
          type="button"
          className="fixed inset-0 z-40 bg-black/75 backdrop-blur-sm cursor-default"
          onClick={() => setExpanded(false)}
          aria-label="Exit full screen"
        />
      )}
      <div
        ref={box}
        className={
          expanded
            ? "fixed inset-2 sm:inset-4 z-50 bg-panel border border-line rounded-2xl shadow-2xl p-4 sm:p-5 flex flex-col gap-3 overflow-y-auto"
            : "p-4 sm:p-5 space-y-3"
        }
      >
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex bg-panel-2 border border-line rounded-lg p-0.5">
            {(
              [
                ["files", "Files", "Which file imports or calls which"],
                ["symbols", "Symbols", "Which function calls which, and which type implements what"],
              ] as const
            ).map(([key, label, title]) => (
              <button
                key={key}
                type="button"
                title={title}
                aria-pressed={mode === key}
                onClick={() => setMode(key)}
                className={`px-3 py-1 rounded-md text-xs font-medium transition-colors cursor-pointer ${
                  mode === key ? "bg-ink text-canvas" : "text-muted hover:text-ink"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="flex gap-2 ml-auto sm:ml-0 sm:order-last">
            <button
              type="button"
              onClick={() => fgRef.current?.zoomToFit(350, 36)}
              title="Fit the graph to the view"
              aria-label="Fit the graph to the view"
              className="btn-second size-8 flex items-center justify-center cursor-pointer"
            >
              <Crosshair className="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              title={expanded ? "Exit full screen (Esc)" : "Full screen"}
              aria-label={expanded ? "Exit full screen" : "Full screen"}
              className="btn-second size-8 flex items-center justify-center cursor-pointer"
            >
              {expanded ? <Minimize2 className="w-3.5 h-3.5" /> : <Maximize2 className="w-3.5 h-3.5" />}
            </button>
          </div>

          <form
            onSubmit={(e: FormEvent) => {
              e.preventDefault();
              setFolder(cleanPathPrefix(folderInput));
            }}
            className="flex items-center gap-1.5"
          >
            <input
              type="search"
              aria-label="Show only this folder"
              maxLength={1024}
              value={folderInput}
              onChange={(e) => {
                setFolderInput(e.target.value);
                if (!e.target.value) setFolder("");
              }}
              placeholder="Folder (optional)"
              className="h-8 w-40 sm:w-56 bg-panel-2 border border-line rounded-lg px-2.5 text-xs text-ink focus:border-line-strong"
            />
            <button type="submit" className="btn-second h-8 px-2.5 text-xs cursor-pointer">
              Show
            </button>
          </form>

          <form
            onSubmit={(e: FormEvent) => {
              e.preventDefault();
              void inspect(inspectInput);
            }}
            className="flex items-center gap-1.5 flex-1 min-w-64"
          >
            <input
              type="search"
              aria-label="Look up a function, type or file"
              maxLength={512}
              value={inspectInput}
              onChange={(e) => setInspectInput(e.target.value)}
              placeholder="Function, type or file name"
              className="h-8 flex-1 min-w-0 bg-panel-2 border border-line rounded-lg px-2.5 text-xs text-ink focus:border-line-strong"
            />
            <button
              type="submit"
              disabled={inspecting || !inspectInput.trim()}
              className="btn-accent h-8 px-3 text-xs flex items-center gap-1.5 cursor-pointer disabled:opacity-40"
            >
              {inspecting && <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" />}
              Look up
            </button>
          </form>
        </div>

        <div
          className={`grid grid-cols-1 gap-4 ${inspectorOpen ? "xl:grid-cols-[minmax(0,1fr)_380px]" : ""} ${
            expanded ? "flex-1 xl:min-h-0" : "items-start"
          }`}
        >
          <div
            ref={containerRef}
            aria-busy={loadingGraph}
            className={`relative bg-canvas border border-line rounded-xl overflow-hidden ${
              expanded ? "h-full min-h-[420px]" : "h-[calc(100vh-310px)] min-h-[420px] max-h-[760px]"
            }`}
          >
            {simData.nodes.length > 0 ? (
              <Suspense
                fallback={<p className="h-full flex items-center justify-center text-xs text-muted">Loading the graph…</p>}
              >
                <ForceGraph2D
                  ref={attachGraph as never}
                  width={canvasSize.width}
                  height={canvasSize.height}
                  backgroundColor="rgba(0,0,0,0)" // the box around it has the colour of the canvas
                  graphData={simData}
                  nodeRelSize={NODE_SIZE}
                  nodeColor={(n) => nodeColor((n as GraphNode).symbol_kind)}
                  nodeLabel={(n) => {
                    const { symbol_name, symbol_kind, rel_path, start_line } = n as GraphNode;
                    return symbol_name
                      ? `<b>${esc(`${symbol_kind} ${symbol_name}`)}</b><br>${esc(`${rel_path}:${start_line}`)}`
                      : esc(rel_path);
                  }}
                  linkColor={(l) => colors.links[(l as GraphLink).kind]}
                  linkWidth={(l) => Math.min(3, 1 + Math.log2((l as GraphLink).weight || 1))}
                  linkDirectionalArrowLength={4.5}
                  linkDirectionalArrowRelPos={1}
                  linkLabel={(l) => {
                    const { source, target, kind, weight } = l as GraphLink;
                    const times = weight > 1 ? ` (${weight} calls)` : "";
                    return esc(`${(source as GraphNode).label} ${kind} ${(target as GraphNode).label}${times}`);
                  }}
                  onEngineStop={() => {
                    if (!fitPending.current) return;
                    fitPending.current = false;
                    fgRef.current?.zoomToFit(400, 36);
                  }}
                  onNodeClick={(n) => {
                    const { symbol_name, rel_path } = n as GraphNode;
                    void inspect(symbol_name || rel_path);
                  }}
                  onRenderFramePost={(ctx, scale) =>
                    drawNames(
                      ctx,
                      scale,
                      byWeight.map(({ label, x, y, val }) => ({
                        name: label,
                        x,
                        y,
                        radius: Math.sqrt(val) * NODE_SIZE,
                        color: colors.name,
                      })),
                      "ui-monospace, SFMono-Regular, Menlo, monospace",
                      colors.edge,
                    )
                  }
                />
              </Suspense>
            ) : (
              <div className="h-full flex flex-col items-center justify-center gap-3 text-xs text-muted px-6 text-center">
                {graphError ? (
                  <>
                    <ErrorNote>{graphError}</ErrorNote>
                    <button
                      type="button"
                      onClick={() => void loadGraph()}
                      className="btn-second px-3 py-1.5 text-xs cursor-pointer"
                    >
                      Try again
                    </button>
                  </>
                ) : loadingGraph ? null : folder ? (
                  `Nothing in the folder "${folder}". Check its path, or empty the field to see everything.`
                ) : (
                  `This checkout has no ${mode === "files" ? "files" : "functions or types"} to draw.`
                )}
              </div>
            )}

            {loadingGraph && (
              <div
                role="status"
                className="absolute left-1/2 top-3 -translate-x-1/2 px-3 py-1.5 rounded-full bg-panel/95 border border-line text-[0.6875rem] text-ink-2 flex items-center gap-1.5 whitespace-nowrap pointer-events-none"
              >
                <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
                Loading the graph…
              </div>
            )}

            {simData.nodes.length > 0 && (
              <div className="absolute left-3 bottom-3 max-w-[calc(100%-1.5rem)] px-2.5 py-1.5 rounded-lg bg-panel/90 border border-line text-[0.6875rem] text-muted flex flex-wrap items-center gap-x-3 gap-y-1 pointer-events-none">
                {nodeKinds.length > 1 &&
                  nodeKinds.map((kind) => (
                    <span key={kind} className="flex items-center gap-1.5">
                      <span className="size-2 rounded-full" style={{ background: nodeColor(kind) }} />
                      {kind}
                    </span>
                  ))}
                {linkKinds.map((kind) => (
                  <span key={kind} className="flex items-center gap-1.5">
                    <span className="w-4 h-0.5" style={{ background: colors.links[kind] }} />
                    {kind}
                  </span>
                ))}
                <span>Select a {mode === "files" ? "file" : "symbol"} for details</span>
              </div>
            )}
          </div>

          {inspectorOpen && (
            <aside
              ref={inspectorRef}
              aria-label="Details"
              className={`bg-panel-2/60 border border-line rounded-xl overflow-hidden flex flex-col ${
                expanded ? "max-xl:max-h-[420px] xl:min-h-0" : "max-h-[max(420px,calc(100vh-310px))]"
              }`}
            >
              <div className="px-3.5 py-2 border-b border-line flex items-center justify-between gap-2 bg-panel">
                <h3 className="min-w-0 font-mono text-xs font-semibold text-ink wrap-anywhere">
                  {inspection?.query ?? inspectInput}
                </h3>
                <button
                  type="button"
                  onClick={closeInspector}
                  aria-label="Close details"
                  className="p-1.5 text-muted hover:text-ink rounded cursor-pointer"
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              </div>

              <div className="p-3.5 space-y-3.5 overflow-y-auto text-xs">
                {inspectError && <ErrorNote>{inspectError}</ErrorNote>}
                {inspection && (
                  <>
                    {inspection.definitions.length === 0 && (
                      <p className="text-muted leading-relaxed">
                        No function, type or file in this checkout has this name. Check the spelling, or
                        describe what it does under Search code.
                      </p>
                    )}
                    {inspection.related_facts.length > 0 && (
                      <section>
                        <h4 className="text-[0.6875rem] font-medium text-muted mb-1">
                          Facts that mention it ({inspection.related_facts.length})
                        </h4>
                        <ul className="space-y-1">
                          {inspection.related_facts.map((f) => (
                            <li
                              key={f.uuid}
                              className="bg-panel border border-line rounded-lg px-2.5 py-2 text-ink-2 leading-relaxed"
                            >
                              {!f.active && <span className="text-amber-300">No longer true: </span>}
                              {f.fact}
                            </li>
                          ))}
                        </ul>
                      </section>
                    )}
                    <Refs title="Called by" items={inspection.callers} limit={NEIGHBOR_LIMIT} onOpen={inspect} />
                    <Refs title="Calls" items={inspection.callees} limit={NEIGHBOR_LIMIT} onOpen={inspect} />
                    <Refs title="Implements" items={inspection.implements} limit={NEIGHBOR_LIMIT} onOpen={inspect} />
                    <Refs
                      title="Implemented by"
                      items={inspection.implemented_by}
                      limit={NEIGHBOR_LIMIT}
                      onOpen={inspect}
                    />
                    <Refs
                      title="Imports"
                      items={inspection.imports.map((rel_path) => ({ rel_path }))}
                      onOpen={inspect}
                    />
                    <Refs
                      title="Imported by"
                      items={inspection.imported_by.map((rel_path) => ({ rel_path }))}
                      onOpen={inspect}
                    />
                    {inspection.definitions.length > 0 && (
                      <section>
                        <h4 className="text-[0.6875rem] font-medium text-muted mb-1">
                          Code{inspection.definitions.length === DEFINITION_LIMIT && ` (first ${DEFINITION_LIMIT} places)`}
                        </h4>
                        <ul className="space-y-2">
                          {inspection.definitions.map((d) => (
                            <li key={d.chunk_id} className="border border-line rounded-lg overflow-hidden">
                              <p className="px-3 py-1.5 font-mono text-[0.6875rem] text-ink wrap-anywhere" title={d.signature}>
                                {d.rel_path}<span className="whitespace-nowrap">:{d.start_line}-{d.end_line}</span>
                              </p>
                              <CodeSnippet content={d.content} path={d.rel_path} startLine={d.start_line} />
                            </li>
                          ))}
                        </ul>
                      </section>
                    )}
                    {inspection.definitions.length > 0 && inspection.related_facts.length === 0 && (
                      <p className="text-muted">No fact in memory mentions it.</p>
                    )}
                  </>
                )}
              </div>
            </aside>
          )}
        </div>

        {graph && (
          <p className="text-[0.6875rem] text-muted">
            {simData.nodes.length} {mode} and {simData.links.length} connections (counted).
            {simData.nodes.length === NODE_LIMIT &&
              " One picture holds no more, so some may be missing. Enter a folder above to see it completely."}
          </p>
        )}
      </div>
    </>
  );
}
