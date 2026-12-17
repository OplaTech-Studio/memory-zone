"use client";

import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, Box, Info, Loader2, Maximize2, Minimize2, Scan, Search, Square, Waypoints, X } from "lucide-react";

import type { MemoryEntity, MemoryFact } from "@/types";

// Both renderers come from the same family (force-graph / 3d-force-graph), so data shape,
// accessors and interactions are shared. 2D draws to a canvas, 3D to WebGL via three.js;
// each is code-split and fetched only when first shown, and neither touches the DOM at build.
const ForceGraph2D = lazy(() => import("react-force-graph-2d"));
const ForceGraph3D = lazy(() => import("react-force-graph-3d"));

interface GraphViewProps {
  graphMode: "2d" | "3d";
  setGraphMode: (mode: "2d" | "3d") => void;
  entities: MemoryEntity[];
  edges: MemoryFact[];
  handleFetchLineage: (edgeUuid: string) => Promise<void>;
  /** Rendered floating at the bottom-left of the canvas (the KPI chips). */
  children?: React.ReactNode;
}

interface GNode {
  id: string;
  name: string;
  summary: string;
  labels: string[];
  degree: number;
  color: string;
  val: number;
  x?: number;
  y?: number;
  z?: number;
}
interface GLink {
  source: string | GNode;
  target: string | GNode;
  label: string;
  fact: string;
}
/** The handful of imperative methods used, common to both renderers. */
interface GraphHandle {
  zoomToFit: (ms?: number, padding?: number) => void;
  centerAt?: (x: number, y: number, ms?: number) => void;
  zoom?: (k: number, ms?: number) => void;
  cameraPosition?: (pos: object, lookAt?: object, ms?: number) => void;
  controls?: () => { autoRotate: boolean; autoRotateSpeed: number } | undefined;
}

// Cluster palette, tuned for a near-black background.
const PALETTE = ["#a78bfa", "#2dd4bf", "#f472b6", "#fbbf24", "#60a5fa", "#4ade80", "#fb7185", "#22d3ee", "#c084fc", "#facc15"];
const REL_SIZE = 3;

const hash = (s: string) => {
  let h = 0;
  for (const ch of s) h = (h * 31 + ch.charCodeAt(0)) | 0;
  return Math.abs(h);
};
const idOf = (v: string | GNode) => (typeof v === "object" ? v.id : v);

// nodeLabel/linkLabel take an HTML string, and entity names/facts are LLM-extracted from
// ingested user content — interpolating them raw makes any memory a script injection.
const esc = (s: string) =>
  String(s).replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!,
  );

function buildGraph(entities: MemoryEntity[], edges: MemoryFact[]) {
  // d3-force resolves every link against the node set and *throws* "node not found" on a miss
  // — on the simulation's first tick, asynchronously, where no try/catch sees it. The loop then
  // dies with every node at the origin (a 505-node project rendered as one sphere). The server
  // is meant to return a consistent subgraph (get_memories in app/routes/projects.py); this
  // filter stays anyway — one Set lookup per link against a silent, total failure.
  const known = new Set(entities.map((e) => e.uuid));
  const usable = edges.filter((e) => known.has(e.source_node_uuid) && known.has(e.target_node_uuid));
  if (usable.length !== edges.length) {
    console.warn(
      `[GraphView] ${edges.length - usable.length} of ${edges.length} relations reference ` +
        "an entity that was not returned, and cannot be drawn. The graph shown is incomplete.",
    );
  }

  const neighbors = new Map<string, Set<string>>(entities.map((e) => [e.uuid, new Set()]));
  for (const e of usable) {
    neighbors.get(e.source_node_uuid)!.add(e.target_node_uuid);
    neighbors.get(e.target_node_uuid)!.add(e.source_node_uuid);
  }
  const degree = (id: string) => neighbors.get(id)!.size;

  // ponytail: colour = the biggest hub among a node and its neighbours, so hubs and their
  // satellites share a hue. Not real community detection — use the Communities data if needed.
  const hubOf = (id: string) => {
    let best = id;
    for (const n of neighbors.get(id)!) if (degree(n) > degree(best)) best = n;
    return best;
  };

  const nodes: GNode[] = entities.map((e) => {
    const labels = e.labels ?? [];
    const color = labels.includes("Episodic")
      ? "#4ade80"
      : labels.includes("Community")
        ? "#fbbf24"
        : PALETTE[hash(hubOf(e.uuid)) % PALETTE.length];
    return {
      id: e.uuid,
      name: e.name,
      summary: e.summary || "",
      labels: labels.filter((l) => l !== "Entity"),
      degree: degree(e.uuid),
      color,
      val: 1 + Math.sqrt(degree(e.uuid)) * 1.5,
    };
  });
  const links: GLink[] = usable.map((e) => ({
    source: e.source_node_uuid,
    target: e.target_node_uuid,
    label: e.name,
    fact: e.fact || "",
  }));
  return { data: { nodes, links }, neighbors, usable };
}

