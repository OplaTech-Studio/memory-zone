// Run: node --experimental-strip-types src/lib/hooks.check.ts   (Node 22.15 or newer)
//
// Runs the data hooks by themselves, without a browser. What was loaded for one project must not be
// shown once another one is open, or none, no click may hide that the session is over, and what is
// said of a copy is about the text that was copied last.
import assert from "node:assert/strict";
import * as nodeModule from "node:module";

/* eslint-disable @typescript-eslint/no-explicit-any, react-hooks/exhaustive-deps */

interface Slot {
  value?: any;
  deps?: unknown[];
  clean?: void | (() => void);
}

// Just enough of React: state, memory and effects, with every cleanup before the first new effect.
const react: Record<string, any> = {};
(globalThis as any).reactOfTheCheck = react;

function run<T>(hook: () => T): { now: T; render: () => void } {
  const slots: Slot[] = [];
  let at = 0;
  let busy = false;
  let again = false;
  let effects: { slot: Slot; start: () => void | (() => void); deps: unknown[] }[] = [];
  const next = () => (slots[at++] ??= {});
  const same = (slot: Slot, deps: unknown[]) => slot.deps?.every((d, i) => Object.is(d, deps[i])) ?? false;
  const useMemo = (make: () => any, deps: unknown[]) => {
    const slot = next();
    if (!same(slot, deps)) Object.assign(slot, { value: make(), deps });
    return slot.value;
  };
  const hooks = {
    useState(first: any) {
      const slot = next();
      if (!("value" in slot)) slot.value = typeof first === "function" ? first() : first;
      const set = (to: any) => {
        const value = typeof to === "function" ? to(slot.value) : to;
        if (Object.is(value, slot.value)) return;
        slot.value = value;
        result.render();
      };
      return [slot.value, set];
    },
    useMemo,
    useCallback: (fn: any, deps: unknown[]) => useMemo(() => fn, deps),
    useRef: (first: any) => useMemo(() => ({ current: first }), []),
    useEffect(start: () => void | (() => void), deps: unknown[]) {
      const slot = next();
      if (!same(slot, deps)) effects.push({ slot, start, deps });
    },
  };
  const result = {
    now: undefined as T,
    render() {
      again = true;
      if (busy) return;
      busy = true;
      while (again) {
        again = false;
        at = 0;
        effects = [];
        Object.assign(react, hooks);
        result.now = hook();
        if (again) continue; // state was set while rendering
        for (const { slot } of effects) slot.clean?.();
        for (const { slot, start, deps } of effects) Object.assign(slot, { deps, clean: start() });
      }
      busy = false;
    },
  };
  result.render();
  return result;
}

(nodeModule as any).registerHooks({
  resolve(name: string, context: unknown, onward: (name: string, context: unknown) => unknown) {
    if (name === "react") {
      const names = ["useState", "useMemo", "useCallback", "useRef", "useEffect"];
      const code = names.map((n) => `export const ${n} = (...a) => reactOfTheCheck.${n}(...a);`).join("");
      return { url: `data:text/javascript,${encodeURIComponent(code)}`, shortCircuit: true };
    }
    if (name.startsWith("@/")) return onward(new URL(`../${name.slice(2)}.ts`, import.meta.url).href, context);
    return onward(name, context);
  },
});

const stored = new Map<string, string>();
Object.assign(globalThis, {
  localStorage: {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => void stored.set(key, value),
    removeItem: (key: string) => void stored.delete(key),
  },
});

const ANSWERS: [RegExp, unknown][] = [
  [/\/stats$/, { stats: { entity_count: 1, relationship_count: 1, episode_count: 1 } }],
  // Two pages of facts, the older one first.
  [/\/projects\/two\/memories\?limit=\d+$/, { entities: [{ uuid: "n", name: "N" }], edges: [{ uuid: "old", fact: "f", name: "R", created_at: "2026-01-01", source_node_uuid: "n", target_node_uuid: "m" }], next_cursor: "old|~" }],
  [/\/projects\/two\/memories\?.*cursor=old%7C~$/, { entities: [{ uuid: "m", name: "M" }], edges: [{ uuid: "new", fact: "f", name: "R", created_at: "2026-02-01", source_node_uuid: "m", target_node_uuid: "n" }], next_cursor: null }],
  [/\/memories\?/, { entities: [{ uuid: "n", name: "N" }], edges: [{ uuid: "e", fact: "f", name: "R", source_node_uuid: "n", target_node_uuid: "n" }] }],
  [/\/projects\/two\/episodes\?limit=\d+$/, { episodes: [{ uuid: "ep2" }], next_cursor: "t|ep2" }],
  [/\/projects\/two\/episodes\?.*cursor=t%7Cep2$/, { episodes: [{ uuid: "ep2" }, { uuid: "ep1" }], next_cursor: null }],
  [/\/episodes\?/, { episodes: [{ uuid: "ep" }] }],
  [/\/sagas$/, { sagas: [{ name: "s" }] }],
  [/\/communities$/, { communities: [] }],
  [/\/lineage$/, { edge: { uuid: "e" }, episodes: [] }],
];
const asked: string[] = [];
let status = 200;
/** While it is set, the server does not answer; it does when this is called. */
let held: (() => void)[] | null = null;
globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
  asked.push(url);
  if (held) await new Promise<void>((go) => held!.push(go));
  if (init.signal?.aborted) throw new DOMException("aborted", "AbortError");
  return new Response(JSON.stringify(ANSWERS.find(([path]) => path.test(url))?.[1] ?? {}), { status });
}) as typeof fetch;
const release = async (work: Promise<void>) => {
  const waiting = held!;
  held = null;
  waiting.forEach((go) => go());
  await work;
};

