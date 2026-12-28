/**
 * What the Communities page says about a rebuild (see communityRebuild.check.ts).
 *
 * A rebuild is a job of minutes, and the API answers for programs: a job id, a state, and an
 * error such as "APIConnectionError: Connection error.". These functions turn one look at the
 * job into a sentence for the person who asked for it, and say when the page stops looking.
 */

/** The job as GET /memory/jobs/{id} returns it. */
export interface RebuildJob {
  state: string;
  error: string | null;
}

export interface Rebuild {
  /**
   * working: the page looks again. done, failed: the job is over. lost: the page has stopped
   * looking but the job may go on, so the person can have it look again.
   */
  phase: "working" | "done" | "failed" | "lost";
  text: string;
}

/** Looks in a row that may go unanswered: a restart of the server must not end the wait. */
const MAX_MISSES = 10;
/** The server stops an attempt after half an hour. A wait for quota can last for days. */
const MAX_WAIT_MS = 60 * 60_000;

/** Pause before the next look: short while a small project may be done any moment, then long. */
export function lookPause(waitedMs: number): number {
  return waitedMs < 60_000 ? 3_000 : 15_000;
}

/**
 * What one look at the job means. `job` is "gone" when the server does not know it (404), and
 * null when the server gave no usable answer, `misses` times in a row by now.
 */
export function describeRebuild(job: RebuildJob | "gone" | null, waitedMs: number, misses: number): Rebuild {
  if (job === "gone") {
    return {
      phase: "failed",
      text: "The server no longer knows this rebuild. That happens when the memory of the project is cleared. Start it again if you still need it.",
    };
  }
  if (job?.state === "done") return describeResult(null);
  if (job?.state === "failed") return { phase: "failed", text: failureText(job.error ?? "") };
  if (job === null && misses >= MAX_MISSES) {
    return {
      phase: "lost",
      text: "Could not reach the server. The rebuild may still be going on there. Check your connection, then click Check again.",
    };
  }
  if (waitedMs >= MAX_WAIT_MS) {
    return {
      phase: "lost",
      text: "This takes much longer than usual, so the page has stopped checking. The server carries on by itself. Click Check again to see how far it is.",
    };
  }
  return { phase: "working", text: workingText(job?.state, waitedMs) };
}

/** The end of a rebuild that worked. `found` is null when the new list could not be loaded. */
export function describeResult(found: number | null): Rebuild {
  if (found === null) {
    return {
      phase: "done",
      text: "The rebuild is done, but the communities could not be loaded. Click Refresh at the top to try again.",
    };
  }
  if (found === 0) {
    return { phase: "done", text: "There is nothing to group yet. Communities appear once this project has facts." };
  }
  return { phase: "done", text: `Done. ${found} ${found === 1 ? "community" : "communities"} found.` };
}

/** Why the server did not take the request. `detail` names a setting only its operator knows. */
export function describeRefusal(status: number, detail: unknown): Rebuild {
  // A proxy in front of a stopped server answers 503 as well, but not with this text.
  const off = status === 503 && typeof detail === "string" && detail.includes("disabled");
  return { phase: "failed", text: off ? SWITCHED_OFF : "Could not start the rebuild. Try again in a few minutes." };
}

const SWITCHED_OFF =
  "Rebuilding communities is switched off on this server. Whoever runs the server can switch it on.";

function workingText(state: string | undefined, waitedMs: number): string {
  switch (state) {
    case undefined:
      return "Could not reach the server. Trying again…";
    case "pending":
      return "Waiting for the server to start. It rebuilds one project at a time.";
    case "retrying":
      return "The last attempt did not work. The server tries again by itself in a few minutes.";
    case "waiting for quota":
      return "The AI model of the server has reached its usage limit. The rebuild goes on by itself when the limit is lifted, which can take hours.";
    case "waiting for the model":
      return "The AI model or the graph database of the server cannot be reached. The rebuild goes on by itself when it is back.";
    default:
      return waitedMs < 10 * 60_000
        ? "Grouping what this project knows. This can take several minutes. You can leave this page."
        : "Still grouping. A large project can take half an hour. You can leave this page.";
  }
}

/** `error` is written by the worker: a sentence of its own, or "ExceptionName: message". */
function failureText(error: string): string {
  if (error.includes("disabled")) return SWITCHED_OFF;
  if (error.startsWith("dropped: project memory was flushed")) {
    return "The rebuild was dropped, because the memory of this project was cleared after it was started.";
  }
  return `The rebuild did not finish. ${failureReason(error)}`;
}

function failureReason(error: string): string {
  if (error.startsWith("timed out")) {
    return "It took longer than the server allows. Try again when the server is less busy.";
  }
  if (/RateLimit|quota/i.test(error)) {
    return "The AI model of the server has reached its usage limit. Try again when the limit is lifted.";
  }
  if (/APIConnectionError|APITimeoutError/.test(error)) {
    return "The server could not reach its AI model. Try again in a few minutes.";
  }
  if (/AuthenticationError|PermissionDeniedError/.test(error)) {
    return "The AI model did not accept the key of the server. Whoever runs the server has to check it.";
  }
  return "Something went wrong on the server, and its log says what. You can try again.";
}
