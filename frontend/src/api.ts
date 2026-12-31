import type { ActivationChoice, ActivationPreview, ActivationResult, JudgedDecision, MoveVersionResult, ApiTokenRow, ArchivedEvidenceSection, AssetApproval, Assessment, AuditLogPage, AuthUser, BaselineControlDraft, BaselineImportPreview, BaselineImportResult, Contact, ControlStateRow, CreatedApiToken, DashboardData, EnvironmentData, DiagramUpload, DocumentIngestResult, DryRunResult, EvidenceRow, GenerateJob, EvidenceTaskRow, FetchUrlsResult, Framework, IntegrationConnector, InvitedUser, LiongardContactSelection, LiongardEnvironmentMapping, LiongardEnvironmentOption, LiongardIdentityListResult, LiongardImportResult, LiongardUnmapResult, MembershipGrantResult, MfaEnrollData, MspOrg, OnboardingStatus, Org, OrgProfile, PasswordResetIssued, PractitionerNotesUpdate, ProductDetail, ProductDocumentItem, ProductFootprintRow, AssetApprovalResult, LiongardSyncResultDetail, LiongardSyncResultRow, ProductLibraryItem, ProductMetaDraft, ProductPublishState, ProductRow, ProductVersionItem, RaciAssignmentRow, ReviewCycle, ReviewCycleDetail, ReviewCycleFlag, ReviewCycleReviewer, ScheduledJob, ScopeChange, SnapshotStatus, DeploymentWarnings, TlsExpiry, ScopeEntity, SessionRow, SprsSubmission, StatementRow, StepUpIn, SystemDescriptionData, UrlSuggestion, UserAccess, UserDirectoryEntry, UserRow, DocumentApprovalRow, DocumentRow, DocumentDetail, DocumentVersionRow, DocumentVersionDetail, DocumentDiff, DocumentHistory, DocumentSaveConflict, DocumentType, ListViewData, ListViewSummary, LibraryListDetail, LibraryListSaveConflict, LibraryListSummary, LibraryListVersion, ListImportReport, LibraryListCreate, ListTagEvent, AdoptResult, TakeTemplateResult, ListEvidenceCandidate, ListEvidenceLink, ListEvidenceStatus, ListLinkEvent, TagRemovalCheck, DocumentEvidenceCandidate, DocumentTagsAdded, SspConflict, SspDecisionIn, SspImportSummary, SspImportView, ResponsibilityChoice, ResponsibilityDecision } from "./types";
import type { Recommendation } from "./lib/recommendation";

const BASE = "/api";

/** The lists a bundle should embed (roadmap L.3), as repeated `list_id`
 * params. Empty means none: the bundle never includes a list by default. */
export function bundleQuery(listIds: string[]): string {
  if (listIds.length === 0) return "";
  return "?" + listIds.map((id) => `list_id=${encodeURIComponent(id)}`).join("&");
}

// The backend has no idea it's mounted behind /api (that's an nginx/Vite-
// dev-proxy detail, see vite.config.ts's proxy rewrite and deploy/nginx's
// location block) -- so backend-constructed app-relative paths (Evidence.
// download_url, system-description diagram urls) come back WITHOUT it.
// Wrap every such value through this before using it as an href/src.
// Presigned storage URLs (org logo) are absolute and pass through
// unchanged -- only ever a bare "/..." path needs the prefix.
export function assetUrl(path: string | null): string | null {
  if (path === null) return null;
  return path.startsWith("/") ? `${BASE}${path}` : path;
}

// Carries the HTTP status alongside the server's detail message so callers
// can branch on it (e.g. UsersPanel distinguishing "blocked, offer
// anonymize" (409) from any other failure) without re-parsing the message.
export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

/**
 * Thrown when a document save lost a race (roadmap N.2's optimistic
 * concurrency). Carries the version that won so the editor can say who it
 * lost to and offer a diff, rather than reporting a generic failure. The
 * caller's text is never discarded -- it is still in the editor, and can be
 * re-saved onto the new base.
 */
export class DocumentConflictError extends Error {
  conflict: DocumentSaveConflict;
  constructor(conflict: DocumentSaveConflict) {
    super(conflict.message);
    this.conflict = conflict;
  }
}

/**
 * Thrown when a list save lost a race (roadmap L.2). Carries the version that
 * won and who saved it, so the editor can re-apply the caller's edit onto it
 * instead of discarding it.
 */
export class ListConflictError extends Error {
  conflict: LibraryListSaveConflict;
  constructor(conflict: LibraryListSaveConflict) {
    super(conflict.message);
    this.conflict = conflict;
  }
}

async function req<T>(path: string, opts?: RequestInit): Promise<T> {
  const r = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  return r.json() as Promise<T>;
}

// The server's own words for a refusal: a plain detail, a {message} detail
// (a 409 that names what blocks it), or FastAPI's 422 list of field errors.
function detailText(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((d) => (d as { msg?: string }).msg?.replace(/^Value error, /, "") ?? "").join("; ") || fallback;
  }
  if (detail && typeof detail === "object" && "message" in detail) return String((detail as { message: unknown }).message);
  return fallback;
}

/** A tag removal the server refused on the DELETE -- a link made between
 * the check and the click. Carries the check's own fields, so the dialog
 * says it as it says a refused check (X.1). */
export class TagRemovalRefusedError extends ApiError {
  check: TagRemovalCheck;
  constructor(message: string, check: TagRemovalCheck) {
    super(message, 409);
    this.check = check;
  }
}

