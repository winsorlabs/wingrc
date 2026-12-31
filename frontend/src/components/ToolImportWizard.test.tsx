// @vitest-environment jsdom
//
// Coverage for the baseline import wizard's dry-run -> review -> apply
// discipline (G.9 §3e/§4): an invalid file reports every problem and
// blocks Apply; a valid re-import for a product with active tenants shows
// the affected-org warning before anything is written. Documents mode's
// per-control review table is covered separately below: a missing
// coverage_basis renders as a flagged dropdown, picking a value and
// re-checking clears the flag and unblocks Apply.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, GenerateInProgressError } from "../api";
import type {
  BaselineControlDraft,
  BaselineImportPreview,
  DocumentIngestResult,
  GenerateJob,
  ProductDetail,
  ProductMetaDraft,
} from "../types";
import type { Recommendation, RecommendedRow } from "../lib/recommendation";
import { ToolImportWizard } from "./ToolImportWizard";

vi.mock("../api", () => {
  class GenerateInProgressError extends Error {
    jobId: string;
    constructor(message: string, jobId: string) {
      super(message);
      this.jobId = jobId;
    }
  }
  return {
    GenerateInProgressError,
    api: {
      dryRunBaselineImport: vi.fn(),
      applyBaselineImport: vi.fn(),
      startBaselineGenerate: vi.fn(),
      getGenerateJob: vi.fn(),
      getGenerateRecommendation: vi.fn(),
      cancelGenerateJob: vi.fn(),
      retryGenerateJob: vi.fn(),
      discardGenerateJob: vi.fn(),
      previewStructuredBaselineImport: vi.fn(),
      uploadToolDocument: vi.fn(),
      getToolDetail: vi.fn(),
    },
  };
});

// A generate is a job the worker runs (backend/app/generate_jobs.py).
function makeJob(overrides: Partial<GenerateJob> = {}): GenerateJob {
  return {
    id: "job-1",
    kind: "documents",
    product_key: "newtool",
    product_id: null,
    status: "queued",
    step_label: null,
    steps_done: 0,
    steps_total: 1,
    error: null,
    failed_step: null,
    attempts: [],
    input_names: ["crm.pdf"],
    inputs_kept: true,
    retryable: false,
    started_by_name: "Ada Admin",
    created_at: new Date().toISOString(),
    queued_at: new Date().toISOString(),
    started_at: null,
    finished_at: null,
    closed_at: null,
    cancel_requested: false,
    expires_at: null,
    result: null,
    ...overrides,
  };
}

function done(result: DocumentIngestResult): GenerateJob {
  return makeJob({ status: "succeeded", steps_done: 1, result, finished_at: new Date().toISOString() });
}

