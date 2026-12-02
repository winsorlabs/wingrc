import { useEffect, useState } from "react";
import { api } from "../api";
import { isOpen, kindLabel } from "../lib/generateJob";
import type { GenerateJob, ProductLibraryItem } from "../types";
import { GenerateJobPanel, POLL_MS } from "./GenerateJobPanel";
import { ToolDetailPanel } from "./ToolDetailPanel";
import { ToolImportWizard } from "./ToolImportWizard";

// Deployment-tier baseline library management (G.9) — see this file's own
// docstring in backend/app/routers/admin_products.py for the full scope.
// This screen manages the library only: it never writes OrgProduct. Field-
// by-field mapping edits happen in ToolDetailPanel.tsx's "Edit Baseline
// Mapping" button, not here -- this screen is just the list + the initial
// import entry point.
export function ToolsLibraryPanel() {
  const [products, setProducts] = useState<ProductLibraryItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [showImport, setShowImport] = useState(false);
  // Baseline generates a person may still act on (backend/app/
  // generate_jobs.py): running, ready to review, or failed. Opening one
  // opens the wizard on it, so a generate survives its window closing.
  const [jobs, setJobs] = useState<GenerateJob[]>([]);
  const [jobsError, setJobsError] = useState<string | null>(null);
  const [openJob, setOpenJob] = useState<GenerateJob | null>(null);

  function loadJobs() {
    api
      .listGenerateJobs()
      .then((j) => {
        setJobs(j);
        setJobsError(null);
      })
      .catch((e: Error) => setJobsError(e.message));
  }

  useEffect(loadJobs, []);
  const anyOpen = jobs.some(isOpen);
  useEffect(() => {
    if (!anyOpen || showImport || openJob) return;
    const t = window.setInterval(loadJobs, POLL_MS);
    return () => window.clearInterval(t);
  }, [anyOpen, showImport, openJob]);

  function load() {
    setLoading(true);
    setError(null);
    api
      .listToolsLibrary()
      .then(setProducts)
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }

  useEffect(load, []);

  if (selected) {
    return (
      <ToolDetailPanel
        productId={selected}
        onBack={() => {
          setSelected(null);
          load();
        }}
        onChanged={load}
      />
    );
  }

  return (
    <div className="tools-library-panel">
      <div className="products-panel-header" style={{ padding: 0, border: "none", marginBottom: "0.75rem" }}>
        <span className="products-panel-title">Product Baseline Library</span>
        <button className="btn-primary btn-sm" onClick={() => setShowImport(true)}>Import baseline</button>
      </div>

      {jobsError && <div className="form-error">Could not list generates: {jobsError}</div>}
      {jobs.length > 0 && (
        <section className="generate-jobs" aria-label="Generates">
          <h3 className="generate-jobs-title">Generates</h3>
          {jobs.map((j) => (
            <div key={j.id} className="generate-jobs-row">
              <div className="generate-jobs-head">
                <strong>{j.product_key}</strong> <span className="field-hint">{kindLabel(j)}</span>
                <button className="btn-ghost btn-sm" onClick={() => setOpenJob(j)}>
                  {j.status === "succeeded" ? "Review" : "Open"}
                </button>
              </div>
              <GenerateJobPanel
                job={j}
                compact
                onChange={(next) => setJobs((prev) => prev.map((p) => (p.id === next.id ? next : p)))}
              />
            </div>
          ))}
        </section>
      )}

      {loading ? (
        <div className="loading">Loading library…</div>
      ) : error ? (
        <div className="form-error">{error}</div>
      ) : products.length === 0 ? (
        <div className="empty">No products in the library yet.</div>
      ) : (
        <div className="table-scroll">
          <table className="contacts-table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Provider</th>
                <th>Category</th>
                <th>Framework</th>
                <th>Status</th>
                <th>Version</th>
                <th>Controls</th>
                <th>Objectives</th>
              </tr>
            </thead>
            <tbody>
              {products.map((p) => (
                <tr key={p.id} onClick={() => setSelected(p.id)} style={{ cursor: "pointer" }}>
                  <td><strong>{p.name}</strong></td>
                  <td>{p.provider}</td>
                  <td>{p.category} · {p.asset_type}</td>
                  <td>{p.framework_name}</td>
                  <td>
                    <span className={`status-badge ${p.is_published ? "status-active" : "status-inactive"}`}>
                      {p.is_published ? "Published" : "Unpublished"}
                    </span>
                  </td>
                  <td>{p.current_version_number != null ? `v${p.current_version_number}` : "—"}</td>
                  <td>{p.control_count}</td>
                  <td>{p.objective_count}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {showImport && (
        <ToolImportWizard
          onClose={() => {
            setShowImport(false);
            loadJobs();
          }}
          onApplied={() => {
            setShowImport(false);
            load();
            loadJobs();
          }}
        />
      )}

      {openJob && (
        <ToolImportWizard
          jobId={openJob.id}
          editProductId={
            openJob.kind === "documents_with_research" && openJob.product_id ? openJob.product_id : undefined
          }
          onClose={() => {
            setOpenJob(null);
            loadJobs();
          }}
          onApplied={() => {
            setOpenJob(null);
            load();
            loadJobs();
          }}
        />
      )}
    </div>
  );
}
