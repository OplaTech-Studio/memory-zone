"use client";

import type { Stats, RetrievalCostMetrics } from "@/types";

interface KpiCardsProps {
  /** null while they are not known. */
  stats: Stats | null;
  retrievalCost: RetrievalCostMetrics;
  /** Floating over the graph canvas: compact translucent strip instead of full-width bar. */
  overlay?: boolean;
}

export default function KpiCards({ stats, retrievalCost, overlay }: KpiCardsProps) {
  const { calls, perCall } = retrievalCost;
  // Every figure says how it was obtained (see AGENTS.md), once for all that were obtained the
  // same way. Do not add a savings figure here.
  const count = (key: "entity_count" | "relationship_count" | "episode_count" | "total_tokens_used") =>
    stats ? stats[key].toLocaleString("en") : "—"; // "0, counted" would be said of a memory that is full
  const groups: { source: string; how: string; note?: string; items: [string, string][] }[] = [
    {
      source: "counted",
      how: "Exact number of entries in the database",
      items: [
        ["Entities", count("entity_count")],
        ["Facts", count("relationship_count")],
        ["Episodes", count("episode_count")],
      ],
    },
    {
      source: "measured",
      how: "Reported by the language model that turns episodes into facts",
      items: [["Tokens to build memory", count("total_tokens_used")]],
    },
    {
      source: "estimated",
      how: "Worked out from the length of the text an agent was given",
      note: !stats ? undefined : calls > 0 ? `over ${calls.toLocaleString("en")} read${calls === 1 ? "" : "s"}` : "not read yet",
      items: [["Tokens per read", perCall !== null ? perCall.toLocaleString("en") : "—"]],
    },
  ];

  if (overlay) {
    return (
      <section
        aria-label="Size of this memory"
        className="glass rounded-xl w-fit max-w-full flex flex-wrap items-center gap-y-0.5 py-1.5"
      >
        {groups.map(({ source, how, items }) => (
          <div key={source} className="px-3 flex flex-wrap items-baseline gap-x-3">
            {items.map(([label, value]) => (
              <span key={label} className="text-[0.6875rem] text-muted">
                {label} <span className="ml-0.5 text-[0.8125rem] font-semibold tabular-nums text-ink">{value}</span>
              </span>
            ))}
            <span title={how} className="text-[0.6875rem] text-muted">
              {source}
            </span>
          </div>
        ))}
      </section>
    );
  }

  return (
    <section
      aria-label="Size of this memory"
      className="bg-panel border border-line rounded-xl grid grid-cols-2 lg:grid-cols-[2fr_1fr_1fr] overflow-hidden"
    >
      {groups.map(({ source, how, note, items }, i) => (
        <div
          key={source}
          className={`px-4 py-3 space-y-1 border-line ${
            i === 0 ? "col-span-2 lg:col-span-1 border-b lg:border-b-0" : i === 1 ? "lg:border-l" : "border-l"
          }`}
        >
          <dl className={items.length > 1 ? "grid grid-cols-3 gap-3" : undefined}>
            {items.map(([label, value]) => (
              <div key={label}>
                <dt className="text-xs text-muted">{label}</dt>
                <dd className="text-lg font-semibold tabular-nums text-ink leading-tight">{value}</dd>
              </div>
            ))}
          </dl>
          <p title={how} className="text-[0.6875rem] text-muted">
            {source}
            {note && `, ${note}`}
          </p>
        </div>
      ))}
    </section>
  );
}
