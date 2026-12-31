export interface Org {
  id: string;
  name: string;
  created_at: string;
}

export interface Framework {
  id: string;
  key: string;
  name: string;
  version: string;
  published_at: string | null;
}

// Only ever populated on the response to POST .../assessments (RACI
// copy-forward is a one-time-to-report fact about how the assessment was
// created, not a stored property of it) — see backend/app/engine.py's
// copy_forward_raci for the full field-by-field meaning.
export interface RaciCopyForwardSummary {
  source_assessment_id: string | null;
  carried: number;
  skipped_no_match: number;
  skipped_inactive_contact: number;
  total_objectives: number;
  unassigned_objectives: number;
  note: string;
}

export interface Assessment {
  id: string;
  org_id: string;
  framework_id: string;
  name: string;
  assessment_type: string;
  status: string;
  started_at: string;
  // "submitted" means this WinGRC assessment cycle is complete -- NEVER
  // that it was filed with SPRS. See SprsSubmission below for that,
  // genuinely separate, fact.
  submitted_at: string | null;
  closed_at: string | null;
  sprs_score: number | null;
  // G.4: derived at read time (MAX of control_state/implementation_statement
  // updated_at for this assessment) — see backend/app/routers/assessments.py's
  // _last_activity_by_assessment for why this isn't a stored column.
  last_activity_at: string;
  raci_copy_forward?: RaciCopyForwardSummary | null;
}

// Mirrors backend/app/routers/sprs_submissions.py's SprsSubmissionOut --
// what was actually filed with SPRS, never to be confused with
// Assessment.sprs_score/status above (what WinGRC computed / whether the
// WinGRC assessment is complete). Org-scoped, not assessment-scoped.
export interface SprsSubmission {
  id: string;
  org_id: string;
  assessment_id: string | null;
  score: number;
  submitted_date: string;
  submitted_by_contact_id: string | null;
  // Denormalized at record time -- stays correct even after the contact
  // is deleted (contact has no soft-delete in this codebase).
  submitted_by_name: string;
  submitted_by_email: string | null;
  note: string | null;
  created_by: string | null;
  created_at: string;
  // One-way: null means current/authoritative. Never becomes null again
  // once set. The row itself (score/submitted_date/etc.) is never edited
  // by a void -- only this annotation changes.
  voided_at: string | null;
  voided_reason: string | null;
}

// Mirrors backend/app/routers/review_cycles.py -- the periodic review &
// attestation workflow (D.3's first half). A cycle's items/reviewers are
// an immutable snapshot taken at open time; see models.py:ReviewCycle's
// own docstring.
export interface ReviewCycle {
  id: string;
  org_id: string;
  opened_at: string;
  due_at: string;
  closed_at: string | null;
  // closed_undeliverable: no reviewer was ever successfully notified (no
  // SMTP credential, no WINGRC_PUBLIC_URL, or every send failed) --
  // distinct from closed_unattested, which implies a review WAS
  // attempted and at least one reviewer just didn't answer. Added after
  // a live bug (wl-util-1, 2026-09-13) that asserted named reviewers
  // failed to respond to a request nobody ever sent them.
  status: "open" | "completed" | "closed_unattested" | "closed_undeliverable";
  cadence_months: number;
  opened_by: string;
}

export interface ReviewCycleItem {
  id: string;
  subject_type: "user" | "device";
  natural_key: string;
  scope_category: string | null;
  attributes: Record<string, unknown>;
}

export interface ReviewCycleReviewer {
  id: string;
  // null if the reviewer's user account was later anonymized/hard-
  // deleted -- reviewer_name/reviewer_email stay populated regardless
  // (denormalized at request time). Used client-side only to render
  // "is this me" (the Attest button); never the identity of record for
  // the attestation itself.
  user_id: string | null;
  reviewer_name: string;
  reviewer_email: string;
  reviewer_side: "msp" | "client";
  // not_notified: the cycle closed (or is still open) without this
  // reviewer ever being successfully reached -- distinct from
  // no_response, which means they WERE notified and simply didn't
  // answer. See notified_at/notification_error below.
  status: "requested" | "viewed" | "attested" | "no_response" | "not_notified";
  requested_at: string;
  viewed_at: string | null;
  attested_at: string | null;
  comment: string | null;
  // null until the first successful notification, and never cleared by
  // a later failure. notification_error is the most recent attempt's
  // admin-facing reason when it failed, cleared to null on success.
  notified_at: string | null;
  notification_error: string | null;
}

export interface ReviewCycleFlag {
  id: string;
  cycle_item_id: string;
  flagged_by_name: string;
  reason: string;
  created_at: string;
  resolved_at: string | null;
  resolved_note: string | null;
}

// The record a closed cycle wrote, and where it is attached as evidence,
// read from the live links. Only a completed cycle's is attached
// (review_cycles.close_cycle); null while the cycle is open.
export interface ReviewCycleRecord {
  evidence_id: string;
  title: string;
  download_url: string | null;
  attached_to: { assessment_name: string; objective_key: string }[];
}

export interface ReviewCycleDetail extends ReviewCycle {
  items: ReviewCycleItem[];
  reviewers: ReviewCycleReviewer[];
  flags: ReviewCycleFlag[];
  record: ReviewCycleRecord | null;
}

export interface Contributor {
  product_id: string;
  product_key: string;
  product_name: string;
  classification: string;
}

export interface ControlStateRow {
  id: string;
  objective_id: string;
  control_id: string;
  control_db_id: string;
  family: string;
  control_title: string;
  objective_key: string;
  objective_text: string;
  status: string;
  responsibility: string;
  responsibility_set_by?: string | null;
  responsibility_set_at?: string | null;
  contributors: Contributor[];
  statement_status: string | null;
  evidence_count: number;
  raci_letters: string[];
  sprs_weight: number;
  is_level_1: boolean;
}

export interface ProductRow {
  id: string;
  key: string;
  name: string;
  provider: string;
  category: string;
  role: string;
  is_active: boolean;
  activated_at: string | null;
  provider_satisfies_count: number;
  shared_count: number;
  customer_owns_count: number;
  // Baseline versioning (roadmap item P). pinned_version_number is null
  // until first activation. is_on_latest_version is false only when
  // pinned and a newer version has since been imported -- the cue to
  // offer "move to the newer version".
  pinned_version_number: number | null;
  current_version_number: number | null;
  is_on_latest_version: boolean;
}

export interface EvidenceTaskStateRef {
  control_state_id: string;
  objective_id: string;
  control_id: string;
  objective_key: string;
}

export interface EvidenceTaskRow {
  id: string;
  title: string;
  artifact_type: string;
  status: string;
  is_archived: boolean;
  archived_at: string | null;
  collection_session: string | null;
  baseline_spec_id: string | null;
  source_product_key: string | null;
  source_product_name: string | null;
  cadence: string | null;
  linked_states: EvidenceTaskStateRef[];
}

export interface StatementRow {
  id: string | null;
  objective_id: string;
  control_state_id: string | null;
  objective_key: string;
  objective_text: string;
  // Two separately-sourced fields, never blended -- mirrors backend
  // StatementOut/AssessmentObjective field-for-field. official_guidance is
  // government-sourced (CMMC Assessment Guide); practitioner_notes is
  // AI-drafted and advisory. Migration 0032 replaced the old draft/review
  // status with provenance: the AI-authorship caveat is permanent and
  // renders regardless of edit state; practitioner_notes_edited_at/_by say
  // whether (and by whom) an msp_admin has since edited it in place.
  official_guidance: string | null;
  official_guidance_source: string | null;
  practitioner_notes: string | null;
  practitioner_notes_generated_at: string | null;
  practitioner_notes_model: string | null;
  practitioner_notes_edited_at: string | null;
  practitioner_notes_edited_by: ResolvedIdentity | null;
  body: string;
  status: string | null;
  control_discussion: string | null;
  // G.7 Part 2: drives RaciSection's MSP-vs-customer suggestion inline in
  // the drawer -- see StatementOut's own comment on the backend side.
  responsibility: string | null;
  /** Who set responsibility by hand (migration 0075); null for a default or a tool's value. */
  responsibility_set_by: string | null;
  responsibility_set_at: string | null;
}

