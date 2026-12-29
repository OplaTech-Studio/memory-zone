"use client";

import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, Loader2, Maximize2, Minimize2, Scan, Search, X } from "lucide-react";

import { useLayer } from "@/hooks/useLayer";
import { useLook } from "@/hooks/useLook";
import { NoLongerTrue, NothingToShow } from "@/components/FactLedger";
import { clip } from "@/lib/clip";
import { endedAt, type FactEnd } from "@/lib/factDates";
import { drawNames, onScreen, type Camera } from "@/lib/graphNames";
import { finds } from "@/lib/marks";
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
  edges: (MemoryFact & FactEnd)[];
  handleFetchLineage: (edgeUuid: string) => Promise<void>;
  /** Facts the project has beyond the ones that were loaded. */
  notLoaded?: number;
  loading?: boolean;
  failed?: boolean;
  /** Rendered floating at the bottom-left of the canvas (the KPI chips). */
  children?: React.ReactNode;
}

interface GNode {
  id: string;
  name: string;
  summary: string;
  labels: string[];
  degree: number;
  /** Its place in COLORS[look].clusters. */
  cluster: number;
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
  ended: boolean;
}
/** The handful of imperative methods used, common to both renderers. */
interface GraphHandle {
  zoomToFit: (ms?: number, padding?: number) => void;
  centerAt?: (x: number, y: number, ms?: number) => void;
  zoom?: (k: number, ms?: number) => void;
  cameraPosition?: (pos: object, lookAt?: object, ms?: number) => void;
  controls?: () => { autoRotate: boolean; autoRotateSpeed: number } | undefined;
  camera?: () => Camera; // 3D only
}

// The colours of what is drawn on a canvas, which cannot use those of the styles. `clusters` have the
// same hues in the same places, each at least 4.5 to 1 on its background.
const COLORS = {
  dark: {
    clusters: ["#a78bfa", "#2dd4bf", "#f472b6", "#fbbf24", "#60a5fa", "#4ade80", "#fb7185", "#22d3ee", "#c084fc", "#facc15"],
    name: "rgba(233,235,241,0.92)",
    edge: "rgba(9,9,11,0.8)",
    ring: "#ffffff",
    link: "rgba(120,128,150,0.28)",
    dimLink: "rgba(120,128,150,0.08)",
    litLink: "rgba(196,181,253,0.9)",
    particle: "#c4b5fd",
    dim: "rgba(90,96,115,0.25)",
  },
  light: {
    clusters: ["#7c3aed", "#0f766e", "#be185d", "#b45309", "#2563eb", "#15803d", "#e11d48", "#0e7490", "#9333ea", "#a16207"],
    name: "rgba(24,24,27,0.95)",
    edge: "rgba(250,250,250,0.85)",
    ring: "#18181b",
    link: "rgba(90,96,115,0.38)",
    dimLink: "rgba(90,96,115,0.1)",
    litLink: "rgba(109,40,217,0.8)",
    particle: "#6d28d9",
    dim: "rgba(120,126,145,0.25)",
  },
};
/** Places in `clusters`. */
const AMBER = 3;
const GREEN = 5;
const REL_SIZE = 3;
const NAME_FONT = "ui-sans-serif, system-ui, sans-serif";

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

function buildGraph(entities: MemoryEntity[], edges: (MemoryFact & FactEnd)[]) {
  // d3-force resolves every link against the node set and *throws* "node not found" on a miss
  // — on the simulation's first tick, asynchronously, where no try/catch sees it. The loop then
  // dies with every node at the origin (a 505-node project rendered as one sphere). The server
  // is meant to return a consistent subgraph (get_memories in app/routes/projects.py); this
  // filter stays anyway — one Set lookup per link against a silent, total failure.
  const known = new Set(entities.map((e) => e.uuid));
  const usable = edges.filter((e) => known.has(e.source_node_uuid) && known.has(e.target_node_uuid));
  if (usable.length !== edges.length) {
    console.warn(
      `[GraphView] ${edges.length - usable.length} of ${edges.length} facts name ` +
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
    const cluster = labels.includes("Episodic")
      ? GREEN
      : labels.includes("Community")
        ? AMBER
        : hash(hubOf(e.uuid)) % COLORS.dark.clusters.length;
    return {
      id: e.uuid,
      name: e.name,
      summary: e.summary || "",
      labels: labels.filter((l) => l !== "Entity"),
      degree: degree(e.uuid),
      cluster,
      val: 1 + Math.sqrt(degree(e.uuid)) * 1.5,
    };
  });
  const links: GLink[] = usable.map((e) => ({
    source: e.source_node_uuid,
    target: e.target_node_uuid,
    label: e.name,
    fact: e.fact || "",
    ended: endedAt(e) !== null,
  }));
  return { data: { nodes, links }, neighbors, usable };
}