// A generate with no recommendation, unless a test says otherwise.
beforeEach(() => {
  vi.mocked(api.getGenerateRecommendation).mockResolvedValue(null);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function selectFile(input: HTMLElement, name = "baseline.yaml") {
  const file = new File(["key: value"], name, { type: "application/x-yaml" });
  fireEvent.change(input, { target: { files: [file] } });
}

function makePreview(overrides: Partial<BaselineImportPreview> = {}): BaselineImportPreview {
  return {
    problems: [],
    product_key: "rocketcyber",
    product_is_new: false,
    product_name: "RocketCyber",
    control_changes: [
      { control_id: "3.14.6", change_type: "changed", classification: "provider_satisfies", coverage_basis: "customer_system", field_diffs: {} },
    ],
    affected_org_count: 0,
    affected_org_names: [],
    row_problems: [],
    disclaim_flags: [],
    current_version_number: 1,
    next_version_number: 2,
    has_changes: true,
    ...overrides,
  };
}

function makeProduct(overrides: Partial<ProductMetaDraft> = {}): ProductMetaDraft {
  return {
    key: "newtool",
    name: "New Tool",
    provider: "Acme",
    category: "ESP",
    asset_type: "SPA",
    framework: "NIST 800-171 Rev 2 / CMMC L2",
    role: "Does a thing.",
    assumed_config: [],
    source_docs: ["crm.pdf"],
    ai_generated_at: null,
    ai_generated_model: null,
    ...overrides,
  };
}

function makeControlRow(overrides: Partial<BaselineControlDraft> = {}): BaselineControlDraft {
  return {
    row_index: 0,
    control: ["AC.L2-3.1.1"],
    classification: "provider_satisfies",
    coverage_basis: null,
    objectives: ["a"],
    provider_contribution: null,
    customer_action: null,
    evidence: [],
    note: null,
    scope_note: null,
    source: null,
    ...overrides,
  };
}

function makeProductDetail(overrides: Partial<ProductDetail> = {}): ProductDetail {
  return {
    id: "p1",
    key: "rocketcyber",
    name: "RocketCyber",
    provider: "Kaseya",
    category: "ESP",
    asset_type: "SPA",
    role: "Managed SIEM + SOC",
    assumed_config: [],
    is_published: true,
    source_docs: [],
    ai_generated_at: null,
    ai_generated_model: null,
    current_version_number: 1,
    baseline_controls: [
      {
        control_id: "AC.L2-3.1.1",
        family: "AC",
        title: "Limit system access",
        objectives: ["a"],
        classification: "provider_satisfies",
        coverage_basis: "customer_system",
        provider_contribution: null,
        customer_action: null,
        note: null,
        scope_note: null,
        evidence_specs: [],
      },
    ],
    documents: [],
    ...overrides,
  };
}

describe("ToolImportWizard — invalid file", () => {
  it("reports every problem at once and disables Apply", async () => {
    vi.mocked(api.dryRunBaselineImport).mockResolvedValue(
      makePreview({
        problems: [
          "Unknown control id: 3.99.99",
          "Evidence spec on a customer_owns row for 3.14.6",
          "coverage_basis 'bogus' is not valid",
        ],
      })
    );

    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    selectFile(document.querySelector("input[type=file]")!);
    fireEvent.click(screen.getByRole("button", { name: /Preview Import/ }));

    await screen.findByText(/3 problems/);
    expect(screen.getByText(/Unknown control id/)).toBeTruthy();
    expect(screen.getByText(/Evidence spec on a customer_owns row/)).toBeTruthy();
    expect(screen.getByText(/coverage_basis 'bogus'/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", true);
    expect(api.applyBaselineImport).not.toHaveBeenCalled();
  });
});

describe("ToolImportWizard — valid re-import with active tenants", () => {
  it("warns with the affected-org count before apply, then applies", async () => {
    vi.mocked(api.dryRunBaselineImport).mockResolvedValue(
      makePreview({ affected_org_count: 2, affected_org_names: ["Acme Corp", "Widgets Inc"] })
    );
    vi.mocked(api.applyBaselineImport).mockResolvedValue({
      product_id: "p1",
      product_key: "rocketcyber",
      baseline_controls: 1,
      evidence_specs: 0,
      version_number: 2,
      version_created: true,
      removed_controls: [],
    });

    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    selectFile(document.querySelector("input[type=file]")!);
    fireEvent.click(screen.getByRole("button", { name: /Preview Import/ }));

    await screen.findByText(/2 orgs already have this product/);
    expect(screen.getByText(/Acme Corp, Widgets Inc/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Apply Import/ }));

    await waitFor(() => expect(api.applyBaselineImport).toHaveBeenCalled());
    // An uploaded file makes no claim about how its rows were decided.
    expect(api.applyBaselineImport).toHaveBeenCalledWith(expect.any(File), undefined, undefined);
    await screen.findByText(/Imported 1 baseline control/);
  });
});

describe("ToolImportWizard — generate from vendor documents (per-control table)", () => {
  // Before T.1 (2026-11-19) an unset coverage basis tinted its row red and
  // printed the backend's sentence under it. It is now a question to answer:
  // untinted, a marker in words, counted once in the banner (PLAN-tool-import
  // 5.8). The scenario is the same; what it shows changed.
  it("asks an unset coverage basis as a question, and clears after picking a value and re-checking", async () => {
    vi.mocked(api.startBaselineGenerate).mockResolvedValue(done({
      yaml: "product:\n  key: newtool\ncontrols:\n  - control: AC.L2-3.1.1\n",
      preview: makePreview({
        problems: ["controls[0].coverage_basis must be explicitly set to one of ..."],
        product_is_new: true,
        product_key: "newtool",
        product_name: "New Tool",
        control_changes: [],
        row_problems: [
          {
            row_index: 0,
            field: "coverage_basis",
            message: "controls[0].coverage_basis must be explicitly set to one of ...",
            kind: "coverage_basis_unset",
            value: null,
          },
        ],
      }),
      product: makeProduct(),
      controls: [makeControlRow()],
    }));

    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /Generate from vendor documents/ }));

    fireEvent.change(screen.getByLabelText(/Product key/), { target: { value: "newtool" } });
    const fileInput = document.querySelector("input[type=file]")!;
    const doc = new File(["fake pdf"], "crm.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [doc] } });

    fireEvent.click(screen.getByRole("button", { name: /Generate Baseline/ }));

    await waitFor(() => expect(api.startBaselineGenerate).toHaveBeenCalledWith([doc], "newtool"));
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", true);

    const coverageSelect = screen.getByRole("combobox", { name: "On whose systems for row 0" });
    expect(coverageSelect.className).not.toContain("field-needs-decision");
    expect(screen.getAllByText("Answer: on whose systems?").length).toBe(1);
    expect(screen.getByRole("button", { name: /1 row needs “On whose systems\?” answered/ })).toBeTruthy();
    expect(screen.queryByText(/must be explicitly set/)).toBeNull();
    expect(document.querySelector("tr.needs-decision")).toBeNull();

    // Reviewer picks a value via the dropdown, then re-checks -- no YAML
    // text editing, no page reload of the row.
    vi.mocked(api.previewStructuredBaselineImport).mockResolvedValue({
      yaml: "product:\n  key: newtool\ncontrols:\n  - control: AC.L2-3.1.1\n    coverage_basis: customer_system\n",
      preview: makePreview({ product_is_new: true, product_key: "newtool", product_name: "New Tool" }),
      product: makeProduct(),
      controls: [makeControlRow({ coverage_basis: "customer_system" })],
    });

    fireEvent.change(coverageSelect, { target: { value: "customer_system" } });
    fireEvent.click(screen.getByRole("button", { name: /Re-check/ }));

    await waitFor(() =>
      expect(api.previewStructuredBaselineImport).toHaveBeenCalledWith(
        expect.objectContaining({
          controls: [expect.objectContaining({ coverage_basis: "customer_system" })],
        })
      )
    );
    await waitFor(() => expect(screen.queryByText("Answer: on whose systems?")).toBeNull());
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", false);
  });

  it("blocks Apply while a row is edited but not yet re-checked", async () => {
    vi.mocked(api.startBaselineGenerate).mockResolvedValue(done({
      yaml: "product:\n  key: newtool\ncontrols:\n  - control: AC.L2-3.1.1\n    coverage_basis: customer_system\n",
      preview: makePreview({ product_is_new: true, product_key: "newtool", product_name: "New Tool", control_changes: [] }),
      product: makeProduct(),
      controls: [makeControlRow({ coverage_basis: "customer_system" })],
    }));

    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /Generate from vendor documents/ }));
    fireEvent.change(screen.getByLabelText(/Product key/), { target: { value: "newtool" } });
    const doc = new File(["fake pdf"], "crm.pdf", { type: "application/pdf" });
    fireEvent.change(document.querySelector("input[type=file]")!, { target: { files: [doc] } });
    fireEvent.click(screen.getByRole("button", { name: /Generate Baseline/ }));

    await waitFor(() => expect(api.startBaselineGenerate).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", false);

    // Editing a field after the last successful check must re-block Apply
    // -- otherwise Apply could submit a `yaml` that no longer matches
    // what's on screen.
    fireEvent.change(screen.getByRole("combobox", { name: "Who is responsible for row 0" }), {
      target: { value: "shared" },
    });
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", true);
  });

  it("applies naming the generate, which attaches its documents on the server", async () => {
    vi.mocked(api.startBaselineGenerate).mockResolvedValue(done({
      yaml: "product:\n  key: newtool\ncontrols: []\n",
      preview: makePreview({ product_is_new: true, product_key: "newtool", control_changes: [] }),
      product: makeProduct(),
      controls: [],
    }));
    vi.mocked(api.applyBaselineImport).mockResolvedValue({
      product_id: "p-new",
      product_key: "newtool",
      baseline_controls: 0,
      evidence_specs: 0,
      version_number: 1,
      version_created: true,
      removed_controls: [],
    });

    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /Generate from vendor documents/ }));
    fireEvent.change(screen.getByLabelText(/Product key/), { target: { value: "newtool" } });
    const doc = new File(["fake pdf"], "crm.pdf", { type: "application/pdf" });
    fireEvent.change(document.querySelector("input[type=file]")!, { target: { files: [doc] } });
    fireEvent.click(screen.getByRole("button", { name: /Generate Baseline/ }));

    await waitFor(() => expect(api.startBaselineGenerate).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: /Apply Import/ }));

    await waitFor(() => expect(api.applyBaselineImport).toHaveBeenCalledWith(expect.any(File), "job-1", "[]"));
    expect(api.uploadToolDocument).not.toHaveBeenCalled();
  });

  function startGenerate() {
    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /Generate from vendor documents/ }));
    fireEvent.change(screen.getByLabelText(/Product key/), { target: { value: "newtool" } });
    const doc = new File(["fake pdf"], "crm.pdf", { type: "application/pdf" });
    fireEvent.change(document.querySelector("input[type=file]")!, { target: { files: [doc] } });
    fireEvent.click(screen.getByRole("button", { name: /Generate Baseline/ }));
  }

  it("shows a queued generate, polls it, and opens its result when it succeeds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(api.startBaselineGenerate).mockResolvedValue(makeJob());
      vi.mocked(api.getGenerateJob)
        .mockResolvedValueOnce(
          makeJob({ status: "running", step_label: "Reading the documents", started_at: new Date().toISOString() })
        )
        .mockResolvedValueOnce(
          done({
            yaml: "product:\n  key: newtool\ncontrols: []\n",
            preview: makePreview({ product_is_new: true, product_key: "newtool", control_changes: [] }),
            product: makeProduct(),
            controls: [],
          })
        );
      startGenerate();
      expect(await screen.findByText(/waiting for the worker/)).toBeTruthy();
      expect(screen.getByText(/You can close this window/)).toBeTruthy();
      expect(screen.queryByRole("button", { name: /Generate Baseline/ })).toBeNull();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(await screen.findByText(/Reading the documents: model call 1 of 1/)).toBeTruthy();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(await screen.findByRole("button", { name: /Apply Import/ })).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says where a generate failed and offers Retry", async () => {
    vi.mocked(api.startBaselineGenerate).mockResolvedValue(
      makeJob({
        status: "failed",
        failed_step: "Reading the documents",
        error: "Anthropic returned HTTP 529 (after one retry): Overloaded",
        retryable: true,
        finished_at: new Date().toISOString(),
        expires_at: new Date(Date.now() + 3 * 86400000).toISOString(),
      })
    );
    vi.mocked(api.retryGenerateJob).mockResolvedValue(makeJob());
    startGenerate();
    expect(await screen.findByText(/Failed at "Reading the documents": Anthropic returned HTTP 529/)).toBeTruthy();
    expect(screen.getByText(/kept until .* for Retry/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.retryGenerateJob).toHaveBeenCalledWith("job-1"));
    expect(await screen.findByText(/waiting for the worker/)).toBeTruthy();
  });

  it("refuses a second generate for the tool and offers to open the first", async () => {
    vi.mocked(api.startBaselineGenerate).mockRejectedValue(
      new GenerateInProgressError("A generate for newtool is already running, started by Ada Admin.", "job-9")
    );
    vi.mocked(api.getGenerateJob).mockResolvedValue(
      makeJob({ id: "job-9", status: "running", step_label: "Web page 2 of 6", steps_done: 2, steps_total: 7 })
    );
    startGenerate();
    expect(await screen.findByText(/already running, started by Ada Admin/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Open that generate" }));
    expect(await screen.findByText(/Web page 2 of 6: model call 3 of 7/)).toBeTruthy();
  });
});