export interface EvidenceRow {
  id: string;
  title: string;
  artifact_type: string;
  kind: string;
  reference_location: string | null;
  note: string | null;
  mime_type: string | null;
  file_size_bytes: number | null;
  collected_at: string;
  download_url: string | null;
}

/**
 * A link that no longer counts on an objective (evidence_links.py), in
 * fields; EvidenceSection writes the sentence. "Replaced by" exists only
 * when a person named the replacement at deactivation.
 */
export interface ArchivedEvidence {
  link_id: string;
  evidence_id: string;
  source: "evidence" | "list" | "document";
  kind: string;
  title: string;
  artifact_type: string;
  version_number: number | null;
  download_url: string | null;
  archive_cause: "deactivation" | "detached" | "attestation_detach";
  archived_at: string | null;
  detached_by: string | null;
  detached_at: string | null;
  product_name: string | null;
  deactivated_by: string | null;
  replaced_by_name: string | null;
  replaced_by_covers: boolean | null;
}

export interface ArchivedEvidenceSection {
  items: ArchivedEvidence[];
  // Counted by the server: live links of every kind on this objective,
  // and the products contributing to it now.
  live_evidence: number;
  covered_by: string[];
}

export interface OrgProfile {
  id: string;
  name: string;
  created_at: string;
  updated_at: string | null;
  cage_code: string | null;
  uei: string | null;
  year_established: number | null;
  industry: string | null;
  address_line1: string | null;
  address_line2: string | null;
  city: string | null;
  state_or_province: string | null;
  postal_code: string | null;
  country: string | null;
  phone_primary: string | null;
  phone_secondary: string | null;
  website: string | null;
  logo_storage_key: string | null;
  logo_url: string | null;
  // AC.L2-3.1.1[a]/[c]: how often this org's periodic user/device review
  // runs (Scope -> Periodic Review). Per-org, not deployment-wide --
  // different clients, different contracts.
  review_cadence_months: number;
}

export interface StorageLocation {
  type: string;
  description: string;
}

export interface ExternalConnection {
  name: string;
  direction: string;
  purpose: string;
}

export interface SystemDescriptionData {
  id: string;
  org_id: string;
  system_name: string;
  system_type: string;
  operational_status: string;
  system_description: string | null;
  cui_categories: string[];
  cui_storage_locations: StorageLocation[];
  authorization_boundary_description: string | null;
  external_connections: ExternalConnection[];
  cui_flow_description: string | null;
  // Diagram slots (migration 0029) — mirrors backend/app/routers/orgs.py's
  // SystemDescriptionOut field-for-field.
  network_diagram_evidence_id: string | null;
  network_diagram_url: string | null;
  data_flow_diagram_evidence_id: string | null;
  data_flow_diagram_url: string | null;
  created_at: string;
  updated_at: string;
}

export interface DiagramUpload {
  evidence_id: string;
  url: string | null;
  mime_type: string;
}

export interface ContactDocRole {
  role: string;
  notes: string | null;
}

export interface Contact {
  id: string;
  org_id: string;
  name: string;
  email: string;
  affiliation: string;
  phone: string | null;
  role_title: string | null;
  contract_ref: string | null;
  notes: string | null;
  source: string;
  source_ref: string | null;
  documentation_roles: ContactDocRole[];
  created_at: string;
}

export interface RaciAssignmentRow {
  id: string;
  control_state_id: string;
  contact_id: string;
  contact_name: string;
  // G.7 Part 3: shown alongside the name in RolesPanel/RaciSection so the
  // MSP-vs-customer split is visible without opening the picker.
  contact_affiliation: string;
  raci_letter: string;
  created_at: string;
}

export interface OnboardingStatus {
  profile: { complete: boolean; missing_fields: string[] };
  system_description: { complete: boolean };
  personnel: { complete: boolean; contact_count: number; roles_covered: string[] };
}

// GET /orgs/{org_id}/assessments/{assessment_id}/dashboard (G.3) — mirrors
// backend/app/routers/dashboard.py's DashboardOut and its nested models
// field-for-field.
export interface FamilyHeatmapEntry {
  family: string;
  controls_met: number;
  controls_total: number;
}

export interface SprsTrajectoryPoint {
  computed_at: string;
  score: number;
}

export interface SprsWidgetData {
  current_score: number | null;
  trajectory: SprsTrajectoryPoint[];
}

export interface StatementProgress {
  draft: number;
  reviewed: number;
  approved: number;
  not_started: number;
}

export interface EvidenceExpiringItem {
  task_id: string;
  title: string;
  expires_at: string;
}

export interface ReviewQueueItem {
  control_state_id: string;
  control_id: string;
  family: string;
  objective_key: string;
}

export interface BlockedObjectiveItem {
  control_state_id: string;
  control_id: string;
  family: string;
  objective_key: string;
}

export interface RaciBucket {
  contact_id: string | null;
  contact_name: string | null;
  open_task_count: number;
}

export interface PoamSummary {
  open: number;
  on_track: number;
  delayed: number;
  completed: number;
  cancelled: number;
}

export interface RaciLoadByContact {
  contact_id: string;
  contact_name: string;
  count: number;
}

// G.7 Part 4: R (Responsible) assignments only -- see RaciLoadWidget's own
// docstring in routers/dashboard.py for why not a raw letter count.
export interface RaciLoadWidgetData {
  msp_count: number;
  customer_count: number;
  other_count: number;
  by_contact: RaciLoadByContact[];
}

/**
 * Documents whose review needs a person (N.3).
 *
 * Org-scoped, unlike every other widget on this dashboard -- documents
 * outlive any one assessment. It is here because an overdue policy review
 * is a finding, and the engineer running the assessment is who needs to
 * see it.
 *
 * `items` is a capped preview; the counts are complete. The full list is
 * the document library filtered by review_status=needs_attention.
 */
export interface DocumentReviewWidgetItem {
  document_id: string;
  doc_id: string;
  title: string;
  status: DocumentReviewStatus;
  last_approved_at: string | null;
  next_due_at: string | null;
  days_until_due: number | null;
}

export interface DocumentReviewWidgetData {
  overdue_count: number;
  due_soon_count: number;
  never_approved_count: number;
  items: DocumentReviewWidgetItem[];
}

export interface DashboardData {
  family_heatmap: FamilyHeatmapEntry[];
  sprs: SprsWidgetData;
  statement_progress: StatementProgress;
  evidence_expiring: EvidenceExpiringItem[];
  needs_review: ReviewQueueItem[];
  needs_review_count: number;
  blocked_objectives: BlockedObjectiveItem[];
  blocked_objectives_count: number;
  raci_open_tasks: RaciBucket[];
  poam_summary: PoamSummary;
  raci_load: RaciLoadWidgetData;
  document_reviews: DocumentReviewWidgetData;
  // Q.0: listed in the environment view beside document reviews; the
  // count is the server's COUNT(*), not the length of the capped list.
  open_evidence_tasks: OpenEvidenceTaskItem[];
  open_evidence_tasks_count: number;
}

export interface OpenEvidenceTaskItem {
  task_id: string;
  title: string;
  artifact_type: string;
  collection_session: string | null;
  due_date: string | null;
}