/** A browser may be unable to draw in 3D: no graphics card, or one that is switched off. Without this
 *  that error takes the whole dashboard along, and the graph is the first page anybody opens. */
class Without3D extends React.Component<{ onFail: () => void; children: React.ReactNode }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  componentDidCatch() {
    this.props.onFail();
  }
  render() {
    return this.state.failed ? null : this.props.children;
  }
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
  notLoaded = 0,
  loading,
  failed,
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
  const [no3D, setNo3D] = useState(false);

  const colors = COLORS[useLook()];
  const colorOf = useCallback((n: GNode) => colors.clusters[n.cluster], [colors]);
  const { data, neighbors, usable } = useMemo(() => buildGraph(entities, edges), [entities, edges]);
  const nodeById = useMemo(() => new Map(data.nodes.map((n) => [n.id, n])), [data]);
  const big = data.nodes.length > 800;

  // New data or renderer → fit once the layout settles.
  useEffect(() => {
    fitted.current = false;
  }, [nodeById, graphMode]);

  // A selection from before a refresh may be gone; treat it as no selection.
  const selected = selectedId ? nodeById.get(selectedId) : undefined;
  useLayer(selected !== undefined, () => setSelectedId(null));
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
        c.autoRotate = !selected && !matchMedia("(prefers-reduced-motion: reduce)").matches;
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
      `<div style="font-weight:600;color:var(--color-ink);margin-bottom:2px">${esc(n.name)}</div>` +
      (n.summary ? `<div>${esc(clip(n.summary, 220))}</div>` : ""),
    [],
  );
  const linkLabel = useCallback(
    (l: GLink) =>
      `<div style="color:var(--color-ink);margin-bottom:2px">${esc(l.fact)}</div>` +
      `<div>${esc(l.label)}${l.ended ? " · no longer true" : ""}</div>`,
    [],
  );
  const linkColor = useCallback(
    (l: GLink) => (isLitLink(l) ? colors.litLink : lit ? colors.dimLink : colors.link),
    [isLitLink, lit, colors],
  );
  const onEngineStop = useCallback(() => {
    if (fitted.current) return;
    fitted.current = true;
    if (selected) focusNode(selected.id);
    else fgRef.current?.zoomToFit(500, 60);
  }, [selected, focusNode]);

  // 2D: draw our own node — dot, ring when focused. The names come after all dots, in paintNames.
  const paintNode = useCallback(
    (n: GNode, ctx: CanvasRenderingContext2D, scale: number) => {
      if (n.x === undefined || n.y === undefined) return;
      const r = Math.sqrt(n.val) * REL_SIZE;
      const dim = lit && !lit.has(n.id);
      ctx.globalAlpha = dim ? 0.12 : 1;
      if (lit?.has(n.id)) {
        ctx.beginPath();
        ctx.arc(n.x, n.y, r * 1.6, 0, 2 * Math.PI);
        ctx.fillStyle = colorOf(n) + "26";
        ctx.fill();
      }
      ctx.beginPath();
      ctx.arc(n.x, n.y, r, 0, 2 * Math.PI);
      ctx.fillStyle = colorOf(n);
      ctx.fill();
      if (n.id === selectedId || n.id === hoverId) {
        ctx.lineWidth = 1.5 / scale;
        ctx.strokeStyle = colors.ring;
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    },
    [lit, selectedId, hoverId, colors, colorOf],
  );

  // What a person looks at comes first, then its neighbours, then the rest.
  const rank = useCallback(
    (n: GNode) => (n.id === focusId ? 0 : n.id === selectedId ? 1 : lit?.has(n.id) ? 2 : 3),
    [lit, selectedId, focusId],
  );
  const nameOf = useCallback(
    (n: GNode) => ({ name: clip(n.name, 32), color: colors.name, bold: n.id === focusId }),
    [focusId, colors],
  );
  // While one is looked at, only it and its neighbours have names. The others are dim.
  const byWeight = useMemo(
    () => data.nodes.filter((n) => !lit || lit.has(n.id)).sort((a, b) => rank(a) - rank(b) || b.degree - a.degree),
    [data, lit, rank],
  );
  const paintNames = useCallback(
    (ctx: CanvasRenderingContext2D, scale: number) => {
      const dots = byWeight.map((n) => ({ ...nameOf(n), x: n.x, y: n.y, radius: Math.sqrt(n.val) * REL_SIZE }));
      drawNames(ctx, scale, dots, NAME_FONT, colors.edge);
    },
    [byWeight, nameOf, colors],
  );

  // 3D: the names lie on a canvas of their own above the scene.
  const namesRef = useRef<HTMLCanvasElement>(null);
  const layoutSteps = useRef(0);
  useEffect(() => {
    const canvas = namesRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;
    let frame = 0;
    let drawn = "";
    const draw = () => {
      frame = requestAnimationFrame(draw);
      const camera = fgRef.current?.camera?.();
      if (!camera) return;
      const now = `${layoutSteps.current} ${camera.matrixWorldInverse.elements}`;
      if (now === drawn) return; // neither the camera nor a dot has moved
      drawn = now;

      const density = canvas.width / size.width;
      ctx.setTransform(density, 0, 0, density, 0, 0);
      ctx.clearRect(0, 0, size.width, size.height);
      const dots = [];
      for (const n of byWeight) {
        if (n.x === undefined || n.y === undefined || n.z === undefined) continue;
        const at = onScreen(camera, size.width, size.height, n.x, n.y, n.z);
        if (at) dots.push({ ...nameOf(n), x: at.x, y: at.y, radius: Math.cbrt(n.val) * REL_SIZE * at.unit, rank: rank(n) });
      }
      // The largest on screen are the nearest and the best connected.
      drawNames(ctx, 1, dots.sort((a, b) => a.rank - b.rank || b.radius - a.radius), NAME_FONT, colors.edge);
    };
    draw();
    return () => cancelAnimationFrame(frame);
  }, [graphMode, size, byWeight, rank, nameOf, colors]);

  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    const fits = finds(q);
    // Enter opens the first one: the name as typed, then names that begin with it. Of two with the
    // same name, as an agent and a person may each have made one, that with more to tell.
    const rank = (name: string) => (name === q ? 0 : name.startsWith(q) ? 1 : 2);
    return data.nodes
      .filter((n) => fits(n.name))
      .sort((a, b) => rank(a.name.toLowerCase()) - rank(b.name.toLowerCase()) || b.degree - a.degree)
      .slice(0, 8);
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
    // Each arrow is a body of its own in 3D, and there are thousands of them in a big graph.
    linkDirectionalArrowLength: big && graphMode === "3d" ? 0 : 3.5,
    linkDirectionalArrowRelPos: 1,
    linkDirectionalArrowColor: linkColor as never,
    // Particles only on the links around the focused node: animating every link is the frame
    // budget at ~900 links, and the graph people most need to rotate is the big one.
    linkDirectionalParticles: ((l: GLink) => (isLitLink(l) ? 2 : 0)) as never,
    linkDirectionalParticleWidth: 2.2,
    linkDirectionalParticleSpeed: 0.006,
    linkDirectionalParticleColor: (() => colors.particle) as never,
    onNodeHover: ((n: GNode | null) => setHoverId(n?.id ?? null)) as never,
    onNodeClick: ((n: GNode) => focusNode(n.id)) as never,
    onBackgroundClick: () => setSelectedId(null),
    onEngineTick: () => void layoutSteps.current++,
    onEngineStop,
    cooldownTicks: big ? 120 : 300,
  };

  if (entities.length === 0) {
    return (
      <div className="h-full flex items-center justify-center app-backdrop">
        <NothingToShow what="facts" loading={loading} failed={failed} />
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
                <Loader2 aria-hidden="true" className="w-4 h-4 animate-spin motion-reduce:animate-none text-ink" /> Loading the graph…
              </div>
            }
          >
            {graphMode === "2d" ? (
              <ForceGraph2D
                {...common}
                backgroundColor="rgba(0,0,0,0)"
                nodeCanvasObject={paintNode as never}
                onRenderFramePost={paintNames}
                d3VelocityDecay={0.3}
              />
            ) : (
              <Without3D
                onFail={() => {
                  setNo3D(true);
                  setGraphMode("2d");
                }}
              >
                <ForceGraph3D
                  {...common}
                  backgroundColor="rgba(0,0,0,0)"
                  showNavInfo={false}
                  controlType="orbit"
                  nodeColor={((n: GNode) => (lit && !lit.has(n.id) ? colors.dim : colorOf(n))) as never}
                  nodeOpacity={0.95}
                  nodeResolution={big ? 6 : 14}
                  linkOpacity={0.5}
                />
              </Without3D>
            )}
          </Suspense>
        )}
        {graphMode === "3d" && size.width > 0 && (
          <canvas
            ref={namesRef}
            aria-hidden="true"
            width={size.width * devicePixelRatio}
            height={size.height * devicePixelRatio}
            style={size}
            className="absolute inset-0 pointer-events-none"
          />
        )}
      </div>

      {/* Find an entity */}
      <div className="absolute top-4 left-4 w-72 max-w-[calc(100%-13rem)] [@media(pointer:coarse)]:max-w-[calc(100%-15rem)] z-10">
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
              if (e.key === "Escape" && query) {
                e.stopPropagation(); // or the open entity would be closed as well
                setQuery("");
              }
            }}
            placeholder="Find an entity…"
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
                <span aria-hidden="true" className="size-2 rounded-full shrink-0" style={{ background: colorOf(n) }} />
                <span className="truncate flex-1">{n.name}</span>
                <span className="text-[0.6875rem] text-muted tabular-nums shrink-0">{n.degree} connected</span>
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Renderer controls */}
      <div
        className={`absolute top-4 right-4 z-10 flex items-center gap-1.5 transition-[right] duration-150 ${selected ? "sm:right-[352px]" : ""}`}
      >
        <div className="glass rounded-lg p-0.5 flex">
          {(["2d", "3d"] as const).map((m) => (
            <button
              key={m}
              type="button"
              onClick={() => setGraphMode(m)}
              disabled={m === "3d" && no3D}
              aria-pressed={graphMode === m}
              className={`px-2.5 py-1.5 rounded-md text-xs font-medium transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-default ${
                graphMode === m ? "bg-ink text-canvas" : "text-muted hover:text-ink"
              }`}
            >
              {m.toUpperCase()}
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={() => fgRef.current?.zoomToFit(500, 60)}
          className="glass size-8 rounded-lg flex items-center justify-center text-muted hover:text-ink transition-colors cursor-pointer"
          title="Show the whole graph"
          aria-label="Show the whole graph"
        >
          <Scan className="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          onClick={toggleFullscreen}
          className="glass size-8 rounded-lg flex items-center justify-center text-muted hover:text-ink transition-colors cursor-pointer"
          title={isFullscreen ? "Leave full screen" : "Full screen"}
          aria-label={isFullscreen ? "Leave full screen" : "Full screen"}
        >
          {isFullscreen ? <Minimize2 className="w-3.5 h-3.5" /> : <Maximize2 className="w-3.5 h-3.5" />}
        </button>
      </div>

      {/* Bottom-left HUD */}
      <div
        className={`absolute bottom-4 inset-x-4 z-10 flex flex-col gap-2 pointer-events-none [&>*]:pointer-events-auto ${selected ? "max-sm:hidden sm:right-[352px]" : ""}`}
      >
        {children}
        <p className="text-[0.6875rem] text-muted">
          {data.nodes.length.toLocaleString("en")} entities and {data.links.length.toLocaleString("en")} facts are drawn.
          Choose an entity to read its facts, scroll or pinch to zoom, drag to {graphMode === "3d" ? "turn" : "move"}.
          {no3D && " This browser cannot draw in 3D."}
          {notLoaded > 0 && (
            <span className="text-amber-400">
              {" "}
              {loading
                ? `Loading ${notLoaded.toLocaleString("en")} more facts…`
                : `${notLoaded.toLocaleString("en")} more facts are not in this picture. Search memory to find them.`}
            </span>
          )}
          {usable.length !== edges.length && (
            <span className="text-amber-400">
              {" "}
              {edges.length - usable.length} more cannot be drawn, because an entity they name is missing.
            </span>
          )}
        </p>
      </div>

      {/* Inspector */}
      {selected && (
        <aside
          aria-label={`Facts about ${selected.name}`}
          className="absolute inset-x-4 bottom-4 max-h-[45%] sm:left-auto sm:top-4 sm:w-80 sm:max-h-none z-20 glass rounded-xl flex flex-col animate-slide-left motion-reduce:animate-none overflow-hidden"
        >
          <div className="p-4 border-b border-line">
            <div className="flex items-start gap-2.5">
              <span
                aria-hidden="true"
                className="mt-1.5 size-2.5 rounded-full shrink-0"
                style={{ backgroundColor: colorOf(selected) }}
              />
              <div className="flex-1 min-w-0">
                <h3 className="text-sm font-semibold text-ink leading-snug break-words">{selected.name}</h3>
                {selected.labels.length > 0 && (
                  <p className="mt-0.5 text-xs text-muted">{selected.labels.join(", ")}</p>
                )}
              </div>
              <button
                type="button"
                onClick={() => setSelectedId(null)}
                className="p-1 [@media(pointer:coarse)]:-my-3 [@media(pointer:coarse)]:-mr-3 rounded-md text-muted hover:text-ink hover:bg-panel-3 transition-colors cursor-pointer flex items-center justify-center"
                aria-label="Close"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
          </div>

          {/* The summary scrolls with the facts: a long one would leave them no room. */}
          <div className="flex-1 min-h-0 overflow-y-auto p-3 space-y-2">
            {selected.summary && (
              <p className="px-1 pb-2 text-xs text-ink-2 leading-relaxed whitespace-pre-line break-words">{selected.summary}</p>
            )}
            <h4 className="px-1 text-xs text-muted">
              {selectedFacts.length === 0
                ? "No facts about it are drawn here."
                : `${selectedFacts.length} ${selectedFacts.length === 1 ? "fact" : "facts"} about it${notLoaded > 0 ? " in this picture" : ""}`}
            </h4>
            {selectedFacts.map((f) => {
              const outgoing = f.source_node_uuid === selected.id;
              const otherId = outgoing ? f.target_node_uuid : f.source_node_uuid;
              return (
                <div key={f.uuid} className="rounded-lg bg-panel-2 border border-line p-3 space-y-1.5">
                  <p className={`text-sm leading-relaxed break-words ${endedAt(f) ? "text-muted" : "text-ink"}`}>
                    {f.fact}
                  </p>
                  <NoLongerTrue fact={f} />
                  <div className="flex items-center gap-1.5 text-xs text-muted">
                    <span className="text-[0.6875rem] truncate">{f.name}</span>
                    <ArrowRight
                      aria-label={outgoing ? "to" : "from"}
                      className={`w-3 h-3 shrink-0 ${outgoing ? "" : "rotate-180"}`}
                    />
                    <button
                      type="button"
                      onClick={() => focusNode(otherId)}
                      className="[@media(pointer:coarse)]:py-4 text-ink-2 hover:text-ink truncate hover:underline underline-offset-2 cursor-pointer"
                    >
                      {nodeById.get(otherId)!.name}
                    </button>
                  </div>
                  <button
                    type="button"
                    onClick={() => handleFetchLineage(f.uuid)}
                    className="text-xs text-ink-2 hover:text-ink underline underline-offset-2 decoration-line-strong cursor-pointer"
                  >
                    Where this comes from
                  </button>
                </div>
              );
            })}
          </div>
        </aside>
      )}
    </div>
  );
}
