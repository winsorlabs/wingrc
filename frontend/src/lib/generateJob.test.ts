import { describe, expect, it } from "vitest";
import type { GenerateJob } from "../types";
import { elapsed, isOpen, statusSentence } from "./generateJob";

const NOW = new Date("2026-12-02T12:00:00Z");

function job(overrides: Partial<GenerateJob>): GenerateJob {
  return {
    id: "j",
    kind: "documents_with_research",
    product_key: "rocketcyber",
    product_id: "p",
    status: "queued",
    step_label: null,
    steps_done: 0,
    steps_total: 7,
    error: null,
    failed_step: null,
    attempts: [],
    input_names: ["crm.pdf"],
    inputs_kept: true,
    retryable: false,
    started_by_name: "Ada Admin",
    created_at: "2026-12-02T11:59:30Z",
    queued_at: "2026-12-02T11:59:30Z",
    started_at: null,
    finished_at: null,
    closed_at: null,
    cancel_requested: false,
    expires_at: null,
    result: null,
    ...overrides,
  };
}

describe("what the screen says about a generate", () => {
  it("counts elapsed time in seconds, minutes and hours", () => {
    expect(elapsed("2026-12-02T11:59:15Z", NOW)).toBe("45s");
    expect(elapsed("2026-12-02T11:55:50Z", NOW)).toBe("4m 10s");
    expect(elapsed("2026-12-02T10:30:00Z", NOW)).toBe("1h 30m");
  });

  it("names the step as a model call out of the total while running", () => {
    const s = statusSentence(
      job({ status: "running", step_label: "Web page 3 of 6", steps_done: 3, started_at: "2026-12-02T11:58:00Z" }),
      NOW
    );
    expect(s).toBe("Web page 3 of 6: model call 4 of 7, running for 2m 0s.");
  });

  it("says a cancel waits for the call in progress", () => {
    const s = statusSentence(job({ status: "running", step_label: "Reading the documents", cancel_requested: true }), NOW);
    expect(s).toContain("it stops after the current model call");
  });

  it("says a queued job no worker took may mean no worker is running", () => {
    expect(statusSentence(job({}), NOW)).toBe("Queued 30s ago, waiting for the worker.");
    const late = statusSentence(job({ queued_at: "2026-12-02T11:50:00Z" }), NOW);
    expect(late).toContain("The worker may not be running");
    expect(late).toContain("fails an hour after it was queued");
  });

  it("says where a failure happened, and whether Retry is still possible", () => {
    const retryable = statusSentence(
      job({
        status: "failed",
        failed_step: "Web page 2 of 6",
        error: "Anthropic returned HTTP 529 (after one retry): Overloaded",
        retryable: true,
        expires_at: "2026-12-05T12:00:00Z",
      }),
      NOW
    );
    expect(retryable).toMatch(/^Failed at "Web page 2 of 6": Anthropic returned HTTP 529/);
    expect(retryable).toContain("for Retry, which resumes after the last model call that finished");
    const gone = statusSentence(job({ status: "failed", error: "x", retryable: false, inputs_kept: false }), NOW);
    expect(gone).toContain("cannot be retried");
  });

  it("treats only queued and running as open", () => {
    expect(["queued", "running", "succeeded", "failed"].map((s) => isOpen(job({ status: s as GenerateJob["status"] }))))
      .toEqual([true, true, false, false]);
  });
});