// GET /orgs/{org_id}/environment (Q.0). Org-scoped: see
// backend/app/routers/environment.py for why it is not part of
// DashboardData.
export interface ScopeListRow {
  id: string;
  entity_type: string;
  natural_key: string;
  display_name: string;
  sub_label: string | null;
  scope_category: string | null;
  source: string;
}

export interface ScopeListWidgetData {
  entity_type: string | null;
  status: string;
  in_boundary: boolean | null;
  // COUNT(*) under the same filter as `rows`. Show this, never rows.length.
  total: number;
  cap: number;
  rows: ScopeListRow[];
}

export interface EnvironmentOrgInfo {
  name: string;
  cage_code: string | null;
  uei: string | null;
  address_line1: string | null;
  address_line2: string | null;
  city: string | null;
  state_or_province: string | null;
  postal_code: string | null;
  country: string | null;
  phone_primary: string | null;
  website: string | null;
  missing_ssp_fields: string[];
}

export interface EnvironmentAssessmentRef {
  id: string;
  name: string;
  assessment_type: string;
  status: string;
  framework_name: string;
  framework_version: string;
}

export interface EnvironmentData {
  org: EnvironmentOrgInfo;
  assessments: EnvironmentAssessmentRef[];
  devices_in_boundary: ScopeListWidgetData;
  people_in_boundary: ScopeListWidgetData;
  pending_approval: ScopeListWidgetData;
  devices_out_of_boundary: number;
  people_out_of_boundary: number;
  document_reviews: DocumentReviewWidgetData;
}

export interface AuthUser {
  id: string;
  org_id: string;
  email: string;
  display_name: string;
  role: string;
  login_method: string;
  mfa_enrolled: boolean;
}

export interface MfaEnrollData {
  provisioning_uri: string;
  secret: string;
  // Server-rendered inline SVG data: URI (ADR 0008) — never a third-party
  // request; render directly as an <img src>.
  qr_data_uri: string;
}

// Step-up proof for a self-service account action (I.9) — current password
// or a current TOTP code, never both required. Mirrors the backend's
// StepUpIn (routers/auth.py).
export interface StepUpIn {
  current_password?: string;
  totp_code?: string;
}

export interface SessionRow {
  id: string;
  created_at: string;
  last_activity_at: string;
  expires_at: string;
  is_current: boolean;
}

export interface ApiTokenRow {
  id: string;
  name: string;
  role: string;
  created_at: string;
  expires_at: string | null;
  last_used_at: string | null;
}

export interface CreatedApiToken {
  id: string;
  name: string;
  role: string;
  expires_at: string | null;
  token: string;
}

// Resolved at read time from the current `user` table — never written into
// audit_log itself, which stores only the raw GUID (actor / entity_id).
// status:
//   "active"     — display_name/email are current
//   "anonymized" — user row survives (ADR 0006 anonymize) but PII is
//                  scrubbed; display_name/email are null, never the
//                  placeholder values
//   "deleted"    — no user row at all (ADR 0006 hard-delete); the
//                  expected, documented outcome, not a data bug
export interface ResolvedIdentity {
  id: string;
  status: "active" | "anonymized" | "deleted";
  display_name: string | null;
  email: string | null;
}

// Response shape for PATCH/POST .../objectives/{id}/practitioner-notes
// (and its /revert sibling) -- mirrors backend routers/objectives.py's
// PractitionerNotesOut.
export interface PractitionerNotesUpdate {
  objective_id: string;
  practitioner_notes: string | null;
  practitioner_notes_generated_at: string | null;
  practitioner_notes_model: string | null;
  practitioner_notes_edited_at: string | null;
  practitioner_notes_edited_by: ResolvedIdentity | null;
}

export interface AuditLogRow {
  id: string;
  created_at: string;
  actor: string;
  actor_type: string;
  // null when `actor` isn't a resolvable GUID (e.g. the literal "system").
  actor_user: ResolvedIdentity | null;
  action: string;
  entity_type: string;
  entity_id: string;
  // null unless entity_type === "user".
  entity_user: ResolvedIdentity | null;
  before_value: Record<string, unknown> | null;
  after_value: Record<string, unknown> | null;
  context: Record<string, unknown> | null;
  // NULL means "predates IP capture, or logged outside an HTTP request" —
  // never "hidden by a filter". See AuditLogPanel's own note to the admin.
  ip_address: string | null;
}

export interface AuditLogPage {
  items: AuditLogRow[];
  total: number;
  offset: number;
  limit: number;
}

export interface UserRow {
  id: string;
  org_id: string;
  contact_id: string | null;
  email: string;
  display_name: string;
  role: string;
  login_method: string;
  is_active: boolean;
  mfa_enrolled: boolean;
  requires_admin_reset: boolean;
  // I.5: locked_until alone can't tell an admin apart a 1st/2nd lockout
  // (requires_admin_reset stays false) from a never-locked account.
  // lockout_count is what makes requires_admin_reset legible.
  locked_until: string | null;
  lockout_count: number;
  last_login_at: string | null;
  created_at: string;
  // ADR 0006: permanent, irreversible anonymization marker — distinct from
  // is_active. Once set, the row can never be reactivated.
  deleted_at: string | null;
  // Offboarded by an administrator; sign-in is refused until a PATCH
  // is_active=true clears it. Null on an invitee or an MFA reset.
  deactivated_at: string | null;
}

export interface InvitedUser {
  id: string;
  email: string;
  display_name: string;
  role: string;
  login_method: string;
  is_active: boolean;
  invite_token: string;
  invite_expires_at: string;
  // Whether email_service.py actually sent this. invite_token is always
  // present regardless -- manual delivery must keep working when email
  // isn't configured or the send fails (see routers/users.py's own
  // comment). email_error is set only when email_sent is false.
  email_sent: boolean;
  email_error: string | null;
}

export interface PasswordResetIssued {
  reset_token: string;
  expires_at: string;
  email_sent: boolean;
  email_error: string | null;
}

// ── Scope / Assets (G.5) — mirrors backend/app/routers/scope.py's schemas ──
export interface ScopeEntity {
  id: string;
  entity_type: string;
  natural_key: string;
  scope_category: string | null;
  status: string;
  in_boundary: boolean;
  source: string;
  source_ref: string | null;
  attributes: Record<string, unknown>;
}

export interface AssetApprovalChecklistItem {
  product_key: string;
  product_name: string;
  confirmed: boolean;
}

export interface AssetApproval {
  id: string;
  decision: "approved" | "rejected";
  // The reviewer's name as stored at decision time -- render this
  // verbatim, never re-derive it from a live user lookup (see
  // AssetApproval's own backend docstring).
  decided_by_name: string;
  decided_at: string;
  rejection_reason: string | null;
  checklist: AssetApprovalChecklistItem[];
}

export interface ScopeChangeIncoming {
  scope_category: string | null;
  status: string;
  in_boundary: boolean;
  source: string;
  source_ref: string | null;
  attributes: Record<string, unknown>;
}

export interface ScopeChange {
  change_type: "new" | "changed" | "missing" | "unchanged";
  entity_type: string;
  natural_key: string;
  field_diffs: Record<string, [unknown, unknown]>;
  incoming: ScopeChangeIncoming | null;
  warnings: string[];
}