describe("ToolImportWizard — editing an existing product's mapping", () => {
  it("loads pre-populated and pre-validated, with the key field read-only", async () => {
    vi.mocked(api.getToolDetail).mockResolvedValue(makeProductDetail());
    vi.mocked(api.previewStructuredBaselineImport).mockResolvedValue({
      yaml: "product:\n  key: rocketcyber\ncontrols:\n  - control: AC.L2-3.1.1\n",
      preview: makePreview({ product_key: "rocketcyber", product_name: "RocketCyber" }),
      product: makeProduct({ key: "rocketcyber", name: "RocketCyber" }),
      controls: [makeControlRow({ coverage_basis: "customer_system" })],
    });

    render(<ToolImportWizard editProductId="p1" onClose={vi.fn()} onApplied={vi.fn()} />);

    expect(await screen.findByText("Edit Baseline Mapping")).toBeTruthy();
    await waitFor(() => expect(api.getToolDetail).toHaveBeenCalledWith("p1"));
    await waitFor(() => expect(api.previewStructuredBaselineImport).toHaveBeenCalled());

    // Landed straight in the table -- no chooser screen, no separate
    // "Preview"/"Generate" click needed.
    expect(await screen.findByRole("combobox", { name: "Who is responsible for row 0" })).toBeTruthy();
    const keyInput = screen.getByDisplayValue("rocketcyber") as HTMLInputElement;
    expect(keyInput.disabled).toBe(true);
    expect(screen.getByRole("button", { name: /Save Changes/ })).toHaveProperty("disabled", false);
  });

  it("a newly added blank row survives Re-check with its own flag, instead of vanishing", async () => {
    vi.mocked(api.getToolDetail).mockResolvedValue(makeProductDetail());
    vi.mocked(api.previewStructuredBaselineImport).mockResolvedValueOnce({
      yaml: "product:\n  key: rocketcyber\ncontrols:\n  - control: AC.L2-3.1.1\n",
      preview: makePreview({ product_key: "rocketcyber", product_name: "RocketCyber" }),
      product: makeProduct({ key: "rocketcyber", name: "RocketCyber" }),
      controls: [makeControlRow({ coverage_basis: "customer_system" })],
    });

    render(<ToolImportWizard editProductId="p1" onClose={vi.fn()} onApplied={vi.fn()} />);
    await waitFor(() => expect(api.previewStructuredBaselineImport).toHaveBeenCalledTimes(1));

    fireEvent.click(await screen.findByRole("button", { name: /\+ Add control/ }));

    // The second (Re-check) call reflects the blank row surviving the
    // round trip, with its own row_problem attached.
    vi.mocked(api.previewStructuredBaselineImport).mockResolvedValueOnce({
      yaml: "product:\n  key: rocketcyber\ncontrols:\n  - control: AC.L2-3.1.1\n  - control: ''\n",
      preview: makePreview({
        problems: ["controls[1].control must be a control id or a list of them."],
        product_key: "rocketcyber",
        product_name: "RocketCyber",
        row_problems: [
          {
            row_index: 1,
            field: "control",
            message: "controls[1].control must be a control id or a list of them.",
            kind: "control_missing",
            value: null,
          },
        ],
      }),
      product: makeProduct({ key: "rocketcyber", name: "RocketCyber" }),
      controls: [
        makeControlRow({ coverage_basis: "customer_system" }),
        makeControlRow({ row_index: 1, control: [], classification: null, coverage_basis: null, objectives: [] }),
      ],
    });
    fireEvent.click(screen.getByRole("button", { name: /Re-check/ }));

    await waitFor(() => expect(api.previewStructuredBaselineImport).toHaveBeenCalledTimes(2));
    const secondCallArg = vi.mocked(api.previewStructuredBaselineImport).mock.calls[1][0];
    expect(secondCallArg.controls).toHaveLength(2);

    // The blank row is still rendered (row 1), flagged, not dropped.
    expect(screen.getByRole("combobox", { name: "Who is responsible for row 0" })).toBeTruthy();
    const row1Control = screen.getByRole("textbox", { name: "Control(s) for row 1" });
    expect(row1Control.className).toContain("field-needs-decision");
    // Wrong, not a question: the row is tinted, and says so in words.
    expect(row1Control.closest("tr")?.className).toContain("needs-decision");
    expect(screen.getByText("Name a control")).toBeTruthy();
    expect(screen.queryByText(/must be a control id/)).toBeNull();
  });

  it("shows a disclaim flag as advisory (amber), distinct from a red needs-decision flag, says what was read, and never blocks Apply", async () => {
    vi.mocked(api.startBaselineGenerate).mockResolvedValue(done({
      yaml: "product:\n  key: newtool\ncontrols:\n  - control: AC.L2-3.1.1\n    classification: provider_satisfies\n    coverage_basis: customer_system\n",
      preview: makePreview({
        product_is_new: true,
        product_key: "newtool",
        product_name: "New Tool",
        control_changes: [],
        disclaim_flags: [
          {
            row_index: 0,
            kind: "own_text",
            message:
              "This row's own text says the vendor doesn't cover this, but the row says the provider satisfies it.",
          },
          {
            row_index: 0,
            kind: "own_text_duty",
            message: "This row's own text says the customer has to do this, but the row says the provider satisfies it.",
          },
          {
            row_index: 0,
            kind: "research_conflict",
            message: "Web research at https://docs.vendor.com/sso suggests 'shared' coverage; the web proposal was NOT added.",
          },
        ],
      }),
      product: makeProduct(),
      controls: [
        makeControlRow({
          classification: "provider_satisfies",
          coverage_basis: "customer_system",
          note: "Kaseya explicitly states it does not implement or enforce this control.",
        }),
      ],
    }));

    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /Generate from vendor documents/ }));
    fireEvent.change(screen.getByLabelText(/Product key/), { target: { value: "newtool" } });
    const doc = new File(["fake pdf"], "crm.pdf", { type: "application/pdf" });
    fireEvent.change(document.querySelector("input[type=file]")!, { target: { files: [doc] } });
    fireEvent.click(screen.getByRole("button", { name: /Generate Baseline/ }));

    await waitFor(() => expect(api.startBaselineGenerate).toHaveBeenCalled());

    const clsSelect = screen.getByRole("combobox", { name: "Who is responsible for row 0" });
    expect(clsSelect.className).toContain("field-disclaim-flag");
    expect(clsSelect.className).not.toContain("field-needs-decision");
    // The closed row says it; the sentence is in the expansion, on a click.
    // It names what the check read, the row's own text. That text is the
    // model's after a generate, so nothing on the screen says the CRM
    // said so (Jarrod, 2026-12-31).
    expect(screen.getByText("Check: its own text says the vendor doesn't cover this")).toBeTruthy();
    expect(screen.getByText("Check: a web page's proposal was not added")).toBeTruthy();
    expect(document.body.textContent).not.toContain("CRM disclaims");
    expect(screen.queryByText(/the row says the provider satisfies it/)).toBeNull();
    // The banner counts each kind apart, in its own words, and filters by it.
    expect(
      screen.getByRole("button", {
        name: "1 row credits the vendor for a control, with text of its own saying the vendor doesn't cover it (a nudge, not a block)",
      })
    ).toBeTruthy();
    expect(screen.getByText("Check: its own text says the customer has to do this")).toBeTruthy();
    expect(
      screen.getByRole("button", {
        name: "1 row says the provider satisfies a control, with text of its own saying the customer has to do it (a nudge, not a block)",
      })
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "1 row had a web page's proposal left out (a nudge, not a block)" })
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Open row AC.L2-3.1.1/ }));
    expect(screen.getByText(/says the vendor doesn't cover this, but the row says/)).toBeTruthy();
    expect(screen.getByText(/says the customer has to do this, but the row says/)).toBeTruthy();
    expect(screen.getByText(/the web proposal was NOT added/)).toBeTruthy();
    // No coverage_basis problem here (it's set), no row_problems at all --
    // an advisory-only flag must never block Apply.
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", false);
  });
});