{
  const { useDashboardData } = await import("../hooks/useDashboardData.ts");
  let project = "a";
  const notices: string[] = [];
  const showNotice = (text: string) => void notices.push(text);
  const page = run(() => useDashboardData("token", project, showNotice));
  const open = (id: string) => {
    project = id;
    page.render();
  };
  const onScreen = () => {
    const d = page.now;
    return [d.entities, d.edges, d.episodes, d.sagasList].map((list) => list?.length ?? 0).concat(d.stats?.entity_count ?? 0);
  };

  assert.deepEqual([page.now.stats, page.now.sagasList], [null, null], "what is not loaded yet counts as nothing there");
  await page.now.fetchData();
  assert.deepEqual(onScreen(), [1, 1, 1, 1, 1]);
  assert.equal(page.now.loading, false);

  await page.now.handleFetchLineage("e");
  assert.ok(page.now.lineageData);
  open("b");
  assert.equal(page.now.lineageData, null, "the origin of a fact stays open over another project");
  assert.deepEqual(onScreen(), [0, 0, 0, 0, 0]);
  assert.equal(page.now.loading, true, "a project that is about to be loaded looks empty");
  await page.now.fetchData();
  assert.deepEqual(onScreen(), [1, 1, 1, 1, 1]);

  held = [];
  let work = page.now.handleFetchLineage("e");
  open("a");
  await release(work);
  assert.equal(page.now.lineageData, null, "the origin of a fact opens over another project");

  assert.equal(await page.now.handleDeleteEdge("e"), true);
  assert.deepEqual(notices.splice(0), ["Fact deleted."]);
  status = 500;
  assert.equal(await page.now.handleDeleteEdge("e"), false, "the question about a fact closes though nothing was deleted");
  status = 200;
  assert.deepEqual(notices.splice(0), ["Could not delete this fact. Try again."]);
  open("two");
  await page.now.fetchData();
  assert.deepEqual(
    page.now.edges.map((f) => [f.uuid, f.source_node_name, f.target_node_name]),
    [["new", "M", "N"], ["old", "N", "M"]],
    "facts beyond the first page are missing, or not the newest first",
  );
  await page.now.loadOlderEpisodes();
  assert.deepEqual(page.now.episodes.map((e) => e.uuid), ["ep2", "ep1"], "the older episodes cannot be reached");
  assert.equal(page.now.hasOlderEpisodes, false);
  open("a");

  // The last project is deleted, with everything there and once more while it is loaded.
  await page.now.fetchData();
  open("");
  assert.deepEqual(onScreen(), [0, 0, 0, 0, 0], "a deleted project is still on the page");
  assert.equal(page.now.loading, false);
  asked.length = 0;
  await page.now.fetchData();
  assert.deepEqual(asked, []);
  open("a");
  held = [];
  work = page.now.fetchData();
  open("");
  await release(work);
  assert.deepEqual(onScreen(), [0, 0, 0, 0, 0], "a deleted project comes back");
  assert.equal(page.now.loading, false);
  assert.deepEqual(notices, []);
}

{
  // The session is over: whatever is clicked leads to the sign-in page, not to "Try again".
  const { useDashboardData } = await import("../hooks/useDashboardData.ts");
  const { useSearch } = await import("../hooks/useSearch.ts");
  let ended = 0;
  (globalThis as any).window = { dispatchEvent: () => ended++ };
  const page = run(() => useDashboardData("token", "a", () => {})).now;
  const search = run(() => useSearch("a", "token", []));
  search.now.setGlobalSearchQuery("q");
  status = 401;
  const clicks: Record<string, () => Promise<unknown>> = {
    refresh: page.fetchData,
    source: () => page.handleFetchLineage("e"),
    "delete a fact": () => page.handleDeleteEdge("e"),
    "end a fact": () => page.handleInvalidateEdge("e"),
    "delete an episode": () => page.handleDeleteEpisode("ep"),
    "summarize the sagas": page.handleRunSagas,
    search: () => search.now.handleGlobalSearch({ preventDefault() {} } as any),
  };
  for (const [what, click] of Object.entries(clicks)) {
    ended = 0;
    await click();
    assert.ok(ended > 0, `"${what}" does not say that the session is over`);
  }
  status = 200;
}

{
  const { useCopied } = await import("../hooks/useCopied.ts");
  let refuses = false;
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      clipboard: {
        writeText: async () => {
          if (refuses) throw new DOMException("Document is not focused", "NotAllowedError");
        },
      },
    },
  });
  const timers: (() => void)[] = [];
  globalThis.setTimeout = ((fn: () => void) => timers.push(fn)) as unknown as typeof setTimeout;
  let text = "one";
  const button = run(() => useCopied(text));
  const said = () => button.now[0];
  const copy = () => button.now[1]();

  await copy();
  assert.equal(said(), "yes");
  refuses = true;
  await copy();
  timers.splice(0).forEach((end) => end());
  assert.equal(said(), "failed", "the end of the copy before took the failure away");
  text = "two";
  button.render();
  assert.equal(said(), "", "a text nobody has copied yet says that it could not be copied");
  refuses = false;
  await copy();
  assert.equal(said(), "yes");
  timers.splice(0).forEach((end) => end());
  assert.equal(said(), "");
}

console.log("ok: a project takes what was loaded with it, a session that is over is told, and so is a copy");