export interface DryRunResult {
  summary: Record<string, number>;
  changes: ScopeChange[];
  // Pull-level warnings not tied to any one change row -- e.g. a source
  // record with no usable natural key, so it never became a row at all.
  // Always empty for the workbook import path today.
  warnings: string[];
  // Always empty for the workbook import path. See
  // backend/app/routers/scope.py's LiongardPullStatus docstring -- an
  // empty `changes` list alone can't tell "nothing found," "everything
  // already matches," and "found records but none are confirmed
  // (Inventory state) yet" apart; this can.
  pull_status: LiongardPullStatus[];
  // Set only by the Liongard dry-run endpoint, and only when it found at
  // least one NEW entity -- the LiongardSyncResult it just persisted for
  // Asset Approvals (2026-09-22 fix). Always null for the workbook path.
  sync_result_id: string | null;
}

export interface LiongardPullStatus {
  entity_label: string;
  total_found: number;
  inventory_count: number;
  message: string;
}

// ── Liongard connector (D.2) — mirrors backend/app/routers/scope.py's
// Liongard section field-for-field. Org-scoped, unlike IntegrationConnector
// above (see models.py's OrgLiongardEnvironment docstring for why: the
// credential is deployment-wide, but which Environment maps to which
// WinGRC org is per-tenant data).
export interface LiongardEnvironmentOption {
  id: number;
  name: string;
}

export interface LiongardEnvironmentMapping {
  liongard_environment_id: number;
  liongard_environment_name: string | null;
  updated_at: string | null;
  // Count of this org's scope_entity rows with source="liongard" -- shown
  // as part of the unmap confirmation. See backend/app/routers/scope.py's
  // LiongardEnvironmentMappingOut docstring.
  liongard_sourced_scope_count: number;
}

export interface LiongardUnmapResult {
  liongard_environment_id: number;
  liongard_environment_name: string | null;
  orphaned_scope_entity_count: number;
}

// ── Liongard identities -> contacts import — selection-based (never a bulk
// per-identity create); see backend/app/routers/contacts.py's own module
// docstring for the full design.
export interface LiongardIdentityCandidate {
  liongard_id: string | null;
  email: string | null;
  name: string;
  phone: string | null;
  enabled: boolean;
  has_email: boolean;
  existing_contact: Contact | null;
}

export interface LiongardIdentityListResult {
  source_ref: string;
  candidates: LiongardIdentityCandidate[];
  warnings: string[];
}

export interface LiongardContactSelection {
  email: string;
  name: string;
  phone?: string | null;
  role_title?: string | null;
  affiliation?: string | null;
  contact_id?: string | null;
  refresh_fields?: string[];
}

export interface LiongardImportResultItem {
  email: string;
  outcome: "created" | "refreshed" | "unchanged" | "skipped";
  contact_id: string | null;
  detail: string | null;
}

export interface LiongardImportResult {
  results: LiongardImportResultItem[];
}

// ── Tools library (G.9) — mirrors backend/app/routers/admin_products.py's
// schemas field-for-field. Deployment-wide, not org-scoped: editing this
// data changes compliance conclusions for every org that has activated
// the product, not just one tenant's view of it.
export interface ProductLibraryItem {
  id: string;
  key: string;
  name: string;
  provider: string;
  category: string;
  asset_type: string;
  framework_name: string;
  is_published: boolean;
  control_count: number;
  objective_count: number;
  // Baseline versioning (roadmap item P): the version these counts are
  // computed from. null only for a product with no version yet (should
  // not occur once the library has been seeded/imported at least once).
  current_version_number: number | null;
}

export interface BaselineEvidenceSpecItem {
  id: string;
  artifact_description: string;
  evidence_type: string;
  kb_reference: string | null;
}

export interface BaselineControlItem {
  control_id: string;
  family: string;
  title: string;
  objectives: string[];
  classification: string;
  // "platform_only" is excluded from the magic loop -- vendor
  // self-attestation on its own infrastructure, not customer-system
  // coverage. Render this value distinctly; see engine.py's own comment.
  coverage_basis: string;
  provider_contribution: string | null;
  customer_action: string | null;
  note: string | null;
  scope_note: string | null;
  evidence_specs: BaselineEvidenceSpecItem[];
}

export interface ProductDocumentItem {
  id: string;
  title: string;
  kind: string;
  source_docs_ref: string | null;
  mime_type: string | null;
  file_size_bytes: number | null;
  uploaded_at: string;
}

export interface ProductDetail {
  id: string;
  key: string;
  name: string;
  provider: string;
  category: string;
  asset_type: string;
  role: string;
  assumed_config: string[];
  is_published: boolean;
  // The YAML's source_docs: strings, verbatim -- what the mapping was
  // authored from. A ProductDocumentItem upload references one of these
  // (source_docs_ref); it never replaces the string itself.
  source_docs: string[];
  // Permanent AI-generation provenance -- non-null forever once an
  // ingestion sets them, never cleared by a later hand-edited re-import.
  // null means hand-authored.
  ai_generated_at: string | null;
  ai_generated_model: string | null;
  current_version_number: number | null;
  baseline_controls: BaselineControlItem[];
  documents: ProductDocumentItem[];
}

export interface ProductFootprintRow {
  org_id: string;
  org_name: string;
  status: string;
  // Baseline versioning (roadmap item P): which version this org's
  // activation is pinned to -- null for a candidate row never activated.
  version_number: number | null;
}

export interface ProductVersionItem {
  id: string;
  version_number: number;
  created_at: string;
  is_current: boolean;
}

export interface BaselineControlChange {
  control_id: string;
  change_type: string;
  // Nullable: build_preview() now renders a row for every structurally-
  // parseable entry, not just once the whole file is clean -- an unset/
  // invalid value is exactly what a row exists to surface.
  classification: string | null;
  coverage_basis: string | null;
  field_diffs: Record<string, [unknown, unknown]>;
}

// One problem tagged with the row/field it belongs to (row_index/field
// are null for a product-level problem, e.g. a missing product.name).
export interface RowProblem {
  row_index: number | null;
  field: string | null;
  message: string;
  // What is wrong, as a code lib/baselineReview.ts writes a sentence for,
  // and the value it is about (baseline_import.PROBLEM_KINDS).
  kind?: string | null;
  value?: string | null;
}

// Advisory only -- never affects `problems`/whether Apply is enabled, and
// never implies the classification was changed. A row's own supporting
// text (note/provider_contribution/customer_action/scope_note) reading as
// a vendor denial on a row that credits the vendor ("own_text"), as giving
// the customer the duty on a provider_satisfies row ("own_text_duty"), or a
// web page's proposal the research merge did not add ("research_conflict").
export interface DisclaimFlag {
  row_index: number;
  message: string;
  kind?: string;
}

export interface BaselineImportPreview {
  problems: string[];
  product_key: string;
  product_is_new: boolean;
  product_name: string;
  control_changes: BaselineControlChange[];
  // Live (active/candidate) OrgProduct rows for this product key -- the
  // "how many tenants are affected" warning §4 requires before apply.
  affected_org_count: number;
  affected_org_names: string[];
  row_problems: RowProblem[];
  disclaim_flags: DisclaimFlag[];
  // Each named control's own objective keys ("3 of 4 objectives").
  control_objectives?: Record<string, string[]>;
  // Baseline versioning (roadmap item P). has_changes false means Apply
  // is a true no-op: the existing version is reused, nothing is written,
  // is_published is left exactly as it is.
  current_version_number: number | null;
  next_version_number: number;
  has_changes: boolean;
}

export interface BaselineEvidenceDraft {
  artifact: string;
  type: string;
  kb: string | null;
}

// One editable control row for the per-control review table
// (ToolImportWizard.tsx, documents mode) -- mirrors backend's
// ControlEntryDraft/ControlEntryOut field-for-field.
export interface BaselineControlDraft {
  row_index: number;
  control: string[];
  classification: string | null;
  coverage_basis: string | null;
  objectives: string[];
  provider_contribution: string | null;
  customer_action: string | null;
  evidence: BaselineEvidenceDraft[];
  note: string | null;
  scope_note: string | null;
  // null = from the uploaded CRM/baseline document(s); a URL = proposed by
  // AI research over that fetched page.
  source: string | null;
}