async function generate(preview: BaselineImportPreview, product = makeProduct(), controls = [makeControlRow()]) {
  vi.mocked(api.startBaselineGenerate).mockResolvedValue(done({ yaml: "product: {}\n", preview, product, controls }));
  render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: /Generate from vendor documents/ }));
  fireEvent.change(screen.getByLabelText(/Product key/), { target: { value: product.key } });
  const doc = new File(["fake pdf"], "crm.pdf", { type: "application/pdf" });
  fireEvent.change(document.querySelector("input[type=file]")!, { target: { files: [doc] } });
  fireEvent.click(screen.getByRole("button", { name: /Generate Baseline/ }));
  await waitFor(() => expect(api.startBaselineGenerate).toHaveBeenCalled());
}

describe("ToolImportWizard — T.1: a row a person can read", () => {
  it("keeps an assumed-configuration item holding a comma whole through focus and blur", async () => {
    const item = "Detection sources: Windows Event Log, M365/Entra (SaaS Alerts), FortiGate syslog";
    await generate(
      makePreview({ product_is_new: true, control_changes: [] }),
      makeProduct({ assumed_config: [item, "Second item"] }),
      [makeControlRow({ coverage_basis: "customer_system" })],
    );
    const field = screen.getByLabelText(/Assumed configuration/) as HTMLTextAreaElement;
    expect(field.value).toBe(`${item}\nSecond item`);
    fireEvent.focus(field);
    fireEvent.blur(field);
    vi.mocked(api.previewStructuredBaselineImport).mockResolvedValue({
      yaml: "",
      preview: makePreview({ product_is_new: true, control_changes: [] }),
      product: makeProduct(),
      controls: [makeControlRow({ coverage_basis: "customer_system" })],
    });
    fireEvent.click(screen.getByRole("button", { name: /Re-check/ }));
    await waitFor(() => expect(api.previewStructuredBaselineImport).toHaveBeenCalled());
    const sent = vi.mocked(api.previewStructuredBaselineImport).mock.calls[0][0];
    expect(sent.product.assumed_config).toEqual([item, "Second item"]);
  });

  it("does not re-block Apply when a field is left without a change", async () => {
    await generate(
      makePreview({ product_is_new: true, control_changes: [] }),
      makeProduct({ assumed_config: ["One, with a comma"] }),
      [makeControlRow({ coverage_basis: "customer_system" })],
    );
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", false);
    const field = screen.getByLabelText(/Assumed configuration/);
    fireEvent.focus(field);
    fireEvent.blur(field);
    fireEvent.blur(screen.getByRole("textbox", { name: "Control(s) for row 0" }));
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", false);
    fireEvent.change(field, { target: { value: "One, with a comma\nTwo" } });
    fireEvent.blur(field);
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", true);
  });

  it("labels the tool's fields in words, with a read-only framework", async () => {
    await generate(makePreview({ product_is_new: true, control_changes: [] }));
    for (const label of ["Tool name", "Vendor", "Short ID", "What it does here", "Provider type", "Asset category"]) {
      expect(screen.getByLabelText(new RegExp(label))).toBeTruthy();
    }
    expect(screen.queryByText("asset_type")).toBeNull();
    // One or two sentences, per its own hint: a textarea, like the row fields.
    expect(screen.getByLabelText(/What it does here/).tagName).toBe("TEXTAREA");
    expect(screen.getByText("NIST SP 800-171 Rev 2 / CMMC Level 2")).toBeTruthy();
  });

  it("shows the legend first, open, and remembers closing it", async () => {
    window.localStorage.removeItem("wingrc.toolImport.legendOpen");
    await generate(makePreview({ product_is_new: true, control_changes: [] }));
    const legend = screen.getByRole("region", { name: "What each column asks" });
    expect(legend.textContent).toContain("Who is responsible?");
    expect(legend.textContent).toContain("Heimdal");
    fireEvent.click(screen.getByRole("button", { name: /What each column asks/ }));
    expect(window.localStorage.getItem("wingrc.toolImport.legendOpen")).toBe("closed");
    expect(legend.textContent).not.toContain("Heimdal");
  });

  it("counts problems once in a banner, tints only what is wrong, and filters by a count", async () => {
    await generate(
      makePreview({
        product_is_new: true,
        control_changes: [],
        problems: ["x", "y", "z"],
        row_problems: [
          { row_index: 0, field: "coverage_basis", message: "controls[0].coverage_basis must be ...", kind: "coverage_basis_unset", value: null },
          { row_index: 1, field: "coverage_basis", message: "controls[1].coverage_basis must be ...", kind: "coverage_basis_unset", value: null },
          { row_index: 2, field: "control", message: "controls[2]: unknown control id 'AC.L2-9.9.9'.", kind: "control_unknown", value: "AC.L2-9.9.9" },
        ],
      }),
      makeProduct(),
      [
        makeControlRow({ row_index: 0 }),
        makeControlRow({ row_index: 1, control: ["AC.L2-3.1.2"] }),
        makeControlRow({ row_index: 2, control: ["AC.L2-9.9.9"] }),
      ],
    );
    expect(screen.queryByText(/controls\[/)).toBeNull();
    expect(document.querySelectorAll("tr.needs-decision")).toHaveLength(1);
    // No row opens itself, whatever is wrong with it (Jarrod, 2026-12-30).
    // Each row says what it needs without being opened.
    expect(document.querySelectorAll("tr.row-expansion")).toHaveLength(0);
    expect(screen.getAllByText("Answer: on whose systems?")).toHaveLength(2);
    expect(screen.getByText("Unknown control")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Open row AC.L2-9.9.9/ }));
    expect(screen.getByText("AC.L2-9.9.9 is not a control in the catalog.")).toBeTruthy();
    expect(document.querySelectorAll("tr.row-expansion")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "2 rows need “On whose systems?” answered" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "1 row has an unknown control" }));
    expect(screen.queryByRole("textbox", { name: "Control(s) for row 0" })).toBeNull();
    expect(screen.getByRole("textbox", { name: "Control(s) for row 2" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show every row" }));
    expect(screen.getByRole("textbox", { name: "Control(s) for row 0" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Apply Import/ })).toHaveProperty("disabled", true);
  });

  it("puts the four text fields in the row's expansion, and says how much of the control a row covers", async () => {
    await generate(
      makePreview({ product_is_new: true, control_changes: [], control_objectives: { "AC.L2-3.1.1": ["a", "b", "c", "d"] } }),
      makeProduct(),
      [makeControlRow({ coverage_basis: "customer_system", objectives: ["a", "b", "c"], customer_action: "Enforce MFA in the IdP." })],
    );
    expect(screen.getByText("3 of 4 objectives · 0 evidence items")).toBeTruthy();
    expect(screen.queryByLabelText(/What the customer must do/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Open row AC.L2-3.1.1/ }));
    expect((screen.getByLabelText(/What the customer must do/) as HTMLTextAreaElement).value).toBe("Enforce MFA in the IdP.");
  });

  it("shows the existing-mapping diff in documents mode, with the questions as its headers", async () => {
    await generate(makePreview({ product_is_new: false }), makeProduct({ key: "rocketcyber" }), [
      makeControlRow({ control: ["3.14.6"], coverage_basis: "customer_system" }),
    ]);
    expect(screen.getByText(/Changes against version 1 of RocketCyber/)).toBeTruthy();
    expect(screen.getAllByRole("columnheader", { name: "Who is responsible?" }).length).toBe(2);
  });
});

