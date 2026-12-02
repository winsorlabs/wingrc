import { useEffect, useState } from "react";
import { api } from "../api";
import { isOpen, kindLabel, startedLine, statusSentence } from "../lib/generateJob";
import type { GenerateJob } from "../types";

// A baseline generate the worker runs: where it is, and what a person can
// do (Cancel while it is open; Retry or Discard once it has failed).
// Polls while the job is open. Shared by the wizard and Library > Tools.
export const POLL_MS = 3000;

export function useGenerateJobPolling(
  job: GenerateJob | null,
  onUpdate: (job: GenerateJob) => void,
  onError: (message: string) => void
) {
  const id = job?.id;
  const open = job ? isOpen(job) : false;
  useEffect(() => {
    if (!id || !open) return;
    const t = window.setTimeout(() => {
      api
        .getGenerateJob(id)
        .then(onUpdate)
        .catch((e) => onError(e instanceof Error ? e.message : "Could not read the generate"));
    }, POLL_MS);
    return () => window.clearTimeout(t);
    // Re-armed on every update of the job, which changes `job`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, open, job]);
}

function useNow(active: boolean): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    if (!active) return;
    const t = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(t);
  }, [active]);
  return now;
}

interface Props {
  job: GenerateJob;
  onChange: (job: GenerateJob) => void;
  compact?: boolean;
}

export function GenerateJobPanel({ job, onChange, compact }: Props) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const now = useNow(isOpen(job));

  async function act(fn: (id: string) => Promise<GenerateJob>) {
    setBusy(true);
    setError(null);
    try {
      onChange(await fn(job.id));
    } catch (e) {
      setError(e instanceof Error ? e.message : "That did not work");
    } finally {
      setBusy(false);
    }
  }

  const failed = job.status === "failed";
  return (
    <div className={`generate-job generate-job--${job.status}`} role="status">
      {!compact && (
        <div className="generate-job-title">
          Generate for <strong>{job.product_key}</strong>, {kindLabel(job)}
          {job.input_names.length > 0 && <> ({job.input_names.join(", ")})</>}
        </div>
      )}
      <div className={failed ? "form-error" : "field-hint"}>{statusSentence(job, now)}</div>
      {!compact && <div className="field-hint">{startedLine(job)}</div>}
      {job.attempts.length > 0 && !compact && (
        <div className="field-hint">
          Earlier attempt{job.attempts.length === 1 ? "" : "s"}:{" "}
          {job.attempts.map((a) => `failed at "${a.failed_step ?? "the start"}": ${a.error ?? "no reason"}`).join("; ")}
        </div>
      )}
      {error && <div className="form-error">{error}</div>}
      <div className="generate-job-actions">
        {isOpen(job) && !job.cancel_requested && (
          <button className="btn-ghost btn-sm" disabled={busy} onClick={() => act(api.cancelGenerateJob)}>
            Cancel generate
          </button>
        )}
        {failed && job.retryable && (
          <button className="btn-primary btn-sm" disabled={busy} onClick={() => act(api.retryGenerateJob)}>
            Retry
          </button>
        )}
        {(failed || job.status === "succeeded") && (
          <button className="btn-ghost btn-sm" disabled={busy} onClick={() => act(api.discardGenerateJob)}>
            Discard
          </button>
        )}
      </div>
      {isOpen(job) && !compact && (
        <div className="field-hint">
          You can close this window: the generate keeps running, and Library › Tools lists it until it is applied
          or discarded.
        </div>
      )}
    </div>
  );
}