export interface ProductMetaDraft {
  key: string;
  name: string;
  provider: string;
  category: string;
  asset_type: string;
  framework: string;
  role: string;
  assumed_config: string[];
  source_docs: string[];
  ai_generated_at: string | null;
  ai_generated_model: string | null;
}

export interface BaselineImportResult {
  product_id: string;
  product_key: string;
  baseline_controls: number;
  evidence_specs: number;
  // Baseline versioning (roadmap item P).
  version_number: number | null;
  version_created: boolean;
  removed_controls: string[];
}

export interface ProductPublishState {
  id: string;
  is_published: boolean;
}

// §5 -- cost/latency impact of adding AI research, surfaced alongside the
// resulting mapping. Absent (undefined) on a plain, non-research ingestion.
export interface ResearchCost {
  pages_included: number;
  total_web_characters: number;
  estimated_added_tokens: number;
  ai_calls_added: number;
  elapsed_seconds: number;
  controls_added_from_web: number;
  conflicts_flagged: number;
}

export interface DocumentIngestResult {
  // The latest server-serialized YAML for whatever was just validated --
  // never hand-edited; Apply submits this as-is via the existing
  // YAML-file endpoint. Editing happens on `product`/`controls` instead.
  yaml: string;
  preview: BaselineImportPreview;
  product: ProductMetaDraft;
  controls: BaselineControlDraft[];
  research?: ResearchCost | null;
}

// A baseline generate the worker runs (backend/app/generate_jobs.py). The
// screen polls it; `result` is present once it has succeeded.
export type GenerateJobStatus =
  | "queued"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "applied"
  | "discarded"
  | "replaced"
  | "expired";

export interface GenerateJobAttempt {
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  failed_step: string | null;
}

export interface GenerateJob {
  id: string;
  kind: "documents" | "documents_with_research";
  product_key: string;
  product_id: string | null;
  status: GenerateJobStatus;
  step_label: string | null;
  steps_done: number;
  steps_total: number;
  error: string | null;
  failed_step: string | null;
  attempts: GenerateJobAttempt[];
  input_names: string[];
  inputs_kept: boolean;
  retryable: boolean;
  started_by_name: string | null;
  created_at: string;
  queued_at: string;
  started_at: string | null;
  finished_at: string | null;
  closed_at: string | null;
  cancel_requested: boolean;
  expires_at: string | null;
  result: DocumentIngestResult | null;
}

export interface UrlSuggestion {
  url: string;
  rationale: string;
}

export interface FetchUrlResult {
  url: string;
  final_url: string;
  ok: boolean;
  title: string | null;
  characters: number | null;
  document_id: string | null;
  error: string | null;
}

export interface FetchUrlsResult {
  results: FetchUrlResult[];
  pages_fetched: number;
  total_characters: number;
  estimated_added_tokens: number;
}

// Mirrors backend/app/connectors/__init__.py's ConfigFieldOption. Field
// name -> value to pre-fill when this option is picked, but ONLY if that
// field is currently blank -- a suggestion, never an overwrite (see
// IntegrationsPanel.tsx's own handling).
export interface ConfigFieldOption {
  value: string;
  label: string;
  suggests: Record<string, string>;
}

// Mirrors backend/app/connectors/__init__.py's ConfigField -- a config
// field carries enough for the form to render itself (2026-09-14, after
// a live SMTP2GO misconfiguration where `encryption_mode: tls` read as
// "yes, encrypt this" but was wrong for the port in use: the field was a
// bare text input, so nothing in the form explained the three modes even
// though help_text did, in a paragraph nobody was looking at when they
// typed the value in).
export interface ConfigField {
  name: string;
  label: string;
  type: "text" | "number" | "select" | "boolean";
  help_text: string | null;
  required: boolean;
  options: ConfigFieldOption[];
}

// ── Integrations (D.1) — mirrors backend/app/routers/integrations.py's
// IntegrationOut field-for-field. Deployment-wide, not org-scoped -- see
// that router's own module docstring for why (Liongard's API key is scoped
// to the whole MSP instance, not per client).
export interface IntegrationConnector {
  connector_key: string;
  name: string;
  configured: boolean;
  config: Record<string, string>;
  // Last 4 characters of the credential secret only -- never returned in
  // full. null until a credential has been set.
  credential_hint: string | null;
  last_tested_at: string | null;
  last_test_ok: boolean | null;
  last_test_error: string | null;
  help_text: string;
  config_fields: ConfigField[];
  credential_fields: string[];
  // "data_source" (feeds compliance scope, e.g. Liongard) or
  // "notification" (outbound comms, e.g. SMTP) -- which Administration
  // section (Integrations vs. Email) this connector's card renders under.
  kind: string;
  // credential_fields entries that may be submitted blank (e.g. SMTP's
  // username/password for an unauthenticated relay) -- skip the
  // "required" marker on these in the credential form. Config fields
  // carry their own `required` on ConfigField instead.
  optional_fields: string[];
  // null: this connector's test takes no extra input (Liongard) -- show
  // only "Test connection". A label: show one optional text field with
  // this label before running the test (e.g. SMTP's "Send a test
  // message to (optional)"), never prefilled or remembered between runs.
  test_input_label: string | null;
}

// ── Deployment-wide user directory (ADR 0009 M.7/M.8, G.11) — mirrors
// backend/app/routers/admin_users.py's schemas field-for-field.
// Deliberately no bare "role" field: as of M.4, User.role no longer
// governs access anywhere in the normal request path (it's a logged
// fallback for a membership row that should always exist) -- showing it
// next to real per-org membership roles would suggest it means something
// it doesn't. See that router's own docstring.
export interface MembershipEntry {
  org_id: string;
  org_name: string;
  role: string;
}

export interface UserDirectoryEntry {
  id: string;
  email: string;
  display_name: string;
  home_org_id: string;
  home_org_name: string;
  deleted_at: string | null;
  // What lib/userStatus.ts reads, so the directory says whether the access
  // it lists can be used.
  is_active: boolean;
  deactivated_at: string | null;
  login_method: string;
  memberships: MembershipEntry[];
}

// GET /orgs/{org_id}/users/{user_id}/access: what deactivating or
// reactivating the account reaches. Deactivation is on the user, so it
// ends access to every org listed, not only the one whose tab it is
// taken from. reactivates_to is computed by the rule PATCH applies.
export interface UserAccess {
  memberships: MembershipEntry[];
  reactivates_to: "active" | "awaiting_enrolment";
}

// null when no org has been designated yet (a fresh deployment that
// hasn't run `manage.py bootstrap-admin`) -- the Users screen must
// degrade to a clear prompt in that state, not error.
export interface MspOrg {
  org_id: string;
  org_name: string;
}

// Mirrors backend/app/routers/scheduled_jobs.py's ScheduledJobOut. Read
// only in this slice -- no run-now/enable-disable fields exist because
// no such actions exist yet.
export interface ScheduledJobLastRun {
  started_at: string;
  finished_at: string | null;
  status: "running" | "succeeded" | "failed";
  error: string | null;
  result: Record<string, unknown> | null;
  worker_id: string;
}

export interface ScheduledJob {
  job_name: string;
  interval_seconds: number;
  // null means "never run -- due now," not "no schedule."
  last_run: ScheduledJobLastRun | null;
  next_due_at: string | null;
}

// Mirrors backend/app/routers/scheduled_jobs.py's TlsExpiryOut: what the
// last tls_expiry_check read from nginx, judged when asked (tls_expiry.py).
export interface TlsCert {
  name: string;
  not_after: string | null;
  days_left: number | null;
  verdict: "ok" | "expiring" | "expired" | "unreadable";
  error: string | null;
}