describe("ToolImportWizard — yaml mode", () => {
  it("shows the legend and the diff under the two questions, in words", async () => {
    vi.mocked(api.dryRunBaselineImport).mockResolvedValue(makePreview());
    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    selectFile(document.querySelector("input[type=file]")!);
    fireEvent.click(screen.getByRole("button", { name: /Preview Import/ }));
    await screen.findByRole("region", { name: "What each column asks" });
    expect(screen.getByRole("columnheader", { name: "On whose systems?" })).toBeTruthy();
    expect(screen.getByText("Customer system")).toBeTruthy();
    expect(screen.getByText("Provider satisfies")).toBeTruthy();
  });

  it("says a customer-owned row's systems are not asked", async () => {
    vi.mocked(api.dryRunBaselineImport).mockResolvedValue(
      makePreview({
        control_changes: [
          { control_id: "AC.L2-3.1.8", change_type: "unchanged", classification: "customer_owns", coverage_basis: "customer_system", field_diffs: {} },
        ],
      })
    );
    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    selectFile(document.querySelector("input[type=file]")!);
    fireEvent.click(screen.getByRole("button", { name: /Preview Import/ }));
    expect(await screen.findByText("not asked: the customer owns it")).toBeTruthy();
    expect(screen.queryByText("Customer system")).toBeNull();
  });
});

