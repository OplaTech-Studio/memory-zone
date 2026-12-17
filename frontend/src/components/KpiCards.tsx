"use client";


import type { Stats, RetrievalCostMetrics } from "@/types";

interface KpiCardsProps {
  stats: Stats;
  retrievalCost: RetrievalCostMetrics;
  /** Floating over the graph canvas: compact translucent strip instead of full-width bar. */
  overlay?: boolean;
}

// Every figure says how it was obtained (see AGENTS.md): counted = exact rows, measured = the
// model endpoint's usage field, estimated = characters/4. Do not add a savings figure here.
const SOURCE_STYLE = {
  counted: "text-emerald-400/90",
  measured: "text-sky-400/90",
  estimated: "text-amber-400/90",
} as const;

export default function KpiCards({ stats, retrievalCost, overlay }: KpiCardsProps) {
  const tiles: {
    label: string;
    value: string;
    source: keyof typeof SOURCE_STYLE;
    note?: string;
  }[] = [
    { label: "Entities", value: stats.entity_count.toLocaleString(), source: "counted" },
    { label: "Relations", value: stats.relationship_count.toLocaleString(), source: "counted" },
    { label: "Episodes", value: stats.episode_count.toLocaleString(), source: "counted" },
    { label: "Build tokens", value: stats.total_tokens_used.toLocaleString(), source: "measured" },
    {
      label: "Tokens / read",
      value: retrievalCost.perCall !== null ? retrievalCost.perCall.toLocaleString() : "—",
      source: "estimated",
      note:
        retrievalCost.calls > 0
          ? `over ${retrievalCost.calls.toLocaleString()} read${retrievalCost.calls === 1 ? "" : "s"}`
          : "never read yet",
    },
  ];

  if (overlay) {
    return (
      <section
        aria-label="Project memory metrics"
        className="glass rounded-xl inline-flex flex-wrap items-center divide-x divide-line max-w-full"
      >
        {tiles.map(({ label, value, source }) => (
          <div key={label} className="px-3 py-1.5 flex items-baseline gap-2">
            <span className="text-[11px] text-muted">{label}</span>
            <span className="text-[13px] font-semibold tabular-nums text-ink">{value}</span>
            <span className={`text-[10px] ${SOURCE_STYLE[source]}`}>{source}</span>
          </div>
        ))}
      </section>
    );
  }

  return (
    <section
      aria-label="Project memory metrics"
      className="bg-panel border border-line rounded-xl grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 divide-y sm:divide-y-0 sm:divide-x divide-line overflow-hidden"
    >
      {tiles.map(({ label, value, source, note }) => (
        <div key={label} className="px-4 py-3 flex flex-col justify-between gap-1 min-w-0">
          <div className="flex items-center justify-between gap-2 text-[11px]">
            <span className="text-muted truncate">{label}</span>
            <span className={`${SOURCE_STYLE[source]} shrink-0`}>{source}</span>
          </div>
          <div className="flex items-baseline gap-2 min-w-0">
            <span className="text-lg font-semibold tabular-nums text-ink leading-tight">
              {value}
            </span>
            {note && <span className="text-[11px] text-muted truncate">{note}</span>}
          </div>
        </div>
      ))}
    </section>
  );
}