export interface TlsExpiry {
  configured: boolean;
  attention: boolean;
  checked_at: string | null;
  stale: boolean;
  window_days: number;
  certs: TlsCert[];
}

// Mirrors backend/app/routers/scheduled_jobs.py's SnapshotStatusOut: the
// newest local snapshot's age, read when asked (snapshots.py, item S).
export interface SnapshotStatus {
  status: "ok" | "stale" | "none" | "invalid" | "unreadable" | "not configured";
  attention: boolean;
  max_age_hours: number;
  newest: string | null;
  age_hours: number | null;
  count: number | null;
  detail: string | null;
}

// backend/app/deployment_checks.py: what is wrong with the deployment and
// fixable. `detail` is /health's sentence; the banner writes its own from
// the fields.
export interface DeploymentWarning {
  key: "storage_unreachable" | "storage_account" | "database_role";
  detail: string;
  administers?: boolean | null;
  beyond_the_app?: string[] | null;
  missing?: string[] | null;
  role?: string | null;
  superuser?: boolean | null;
  bypassrls?: boolean | null;
  owner_of_rls_tables?: number | null;
}

export interface DeploymentWarnings {
  warnings: DeploymentWarning[];
}

export interface MembershipGrantResult {
  user_id: string;
  org_id: string;
  role: string;
  // False when the membership already existed -- the grant call is
  // idempotent, this isn't a failure.
  granted: boolean;
}

// ── D.3 second half: daily Liongard sync + asset/user onboarding
// approval — mirrors backend/app/routers/liongard_sync.py's schemas
// field-for-field.
export interface LiongardSyncResultRow {
  id: string;
  org_id: string;
  liongard_environment_id: number;
  liongard_environment_name: string | null;
  pulled_at: string;
  status: string;
  summary: Record<string, number>;
  warnings: string[];
  created_at: string;
}

export interface LiongardSyncResultChangeRow {
  id: string;
  change_type: string;
  entity_type: string;
  natural_key: string;
  field_diffs: Record<string, [unknown, unknown]>;
  // The full frozen CanonicalEntity this change would write -- null only
  // for change_type="missing". Already carries status="pending_approval"
  // for a brand-new entity.
  incoming: {
    entity_type: string;
    natural_key: string;
    attributes: Record<string, unknown>;
    scope_category: string | null;
    status: string;
    in_boundary: boolean;
    source: string;
    source_ref: string | null;
  } | null;
  warnings: string[];
  // Only meaningful for change_type="new" -- null for "changed"/"missing".
  resolution: string | null;
  resolved_at: string | null;
  resolved_by: string | null;
}

export interface ChecklistProduct {
  product_key: string;
  product_name: string;
}

export interface LiongardSyncResultDetail extends LiongardSyncResultRow {
  changes: LiongardSyncResultChangeRow[];
  checklist_products: ChecklistProduct[];
}

export interface AssetApprovalResult {
  id: string;
  scope_entity_id: string;
  decision: string;
  decided_by_name: string;
  decided_at: string;
  rejection_reason: string | null;
}


// ---------------------------------------------------------------------------
// Document library (roadmap N.1/N.2)
// ---------------------------------------------------------------------------
//
// Not to be confused with DocumentIngestResult above -- that belongs to the
// AI vendor-CRM/baseline extractor (importers/document.py), a different
// feature entirely. The library's own backend is routers/documents.py.
//
// `body` is always GFM-subset Markdown, never HTML. The server deliberately
// does not send rendered HTML: bodies are rendered to React elements by
// lib/markdown.tsx, which is what keeps the SPA free of
// dangerouslySetInnerHTML. See that module and backend/app/markdown_doc.py.

export type DocumentType =
  | "policy"
  | "procedure"
  | "plan"
  | "baseline"
  | "list"
  | "sop"
  | "form"
  | "other";

// CMMC list views (backend catalog.py / list_projection.py). A list is a
// read-only projection of the scope graph; rows are edited as entities.
export interface ListViewSummary {
  id: string;
  sheet_title: string;
  title: string;
  control_ids: string[];
  description: string;
  entity_type: string;
  // In-boundary entities only; out-of-boundary ones are counted separately.
  row_count: number;
  excluded_out_of_boundary: number;
}

export interface ListCell {
  value: string;
  // Set for a "[PLACEHOLDER - reason]" cell: known absent, for this reason.
  placeholder_reason: string | null;
}

export interface ListViewData {
  id: string;
  sheet_title: string;
  title: string;
  control_ids: string[];
  description: string;
  entity_type: string;
  columns: string[];
  rows: { natural_key: string; cells: ListCell[] }[];
  empty_explanation: string;
  // Out-of-boundary entities are left out of an authorized list; this says
  // how many, so the filter is never invisible to an assessor.
  excluded_out_of_boundary: number;
  excluded_note: string;
}

export type DocumentVersionStatus = "draft" | "under_review" | "approved" | "superseded";

export interface DocumentVersionRow {
  id: string;
  version_number: number;
  status: DocumentVersionStatus;
  body: string | null;
  is_template_derived: boolean;
  template_ref: string | null;
  approved_at: string | null;
  approved_by_contact_id: string | null;
  created_at: string;
}

export interface DocumentVersionDetail extends DocumentVersionRow {
  objective_ids: string[];
  // "published" -- the exact set this version was approved against,
  // recovered from its own evidence links (archived ones included).
  // "current"   -- the document's tag set as it stands now, because an
  //                unpublished version has no such record. Tags hang off
  //                the document, not the version, so this distinction is
  //                real and the UI labels it rather than hiding it.
  objective_basis: "published" | "current";
}

/**
 * Where a document stands against its review cadence (N.3).
 *
 * Derived server-side on every read, never stored -- see
 * backend/app/document_reviews.py. `never_approved` is distinct from
 * `overdue` on purpose: a document that has never been approved has not
 * lapsed, it has not yet been through the control at all, and an operator
 * does something different about each.
 */
export type DocumentReviewStatus = "never_approved" | "current" | "due_soon" | "overdue";

export interface DocumentReviewState {
  status: DocumentReviewStatus;
  last_approved_at: string | null;
  /** null when there is no approval to count from, or cadence_months <= 0. */
  next_due_at: string | null;
  /** Negative once overdue. */
  days_until_due: number | null;
}

export type DocumentApprovalType = "initial" | "reaffirmation";

/**
 * One approval decision.
 *
 * `approver_name` is the named Contact whose decision satisfies the
 * cadence -- NOT whoever was signed in when it was recorded. Those are
 * usually different people (the approver is often a customer signatory
 * with no login at all), and the UI must not imply the clicker approved
 * it. The authenticated actor is in the audit timeline, which
 * DocumentHistoryPanel already shows.
 */
export interface DocumentApprovalRow {
  id: string;
  document_version_id: string;
  version_number: number | null;
  approval_type: DocumentApprovalType;
  approved_at: string;
  approved_by_contact_id: string | null;
  approver_name: string;
  note: string | null;
}

export interface DocumentRow {
  id: string;
  doc_id: string;
  doc_type: DocumentType;
  title: string;
  cadence_months: number;
  is_template_derived: boolean;
  template_ref: string | null;
  current_version: DocumentVersionRow | null;
  review: DocumentReviewState;
  created_at: string;
  updated_at: string;
}

export interface TaggedObjective {
  objective_id: string;
  /** In full: "AC.L2-3.1.1[a]". */
  objective_key: string;
  text: string;
}