// Tool Import T.2: what the generate recommended is shown beside each row,
// and nothing is taken from it (docs/PLAN-tool-import.md, section 7).
function makeRecRow(overrides: Partial<RecommendedRow> = {}): RecommendedRow {
  return {
    row_index: 0,
    control: ["AC.L2-3.1.1"],
    classification: "shared",
    coverage_basis: "customer_system",
    reasoning: "The agent enforces the policy on each endpoint; the customer writes the policy.",
    citations: [
      { source: "crm.pdf", quote: "The agent enforces access policy on managed endpoints.", verified: true, outcome: "verified", claimed_label: "customer_systems" },
    ],
    held_back: [],
    ...overrides,
  };
}

function makeRec(rows: RecommendedRow[]): Recommendation {
  return {
    id: "rec-1",
    generate_job_id: "job-1",
    product_key: "newtool",
    route: "documents",
    model: "anthropic:test-model",
    created_at: new Date().toISOString(),
    applied_at: null,
    sources: [{ id: "crm.pdf", kind: "document" }],
    rows,
  };
}

function rowText(index: number): string {
  return document.querySelector(`[data-row-index="${index}"]`)?.textContent ?? "";
}

describe("ToolImportWizard — T.2: the recommendation column", () => {
  const newTool = () => makePreview({ product_is_new: true, control_changes: [] });

  // An earlier test closes the legend and the browser remembers it. A
  // closed legend has no lines, so "no Recommendation line" would pass
  // without looking.
  beforeEach(() => window.localStorage.clear());

  it("shows what was recommended beside the row, and puts none of it into the row", async () => {
    vi.mocked(api.getGenerateRecommendation).mockResolvedValue(makeRec([makeRecRow()]));
    await generate(newTool(), makeProduct(), [makeControlRow({ classification: "shared", coverage_basis: null })]);

    await screen.findByRole("columnheader", { name: "Recommendation" });
    expect(api.getGenerateRecommendation).toHaveBeenCalledWith("job-1");
    const text = rowText(0);
    expect(text).toContain("Who: Shared");
    expect(text).toContain("Systems: Customer system");
    expect(text).toContain("✓ Recommended");
    expect(text).toContain("Read in: crm.pdf");
    // The recommended coverage basis is shown, never chosen for the person.
    const systems = screen.getByRole("combobox", { name: "On whose systems for row 0" }) as HTMLSelectElement;
    expect(systems.value).toBe("");
    // T.2 offers no way to take a recommendation.
    expect(screen.queryByRole("button", { name: /accept/i })).toBeNull();
    // The legend gains a line for the column it now has.
    const legend = screen.getByRole("region", { name: "What each column asks" });
    expect(legend.textContent).toContain("A recommendation is not an answer");
  });

  it("says why a row is held back in the closed row, opens none, and an unverified quote says it counts as no source", async () => {
    vi.mocked(api.getGenerateRecommendation).mockResolvedValue(
      makeRec([
        makeRecRow(),
        makeRecRow({
          row_index: 1,
          control: ["AC.L2-3.1.2"],
          classification: "provider_satisfies",
          citations: [
            { source: "crm.pdf", quote: "Fully handled by the platform for you.", verified: false, outcome: "not_found", claimed_label: "vendor_platform" },
          ],
          held_back: [{ code: "H2", reason: "No source found: no citation, or none whose quote was found in its source." }],
        }),
      ])
    );
    await generate(newTool(), makeProduct(), [
      makeControlRow({ classification: "shared", coverage_basis: "customer_system" }),
      makeControlRow({ row_index: 1, control: ["AC.L2-3.1.2"], coverage_basis: "customer_system" }),
    ]);

    await screen.findByRole("columnheader", { name: "Recommendation" });
    // The closed row carries the reason itself, not a count of reasons.
    expect(rowText(1)).toContain(
      "⚠ Held back:No source found: no citation, or none whose quote was found in its source."
    );
    expect(rowText(1)).toContain("Who: Provider satisfies");
    expect(rowText(0)).not.toContain("Held back");
    // No row is open without a click, the held-back one included.
    expect(screen.queryAllByRole("region", { name: "Recommendation" })).toHaveLength(0);
    expect(document.querySelectorAll("tr.row-expansion")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: /Open row AC.L2-3.1.2/ }));
    const details = screen.getAllByRole("region", { name: "Recommendation" });
    expect(details.length).toBe(1);
    expect(details[0].textContent).toContain("Fully handled by the platform for you.");
    expect(details[0].textContent).toContain("Unverified: this quote was not found in the source it names. It counts as no source.");
    expect(details[0].textContent).toContain("That is the model's claim, and nothing checked it.");
    expect(details[0].textContent).not.toContain("the quote is there");

    fireEvent.click(screen.getByRole("button", { name: /1 is held back/ }));
    expect(screen.queryByRole("textbox", { name: "Control(s) for row 0" })).toBeNull();
    expect(screen.getByRole("textbox", { name: "Control(s) for row 1" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show every row" }));
    expect(screen.getByRole("textbox", { name: "Control(s) for row 0" })).toBeTruthy();
  });

  it("says when the row's answer is not the recommended one", async () => {
    vi.mocked(api.getGenerateRecommendation).mockResolvedValue(makeRec([makeRecRow()]));
    await generate(newTool(), makeProduct(), [makeControlRow({ classification: "shared", coverage_basis: null })]);
    await screen.findByRole("columnheader", { name: "Recommendation" });
    expect(rowText(0)).not.toContain("You chose");
    fireEvent.change(screen.getByRole("combobox", { name: "On whose systems for row 0" }), { target: { value: "platform_only" } });
    expect(rowText(0)).toContain("You chose: Platform only");
    expect(rowText(0)).toContain("Systems: Customer system");
  });

  it("does not show a row a recommendation made for a different control", async () => {
    vi.mocked(api.getGenerateRecommendation).mockResolvedValue(makeRec([makeRecRow()]));
    await generate(newTool(), makeProduct(), [makeControlRow({ control: ["AC.L2-3.1.5"], classification: "shared" })]);
    await screen.findByRole("columnheader", { name: "Recommendation" });
    expect(rowText(0)).toContain("None shown: the recommendation was for AC.L2-3.1.1");
    expect(rowText(0)).not.toContain("Who: Shared");
  });

  it("has no column, and no legend line, for a generate with no recommendation", async () => {
    await generate(newTool(), makeProduct(), [makeControlRow()]);
    await waitFor(() => expect(api.getGenerateRecommendation).toHaveBeenCalledWith("job-1"));
    expect(screen.queryByRole("columnheader", { name: "Recommendation" })).toBeNull();
    const legend = screen.getByRole("region", { name: "What each column asks" }).textContent ?? "";
    expect(legend, "the legend must be open, or this proves nothing").toContain("Which requirement this row is about.");
    expect(legend).not.toContain("Recommendation");
  });

  it("says so when the recommendations could not be loaded, and shows no column", async () => {
    vi.mocked(api.getGenerateRecommendation).mockRejectedValue(new Error("500 Internal Server Error"));
    await generate(newTool(), makeProduct(), [makeControlRow()]);
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("recommendations could not be loaded (500 Internal Server Error)");
    expect(screen.queryByRole("columnheader", { name: "Recommendation" })).toBeNull();
  });

  it("yaml mode has no recommendation column and never asks for one", async () => {
    vi.mocked(api.dryRunBaselineImport).mockResolvedValue(makePreview());
    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} />);
    selectFile(document.querySelector("input[type=file]")!);
    fireEvent.click(screen.getByRole("button", { name: /Preview Import/ }));
    await screen.findByRole("columnheader", { name: "On whose systems?" });
    expect(screen.queryByRole("columnheader", { name: "Recommendation" })).toBeNull();
    expect(api.getGenerateRecommendation).not.toHaveBeenCalled();
  });

  it("editing the current mapping, with no generate, never asks for one", async () => {
    vi.mocked(api.getToolDetail).mockResolvedValue(makeProductDetail());
    vi.mocked(api.previewStructuredBaselineImport).mockResolvedValue({
      yaml: "product: {}\n",
      preview: makePreview(),
      product: makeProduct({ key: "rocketcyber" }),
      controls: [makeControlRow({ coverage_basis: "customer_system" })],
    });
    render(<ToolImportWizard onClose={vi.fn()} onApplied={vi.fn()} editProductId="p1" />);
    await screen.findByRole("textbox", { name: "Control(s) for row 0" });
    expect(screen.queryByRole("columnheader", { name: "Recommendation" })).toBeNull();
    expect(api.getGenerateRecommendation).not.toHaveBeenCalled();
  });
});