/** Report an element's size; the renderers need explicit pixel dimensions. A callback ref,
 *  because the element mounts later than this hook (after the empty state gives way). */
function useSize() {
  const [el, setEl] = useState<HTMLElement | null>(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  useEffect(() => {
    if (!el) return;
    const ro = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      setSize({ width: Math.floor(width), height: Math.floor(height) });
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [el]);
  return [setEl, size] as const;
}

export default function GraphView({
  graphMode,
  setGraphMode,
  entities,
  edges,
  handleFetchLineage,
  children,
}: GraphViewProps) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const [canvasRef, size] = useSize();
  const fgRef = useRef<GraphHandle | undefined>(undefined);
  const fitted = useRef(false);

  const [hoverId, setHoverId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [isFullscreen, setIsFullscreen] = useState(false);

  const { data, neighbors, usable } = useMemo(() => buildGraph(entities, edges), [entities, edges]);
  const nodeById = useMemo(() => new Map(data.nodes.map((n) => [n.id, n])), [data]);
  const big = data.nodes.length > 800;

  // New data or renderer → fit once the layout settles.
  useEffect(() => {
    fitted.current = false;
  }, [nodeById, graphMode]);

  // A selection from before a refresh may be gone; treat it as no selection.
  const selected = selectedId ? nodeById.get(selectedId) : undefined;
  const focusId = hoverId ?? selected?.id ?? null;
  const lit = useMemo(() => {
    if (!focusId) return null;
    return new Set([focusId, ...(neighbors.get(focusId) ?? [])]);
  }, [focusId, neighbors]);
  const isLitLink = useCallback(
    (l: GLink) => !!focusId && (idOf(l.source) === focusId || idOf(l.target) === focusId),
    [focusId],
  );

  const focusNode = useCallback(
    (id: string) => {
      setSelectedId(id);
      const n = nodeById.get(id);
      const fg = fgRef.current;
      if (!n || !fg || n.x === undefined || n.y === undefined) return;
      if (graphMode === "2d") {
        fg.centerAt?.(n.x, n.y, 600);
        fg.zoom?.(2.2, 600);
      } else {
        const z = n.z ?? 0;
        const r = 1 + 90 / (Math.hypot(n.x, n.y, z) || 1);
        fg.cameraPosition?.({ x: n.x * r, y: n.y * r, z: z * r }, { x: n.x, y: n.y, z }, 900);
      }
    },
    [graphMode, nodeById],
  );

  // 3D drifts slowly until something is picked, then holds still so it can be read.
  useEffect(() => {
    if (graphMode !== "3d") return;
    const t = setTimeout(() => {
      const c = fgRef.current?.controls?.();
      if (c) {
        c.autoRotate = !selected;
        c.autoRotateSpeed = 0.4;
      }
    }, 300);
    return () => clearTimeout(t);
  }, [graphMode, selected, size.width]);

  useEffect(() => {
    const onChange = () => setIsFullscreen(document.fullscreenElement === wrapRef.current);
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, []);
  const toggleFullscreen = () =>
    document.fullscreenElement ? document.exitFullscreen() : wrapRef.current?.requestFullscreen();

  const nodeLabel = useCallback(
    (n: GNode) =>
      `<div style="font-weight:600;color:#e9ebf1;margin-bottom:2px">${esc(n.name)}</div>` +
      (n.summary ? `<div>${esc(n.summary.slice(0, 220))}${n.summary.length > 220 ? "…" : ""}</div>` : ""),
    [],
  );
  const linkLabel = useCallback(
    (l: GLink) =>
      `<div style="font-weight:600;color:#c4b5fd;margin-bottom:2px">${esc(l.label)}</div><div>${esc(l.fact)}</div>`,
    [],
  );
  const linkColor = useCallback(
    (l: GLink) => (isLitLink(l) ? "rgba(196,181,253,0.9)" : lit ? "rgba(120,128,150,0.08)" : "rgba(120,128,150,0.28)"),
    [isLitLink, lit],
  );
  const onEngineStop = useCallback(() => {
    if (fitted.current) return;
    fitted.current = true;
    fgRef.current?.zoomToFit(500, 60);
  }, []);

  // 2D: draw our own node — dot, ring when focused, label when zoomed in or relevant.
  const paintNode = useCallback(
    (n: GNode, ctx: CanvasRenderingContext2D, scale: number) => {
      if (n.x === undefined || n.y === undefined) return;
      const r = Math.sqrt(n.val) * REL_SIZE;
      const dim = lit && !lit.has(n.id);
      ctx.globalAlpha = dim ? 0.12 : 1;
      if (lit?.has(n.id)) {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r * 1.6, 0, 2 * Math.PI);
        ctx.fillStyle = n.color + "26";
        ctx.fill();
      }
      ctx.beginPath();
      ctx.arc(n.x, n.y, r, 0, 2 * Math.PI);
      ctx.fillStyle = n.color;
      ctx.fill();
      if (n.id === selectedId || n.id === hoverId) {
        ctx.lineWidth = 1.5 / scale;
        ctx.strokeStyle = "#ffffff";
        ctx.stroke();
      }
      const showLabel = (lit ? lit.has(n.id) : false) || scale > 1.6 || (n.degree >= 6 && scale > 0.7);
      if (showLabel) {
        const fs = Math.max(11 / scale, 1.5);
        ctx.font = `${n.id === focusId ? 600 : 500} ${fs}px ui-sans-serif, system-ui, sans-serif`;
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        ctx.fillStyle = dim ? "#7a8093" : "rgba(233,235,241,0.92)";
        const name = n.name.length > 32 ? n.name.slice(0, 31) + "…" : n.name;
        ctx.fillText(name, n.x, n.y + r + 2 / scale);
      }
      ctx.globalAlpha = 1;
    },
    [lit, selectedId, hoverId, focusId],
  );

  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    return data.nodes.filter((n) => n.name.toLowerCase().includes(q)).slice(0, 8);
  }, [query, data]);

  const selectedFacts = useMemo(
    () => (selectedId ? usable.filter((e) => e.source_node_uuid === selectedId || e.target_node_uuid === selectedId) : []),
    [selectedId, usable],
  );

  const common = {
    ref: fgRef as never,
    width: size.width,
    height: size.height,
    graphData: data,
    nodeId: "id",
    nodeVal: "val",
    nodeRelSize: REL_SIZE,
    nodeLabel: nodeLabel as never,
    linkLabel: linkLabel as never,
    linkColor: linkColor as never,
    linkWidth: ((l: GLink) => (isLitLink(l) ? 1.6 : 0.6)) as never,
    linkDirectionalArrowLength: 3.5,
    linkDirectionalArrowRelPos: 1,
    linkDirectionalArrowColor: linkColor as never,
    // Particles only on the links around the focused node: animating every link is the frame
    // budget at ~900 links, and the graph people most need to rotate is the big one.
    linkDirectionalParticles: ((l: GLink) => (isLitLink(l) ? 2 : 0)) as never,
    linkDirectionalParticleWidth: 2.2,
    linkDirectionalParticleSpeed: 0.006,
    linkDirectionalParticleColor: (() => "#c4b5fd") as never,
    onNodeHover: ((n: GNode | null) => setHoverId(n?.id ?? null)) as never,
    onNodeClick: ((n: GNode) => focusNode(n.id)) as never,
    onBackgroundClick: () => setSelectedId(null),
    onEngineStop,
    cooldownTicks: big ? 120 : 300,
  };

  if (entities.length === 0) {
    return (
      <div className="h-full flex flex-col items-center justify-center text-center p-8 app-backdrop">
        <div className="relative mb-5">
          <div className="absolute inset-0 bg-accent/30 blur-2xl rounded-full" />
          <Waypoints className="relative w-12 h-12 text-accent-soft" />
        </div>
        <h4 className="font-semibold text-ink mb-1">The graph is empty</h4>
        <p className="text-sm text-muted max-w-sm">
          Connect an agent or MCP client to this project and memories will appear here as they are extracted.
        </p>
      </div>
    );
  }

  return (
    <div ref={wrapRef} className="relative h-full w-full overflow-hidden app-backdrop">
      <div ref={canvasRef} className="absolute inset-0">
        {size.width > 0 && (
          <Suspense
            fallback={
              <div className="h-full flex items-center justify-center gap-2 text-sm text-muted">
                <Loader2 className="w-4 h-4 animate-spin motion-reduce:animate-none text-ink" /> Loading {graphMode.toUpperCase()} renderer…
              </div>
            }
          >
            {graphMode === "2d" ? (
              <ForceGraph2D
                {...common}
                backgroundColor="rgba(0,0,0,0)"
                nodeCanvasObject={paintNode as never}
                d3VelocityDecay={0.3}
              />
            ) : (
              <ForceGraph3D
                {...common}
                backgroundColor="rgba(0,0,0,0)"
                showNavInfo={false}
                controlType="orbit"
                nodeColor={((n: GNode) => (lit && !lit.has(n.id) ? "rgba(90,96,115,0.25)" : n.color)) as never}
                nodeOpacity={0.95}
                nodeResolution={big ? 6 : 14}
                linkOpacity={0.5}
              />
            )}
          </Suspense>
        )}
      </div>

      {/* Find a node */}
      <div className="absolute top-4 left-4 w-72 z-10">
        <div className="relative glass rounded-lg">
          <Search aria-hidden="true" className="absolute left-3 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-muted pointer-events-none" />
          <input
            aria-label="Find entity in graph"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && matches[0]) {
                focusNode(matches[0].id);
                setQuery("");
              }
              if (e.key === "Escape") setQuery("");
            }}
            placeholder={`Find among ${data.nodes.length.toLocaleString()} entities…`}
            className="w-full bg-transparent pl-9 pr-3 py-2 text-xs text-ink rounded-lg"
          />
        </div>
        {matches.length > 0 && (
          <div className="mt-1.5 glass rounded-lg p-1">
            {matches.map((n) => (
              <button
                key={n.id}
                type="button"
                onClick={() => {
                  focusNode(n.id);
                  setQuery("");
                }}
                className="w-full flex items-center gap-2 px-2.5 py-1.5 rounded-md text-left text-xs text-ink-2 hover:bg-panel-3 transition-colors cursor-pointer"
              >
                <span aria-hidden="true" className="size-2 rounded-full shrink-0" style={{ background: n.color }} />
                <span className="truncate flex-1">{n.name}</span>
                <span className="text-[10px] text-muted tabular-nums">{n.degree}</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Renderer controls */}
      <div className="absolute top-4 z-10 flex items-center gap-1.5 transition-[right] duration-150" style={{ right: selected ? 352 : 16 }}>
        <div className="glass rounded-lg p-0.5 flex">
          {(["2d", "3d"] as const).map((m) => (
            <button
              key={m}
              type="button"
              onClick={() => setGraphMode(m)}
              className={`flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium transition-colors cursor-pointer ${
                graphMode === m ? "bg-ink text-canvas" : "text-muted hover:text-ink"
              }`}
            >
              {m === "2d" ? <Square className="w-3 h-3" /> : <Box className="w-3 h-3" />}
              {m.toUpperCase()}
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={() => fgRef.current?.zoomToFit(500, 60)}
          className="glass size-8 rounded-lg flex items-center justify-center text-muted hover:text-ink transition-colors cursor-pointer"
          title="Fit to view"
          aria-label="Fit graph to view"
        >
          <Scan className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={toggleFullscreen}
          className="glass size-8 rounded-lg flex items-center justify-center text-muted hover:text-ink transition-colors cursor-pointer"
          title={isFullscreen ? "Exit fullscreen" : "Fullscreen"}
          aria-label={isFullscreen ? "Exit fullscreen" : "Enter fullscreen"}
        >
          {isFullscreen ? <Minimize2 className="w-3.5 h-3.5" /> : <Maximize2 className="w-3.5 h-3.5" />}
        </button>
      </div>

      {/* Bottom-left HUD */}
      <div className="absolute bottom-4 left-4 z-10 flex flex-col gap-2 pointer-events-none [&>*]:pointer-events-auto" style={{ right: selected ? 352 : 16 }}>
        {children}
        <p className="text-[11px] text-muted">
          {data.nodes.length.toLocaleString()} entities · {data.links.length.toLocaleString()} relations
          {usable.length !== edges.length && (
            <span className="text-amber-400"> · {edges.length - usable.length} relations reference missing entities</span>
          )}
          <span className="text-faint"> · scroll to zoom · drag to {graphMode === "3d" ? "orbit" : "pan"} · click a node</span>
        </p>
      </div>

      {/* Inspector */}
      {selected && (
        <aside className="absolute top-4 right-4 bottom-4 w-80 z-20 glass rounded-xl flex flex-col animate-slide-left motion-reduce:animate-none overflow-hidden">
          <div className="p-4 border-b border-line">
            <div className="flex items-start gap-2.5">
              <span
                aria-hidden="true"
                className="mt-1.5 size-2.5 rounded-full shrink-0"
                style={{ backgroundColor: selected.color }}
              />
              <div className="flex-1 min-w-0">
                <h3 className="text-sm font-semibold text-ink leading-snug break-words">{selected.name}</h3>
                <div className="flex flex-wrap items-center gap-1.5 mt-1.5">
                  {selected.labels.map((l) => (
                    <span key={l} className="text-[10px] font-medium px-1.5 py-0.5 rounded bg-panel-3 border border-line text-ink-2">
                      {l}
                    </span>
                  ))}
                  <span className="text-[11px] text-muted">
                    {selected.degree} connection{selected.degree === 1 ? "" : "s"}
                  </span>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setSelectedId(null)}
                className="p-1 rounded-md text-muted hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer"
                aria-label="Close inspector"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            {selected.summary && <p className="text-xs text-ink-2 leading-relaxed mt-3">{selected.summary}</p>}
          </div>

          <div className="flex-1 overflow-y-auto p-3 space-y-2">
            <h4 className="px-1 text-xs font-medium text-muted">
              Relations ({selectedFacts.length})
            </h4>
            {selectedFacts.map((f) => {
              const outgoing = f.source_node_uuid === selected.id;
              const otherId = outgoing ? f.target_node_uuid : f.source_node_uuid;
              const other = nodeById.get(otherId);
              return (
                <div key={f.uuid} className="rounded-lg bg-panel-2 border border-line p-3 hover:border-line-strong transition-colors">
                  <div className="flex items-center gap-1.5 text-[11px] mb-1.5">
                    {!outgoing && <ArrowRight className="w-3 h-3 text-muted rotate-180 shrink-0" />}
                    <span className="font-mono font-medium text-ink truncate">{f.name}</span>
                    {outgoing && <ArrowRight className="w-3 h-3 text-muted shrink-0" />}
                    <button
                      type="button"
                      onClick={() => focusNode(otherId)}
                      className="font-medium text-ink-2 hover:text-ink truncate hover:underline cursor-pointer"
                    >
                      {other?.name ?? "?"}
                    </button>
                  </div>
                  <p className="text-xs text-ink-2 leading-relaxed">{f.fact}</p>
                  <button
                    type="button"
                    onClick={() => handleFetchLineage(f.uuid)}
                    className="mt-2 flex items-center gap-1 text-[11px] font-medium text-muted hover:text-ink transition-colors cursor-pointer"
                  >
                    <Info className="w-3 h-3" /> Source lineage
                  </button>
                </div>
              );
            })}
            {selectedFacts.length === 0 && <p className="px-1 text-xs text-muted">No relations.</p>}
          </div>
        </aside>
      )}
    </div>
  );
}