export interface DocumentDetail extends DocumentRow {
  versions: DocumentVersionRow[];
  tagged_objective_ids: string[];
  tagged_objectives: TaggedObjective[];
}

export interface DocumentTagsAdded {
  document_id: string;
  added: TaggedObjective[];
  already_tagged: TaggedObjective[];
}

/** Half-open [start, end) character range within one diff line. */
export interface DiffSpan {
  start: number;
  end: number;
}

export interface DocumentDiffRow {
  op: "equal" | "insert" | "delete" | "replace" | "skip";
  old_line_no: number | null;
  new_line_no: number | null;
  old_text: string | null;
  new_text: string | null;
  old_spans: DiffSpan[];
  new_spans: DiffSpan[];
  // Only on op === "skip": how many unchanged lines were collapsed.
  skipped: number;
}

export interface DocumentBodyDiff {
  rows: DocumentDiffRow[];
  added_lines: number;
  removed_lines: number;
  changed_lines: number;
  identical: boolean;
  // True when there is no earlier version -- the view labels this "initial
  // version" instead of "everything was added".
  is_initial: boolean;
}

export interface DocumentSetDiff {
  added: string[];
  removed: string[];
  unchanged: string[];
  changed: boolean;
}

/** An audit_log row as the document history/diff views surface it. */
export interface DocumentAuditEvent {
  id: string;
  created_at: string;
  action: string;
  actor: string;
  actor_type: string;
  actor_user: ResolvedIdentity | null;
  entity_type: string;
  entity_id: string;
  before_value: Record<string, unknown> | null;
  after_value: Record<string, unknown> | null;
}

export interface DocumentDiff {
  document_id: string;
  from_version: DocumentVersionDetail | null;
  to_version: DocumentVersionDetail;
  body: DocumentBodyDiff;
  objectives: DocumentSetDiff;
  // Set when the two sides' objective sets were resolved on different
  // bases, or when neither is published. Displayed verbatim -- the point is
  // not to present a live tag set as a record of what a version covered.
  objective_basis_note: string | null;
  events: DocumentAuditEvent[];
}

export interface DocumentHistory {
  document_id: string;
  versions: DocumentVersionRow[];
  events: DocumentAuditEvent[];
}

/** 409 payload from POST .../versions when someone else saved first. */
export interface DocumentSaveConflict {
  message: string;
  base_version_id: string;
  current_version_id: string | null;
  current_version_number: number | null;
}

// ── List library (roadmap L.1/L.2) ── a list is a definition plus its own
// versioned rows; distinct from ListView* above, which are the four lists
// drawn live from the scope graph.

export interface LibraryListSummary {
  id: string;
  list_key: string;
  title: string;
  is_template: boolean;
  source_ref: string | null;
  projection_view_id: string | null;
  control_keys: string[];
  version_number: number;
  column_count: number;
  row_count: number;
  updated_at: string;
  // Who saved the current version; null for a template import.
  saved_by: string | null;
  cause: VersionCause; // the current version's
  merged_from: string[];
  has_changelog: boolean;
  // Rows still carrying a fill-in token, [PLACEHOLDER] or [CUSTOMER_NAME] (backend list_library.is_populated).
  example_rows: number;
  // Rows with nothing entered where a person may edit (backend list_library.unentered_rows).
  unentered_rows: number;
  adopted_from: AdoptedFrom | null;
  adopted_copies: number; // a template's copies, in every org
}

// A copy of a template (L.7): which template, which version it is based on,
// and where the template stands now. Title and key as the copy took them.
export interface AdoptedFrom {
  template_list_id: string;
  template_org_id: string;
  same_org: boolean;
  template_title: string;
  template_key: string;
  based_on_version_number: number;
  head_version_number: number;
  update_available: boolean;
}

// How many orgs' copies of a template sit at which version -- never whose.
export interface TemplateDistribution {
  version_number: number;
  copies: number;
  this_org: boolean;
}

export interface AdoptItem {
  template_id: string;
  template_title: string;
  template_version_number: number;
  control_keys: string[];
  row_count: number;
  example_rows: number;
  action: "create" | "already_adopted";
  list_id: string | null;
  list_key: string;
}

export interface AdoptResult {
  source_org_id: string;
  same_org: boolean;
  applied: boolean;
  items: AdoptItem[];
}

export interface TakeTemplateResult {
  from_template_version: number;
  to_template_version: number;
  rows_from: "template" | "copy";
  changed_fields: string[];
  columns_added: string[];
  columns_removed: string[];
  dropped_cells: number;
  person_changed: string[];
  edit_ref: string | null;
  tag_add: string[];
  tag_remove: string[];
  applied: boolean;
  version_number: number | null;
}

// Why a list version exists (backend list_library.CAUSES): a person's edit,
// the importer reading a changed source, the importer itself changing, or a
// person building the list by hand (L.2.2) -- never "first_import", which
// would claim a source there was not.
export type VersionCause =
  | "edit"
  | "first_import"
  | "source_changed"
  | "importer_changed"
  | "source_reapplied"
  | "created_by_hand"
  | "adopted_from_template";

export interface LibraryListChangelog {
  path: string;
  text: string;
}

export interface LibraryListVersion {
  id: string;
  version_number: number;
  title: string;
  description: string | null;
  responsible: string | null;
  review_cadence: string | null;
  columns: string[];
  // Columns no edit may change, from the template's source (migration
  // 0073): the ODP list's identifier, gloss and DoD value. Empty otherwise.
  reference_columns: string[];
  rows: string[][];
  provenance: {
    via?: string;
    source_file?: string;
    source_sheet?: string;
    merged_from?: string[];
    changelogs?: LibraryListChangelog[];
    based_on_version?: number;
    note?: string;
    saved_by?: string;
    cause?: VersionCause;
    changed_fields?: string[];
    previous_import_version?: number;
    replaces_edit_in_version?: number;
    importer_build?: string;
    // A person's note on where a hand-built list's content came from. Not
    // lineage: an import's lineage is source_file/source_sha256.
    origin_note?: string;
    // An adopted copy (L.7): the template and the version taken.
    template_title?: string;
    template_version_number?: number;
    previous_template_version_number?: number;
    rows_from?: "template" | "copy";
    dropped_cells?: number;
  };
  created_at: string;
  saved_by: string | null;
  cause: VersionCause;
  example_rows: number;
  // Rows with nothing entered where a person may edit (backend list_library.unentered_rows).
  unentered_rows: number;
}

export interface LibraryListMerge {
  target_ref: string;
  absorbed_ref: string;
  columns: { source_column: string; target_column: string; added: boolean }[];
}

export interface LibraryListDetail {
  id: string;
  list_key: string;
  is_template: boolean;
  source_ref: string | null;
  projection_view_id: string | null;
  control_keys: string[];
  merge: LibraryListMerge | null;
  current: LibraryListVersion;
  adopted_from: AdoptedFrom | null;
  distribution: TemplateDistribution[];
  own_copy_id: string | null; // this org's copy of this template
}

export interface LibraryListSaveConflict {
  message: string;
  base_version_id: string;
  current_version_id: string;
  current_version_number: number;
  saved_by: string | null;
  saved_at: string;
}

// One tag added to or removed from a list (L.2.2). Tags are not version
// content, so these are the record of them, shown beside the versions.
export interface ListTagEvent {
  id: string;
  control_key: string;
  change: "added" | "removed";
  via: "template_import" | "api" | "template_adoption";
  saved_by: string | null;
  at_version: number | null;
  note: string | null;
  created_at: string;
}

// The List Builder's fields are the template header block's: title, row 2's
// practices, What goes here, Responsible, Review cadence, row 10's columns.
export interface LibraryListCreate {
  title: string;
  control_keys: string[];
  description: string;
  responsible: string;
  review_cadence: string;
  columns: string[];
  origin_note: string;
}

