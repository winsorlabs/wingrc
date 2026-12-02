// What the screen says about a baseline generate the worker runs
// (backend/app/generate_jobs.py). Pure, so the sentences are tested.
import type { GenerateJob } from "../types";

export const OPEN_STATUSES = new Set(["queued", "running"]);

export function isOpen(job: GenerateJob): boolean {
  return OPEN_STATUSES.has(job.status);
}

export function elapsed(fromIso: string, now: Date): string {
  const s = Math.max(0, Math.round((now.getTime() - new Date(fromIso).getTime()) / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

function when(iso: string): string {
  return new Date(iso).toLocaleString();
}

export function kindLabel(job: GenerateJob): string {
  return job.kind === "documents_with_research" ? "with web research" : "from documents";
}

export function startedLine(job: GenerateJob): string {
  return `Started by ${job.started_by_name ?? "someone"} at ${when(job.created_at)}.`;
}

/** One or two sentences: where the job is and what happens next. */
export function statusSentence(job: GenerateJob, now: Date): string {
  switch (job.status) {
    case "queued": {
      const waited = elapsed(job.queued_at, now);
      const late = now.getTime() - new Date(job.queued_at).getTime() > 2 * 60 * 1000;
      return late
        ? `Queued ${waited} ago and not started. The worker may not be running; if no worker takes it, it fails an hour after it was queued.`
        : `Queued ${waited} ago, waiting for the worker.`;
    }
    case "running": {
      const step = job.step_label ?? "Starting";
      const call = Math.min(job.steps_done + 1, job.steps_total);
      const since = job.started_at ? `, running for ${elapsed(job.started_at, now)}` : "";
      const stopping = job.cancel_requested ? " Cancel requested: it stops after the current model call." : "";
      return `${step}: model call ${call} of ${job.steps_total}${since}.${stopping}`;
    }
    case "succeeded":
      return job.expires_at
        ? `Ready to review. Kept until ${when(job.expires_at)} unless applied or discarded.`
        : "Ready to review.";
    case "failed": {
      const where = job.failed_step ? ` at "${job.failed_step}"` : "";
      const keep = job.retryable && job.expires_at
        ? ` The documents are kept until ${when(job.expires_at)} for Retry, which resumes after the last model call that finished.`
        : " Its documents are gone, so it cannot be retried; start a new generate.";
      return `Failed${where}: ${job.error ?? "no reason recorded"}.${keep}`;
    }
    case "cancelled":
      return "Cancelled. Its documents were deleted.";
    case "applied":
      return "Applied.";
    case "discarded":
      return "Discarded.";
    case "replaced":
      return "Replaced by a newer generate for this tool.";
    case "expired":
      return "Expired: nobody applied or retried it in time, so its result and documents were deleted.";
  }
}