async function send<T>(path: string, method: string, body?: unknown): Promise<T> {
  const r = await fetch(`${BASE}${path}`, {
    method,
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  const payload = await r.json().catch(() => ({}));
  const d = payload.detail;
  if (r.status === 409 && d && typeof d === "object" && "reason" in d && Array.isArray(d.links)) {
    throw new TagRemovalRefusedError(String(d.message), { removable: false, reason: d.reason, links: d.links });
  }
  if (!r.ok) throw new ApiError(detailText(d, `${r.status} ${r.statusText}`), r.status);
  return payload as T;
}

/** A generate refused because one is already queued or running for the
 * tool. Carries that job's id, so the screen can open it. */
export class GenerateInProgressError extends ApiError {
  jobId: string;
  constructor(message: string, jobId: string) {
    super(message, 409);
    this.jobId = jobId;
  }
}

async function generateStart(url: string, form: FormData): Promise<GenerateJob> {
  const r = await fetch(url, { method: "POST", body: form, credentials: "include" });
  const payload = await r.json().catch(() => ({}));
  const d = payload.detail;
  if (r.status === 409 && d && typeof d === "object" && "job_id" in d) {
    throw new GenerateInProgressError(String(d.message), String(d.job_id));
  }
  if (!r.ok) throw new ApiError(detailText(d, `${r.status} ${r.statusText}`), r.status);
  return payload as GenerateJob;
}

/** An SSP import row whose objective already has a statement (read when
 * the row was decided). Carries that statement, so the screen can show both
 * and the person can choose; nothing was written. */
export class SspConflictError extends ApiError {
  conflict: SspConflict;
  constructor(conflict: SspConflict) {
    super(conflict.message, 409);
    this.conflict = conflict;
  }
}

async function sspSend(path: string, init: RequestInit): Promise<SspImportView> {
  const r = await fetch(`${BASE}${path}`, { credentials: "include", ...init });
  const payload = await r.json().catch(() => ({}));
  const d = payload.detail;
  if (r.status === 409 && d && typeof d === "object" && d.reason === "conflict") {
    throw new SspConflictError(d as SspConflict);
  }
  if (!r.ok) throw new ApiError(detailText(d, `${r.status} ${r.statusText}`), r.status);
  return payload as SspImportView;
}

const sspBase = (orgId: string, assessmentId: string) =>
  `/orgs/${orgId}/assessments/${assessmentId}/ssp-imports`;

export const api = {
  getMe: async (): Promise<AuthUser | null> => {
    const r = await fetch(`${BASE}/auth/me`, { credentials: "include" });
    if (r.status === 401) return null;
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    return r.json() as Promise<AuthUser>;
  },

  logout: async (): Promise<void> => {
    await fetch(`${BASE}/auth/logout`, { method: "POST", credentials: "include" });
  },

  localLogin: async (email: string, password: string): Promise<{ next: string }> => {
    const r = await fetch(`${BASE}/auth/login`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<{ next: string }>;
  },

  mfaVerify: async (code: string): Promise<void> => {
    const r = await fetch(`${BASE}/auth/mfa/verify`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
  },

  setPassword: async (token: string, password: string): Promise<{ next: string }> => {
    const r = await fetch(`${BASE}/auth/set-password`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, password }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<{ next: string }>;
  },

  mfaEnroll: async (): Promise<MfaEnrollData> => {
    const r = await fetch(`${BASE}/auth/mfa/enroll`, {
      method: "POST",
      credentials: "include",
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<MfaEnrollData>;
  },

  mfaEnrollConfirm: async (code: string): Promise<{ backup_codes: string[] }> => {
    const r = await fetch(`${BASE}/auth/mfa/enroll/confirm`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<{ backup_codes: string[] }>;
  },

  // --- Self-service account management (I.9) ---

  changePassword: async (currentPassword: string, newPassword: string): Promise<void> => {
    const r = await fetch(`${BASE}/auth/change-password`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
  },

  mfaReenroll: async (stepUp: StepUpIn): Promise<MfaEnrollData> => {
    const r = await fetch(`${BASE}/auth/mfa/reenroll`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(stepUp),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<MfaEnrollData>;
  },

  mfaReenrollConfirm: async (code: string): Promise<{ backup_codes: string[] }> => {
    const r = await fetch(`${BASE}/auth/mfa/reenroll/confirm`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<{ backup_codes: string[] }>;
  },

  regenerateBackupCodes: async (stepUp: StepUpIn): Promise<{ backup_codes: string[] }> => {
    const r = await fetch(`${BASE}/auth/mfa/backup-codes/regenerate`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(stepUp),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<{ backup_codes: string[] }>;
  },

  listSessions: async (): Promise<SessionRow[]> => {
    const r = await fetch(`${BASE}/auth/sessions`, { credentials: "include" });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    return r.json() as Promise<SessionRow[]>;
  },

  revokeAllSessions: async (): Promise<void> => {
    const r = await fetch(`${BASE}/auth/sessions/revoke-all`, {
      method: "POST",
      credentials: "include",
    });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  // SSP import review session (routers/ssp_imports.py). Each decision is
  // its own request and commit; nothing is held here between them.
  listSspImports: (orgId: string, assessmentId: string) =>
    send<SspImportSummary[]>(sspBase(orgId, assessmentId), "GET"),
  getSspImport: (orgId: string, assessmentId: string, sessionId: string) =>
    sspSend(`${sspBase(orgId, assessmentId)}/${sessionId}`, { method: "GET" }),
  startSspImport: (orgId: string, assessmentId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return sspSend(sspBase(orgId, assessmentId), { method: "POST", body: form });
  },
  decideSspRow: (orgId: string, assessmentId: string, sessionId: string, rowId: string, body: SspDecisionIn) =>
    sspSend(`${sspBase(orgId, assessmentId)}/${sessionId}/rows/${rowId}/decision`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  closeSspImport: (orgId: string, assessmentId: string, sessionId: string, outcome: "completed" | "discarded") =>
    sspSend(`${sspBase(orgId, assessmentId)}/${sessionId}/close`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ outcome }),
    }),

  getOrgs: () => req<Org[]>("/orgs"),
  createOrg: (name: string) =>
    req<Org>("/orgs", { method: "POST", body: JSON.stringify({ name }) }),

  getFrameworks: () => req<Framework[]>("/frameworks"),

  getAssessments: (orgId: string) =>
    req<Assessment[]>(`/orgs/${orgId}/assessments`),
  createAssessment: (orgId: string, frameworkId: string, name: string) =>
    req<Assessment>(`/orgs/${orgId}/assessments`, {
      method: "POST",
      body: JSON.stringify({ framework_id: frameworkId, name }),
    }),

  // in_progress -> submitted. A recorded WinGRC milestone only -- never
  // files anything with SPRS, gates no other capability. See
  // backend/app/engine.py:complete_assessment.
  completeAssessment: (orgId: string, assessmentId: string) =>
    req<Assessment>(`/orgs/${orgId}/assessments/${assessmentId}/complete`, { method: "POST" }),

  // submitted -> in_progress, for a completion made in error.
  reopenAssessment: (orgId: string, assessmentId: string) =>
    req<Assessment>(`/orgs/${orgId}/assessments/${assessmentId}/reopen`, { method: "POST" }),

  getControlStates: (orgId: string, assessmentId: string) =>
    req<ControlStateRow[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states`
    ),

  patchControlState: (
    orgId: string,
    assessmentId: string,
    controlStateId: string,
    status: string
  ) =>
    req<{ id: string; status: string }>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}`,
      { method: "PATCH", body: JSON.stringify({ status }) }
    ),

  getStatements: (orgId: string, assessmentId: string, controlDbId: string) =>
    req<StatementRow[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/controls/${controlDbId}/statements`
    ),

  putStatements: (
    orgId: string,
    assessmentId: string,
    controlDbId: string,
    items: Array<{ objective_id: string; body: string; status: string }>
  ) =>
    req<StatementRow[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/controls/${controlDbId}/statements`,
      { method: "PUT", body: JSON.stringify(items) }
    ),

  getProducts: (orgId: string, assessmentId: string) =>
    req<ProductRow[]>(`/orgs/${orgId}/assessments/${assessmentId}/products`),

  // decisions: the person's answer for exactly the judged objectives the
  // preview showed. The screen always sends it, [] when nothing was judged;
  // leaving it out means nobody was asked, and the server sends every
  // judged objective to needs_review. A 409 means what they were shown has
  // changed: nothing was activated.
  activateProduct: (
    orgId: string,
    assessmentId: string,
    productId: string,
    decisions: JudgedDecision[],
    responsibilityDecisions: ResponsibilityDecision[] = []
  ) =>
    send<ActivationResult>(
      `/orgs/${orgId}/assessments/${assessmentId}/products/${productId}/activate`,
      "POST",
      { decisions, responsibility_decisions: responsibilityDecisions }
    ),

  // What activating would do to objectives a person judged, and the score
  // those choices give, computed by the server running the activation and
  // rolling it back. Writes nothing.
  previewActivation: (
    orgId: string,
    assessmentId: string,
    productId: string,
    choices: { control_state_id: string; choice: ActivationChoice }[] = [],
    responsibilityChoices: { control_state_id: string; choice: ResponsibilityChoice }[] = []
  ) =>
    send<ActivationPreview>(
      `/orgs/${orgId}/assessments/${assessmentId}/products/${productId}/activation-preview`,
      "POST",
      { choices, responsibility_choices: responsibilityChoices }
    ),

  // A person sets an objective's responsibility: the only human write path
  // (engine.set_responsibility). via says whether it came from the drawer's
  // RACI suggestion; a person writes it either way.
  setResponsibility: (
    orgId: string,
    assessmentId: string,
    controlStateId: string,
    responsibility: string,
    via: "manual" | "raci_suggestion" = "manual"
  ) =>
    send<{ id: string; responsibility: string; responsibility_set_by: string | null; responsibility_set_at: string | null }>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/responsibility`,
      "PUT",
      { responsibility, via }
    ),

  // replacedBy: what the person says replaces it, or null. Never inferred.
  deactivateProduct: (orgId: string, assessmentId: string, productId: string, replacedBy: string | null = null) =>
    req<{ controls_flagged: number; tasks_archived: number; evidence_links_archived: number }>(
      `/orgs/${orgId}/assessments/${assessmentId}/products/${productId}/deactivate`,
      { method: "POST", body: JSON.stringify({ replaced_by_product_id: replacedBy }) }
    ),

  // Baseline versioning (roadmap item P): move an already-active product
  // onto a different (normally newer) baseline version. See engine.py:
  // move_org_product_version's own docstring for the needs_review/
  // evidence-survives semantics this triggers.
  moveProductVersion: (
    orgId: string,
    assessmentId: string,
    productId: string,
    targetVersionId: string
  ) =>
    req<MoveVersionResult>(
      `/orgs/${orgId}/assessments/${assessmentId}/products/${productId}/move-version`,
      { method: "POST", body: JSON.stringify({ target_version_id: targetVersionId }) }
    ),

  getEvidenceTasks: (orgId: string, assessmentId: string) =>
    req<EvidenceTaskRow[]>(`/orgs/${orgId}/assessments/${assessmentId}/evidence-tasks`),

  patchEvidenceTask: (orgId: string, assessmentId: string, taskId: string, status: string) =>
    req<{ id: string; status: string; is_archived: boolean }>(
      `/orgs/${orgId}/assessments/${assessmentId}/evidence-tasks/${taskId}`,
      { method: "PATCH", body: JSON.stringify({ status }) }
    ),

  listEvidence: (orgId: string, assessmentId: string, controlStateId: string) =>
    req<EvidenceRow[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/evidence`
    ),

  uploadEvidence: async (
    orgId: string,
    assessmentId: string,
    controlStateId: string,
    file: File,
    artifactType: string
  ): Promise<EvidenceRow> => {
    const form = new FormData();
    form.append("file", file);
    form.append("artifact_type", artifactType);
    const r = await fetch(
      `/api/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/evidence`,
      { method: "POST", body: form }
    );
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    return r.json() as Promise<EvidenceRow>;
  },

  // Archives the link; the artifact and its bytes stay (evidence_links.py).
  detachEvidence: async (
    orgId: string,
    assessmentId: string,
    controlStateId: string,
    evidenceId: string
  ): Promise<void> => {
    const r = await fetch(
      `/api/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/evidence/${evidenceId}/detach`,
      { method: "POST" }
    );
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  archivedEvidence: (orgId: string, assessmentId: string, controlStateId: string) =>
    send<ArchivedEvidenceSection>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/evidence/archived`,
      "GET"
    ),

  // ── L.4: lists as evidence. Offered, never attached: a person links one.
  stateLists: (orgId: string, assessmentId: string, controlStateId: string) =>
    send<ListEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/lists`,
      "GET"
    ),

  linkList: (orgId: string, assessmentId: string, controlStateId: string, listId: string) =>
    send<ListEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/lists/${listId}`,
      "POST"
    ),

  moveListForward: (orgId: string, assessmentId: string, controlStateId: string, listId: string) =>
    send<ListEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/lists/${listId}/move-forward`,
      "POST"
    ),

  unlinkList: (orgId: string, assessmentId: string, controlStateId: string, listId: string) =>
    send<ListEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/lists/${listId}`,
      "DELETE"
    ),

  // ── Item X: documents as evidence, the same way. Publishing attaches nothing.
  stateDocuments: (orgId: string, assessmentId: string, controlStateId: string) =>
    send<DocumentEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/documents`,
      "GET"
    ),

  linkDocument: (orgId: string, assessmentId: string, controlStateId: string, documentId: string) =>
    send<DocumentEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/documents/${documentId}`,
      "POST"
    ),

  moveDocumentForward: (orgId: string, assessmentId: string, controlStateId: string, documentId: string) =>
    send<DocumentEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/documents/${documentId}/move-forward`,
      "POST"
    ),

  unlinkDocument: (orgId: string, assessmentId: string, controlStateId: string, documentId: string) =>
    send<DocumentEvidenceCandidate[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/documents/${documentId}`,
      "DELETE"
    ),

  assessmentListLinks: (orgId: string, assessmentId: string) =>
    send<ListEvidenceLink[]>(`/orgs/${orgId}/assessments/${assessmentId}/list-links`, "GET"),

  listEvidenceStatus: (orgId: string, listId: string) =>
    send<ListEvidenceStatus>(`/orgs/${orgId}/list-definitions/${listId}/evidence-links`, "GET"),

  addReferences: (
    orgId: string,
    assessmentId: string,
    controlStateId: string,
    refs: Array<{ title: string; location: string; artifact_type: string }>
  ) =>
    req<EvidenceRow[]>(
      `/orgs/${orgId}/assessments/${assessmentId}/control-states/${controlStateId}/evidence/references`,
      { method: "POST", body: JSON.stringify(refs) }
    ),

  uploadTaskEvidence: async (
    orgId: string,
    assessmentId: string,
    taskId: string,
    file: File,
    artifactType: string
  ): Promise<EvidenceRow> => {
    const form = new FormData();
    form.append("file", file);
    form.append("artifact_type", artifactType);
    const r = await fetch(
      `/api/orgs/${orgId}/assessments/${assessmentId}/evidence-tasks/${taskId}/collect`,
      { method: "POST", body: form }
    );
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    return r.json() as Promise<EvidenceRow>;
  },

  addTaskReference: (
    orgId: string,
    assessmentId: string,
    taskId: string,
    ref: { title: string; location: string; artifact_type: string }
  ) =>
    req<EvidenceRow>(
      `/orgs/${orgId}/assessments/${assessmentId}/evidence-tasks/${taskId}/collect/reference`,
      { method: "POST", body: JSON.stringify(ref) }
    ),

  // ── Org profile ──────────────────────────────────────────────────────────
  getOrgProfile: (orgId: string) =>
    req<OrgProfile>(`/orgs/${orgId}/profile`),

  patchOrgProfile: (orgId: string, data: Partial<Omit<OrgProfile, "id" | "name" | "created_at" | "updated_at" | "logo_storage_key" | "logo_url">>) =>
    req<OrgProfile>(`/orgs/${orgId}/profile`, {
      method: "PATCH",
      body: JSON.stringify(data),
    }),

  uploadLogo: async (orgId: string, file: File): Promise<{ logo_storage_key: string; logo_url: string }> => {
    const form = new FormData();
    form.append("file", file);
    const r = await fetch(`/api/orgs/${orgId}/logo`, { method: "POST", body: form });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    return r.json() as Promise<{ logo_storage_key: string; logo_url: string }>;
  },

  // ── System description ────────────────────────────────────────────────────
  getSystemDescription: async (orgId: string): Promise<SystemDescriptionData | null> => {
    const r = await fetch(`/api/orgs/${orgId}/system-description`, {
      headers: { "Content-Type": "application/json" },
    });
    if (r.status === 404) return null;
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    return r.json() as Promise<SystemDescriptionData>;
  },

  putSystemDescription: (
    orgId: string,
    data: Omit<
      SystemDescriptionData,
      | "id"
      | "org_id"
      | "created_at"
      | "updated_at"
      | "network_diagram_evidence_id"
      | "network_diagram_url"
      | "data_flow_diagram_evidence_id"
      | "data_flow_diagram_url"
    >
  ) =>
    req<SystemDescriptionData>(`/orgs/${orgId}/system-description`, {
      method: "PUT",
      body: JSON.stringify(data),
    }),

  uploadNetworkDiagram: async (orgId: string, file: File): Promise<DiagramUpload> => {
    const form = new FormData();
    form.append("file", file);
    const r = await fetch(`/api/orgs/${orgId}/system-description/network-diagram`, {
      method: "POST",
      body: form,
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<DiagramUpload>;
  },

  uploadDataFlowDiagram: async (orgId: string, file: File): Promise<DiagramUpload> => {
    const form = new FormData();
    form.append("file", file);
    const r = await fetch(`/api/orgs/${orgId}/system-description/data-flow-diagram`, {
      method: "POST",
      body: form,
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<DiagramUpload>;
  },

  // ── Onboarding status ─────────────────────────────────────────────────────
  getOnboardingStatus: (orgId: string) =>
    req<OnboardingStatus>(`/orgs/${orgId}/onboarding-status`),

  // ── Org dashboard (G.3) ───────────────────────────────────────────────────
  getDashboard: (orgId: string, assessmentId: string) =>
    req<DashboardData>(`/orgs/${orgId}/assessments/${assessmentId}/dashboard`),

  getEnvironment: (orgId: string) =>
    req<EnvironmentData>(`/orgs/${orgId}/environment`),

  // ── Contacts ──────────────────────────────────────────────────────────────
  getContacts: (orgId: string) =>
    req<Contact[]>(`/orgs/${orgId}/contacts`),

  createContact: (
    orgId: string,
    data: { name: string; email: string; affiliation: string; phone?: string | null; role_title?: string | null; contract_ref?: string | null; notes?: string | null }
  ) =>
    req<Contact>(`/orgs/${orgId}/contacts`, { method: "POST", body: JSON.stringify(data) }),

  patchContact: (
    orgId: string,
    contactId: string,
    data: Partial<{ name: string; email: string; affiliation: string; phone: string | null; role_title: string | null; contract_ref: string | null; notes: string | null }>
  ) =>
    req<Contact>(`/orgs/${orgId}/contacts/${contactId}`, { method: "PATCH", body: JSON.stringify(data) }),

  deleteContact: async (orgId: string, contactId: string): Promise<void> => {
    const r = await fetch(`/api/orgs/${orgId}/contacts/${contactId}`, { method: "DELETE" });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  addContactRole: (orgId: string, contactId: string, role: string) =>
    req<{ id: string; contact_id: string; role: string; notes: string | null; created_at: string }>(
      `/orgs/${orgId}/contacts/${contactId}/roles`,
      { method: "POST", body: JSON.stringify({ role }) }
    ),

  removeContactRole: async (orgId: string, contactId: string, role: string): Promise<void> => {
    const r = await fetch(`/api/orgs/${orgId}/contacts/${contactId}/roles/${role}`, { method: "DELETE" });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  // Liongard identities -> contacts import -- errors (no mapping, no
  // credential, Liongard API failure) carry a real message in `detail`,
  // parsed explicitly like the scope-sync Liongard calls above rather than
  // via the plain req() helper.
  listLiongardContactCandidates: async (orgId: string): Promise<LiongardIdentityListResult> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/contacts/import/liongard`);
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<LiongardIdentityListResult>;
  },

  importLiongardContacts: async (
    orgId: string,
    sourceRef: string,
    selections: LiongardContactSelection[]
  ): Promise<LiongardImportResult> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/contacts/import/liongard`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_ref: sourceRef, selections }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<LiongardImportResult>;
  },

  // ── RACI (G.7) ────────────────────────────────────────────────────────────
  getRaciAssignments: (orgId: string, assessmentId: string) =>
    req<RaciAssignmentRow[]>(`/orgs/${orgId}/assessments/${assessmentId}/raci`),

  createRaciAssignment: (
    orgId: string,
    assessmentId: string,
    data: { control_state_id: string; contact_id: string; raci_letter: string }
  ) =>
    req<RaciAssignmentRow>(`/orgs/${orgId}/assessments/${assessmentId}/raci`, {
      method: "POST",
      body: JSON.stringify(data),
    }),

  deleteRaciAssignment: async (orgId: string, assessmentId: string, raciId: string): Promise<void> => {
    const r = await fetch(`/api/orgs/${orgId}/assessments/${assessmentId}/raci/${raciId}`, {
      method: "DELETE",
    });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  bulkAssignRaci: (
    orgId: string,
    assessmentId: string,
    data: { family: string; contact_id: string; raci_letter: string }
  ) =>
    req<{ assigned: number; skipped: number }>(`/orgs/${orgId}/assessments/${assessmentId}/raci/bulk`, {
      method: "POST",
      body: JSON.stringify(data),
    }),

  // ── Users ─────────────────────────────────────────────────────────────────
  listUsers: (orgId: string) =>
    req<UserRow[]>(`/orgs/${orgId}/users`),

  inviteUser: (
    orgId: string,
    data: { email: string; display_name: string; role: string; login_method: string }
  ) =>
    req<InvitedUser>(`/orgs/${orgId}/users`, {
      method: "POST",
      body: JSON.stringify(data),
    }),

  patchUser: (
    orgId: string,
    userId: string,
    data: Partial<{ role: string; is_active: boolean; display_name: string }>
  ) =>
    req<UserRow>(`/orgs/${orgId}/users/${userId}`, {
      method: "PATCH",
      body: JSON.stringify(data),
    }),

  getUserAccess: (orgId: string, userId: string) =>
    req<UserAccess>(`/orgs/${orgId}/users/${userId}/access`),

  deactivateUser: async (orgId: string, userId: string): Promise<void> => {
    const r = await fetch(`/api/orgs/${orgId}/users/${userId}`, { method: "DELETE" });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  resetUserMfa: (orgId: string, userId: string) =>
    req<{ ok: boolean }>(`/orgs/${orgId}/users/${userId}/reset-mfa`, {
      method: "POST",
      body: JSON.stringify({}),
    }),

  unlockUser: (orgId: string, userId: string) =>
    req<{ ok: boolean }>(`/orgs/${orgId}/users/${userId}/unlock`, {
      method: "POST",
      body: JSON.stringify({}),
    }),

  resetUserPassword: (orgId: string, userId: string) =>
    req<PasswordResetIssued>(`/orgs/${orgId}/users/${userId}/reset-password`, {
      method: "POST",
      body: JSON.stringify({}),
    }),

  // ADR 0006 — permanent deletion. Custom fetch (not req<T>) because the
  // 409 "blocked, history exists" response's detail message is the exact
  // copy UsersPanel shows the admin as the anonymize offer; ApiError.status
  // lets the caller distinguish that case from any other failure.
  deleteUserPermanent: async (orgId: string, userId: string): Promise<{ ok: boolean; deleted: boolean }> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/users/${userId}/delete`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new ApiError(body.detail ?? `${r.status} ${r.statusText}`, r.status);
    }
    return r.json();
  },

  anonymizeUser: async (orgId: string, userId: string): Promise<UserRow> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/users/${userId}/anonymize`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new ApiError(body.detail ?? `${r.status} ${r.statusText}`, r.status);
    }
    return r.json();
  },

  // ── API tokens ────────────────────────────────────────────────────────────
  listApiTokens: (orgId: string) =>
    req<ApiTokenRow[]>(`/orgs/${orgId}/api-tokens`),

  createApiToken: (
    orgId: string,
    data: { name: string; role: string; expires_in_days?: number | null }
  ) =>
    req<CreatedApiToken>(`/orgs/${orgId}/api-tokens`, {
      method: "POST",
      body: JSON.stringify(data),
    }),

  revokeApiToken: async (orgId: string, tokenId: string): Promise<void> => {
    const r = await fetch(`/api/orgs/${orgId}/api-tokens/${tokenId}`, { method: "DELETE" });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  // ── Org-access grant/revoke (ADR 0009 M.8) — org-scoped; msp_admin only
  // (backend/app/routers/users.py). ─────────────────────────────────────
  grantMembership: (orgId: string, data: { user_id: string; role: string }) =>
    req<MembershipGrantResult>(`/orgs/${orgId}/memberships`, {
      method: "POST",
      body: JSON.stringify(data),
    }),

  revokeMembership: async (orgId: string, userId: string): Promise<void> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/memberships/${userId}`, { method: "DELETE" });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
  },

  // ── Audit log (read-only, msp_admin only — see backend/app/routers/audit_log.py) ──
  listAuditLog: (
    orgId: string,
    filters: {
      offset?: number;
      limit?: number;
      action?: string;
      actor?: string;
      ip_address?: string;
      start?: string;
      end?: string;
    }
  ) => {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(filters)) {
      if (value !== undefined && value !== "") params.set(key, String(value));
    }
    return req<AuditLogPage>(`/orgs/${orgId}/audit-log?${params.toString()}`);
  },

  // ── CMMC lists (catalog.py) -- read-only projections of the scope graph.
  // The export is a GET so read-only roles (c3pao_assessor) can take it.
  listViews: (orgId: string) => req<ListViewSummary[]>(`/orgs/${orgId}/lists`),

  getListView: (orgId: string, viewId: string) =>
    req<ListViewData>(`/orgs/${orgId}/lists/${encodeURIComponent(viewId)}`),

  listLibrary: (orgId: string) => req<LibraryListSummary[]>(`/orgs/${orgId}/list-definitions`),

  getLibraryList: (orgId: string, listId: string) =>
    req<LibraryListDetail>(`/orgs/${orgId}/list-definitions/${listId}`),

  getLibraryListVersions: (orgId: string, listId: string) =>
    req<LibraryListVersion[]>(`/orgs/${orgId}/list-definitions/${listId}/versions`),

  getListImportReport: (orgId: string) =>
    req<ListImportReport>(`/orgs/${orgId}/list-library/import-report`),

  // L.2.2: the List Builder and tags. Errors carry the server's own words --
  // a refused tag removal names the evidence that blocks it.
  createLibraryList: (orgId: string, body: LibraryListCreate) =>
    send<LibraryListDetail>(`/orgs/${orgId}/list-definitions`, "POST", body),

  // L.7: copy templates held by `sourceOrgId` (this org, or the MSP's) into
  // this org's lists. apply=false returns the set without writing it.
  adoptTemplates: (orgId: string, sourceOrgId: string, templateIds: string[], apply: boolean) =>
    send<AdoptResult>(`/orgs/${orgId}/list-definitions/adopt`, "POST", {
      source_org_id: sourceOrgId,
      template_ids: templateIds,
      apply,
    }),

  takeTemplateVersion: (orgId: string, listId: string, apply: boolean, overwriteEdit?: string | null) =>
    send<TakeTemplateResult>(`/orgs/${orgId}/list-definitions/${listId}/take-template-version`, "POST", {
      apply,
      overwrite_edit: overwriteEdit ?? null,
    }),

  getListTagEvents: (orgId: string, listId: string) =>
    req<ListTagEvent[]>(`/orgs/${orgId}/list-definitions/${listId}/tag-events`),

  addListTag: (orgId: string, listId: string, controlKey: string) =>
    send<ListTagEvent>(`/orgs/${orgId}/list-definitions/${listId}/tags`, "POST", {
      control_key: controlKey,
    }),

  checkTagRemoval: (orgId: string, listId: string, controlKey: string) =>
    req<TagRemovalCheck>(
      `/orgs/${orgId}/list-definitions/${listId}/tags/${encodeURIComponent(controlKey)}/removal`,
    ),

  getListLinkEvents: (orgId: string, listId: string) =>
    req<ListLinkEvent[]>(`/orgs/${orgId}/list-definitions/${listId}/link-events`),

  removeListTag: (orgId: string, listId: string, controlKey: string) =>
    send<ListTagEvent>(
      `/orgs/${orgId}/list-definitions/${listId}/tags/${encodeURIComponent(controlKey)}`,
      "DELETE",
    ),

  createLibraryListVersion: async (
    orgId: string,
    listId: string,
    rows: string[][],
    baseVersionId: string,
    note: string,
    columns?: string[],
  ): Promise<LibraryListVersion> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/list-definitions/${listId}/versions`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ base_version_id: baseVersionId, rows, note: note || null, ...(columns ? { columns } : {}) }),
    });
    const payload = await r.json().catch(() => ({}));
    if (r.status === 409 && payload.detail && typeof payload.detail === "object") {
      throw new ListConflictError(payload.detail as LibraryListSaveConflict);
    }
    if (!r.ok) {
      throw new ApiError(
        typeof payload.detail === "string" ? payload.detail : `${r.status} ${r.statusText}`,
        r.status,
      );
    }
    return payload as LibraryListVersion;
  },

  // L.3: one list version as .xlsx -- the same bytes a bundle embeds. A GET,
  // so an assessor can export what they cannot edit.
  exportLibraryList: async (orgId: string, listId: string, versionNumber?: number): Promise<void> => {
    const q = versionNumber !== undefined ? `?version=${versionNumber}` : "";
    const r = await fetch(`${BASE}/orgs/${orgId}/list-definitions/${listId}/export${q}`, {
      credentials: "include",
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(typeof body.detail === "string" ? body.detail : `${r.status} ${r.statusText}`);
    }
    const blob = await r.blob();
    const match = (r.headers.get("Content-Disposition") ?? "").match(/filename="([^"]+)"/);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = match?.[1] ?? `${listId}.xlsx`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  },

  exportListView: async (orgId: string, viewId: string): Promise<void> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/exports/${encodeURIComponent(viewId)}`);
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${viewId}.xlsx`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  },

  // ── Scope / Assets (G.5) ──────────────────────────────────────────────────
  getScope: (orgId: string, entityType?: string) =>
    req<ScopeEntity[]>(
      `/orgs/${orgId}/scope${entityType ? `?entity_type=${encodeURIComponent(entityType)}` : ""}`
    ),

  // Filtered read (Q.0). A caller that passes `limit` gets at most that
  // many rows and must take any total from elsewhere, never rows.length.
  getScopeFiltered: (
    orgId: string,
    filter: { entityType?: string; status?: string; inBoundary?: boolean; limit?: number },
  ) => {
    const params = new URLSearchParams();
    if (filter.entityType) params.set("entity_type", filter.entityType);
    if (filter.status) params.set("status", filter.status);
    if (filter.inBoundary !== undefined) params.set("in_boundary", String(filter.inBoundary));
    if (filter.limit !== undefined) params.set("limit", String(filter.limit));
    return req<ScopeEntity[]>(`/orgs/${orgId}/scope?${params.toString()}`);
  },

  createScopeEntity: (
    orgId: string,
    data: {
      entity_type: string;
      natural_key: string;
      scope_category?: string | null;
      status?: string;
      in_boundary?: boolean;
      attributes?: Record<string, unknown>;
    }
  ) => req<ScopeEntity>(`/orgs/${orgId}/scope`, { method: "POST", body: JSON.stringify(data) }),

  patchScopeEntity: (
    orgId: string,
    entityId: string,
    data: Partial<{
      scope_category: string | null;
      status: string;
      in_boundary: boolean;
      attributes: Record<string, unknown>;
    }>
  ) =>
    req<ScopeEntity>(`/orgs/${orgId}/scope/${entityId}`, {
      method: "PATCH",
      body: JSON.stringify(data),
    }),

  deleteScopeEntity: async (orgId: string, entityId: string): Promise<void> => {
    const r = await fetch(`/api/orgs/${orgId}/scope/${entityId}`, { method: "DELETE" });
    if (!r.ok) {
      // 409 here means an asset_approval row exists (migration 0057, ON
      // DELETE RESTRICT) -- the detail message names that reason
      // specifically, so it must reach the caller, not just "409".
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
  },

  // The asset's own acceptance history -- most recent first, empty for an
  // asset with no approval record (manual entry, workbook import).
  getScopeEntityApprovals: (orgId: string, entityId: string) =>
    req<AssetApproval[]>(`/orgs/${orgId}/scope/${entityId}/approvals`),

  dryRunWorkbookImport: async (orgId: string, file: File): Promise<DryRunResult> => {
    const form = new FormData();
    form.append("file", file);
    const r = await fetch(`/api/orgs/${orgId}/imports/workbook/dry-run`, {
      method: "POST",
      body: form,
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<DryRunResult>;
  },

  applyWorkbookImport: (orgId: string, changes: ScopeChange[]) =>
    req<{ applied: number }>(`/orgs/${orgId}/imports/workbook/apply`, {
      method: "POST",
      body: JSON.stringify({ changes }),
    }),

  // ── Liongard connector (D.2) — org-scoped; see routers/scope.py's own
  // module docstring for why apply below is applyWorkbookImport, not a
  // second endpoint: its body doesn't actually depend on the source.
  // Errors here (wrong Environment id, expired key, rate limit) carry a
  // specific, real message in `detail` -- parsed explicitly below rather
  // than via the plain req() helper, matching dryRunWorkbookImport's own
  // pattern, so the UI shows Liongard's actual error, not "400 Bad
  // Request". ──────────────────────────────────────────────────────────
  getLiongardEnvironmentMapping: (orgId: string) =>
    req<LiongardEnvironmentMapping | null>(`/orgs/${orgId}/integrations/liongard/environment`),

  unmapLiongardEnvironment: async (orgId: string): Promise<LiongardUnmapResult> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/integrations/liongard/environment`, {
      method: "DELETE",
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<LiongardUnmapResult>;
  },

  listLiongardEnvironments: async (orgId: string): Promise<LiongardEnvironmentOption[]> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/integrations/liongard/environments`);
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<LiongardEnvironmentOption[]>;
  },

  setLiongardEnvironmentMapping: async (
    orgId: string,
    liongardEnvironmentId: number
  ): Promise<LiongardEnvironmentMapping> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/integrations/liongard/environment`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ liongard_environment_id: liongardEnvironmentId }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<LiongardEnvironmentMapping>;
  },

  liongardSyncDryRun: async (orgId: string): Promise<DryRunResult> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/integrations/liongard/sync/dry-run`, {
      method: "POST",
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<DryRunResult>;
  },

  // ── Integrations (D.1) — deployment-wide, not org-scoped; msp_admin only
  // (backend/app/routers/integrations.py). ──────────────────────────────
  listIntegrations: () => req<IntegrationConnector[]>("/integrations"),

  setIntegrationCredential: (
    connectorKey: string,
    data: { config: Record<string, string>; credential: Record<string, string> }
  ) =>
    req<IntegrationConnector>(`/integrations/${connectorKey}/credential`, {
      method: "PUT",
      body: JSON.stringify(data),
    }),

  deleteIntegrationCredential: async (connectorKey: string): Promise<void> => {
    const r = await fetch(`/api/integrations/${connectorKey}/credential`, { method: "DELETE" });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  // testInput (SMTP: a recipient address) is optional and, unlike
  // config/credential fields, is never persisted anywhere -- the caller
  // (IntegrationsPanel.tsx) is responsible for never prefilling or
  // remembering it between test runs.
  testIntegrationConnection: (connectorKey: string, testInput?: string) =>
    req<IntegrationConnector>(`/integrations/${connectorKey}/test`, {
      method: "POST",
      body: JSON.stringify({ test_input: testInput || null }),
    }),

  // ── Tools library (G.9) — deployment-wide, not org-scoped; msp_admin /
  // consultant_admin only (backend/app/routers/admin_products.py). Never
  // writes OrgProduct -- activation stays inside the org (getProducts /
  // activateProduct above). ────────────────────────────────────────────
  listToolsLibrary: () => req<ProductLibraryItem[]>("/admin/products"),

  getToolDetail: (productId: string) => req<ProductDetail>(`/admin/products/${productId}`),

  getToolFootprint: (productId: string) =>
    req<ProductFootprintRow[]>(`/admin/products/${productId}/footprint`),

  // Baseline versioning (roadmap item P): every immutable version this
  // product has ever had, newest first.
  listProductVersions: (productId: string) =>
    req<ProductVersionItem[]>(`/admin/products/${productId}/versions`),

  publishTool: (productId: string) =>
    req<ProductPublishState>(`/admin/products/${productId}/publish`, { method: "POST" }),

  unpublishTool: (productId: string) =>
    req<ProductPublishState>(`/admin/products/${productId}/unpublish`, { method: "POST" }),

  dryRunBaselineImport: async (file: File): Promise<BaselineImportPreview> => {
    const form = new FormData();
    form.append("file", file);
    const r = await fetch(`${BASE}/admin/products/import/dry-run`, { method: "POST", body: form });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<BaselineImportPreview>;
  },

  // generateJobId: the generate the reviewed YAML came from, which applying
  // closes (its documents become the tool's attached documents).
  // decisions: how each row was decided, as JSON (backend/app/
  // baseline_provenance.py). Left out for an uploaded yaml file, which the
  // server records as authored in a file. The wizard's own editor sends a
  // list, empty until it has an accept control (Tool Import T.3).
  applyBaselineImport: async (
    file: File,
    generateJobId?: string,
    decisions?: string
  ): Promise<BaselineImportResult> => {
    const form = new FormData();
    form.append("file", file);
    if (generateJobId) form.append("generate_job_id", generateJobId);
    if (decisions !== undefined) form.append("decisions", decisions);
    const r = await fetch(`${BASE}/admin/products/import/apply`, { method: "POST", body: form });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      const detail = body.detail;
      const msg = detail && typeof detail === "object" && Array.isArray(detail.problems)
        ? detail.problems.join("; ")
        : detail ?? `${r.status} ${r.statusText}`;
      throw new Error(msg);
    }
    return r.json() as Promise<BaselineImportResult>;
  },

  // Runs the document-ingestion engine and returns an editable draft
  // (product + one row per control) plus a dry-run preview over it --
  // writes nothing. The reviewer edits rows in the per-control table
  // (coverage_basis in particular -- the pipeline always leaves it unset),
  // re-checks via previewStructuredBaselineImport, then applies via
  // applyBaselineImport using the latest server-serialized `yaml`.
  //
  // Since 2026-12-02 this starts a job the worker runs and returns it at
  // once (backend/app/generate_jobs.py); poll getGenerateJob for its result.
  startBaselineGenerate: async (files: File[], productKey: string): Promise<GenerateJob> => {
    const form = new FormData();
    for (const f of files) form.append("files", f);
    form.append("product_key", productKey);
    return generateStart(`${BASE}/admin/products/import/from-documents`, form);
  },

  getGenerateJob: (jobId: string) => send<GenerateJob>(`/admin/products/generate-jobs/${jobId}`, "GET"),
  // What a generate recommended for each row (Tool Import T.2). Null when
  // the generate has none (404): it ran before recommendations existed, or
  // its result was dropped. Any other failure is thrown, not read as none.
  getGenerateRecommendation: async (jobId: string): Promise<Recommendation | null> => {
    try {
      return await send<Recommendation>(`/admin/products/generate-jobs/${jobId}/recommendation`, "GET");
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) return null;
      throw e;
    }
  },
  listGenerateJobs: () => send<GenerateJob[]>("/admin/products/generate-jobs", "GET"),
  cancelGenerateJob: (jobId: string) =>
    send<GenerateJob>(`/admin/products/generate-jobs/${jobId}/cancel`, "POST"),
  retryGenerateJob: (jobId: string) =>
    send<GenerateJob>(`/admin/products/generate-jobs/${jobId}/retry`, "POST"),
  discardGenerateJob: (jobId: string) =>
    send<GenerateJob>(`/admin/products/generate-jobs/${jobId}/discard`, "POST"),

  // Structured counterpart to dryRunBaselineImport: takes the edited
  // {product, controls} draft directly as JSON (no YAML round-trip on the
  // frontend) and returns the same enriched shape ingestBaselineFromDocuments
  // does, re-validated. Writes nothing.
  previewStructuredBaselineImport: async (
    draft: { product: ProductMetaDraft; controls: BaselineControlDraft[] }
  ): Promise<DocumentIngestResult> => {
    const r = await fetch(`${BASE}/admin/products/import/dry-run-structured`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(draft),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<DocumentIngestResult>;
  },

  // AI research of vendor platform documentation (§1: propose, then
  // approve, then fetch). suggestResearchUrls only ever proposes; nothing
  // is fetched until fetchResearchUrls is called with an explicit approved
  // list, which may include URLs typed in directly rather than suggested.
  suggestResearchUrls: async (productId: string): Promise<UrlSuggestion[]> => {
    const r = await fetch(`${BASE}/admin/products/${productId}/research/suggest-urls`, {
      method: "POST",
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    const data = (await r.json()) as { suggestions: UrlSuggestion[] };
    return data.suggestions;
  },

  fetchResearchUrls: async (productId: string, urls: string[]): Promise<FetchUrlsResult> => {
    const r = await fetch(`${BASE}/admin/products/${productId}/research/fetch`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ urls }),
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<FetchUrlsResult>;
  },

  // Starts a re-generate for an EXISTING product with the given
  // already-fetched research documents (see fetchResearchUrls) added, as a
  // job the worker runs. Writes nothing to the library -- same dry-run
  // discipline as startBaselineGenerate.
  startBaselineGenerateWithResearch: async (
    productId: string,
    files: File[],
    researchDocumentIds: string[]
  ): Promise<GenerateJob> => {
    const form = new FormData();
    for (const f of files) form.append("files", f);
    form.append("research_document_ids", researchDocumentIds.join(","));
    return generateStart(`${BASE}/admin/products/${productId}/import/from-documents-with-research`, form);
  },

  listToolDocuments: (productId: string) =>
    req<ProductDocumentItem[]>(`/admin/products/${productId}/documents`),

  uploadToolDocument: async (
    productId: string,
    file: File,
    data: { title?: string; kind: string; source_docs_ref?: string }
  ): Promise<ProductDocumentItem> => {
    const form = new FormData();
    form.append("file", file);
    if (data.title) form.append("title", data.title);
    form.append("kind", data.kind);
    if (data.source_docs_ref) form.append("source_docs_ref", data.source_docs_ref);
    const r = await fetch(`${BASE}/admin/products/${productId}/documents`, { method: "POST", body: form });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new Error(detailText(body.detail, `${r.status} ${r.statusText}`));
    }
    return r.json() as Promise<ProductDocumentItem>;
  },

  deleteToolDocument: async (productId: string, documentId: string): Promise<void> => {
    const r = await fetch(`${BASE}/admin/products/${productId}/documents/${documentId}`, { method: "DELETE" });
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  },

  toolDocumentDownloadUrl: (productId: string, documentId: string): string =>
    `${BASE}/admin/products/${productId}/documents/${documentId}/download`,

  // ── User directory (ADR 0009 M.7, G.11) — deployment-wide, not
  // org-scoped; msp_admin only, NOT consultant_admin (backend/app/
  // routers/admin_users.py — identity administration, not compliance-data
  // configuration; see that router's own docstring for the distinction
  // from Integrations/Tools). Grant/revoke itself is org-scoped —
  // grantMembership/revokeMembership above. ─────────────────────────────
  listUserDirectory: () => req<UserDirectoryEntry[]>("/admin/users"),

  getMspOrg: () => req<MspOrg | null>("/admin/users/msp-org"),

  // ── SPRS submissions (what was actually FILED with SPRS, never to be
  // confused with an assessment's computed sprs_score/status above) —
  // org-scoped, not assessment-scoped (backend/app/routers/
  // sprs_submissions.py). Any org member with write access may record
  // one; read is open to every org member including read-only roles. ──
  getCurrentSprsSubmission: (orgId: string) =>
    req<SprsSubmission | null>(`/orgs/${orgId}/sprs-submissions/current`),

  listSprsSubmissions: (orgId: string) =>
    req<SprsSubmission[]>(`/orgs/${orgId}/sprs-submissions`),

  recordSprsSubmission: (
    orgId: string,
    data: {
      score: number;
      submitted_date: string;
      submitted_by_contact_id: string;
      note?: string;
      assessment_id?: string;
    }
  ) =>
    req<SprsSubmission>(`/orgs/${orgId}/sprs-submissions`, {
      method: "POST",
      body: JSON.stringify(data),
    }),

  voidSprsSubmission: (orgId: string, submissionId: string, reason: string) =>
    req<SprsSubmission>(`/orgs/${orgId}/sprs-submissions/${submissionId}/void`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),

  // ── Periodic review & attestation (D.3's first half) — org-scoped
  // (backend/app/routers/review_cycles.py). Read/attest/flag are open to
  // any org member (including customer_poc -- the client's
  // acknowledgement IS the artifact); open/resolveReviewFlag are MSP-side
  // only, enforced server-side (see that router's own docstring). ──────
  listReviewCycles: (orgId: string) => req<ReviewCycle[]>(`/orgs/${orgId}/review-cycles`),

  getReviewCycle: (orgId: string, cycleId: string) =>
    req<ReviewCycleDetail>(`/orgs/${orgId}/review-cycles/${cycleId}`),

  openReviewCycle: (orgId: string) =>
    req<ReviewCycle>(`/orgs/${orgId}/review-cycles`, { method: "POST" }),

  attestReviewCycle: (orgId: string, cycleId: string, comment?: string) =>
    req<ReviewCycleReviewer>(`/orgs/${orgId}/review-cycles/${cycleId}/attest`, {
      method: "POST",
      body: JSON.stringify({ comment: comment ?? null }),
    }),

  flagReviewCycleItem: (orgId: string, cycleId: string, itemId: string, reason: string) =>
    req<ReviewCycleFlag>(`/orgs/${orgId}/review-cycles/${cycleId}/items/${itemId}/flag`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),

  resolveReviewCycleFlag: (orgId: string, cycleId: string, flagId: string, note: string) =>
    req<ReviewCycleFlag>(`/orgs/${orgId}/review-cycles/${cycleId}/flags/${flagId}/resolve`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),

  // ── Daily Liongard sync + asset/user onboarding approval (D.3 second
  // half) — org-scoped (backend/app/routers/liongard_sync.py). Every
  // route is open to any org member with write access -- the org's
  // Security Officer/IT contact is exactly who approves here, same
  // reasoning as review-cycles' attest/flag/read gate above. ───────────
  syncLiongardNow: (orgId: string) =>
    req<LiongardSyncResultRow>(`/orgs/${orgId}/liongard-sync-results/sync-now`, {
      method: "POST",
    }),

  listLiongardSyncResults: (orgId: string) =>
    req<LiongardSyncResultRow[]>(`/orgs/${orgId}/liongard-sync-results`),

  getLiongardSyncResult: (orgId: string, syncResultId: string) =>
    req<LiongardSyncResultDetail>(`/orgs/${orgId}/liongard-sync-results/${syncResultId}`),

  approveLiongardChange: (
    orgId: string,
    syncResultId: string,
    changeId: string,
    checklistConfirmations: Record<string, boolean>
  ) =>
    req<AssetApprovalResult>(
      `/orgs/${orgId}/liongard-sync-results/${syncResultId}/changes/${changeId}/approve`,
      { method: "POST", body: JSON.stringify({ checklist_confirmations: checklistConfirmations }) }
    ),

  rejectLiongardChange: (orgId: string, syncResultId: string, changeId: string, reason: string) =>
    req<AssetApprovalResult>(
      `/orgs/${orgId}/liongard-sync-results/${syncResultId}/changes/${changeId}/reject`,
      { method: "POST", body: JSON.stringify({ reason }) }
    ),

  // ── Scheduled jobs (job scheduler, D.3's second infrastructure
  // prerequisite) — deployment-wide, not org-scoped; msp_admin only
  // (backend/app/routers/scheduled_jobs.py). Read-only in this slice; no
  // run-now/enable-disable actions exist yet. ───────────────────────────
  listScheduledJobs: () => req<ScheduledJob[]>("/admin/scheduled-jobs"),
  getTlsExpiry: () => req<TlsExpiry>("/admin/scheduled-jobs/tls-expiry"),
  getSnapshotStatus: () => req<SnapshotStatus>("/admin/scheduled-jobs/snapshots"),
  getDeploymentWarnings: () =>
    req<DeploymentWarnings>("/admin/scheduled-jobs/deployment-warnings"),

  // ── Practitioner notes (migration 0032) — deployment-wide, not
  // org-scoped; msp_admin only (backend/app/routers/objectives.py). ────
  editPractitionerNotes: (objectiveId: string, text: string) =>
    req<PractitionerNotesUpdate>(`/objectives/${objectiveId}/practitioner-notes`, {
      method: "PATCH",
      body: JSON.stringify({ text }),
    }),

  revertPractitionerNotes: (objectiveId: string) =>
    req<PractitionerNotesUpdate>(`/objectives/${objectiveId}/practitioner-notes/revert`, {
      method: "POST",
    }),

  downloadBundle: async (orgId: string, assessmentId: string, listIds: string[] = []): Promise<void> => {
    const q = bundleQuery(listIds);
    const r = await fetch(`/api/orgs/${orgId}/assessments/${assessmentId}/bundle${q}`);
    if (!r.ok) {
      let msg = `${r.status} ${r.statusText}`;
      try { const body = await r.json(); if (body.detail) msg = body.detail; } catch { /* ignore */ }
      throw new Error(msg);
    }
    const blob = await r.blob();
    const cd = r.headers.get("Content-Disposition") ?? "";
    const match = cd.match(/filename="([^"]+)"/);
    const filename = match?.[1] ?? `bundle_${assessmentId}.zip`;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  },

  // --- Document library (roadmap N.1/N.2) -------------------------------
  //
  // Bodies move as Markdown in both directions. Nothing here asks the
  // server for rendered HTML: lib/markdown.tsx renders to React elements,
  // which is how the SPA stays free of dangerouslySetInnerHTML.

  listDocuments: (orgId: string, docType?: DocumentType) =>
    req<DocumentRow[]>(
      `/orgs/${orgId}/documents${docType ? `?doc_type=${encodeURIComponent(docType)}` : ""}`,
    ),

  getDocument: (orgId: string, documentId: string) =>
    req<DocumentDetail>(`/orgs/${orgId}/documents/${documentId}`),

  createDocument: (
    orgId: string,
    payload: { doc_id: string; doc_type: DocumentType; title: string; cadence_months?: number; body?: string | null },
  ) =>
    req<DocumentDetail>(`/orgs/${orgId}/documents`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  patchDocument: (
    orgId: string,
    documentId: string,
    payload: { title?: string; doc_type?: DocumentType; cadence_months?: number },
  ) =>
    req<DocumentDetail>(`/orgs/${orgId}/documents/${documentId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  deleteDocument: async (orgId: string, documentId: string): Promise<void> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/documents/${documentId}`, {
      method: "DELETE",
      credentials: "include",
    });
    if (!r.ok) {
      const body = await r.json().catch(() => ({}));
      throw new ApiError(body.detail ?? `${r.status} ${r.statusText}`, r.status);
    }
  },

  getDocumentVersion: (orgId: string, documentId: string, versionId: string) =>
    req<DocumentVersionDetail>(
      `/orgs/${orgId}/documents/${documentId}/versions/${versionId}`,
    ),

  /**
   * Save an edit as a new version. `baseVersionId` is the version the
   * editor was opened on; a 409 means someone else saved first and comes
   * back as DocumentConflictError carrying the winner.
   */
  createDocumentVersion: async (
    orgId: string,
    documentId: string,
    body: string,
    baseVersionId: string,
  ): Promise<DocumentVersionRow> => {
    const r = await fetch(`${BASE}/orgs/${orgId}/documents/${documentId}/versions`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ body, base_version_id: baseVersionId }),
    });
    if (r.status === 409) {
      const payload = await r.json().catch(() => ({}));
      const detail = payload.detail;
      if (detail && typeof detail === "object") {
        throw new DocumentConflictError(detail as DocumentSaveConflict);
      }
      throw new ApiError(typeof detail === "string" ? detail : "Save conflict", 409);
    }
    if (!r.ok) {
      const payload = await r.json().catch(() => ({}));
      throw new ApiError(
        typeof payload.detail === "string" ? payload.detail : `${r.status} ${r.statusText}`,
        r.status,
      );
    }
    return r.json() as Promise<DocumentVersionRow>;
  },

  setDocumentVersionStatus: (
    orgId: string,
    documentId: string,
    versionId: string,
    status: "draft" | "under_review",
  ) =>
    req<DocumentVersionRow>(
      `/orgs/${orgId}/documents/${documentId}/versions/${versionId}`,
      { method: "PATCH", body: JSON.stringify({ status }) },
    ),

  getDocumentDiff: (
    orgId: string,
    documentId: string,
    opts?: { fromVersionId?: string; toVersionId?: string; contextLines?: number },
  ) => {
    const params = new URLSearchParams();
    if (opts?.fromVersionId) params.set("from_version_id", opts.fromVersionId);
    if (opts?.toVersionId) params.set("to_version_id", opts.toVersionId);
    if (opts?.contextLines !== undefined) params.set("context_lines", String(opts.contextLines));
    const qs = params.toString();
    return req<DocumentDiff>(
      `/orgs/${orgId}/documents/${documentId}/diff${qs ? `?${qs}` : ""}`,
    );
  },

  getDocumentHistory: (orgId: string, documentId: string) =>
    req<DocumentHistory>(`/orgs/${orgId}/documents/${documentId}/history`),

  /** `objectiveKey` as typed: "AC.L2-3.1.1[a]" or "3.1.1[a]" for one
   * objective, "AC.L2-3.1.1" or "3.1.1" for each of the practice's (X.1). */
  addDocumentObjectiveTag: (orgId: string, documentId: string, objectiveKey: string) =>
    send<DocumentTagsAdded>(`/orgs/${orgId}/documents/${documentId}/objective-tags`, "POST", {
      objective_key: objectiveKey,
    }),

  checkDocumentTagRemoval: (orgId: string, documentId: string, objectiveId: string) =>
    req<TagRemovalCheck>(
      `/orgs/${orgId}/documents/${documentId}/objective-tags/${objectiveId}/removal`,
    ),

  removeDocumentObjectiveTag: (orgId: string, documentId: string, objectiveId: string) =>
    send<void>(`/orgs/${orgId}/documents/${documentId}/objective-tags/${objectiveId}`, "DELETE"),

  publishDocument: (orgId: string, documentId: string, approvedByContactId: string) =>
    req<DocumentRow>(`/orgs/${orgId}/documents/${documentId}/publish`, {
      method: "POST",
      body: JSON.stringify({ approved_by_contact_id: approvedByContactId }),
    }),

  // N.3. Records "reviewed and still current" against the already-approved
  // version. Creates no new version and changes nothing else -- see
  // backend/app/document_reviews.py:reaffirm.
  reaffirmDocument: (
    orgId: string,
    documentId: string,
    approvedByContactId: string,
    note?: string,
  ) =>
    req<DocumentDetail>(`/orgs/${orgId}/documents/${documentId}/reaffirm`, {
      method: "POST",
      body: JSON.stringify({
        approved_by_contact_id: approvedByContactId,
        note: note?.trim() ? note.trim() : null,
      }),
    }),

  listDocumentApprovals: (orgId: string, documentId: string) =>
    req<DocumentApprovalRow[]>(`/orgs/${orgId}/documents/${documentId}/approvals`),

};

const CACHE_PREFIX = "wingrc_assessment_";

export function getCachedAssessmentId(orgId: string): string | null {
  return localStorage.getItem(`${CACHE_PREFIX}${orgId}`);
}

export function setCachedAssessmentId(orgId: string, assessmentId: string) {
  localStorage.setItem(`${CACHE_PREFIX}${orgId}`, assessmentId);
}