export interface ListImportReport {
  recorded_at: string | null;
  not_imported: { source_ref: string; status: string; reason: string }[];
  not_ingested: string[];
}

// ── L.4: a list version linked as evidence ─────────────────────────────────

/** A list tagged with an objective's practice, as its evidence section shows
 * it: offered or why not, and the version linked here, if one is. */
// A document on one objective (item X): tagged with it, attached to it, or both.
export interface DocumentEvidenceCandidate {
  document_id: string;
  doc_id: string;
  title: string;
  approved_version_id: string | null;
  approved_version_number: number | null;
  offered: boolean;
  not_offered: string | null;
  linked_version_id: string | null;
  linked_version_number: number | null;
  linked_superseded: boolean;
  evidence_id: string | null;
  // "Version 2, attached here, is superseded: version 3 is the approved one, …"
  superseded: string | null;
}

export interface ListEvidenceCandidate {
  list_id: string;
  list_key: string;
  title: string;
  current_version_id: string | null;
  current_version_number: number | null;
  offered: boolean;
  not_offered: string | null;
  linked_version_id: string | null;
  linked_version_number: number | null;
  evidence_id: string | null;
  // "List version 4 is available. This evidence stays on version 2 until …"
  drift: string | null;
  is_template: boolean;
}

/** One live list link, on a list's page or in an assessment. */
export interface ListEvidenceLink {
  list_id: string;
  list_key: string;
  title: string;
  current_version_number: number | null;
  linked_version_id: string;
  linked_version_number: number;
  assessment_id: string;
  assessment_name: string;
  control_state_id: string;
  control_key: string;
  objective_key: string;
  drift: string | null;
}

export interface ListEvidenceStatus {
  offered: boolean;
  not_offered: string | null;
  links: ListEvidenceLink[];
}

/** One link change, as the list's History shows it (L.10). */
export interface ListLinkEvent {
  id: string;
  change: "linked" | "moved_forward" | "unlinked";
  version_number: number;
  from_version_numbers: number[] | null;
  assessment_id: string;
  assessment_name: string;
  control_key: string;
  objective_key: string;
  saved_by: string | null;
  created_at: string;
}

/** One live evidence link a tag removal would narrow (L.10, X.1). */
export interface RestingLink {
  version_number: number;
  /** In full: "PE.L2-3.10.6[b]". */
  objective_key: string;
  assessment_name: string;
}

/** What removing a tag would do, computed by the server's own checks (L.10).
 * Fields, not a sentence: the screen writes the sentence (X.1). */
export interface TagRemovalCheck {
  removable: boolean;
  reason: "last_tag" | "evidence" | null;
  links: RestingLink[];
}

// Activation asks before it overwrites a judgement (2026-11-03): the
// objectives a person judged that a tool would be the first to cover.
export type ActivationChoice = "keep" | "needs_review";

export interface JudgedObjective {
  control_state_id: string;
  control_id: string;
  objective_key: string;
  objective_text: string;
  status: string;
  default: ActivationChoice;
  choice: ActivationChoice;
  becomes: string;
  /** Its practice already loses its points, so a downgrade here costs nothing. */
  practice_deducts_now: boolean;
}

export interface ActivationPreview {
  sprs_now: number | null;
  sprs_after: number | null;
  objectives: JudgedObjective[];
  /** Practices that lose their points only after these choices. */
  practices_starting: string[];
  /** Responsibilities a person set that this tool would change. */
  responsibility: ResponsibilityAsk[];
}

export interface JudgedDecision {
  control_state_id: string;
  shown_status: string;
  choice: ActivationChoice;
}

// What a baseline version move left at needs_review, and why
// (engine.py:MOVE_REVIEW_REASONS).
export interface MovedToReview {
  control_state_id: string;
  control_id: string;
  objective_key: string;
  objective_text: string;
  status_before: string;
  why: "no_longer_covered" | "mapping_changed" | "judged_newly_covered";
  still_covered: boolean;
}

export interface MoveVersionResult {
  controls_gained: number;
  controls_lost: number;
  controls_changed: number;
  tasks_created: number;
  from_version: number | null;
  to_version: number;
  set_to_needs_review: MovedToReview[];
  /** A responsibility a person set, kept over the new version's value: the move does not ask. */
  responsibility_kept: ResponsibilityKept[];
}

export interface ResponsibilityKept {
  control_state_id: string;
  control_id: string;
  objective_key: string;
  objective_text: string;
  kept: string;
  tool_would_set: string;
  set_by: string | null;
}

export type ResponsibilityChoice = "keep" | "take_tool";

/** A responsibility a person set that this tool would change: asked at activation. */
export interface ResponsibilityAsk {
  control_state_id: string;
  control_id: string;
  objective_key: string;
  objective_text: string;
  responsibility: string;
  set_by: string | null;
  tool_would_set: string;
  default: ResponsibilityChoice;
  choice: ResponsibilityChoice;
  becomes: string;
}

export interface ResponsibilityDecision {
  control_state_id: string;
  shown_responsibility: string;
  tool_responsibility: string;
  choice: ResponsibilityChoice;
}

export interface ActivationResult {
  objectives_updated: number;
  tasks_created: number;
  judged: {
    control_state_id: string;
    status_before: string;
    status_after: string;
    decided_by: "person" | "default";
  }[];
}

// SSP import review session (routers/ssp_imports.py). The file itself is
// not kept; the session pins it by hash.
export interface SspImportSummary {
  id: string;
  status: "open" | "completed" | "discarded";
  file_name: string;
  file_sha256: string;
  file_size: number;
  started_by: string | null;
  started_at: string;
  closed_by: string | null;
  closed_at: string | null;
  rows: number;
  decided: number;
  written: number;
}

export interface SspImportCandidate {
  objective_id: string;
  ref: string;
  score: number;
  text: string; // the catalog text, read against the source's
  exact_text: boolean;
  offered: boolean; // exact text, or a near match at or above the floor
}

export interface SspImportExisting {
  id: string;
  body: string;
  status: string;
  updated_at: string;
  from_this_session: boolean;
}

export type SspMatchKind = "exact" | "ambiguous" | "family_mismatch" | "no_family" | "unmatched";
export type SspDecision = "pending" | "accepted" | "edited" | "rejected";

export interface SspImportRow {
  id: string;
  number: number;
  family: string;
  heading: string | null;
  control_text: string;
  statement: string | null;
  source_status: string | null;
  notes_present: boolean;
  raci_present: boolean;
  match_kind: SspMatchKind;
  objective_id: string | null;
  objective_ref: string | null;
  objective_text: string | null;
  candidates: SspImportCandidate[];
  near_match_floor: number;
  acceptable_onto: string[];
  not_acceptable: string | null;
  decision: SspDecision;
  resolution: "replaced" | "kept_existing" | null;
  decided_objective_id: string | null;
  decided_ref: string | null;
  statement_id: string | null;
  decided_by: string | null;
  decided_at: string | null;
  existing: SspImportExisting | null;
  shares_objective_with: number[];
}

export interface SspImportFamily {
  key: string;
  heading: string;
  total: number;
  decided: number;
}

export interface SspImportView {
  session: SspImportSummary;
  families: SspImportFamily[];
  families_complete: number;
  rows: SspImportRow[];
}

export interface SspDecisionIn {
  action: "accept" | "edit" | "reject" | "keep_existing" | "reopen";
  objective_id?: string;
  body?: string;
  replace_statement_id?: string;
  replace_updated_at?: string;
}

export interface SspConflict {
  reason: "conflict";
  message: string;
  statement: { id: string; body: string; status: string; updated_at: string };
}
