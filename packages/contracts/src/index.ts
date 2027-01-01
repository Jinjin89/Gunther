import { z } from "zod";

export const sourceKinds = ["note", "paper", "link", "file", "image", "table", "recording", "course"] as const;
export const sourceKindSchema = z.enum(sourceKinds);
export type SourceKind = z.infer<typeof sourceKindSchema>;

export const assertionStatuses = ["provisional", "verified", "disputed"] as const;
export const assertionStatusSchema = z.enum(assertionStatuses);
export type AssertionStatus = z.infer<typeof assertionStatusSchema>;

export const createSourceSchema = z.object({
  title: z.string().trim().min(1).max(160),
  kind: sourceKindSchema,
  content: z.string().trim().min(3).max(1_000_000),
  knowledgeBaseId: z.string().max(160).optional(),
});
export type CreateSourceInput = z.infer<typeof createSourceSchema>;

export const notebookNoteStatuses = ["inbox", "filed", "archived"] as const;
export type NotebookNoteStatus = typeof notebookNoteStatuses[number];

export const createNotebookNoteSchema = z.object({
  title: z.string().trim().min(1).max(160).default("Untitled note"),
  content: z.string().max(50_000).default(""),
  pinned: z.boolean().default(false),
  clientCaptureId: z.string().regex(/^[A-Za-z0-9_-]{8,128}$/).optional(),
});
export type CreateNotebookNoteInput = z.input<typeof createNotebookNoteSchema>;

export const updateNotebookNoteSchema = z.object({
  title: z.string().trim().min(1).max(160).optional(),
  content: z.string().max(50_000).optional(),
  pinned: z.boolean().optional(),
  status: z.enum(notebookNoteStatuses).optional(),
});
export type UpdateNotebookNoteInput = z.infer<typeof updateNotebookNoteSchema>;

export interface NotebookNote {
  id: string;
  title: string;
  content: string;
  status: NotebookNoteStatus;
  pinned: boolean;
  knowledgeBaseId: string | null;
  promotedSourceId: string | null;
  createdAt: string;
  updatedAt: string;
  /** When the note was moved to Trash; absent or null while it is in use. */
  trashedAt?: string | null;
}

export const updateAssertionStatusSchema = z.object({
  status: assertionStatusSchema,
  reason: z.string().trim().max(500).optional(),
});
export type UpdateAssertionStatusInput = z.infer<typeof updateAssertionStatusSchema>;

export interface Asset {
  id: string;
  contentHash: string;
  originalName: string;
  mediaType: string;
  sizeBytes: number;
  downloadUrl: string;
  createdAt: string;
}

export interface WebSnapshot {
  originalUrl: string;
  finalUrl: string;
  capturedAt: string;
  status: number;
  contentType: string;
  contentHash: string;
  assetId: string;
}

export const webCaptureSchema = z
  .object({
    originalUrl: z.string().trim().min(1).max(4_096).optional(),
    url: z.string().trim().min(1).max(4_096).optional(),
    title: z.string().trim().min(1).max(160).optional(),
    notes: z.string().max(5_000).default(""),
    knowledgeBaseId: z.string().max(160).optional(),
    clientCaptureId: z.string().regex(/^[A-Za-z0-9_-]{8,128}$/).optional(),
  })
  .refine((value) => Boolean(value.originalUrl || value.url), {
    message: "Provide originalUrl or url",
  })
  .refine(
    (value) => !value.originalUrl || !value.url || value.originalUrl === value.url,
    { message: "originalUrl and url must match when both are provided" },
  );
export type WebCaptureInput = z.input<typeof webCaptureSchema> & (
  | { url: string }
  | { originalUrl: string }
);

export interface SourceSummary {
  origin?: Record<string, unknown> | null;
  isDerived?: boolean;
  upstreamStale?: boolean;
  id: string;
  title: string;
  kind: SourceKind;
  createdAt: string;
  assertionCount: number;
  entityCount: number;
  asset?: Asset | null;
  processing?: SourceProcessing;
  recordingId?: string | null;
  /** The selected audio reference is the last nonempty line of a raw transcript. */
  recordingReferenceAtEnd?: boolean;
  /** The measured audio duration, with the capture's estimate as a fallback. */
  recordingDurationSeconds?: number | null;
  recordingDurationPending?: boolean;
}

export interface SourceProcessing {
  state: "pending" | "queued" | "running" | "ready" | "partial" | "failed" | "cancelled";
  jobId: string | null;
  revisionId: string | null;
  warning: string | null;
}

export interface ContentBlock {
  id: string;
  parentId: string | null;
  kind: string;
  content: string;
  locator: string;
  headings: string[];
  anchor: { page?: number; bboxPpm?: number[]; startSeconds?: number; endSeconds?: number; charStart?: number; charEnd?: number };
  payload?: Record<string, unknown>;
}

export interface SourceStructure {
  sourceId: string;
  revisionId: string | null;
  processing: SourceProcessing;
  parser: string | null;
  nextOffset: number | null;
  blocks: ContentBlock[];
}

export interface DocumentMention {
  id: string;
  start: number;
  end: number;
  raw: string;
  status: "resolved" | "ambiguous" | "unresolved";
  targets: string[];
}

export interface DocumentElement extends ContentBlock {
  mentions: DocumentMention[];
}

export interface DocumentReference {
  id: string;
  elementId: string;
  label: string;
  raw: string;
  metadata: Record<string, unknown>;
}

export interface SourceDocument extends Omit<SourceStructure, "blocks"> {
  elements: DocumentElement[];
  references: DocumentReference[];
  manifest: Record<string, unknown>;
}

export interface KnowledgeTopic {
  id: string;
  knowledgeBaseId: string;
  parentId: string | null;
  title: string;
  description: string;
  position: number;
  version: number;
  blockIds: string[];
  /** Whole sources filed under this topic. */
  sourceIds: string[];
}

export type TopicInput = Pick<KnowledgeTopic, "title" | "description" | "parentId"> & {
  /** Left out, a new section goes to the end of its parent and an edited one keeps its place. */
  position?: number;
  version?: number;
  /** Whole sources to file under a new topic. */
  sourceIds?: string[];
};

/** A heading in a library's contents (stored as a topic). */
export interface ContentsSection {
  id: string;
  parentId: string | null;
  title: string;
  description: string;
  /** Shares one order with the sources placed in the same parent. */
  position: number;
  version: number;
  passageCount: number;
}

export interface ContentsPlacement {
  sourceId: string;
  sectionId: string;
  position: number;
}

/** What a contents row shows about a source; unknown details are null. */
export interface ContentsSource {
  id: string;
  title: string;
  kind: SourceKind;
  createdAt: string;
  durationSeconds: number | null;
  durationPending?: boolean;
  authors: string | null;
  year: number | null;
  pages: number | null;
  mediaType: string | null;
  host: string | null;
  processing: "ready" | "reading" | "failed";
}

/** Every section, where each source is placed, and every live source of a library. */
export interface LibraryContents {
  sections: ContentsSection[];
  placements: ContentsPlacement[];
  sources: ContentsSource[];
}

export interface ContentsItemRef {
  kind: "source" | "section";
  id: string;
}

/** Move items, in this order, under a section (null = top level / not placed). */
export interface ContentsMoveInput {
  items: ContentsItemRef[];
  parentId: string | null;
  /** Among the parent's remaining children; null = at the end. */
  index: number | null;
}

export interface ContentsOrderInput {
  parentId: string | null;
  children: ContentsItemRef[];
}

/** A group of papers, not yet in a topic, that could become one. */
export interface TopicSuggestion {
  key: string;
  title: string;
  keywords: string[];
  sourceIds: string[];
  /** Titles of the most typical papers in the group. */
  examples: string[];
  years: [number, number] | null;
}

export interface TopicSuggestions {
  suggestions: TopicSuggestion[];
  /** Papers not in any topic yet (copies counted once). */
  unfiled: number;
  method: "semantic" | "keywords" | null;
  /** Why there are no suggestions, when there are none. */
  reason: string | null;
}

export interface TopicOverviewCitation {
  number: number;
  sourceId: string;
  sourceTitle: string;
  blockId: string | null;
  revisionId: string;
  quote: string;
}

/** A topic's written overview, cited to its papers' abstracts. */
export interface TopicOverview {
  topicId: string;
  markdown: string;
  citations: TopicOverviewCitation[];
  /** "local" (the papers' own abstracts) or "deepseek:<model>". */
  method: string;
  sourceCount: number;
  createdAt: string;
}

/** What a source says about itself: read from its text, without a model. */
export interface SourcePaper {
  sourceId: string;
  revisionId: string;
  title: string;
  authors: string;
  year: number | null;
  doi: string | null;
  arxivId: string | null;
  abstract: string;
  abstractBlockIds: string[];
  outline: string[];
  summaryMarkdown: string;
  /** Other sources that are copies of the same paper. */
  copies: { id: string; title: string }[];
}

/** One passage a summary's key point came from. */
export interface DigestCitation {
  number: number;
  blockId: string;
  quote: string;
  locator: string;
}

/** A capture's summary, written after it was read. Never part of the evidence. */
export interface SourceDigest {
  sourceId: string;
  revisionId: string;
  profile: "lecture" | "meeting" | "memo" | "image" | "table" | "paper" | "document" | "web" | "note";
  method: string;
  /** Who wrote it: a provider's name ("DeepSeek", "Kimi", "My server"). */
  engine: string;
  model: string | null;
  suggestedTitle: string | null;
  overview: string;
  keyPoints: { text: string; citations: DigestCitation[] }[];
  actionItems: string[];
  openQuestions: string[];
  terms: string[];
  markdown: string;
  updatedAt: string;
}

export interface SourceDigestState {
  sourceId: string;
  /** reading: the source is still being read; writing: its summary is on its way. */
  state: "reading" | "writing" | "ready" | "none" | "failed" | "off";
  /** The summary describes an earlier version of the source. */
  stale: boolean;
  method: string | null;
  /** Why there are no summaries: no OpenAI or DeepSeek key, or turned off. */
  offReason: "no_key" | "setting" | null;
  /** Why the last attempt failed, when it did. */
  error: string | null;
  digest: SourceDigest | null;
}

export interface LibraryOverview {
  state: "empty" | "writing" | "ready" | "needs_model" | "failed";
  summary: string;
  suggestedQuestions: string[];
  error: string | null;
}

export const inboxItemTypes = ["source", "quick_note"] as const;
export type InboxItemType = typeof inboxItemTypes[number];
export const inboxItemStates = ["unfiled", "needs_review"] as const;
export type InboxItemState = typeof inboxItemStates[number];

export interface InboxKnowledgeBaseRef {
  id: string;
  title: string;
}

export interface InboxItem {
  id: string;
  itemType: InboxItemType;
  state: InboxItemState;
  title: string;
  preview: string;
  sourceKind: SourceKind | null;
  knowledgeBases: InboxKnowledgeBaseRef[];
  sourceId: string | null;
  noteId: string | null;
  /** Number of provisional claims that still need review. */
  assertionCount: number;
  createdAt: string;
  updatedAt: string;
}

export const fileSourceSchema = z.object({
  knowledgeBaseId: z.string().trim().min(1).max(160),
});
export type FileSourceInput = z.infer<typeof fileSourceSchema>;

export interface FileSourceResult {
  source: SourceSummary;
  knowledgeBase: InboxKnowledgeBaseRef;
  membershipCreated: boolean;
}

export interface SourceDetail extends SourceSummary {
  content: string;
  contentHash?: string;
  canEditContent?: boolean;
  assertions: Assertion[];
  analysis?: SourceAnalysis | null;
  webSnapshot: WebSnapshot | null;
  /** Libraries this source is filed in; empty while it waits in Inbox. */
  knowledgeBases?: InboxKnowledgeBaseRef[];
  /** When the source was moved to Trash; absent or null while it is in use. */
  trashedAt?: string | null;
}

export interface UpdateSourceContentInput {
  title?: string;
  content: string;
  expectedContentHash: string;
  expectedTitle: string;
}

export interface SourceAnalysis {
  jobId: string;
  state: "queued" | "running" | "completed" | "failed" | "needs_model" | "cancelled";
  error: string | null;
}

/** Keyword and semantic search on this device. */
export interface RetrievalStatus {
  /** Semantic search is running with the local model. */
  semanticConfigured: boolean;
  /** Why semantic search is off, when it is. */
  semanticOffReason: string | null;
  model: string | null;
  /** The last semantic lookup fell back to keywords, and why. */
  warning: string | null;
  /** Passages of current revisions, and how many of them have vectors. */
  passages: number;
  embeddedBlocks: number;
  /** Sources still waiting to be embedded. */
  embeddingJobs: number;
}

/** Where this workspace keeps its libraries on disk. */
export interface StorageStatus {
  libraryRoot: string | null;
  foldersEnabled: boolean;
  /** Why a configured library root is not in use. */
  problem: string | null;
  lastSyncedAt: string | null;
  lastError: string | null;
  usedBytes?: number | null;
  quotaBytes?: number | null;
  trashRetentionDays?: number | null;
  lastBackupAt?: string | null;
}

/** A level a model can do, named its own way ("High", or "On" where thinking only switches). */
export interface EffortLevel {
  id: Effort;
  label: string;
}

/** A model Ask can use now, for the model menu. */
export interface ModelChoice {
  ref: string;
  provider: string;
  label: string;
  display: string;
  vision: boolean;
  /** Empty when the model has no thinking setting. */
  levels: EffortLevel[];
}

export interface ModelMenu {
  models: ModelChoice[];
  default: { model: string; effort: Effort } | null;
  efforts: EffortLevel[];
}

export type ProviderKind = "deepseek" | "kimi" | "glm" | "qwen" | "openai" | "anthropic" | "compatible";

export interface ProviderModel {
  id: string;
  ref: string;
  label: string;
  vision: boolean;
  visionBuiltIn: boolean;
  dialect: string;
  dialectBuiltIn: string;
  levels: EffortLevel[];
}

export interface ProviderStatus {
  state: ServiceState;
  summary: string;
  check: (ServiceCheck & { checkedAt: string }) | null;
}

export type WireApi = "auto" | "chat" | "responses" | "messages";
export type ResolvedWireApi = Exclude<WireApi, "auto">;

export interface ModelProvider {
  api?: WireApi;
  wireApi?: ResolvedWireApi;
  id: string;
  name: string;
  kind: ProviderKind;
  baseUrl: string;
  keySet: boolean;
  keyHint: string | null;
  /** saved here, the OpenAI services key, the environment (.env), or none. */
  keySource: "saved" | "environment" | "none";
  keyOptional: boolean;
  note: string;
  models: ProviderModel[];
  status: ProviderStatus;
}

export interface ModelRole {
  id: "analysis" | "ask" | "outputs" | "photos";
  label: string;
  description: string;
  needsVision: boolean;
  model: string | null;
  effort: Effort;
  problem: string | null;
}

export interface ProviderPreset {
  kind: ProviderKind;
  name: string;
  baseUrl: string;
  models: string[];
  keyOptional: boolean;
  note: string;
}

export interface ModelsOverview {
  persisted: boolean;
  /** Providers come from LLM_* settings until some are saved here. */
  fromEnvironment: boolean;
  providers: ModelProvider[];
  roles: ModelRole[];
  presets: ProviderPreset[];
  dialects: { id: string; label: string; levels: EffortLevel[] }[];
  efforts: EffortLevel[];
}

export interface ProviderInput {
  /** Test with a synthetic tool round trip. */
  probeTools?: boolean;
  api?: WireApi;
  wireApi?: ResolvedWireApi;
  kind?: ProviderKind;
  name?: string;
  baseUrl?: string;
  /** Left out: keep the saved key. Empty: remove it. */
  apiKey?: string;
  models?: (string | { id: string; label?: string; vision?: boolean | null; dialect?: string | null })[];
}

export interface ProviderProbe {
  ok?: boolean;
  modelId?: string;
  wireApi?: ResolvedWireApi;
  probedApi?: ResolvedWireApi | null;
  nativeTools?: boolean;
}

export interface ProviderTestResult extends ServiceCheck {
  /** Tool round trips keyed by model ID, separate from the model directory. */
  models?: Record<string, ProviderProbe>;
  wireApi?: ResolvedWireApi;
  probedApi?: ResolvedWireApi | null;
  nativeTools?: boolean;
  probe?: ProviderProbe | null;
  toolProbe?: ProviderProbe | null;
  /** The models the provider offers. */
  available: string[];
  overview?: ModelsOverview;
}

export type SpeechKind = "sensevoice" | "deepseek" | "qwen" | "glm" | "openai" | "compatible";

export interface SharedKeySource {
  area: "models" | "transcription" | "read_aloud";
  providerId: string;
  providerName: string;
}

export type SpeechHintMode = "none" | "prompt" | "context" | "hotwords";

export interface SpeechModel {
  id: string;
  ref: string;
  label: string;
  acceptsHints?: boolean;
  acceptsLanguage?: boolean;
  supportsUpload?: boolean;
  supportsRecheck?: boolean;
  supportsLive?: boolean;
  hintMode?: SpeechHintMode;
  maxClipMs?: number;
  maxUploadBytes?: number;
  defaultLanguages?: string[];
  audioProblem?: string | null;
}

export interface SpeechProvider {
  id: string;
  /** Single-model endpoints allow edits to the display name only. */
  allowsCustomModels: boolean;
  acceptsApiKey: boolean;
  name: string;
  kind: SpeechKind;
  baseUrl: string;
  sharedFrom?: SharedKeySource | null;
  keySet: boolean;
  keyHint: string | null;
  keySource: "saved" | "environment" | "none";
  /** Uses a key saved for the same provider and server origin. */
  keyShared: boolean;
  keyOptional: boolean;
  note: string;
  models: SpeechModel[];
  status: ProviderStatus & {
    check: (SpeechTestResult & { checkedAt: string }) | null;
  };
}

/** A job: which transcription model does it, and whether it works live. */
export interface SpeechRole {
  id: "recording" | "dictation";
  label: string;
  description: string;
  model: string | null;
  /** Live: words appear as you speak. Off: the whole take is sent at the end. */
  stream: boolean;
  language: string;
  problem: string | null;
  /** Recording only: the "Check each minute again" switch. */
  checkAgain?: boolean;
  disabled?: boolean;
}

export interface SpeechPreset {
  kind: SpeechKind;
  name: string;
  baseUrl: string;
  models: string[];
  keyOptional: boolean;
  note: string;
}

export const SPEECH_VOCABULARY_MAX_TERMS = 60;
export const SPEECH_VOCABULARY_MAX_TERM_CHARS = 80;

export interface SpeechOverview {
  persisted: boolean;
  /** Providers come from STT_* settings until some are saved here. */
  fromEnvironment: boolean;
  providers: SpeechProvider[];
  roles: SpeechRole[];
  presets: SpeechPreset[];
  vocabulary?: string[];
}

export interface SpeechRoleInput {
  model: string | null;
  disabled?: boolean;
  stream?: boolean;
  language?: string;
  check_again?: boolean;
}

export interface SpeechProviderInput {
  kind?: SpeechKind;
  name?: string;
  baseUrl?: string;
  /** Left out: keep the saved key. Empty: remove it. */
  apiKey?: string;
  models?: (string | { id: string; label?: string })[];
}

export interface SpeechModelCheck {
  id: string;
  ok: boolean;
  message: string;
  warning?: string | null;
}

export interface SpeechTestResult extends ServiceCheck {
  overview?: SpeechOverview;
  models?: SpeechModelCheck[];
}

/** One option only a voice supplier has (voice, language, tone...). */
export interface TtsOption {
  key: string;
  label: string;
  default: string;
  /** A value the list lacks may be typed. */
  allowCustom: boolean;
  help: string;
  choices: { value: string; label: string }[];
}

/** A voice supplier Gunther can add: its models and the options only it has. */
export interface TtsPreset {
  kind: string;
  name: string;
  baseUrl: string;
  models: string[];
  keyOptional: boolean;
  /** Its voice model speaks tables and pictures itself, so nothing is described first. */
  readsStructure: boolean;
  note: string;
  options: TtsOption[];
}

/** A voice provider that has been set up, shaped like a transcription provider. */
export interface TtsProvider {
  id: string;
  name: string;
  kind: string;
  baseUrl: string;
  keySource?: "saved" | "environment" | "none";
  sharedFrom?: SharedKeySource | null;
  keySet: boolean;
  keyHint: string | null;
  /** Uses a key from a provider with the same server origin. */
  keyShared: boolean;
  keyOptional: boolean;
  readsStructure: boolean;
  note: string;
  models: SpeechModel[];
  status: ProviderStatus;
}

/** A job: which voice model speaks it, with which voice. */
export interface TtsRole {
  id: "answers";
  label: string;
  description: string;
  model: string | null;
  /** The supplier of the chosen model, whose options apply. */
  kind: string | null;
  options: Record<string, string>;
  autoRead: boolean;
  problem: string | null;
}

export interface TtsOverview {
  persisted: boolean;
  /** The Answers job reads new answers by itself. */
  autoRead: boolean;
  /** Why answers cannot be read aloud, or null when they can. */
  problem: string | null;
  providers: TtsProvider[];
  roles: TtsRole[];
  presets: TtsPreset[];
  cache: { clips: number; bytes: number };
}

export interface TtsProviderInput {
  kind?: string;
  name?: string;
  baseUrl?: string;
  /** Left out: keep the saved key. Empty: remove it. */
  apiKey?: string;
  models?: (string | { id: string; label?: string })[];
}

export interface TtsRoleInput {
  model?: string | null;
  options?: Record<string, string>;
  autoRead?: boolean;
}

/** A short line spoken with the values on screen: a provider being edited, or the Answers job. */
export interface TtsSampleInput {
  /** Include the staged model list when previewing an unsaved configuration. */
  models?: (string | { id: string; label?: string })[];
  providerId?: string;
  baseUrl?: string;
  apiKey?: string;
  model?: string;
  options?: Record<string, string>;
}

/** Settings → Developer. */
export interface DeveloperSettings {
  /** Each answer keeps how it was made, available through Trace. */
  traces: boolean;
  traceCount?: number;
}

/**
 * One step of how an answer was made: plan, search, grade, write, audit, check, cite,
 * or a model call inside one of them. Details depend on the kind.
 */
export interface TraceStep {
  kind: "plan" | "search" | "grade" | "write" | "audit" | "check" | "cite" | "model" | string;
  label: string;
  /** When it started, from the start of the answer. */
  atMs: number;
  ms?: number;
  error?: string;
  children?: TraceStep[];
  [detail: string]: unknown;
}

export interface AnswerTrace {
  version: 1;
  totalMs: number;
  steps: TraceStep[];
}

export interface LogLine {
  at: string;
  level: "info" | "warning" | "error" | "critical" | string;
  logger: string;
  message: string;
}

export interface ClearTracesResult {
  deleted: number;
  traceCount: number;
}

export interface RedactedSettingsExport {
  exportedAt: string;
  version: number;
  settings: Record<string, unknown>;
}

export interface DeveloperDiagnostics {
  generatedAt: string;
  platform: string;
  storageRoot: string | null;
  configRoot: string | null;
  semanticMode: string;
  ocrProvider: string;
  gatewayPhase: string;
  proxyRoute: string;
  failedJobs: number;
  recentWarnings: LogLine[];
}

export interface BackgroundJob {
  id: string;
  kind: string;
  state: "queued" | "running" | "completed" | "failed" | "cancelled" | string;
  attempts: number;
  error: string | null;
  sourceId: string | null;
  sourceTitle: string | null;
  knowledgeBaseId?: string | null;
  knowledgeBaseTitle?: string | null;
  createdAt: string;
  updatedAt: string;
}

/** An answer read aloud and kept on this computer. */
/** Starting an answer: the finished clip, or a job whose parts are fetched one by one. */
export interface SpeechStart {
  clip: SpeechClip | null;
  jobId: string | null;
  parts: number;
}

export interface SpeechClip {
  id: string;
  messageId: string;
  durationSeconds: number;
  bytes: number;
  /** Found on disk rather than made just now. */
  cached: boolean;
  /** The model that described a table or picture in the answer, if any. */
  describedBy: string | null;
  provider: string;
  voice: string | null;
}

/** How a service setting is edited on the Settings page. */
export type ServiceFieldKind = "text" | "secret" | "url" | "select" | "toggle" | "number";
export type ServiceSettingValue = string | number | boolean | null;

export interface ServiceFieldOption {
  value: string;
  label: string;
  description: string;
  /** Values other fields take when this option is picked (a provider's address, say). */
  presets: Record<string, string>;
}

export interface ServiceField {
  key: string;
  label: string;
  kind: ServiceFieldKind;
  help: string;
  placeholder: string;
  options: ServiceFieldOption[];
  min: number | null;
  max: number | null;
  step: number | null;
  required: boolean;
  pattern: string | null;
  patternMessage: string;
  /** Shown only while another field has one of these values. */
  shownWhen: { key: string; values: string[] } | null;
  /** Always null for secrets: the service keeps them. */
  value: ServiceSettingValue;
  default: ServiceSettingValue;
  isSet: boolean;
  /** A secret's last four characters. */
  hint: string | null;
  /** Where the value in use comes from. */
  source: "saved" | "environment" | "default";
  envVar: string;
}

export type ServiceState = "configured" | "not_configured" | "error" | "off";

export interface ServiceCheck {
  ok: boolean;
  message: string;
  warning: string | null;
}

/** An outside service (language model, transcription…) and its settings. */
export interface ServiceSettings {
  id: string;
  title: string;
  description: string;
  note: string;
  fields: ServiceField[];
  canTest: boolean;
  status: {
    state: ServiceState;
    summary: string;
    /** The last connection test of the values in use, if any. */
    checkedAt: string | null;
    check: ServiceCheck | null;
  };
}

export interface ServiceSettingsList {
  /** Saved changes outlast a restart. */
  persisted: boolean;
  services: ServiceSettings[];
}

export interface ServiceTestResult extends ServiceCheck {
  checkedAt: string;
  service: ServiceSettings;
}

export type TrashItemKind = "source" | "note" | "library" | "output";

/** One thing moved to Trash, with everything that went in alongside it. */
export interface TrashItem {
  kind: TrashItemKind;
  id: string;
  title: string;
  trashedAt: string;
  /** Deleted for good at this moment unless restored first. */
  expiresAt: string;
  sourceKind: SourceKind | null;
  /** A library's identity colour. */
  color: "green" | "blue" | "clay" | null;
  /** Sources that went to Trash with a library. */
  itemCount: number;
  /** Libraries a source or note was filed in when it was trashed. */
  libraryTitles: string[];
  outputType?: string | null;
  versionCount?: number;
  open?: OutputActivityOpen | null;
}

export interface Entity {
  id: string;
  label: string;
  type: string;
  aliases: string[];
  createdAt: string;
}

export interface Assertion {
  id: string;
  predicate: string;
  confidence: number;
  status: AssertionStatus;
  qualifiers: Record<string, string>;
  subject: Pick<Entity, "id" | "label" | "type">;
  object: Pick<Entity, "id" | "label" | "type">;
  source: Pick<SourceSummary, "id" | "title" | "kind">;
  evidence: {
    id: string;
    stance: "supports" | "refutes" | "mentions";
    quote: string;
    locator: string;
  }[];
  createdAt: string;
}

export interface Overview {
  counts: {
    sources: number;
    entities: number;
    assertions: number;
    provisional: number;
  };
  recentSources: SourceSummary[];
  recentAssertions: Assertion[];
}

export interface GraphNode {
  id: string;
  label: string;
  type: string;
  assertionCount: number;
}

export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  label: string;
  status: AssertionStatus;
  confidence: number;
}

export interface KnowledgeGraph {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface ImportResult {
  source: SourceSummary;
  created: {
    entities: number;
    assertions: number;
  };
  extractionMode: "local" | "model";
  duplicate: boolean;
}

export interface AssetCaptureResult {
  asset: Asset;
  importResult: ImportResult;
}

export interface WebCaptureResult {
  asset: Asset;
  importResult: ImportResult;
  snapshot: WebSnapshot;
  idempotentReplay: boolean;
  note?: string | null;
}

export interface FileNotebookNoteResult {
  note: NotebookNote;
  importResult: ImportResult;
}

export interface ApiError {
  error: string;
  details?: unknown;
}

export const createKnowledgeBaseSchema = z.object({
  title: z.string().trim().min(1).max(160),
  eyebrow: z.string().trim().min(1).max(80).default("Personal knowledge"),
  subtitle: z.string().trim().min(1).max(240).default("A field worth shaping"),
  question: z.string().trim().min(3).max(1_000),
  description: z.string().trim().min(3).max(2_000),
  color: z.enum(["green", "blue", "clay"]).default("green"),
});
export type CreateKnowledgeBaseInput = z.infer<typeof createKnowledgeBaseSchema>;
export const updateKnowledgeBaseSchema = createKnowledgeBaseSchema.partial();
export type UpdateKnowledgeBaseInput = z.infer<typeof updateKnowledgeBaseSchema>;

export interface KnowledgeBaseMetadata {
  id: string;
  title: string;
  eyebrow: string;
  subtitle: string;
  question: string;
  description: string;
  color: "green" | "blue" | "clay";
  status: "Living" | "Growing" | "Outline";
  sourceCount: number;
  sessionCount: number;
  createdAt: string;
  updatedAt: string;
}

export interface ConversationCitation {
  id: string;
  /** Web and feed citations have an empty sourceId. */
  kind?: "library" | "web" | "feed" | "run";
  feedItemId?: string | null;
  publishedAt?: string | null;
  runId?: string | null;
  toolName?: string | null;
  epistemicLabel?: string | null;
  url?: string | null;
  sourceId: string;
  sourceTitle: string;
  sourceMetadata?: Record<string, unknown>;
  assertionId: string | null;
  quote: string;
  locator: string;
  status: AssertionStatus;
  confidence: number;
  sourceRevisionId?: string | null;
  blockId?: string | null;
  supportText?: string | null;
  sourceOrigin?: "selected" | "library_supplement" | "web_supplement" | null;
  workIdentifier?: string | null;
  figures?: Array<{ assetId: string; elementId: string; caption: string; page: number | null; revisionId: string }>;
  supportSpans?: Array<{ blockId: string; revisionId: string; start: number; end: number; anchor: ContentBlock["anchor"] }>;
  anchor?: ContentBlock["anchor"];
  /** Its number in the conversation's source pool: `[ref]` in every answer of the conversation. Older answers have none and count from 1. */
  ref?: number | null;
  /** Live match in the library at read time. */
  librarySourceId?: string | null;
}

export interface SearchedHit {
  kind: "library" | "web" | "feed";
  feedItemId?: string | null;
  feedVersion?: string | null;
  title: string;
  url: string | null;
  sourceId: string | null;
  locator: string;
  snippet: string;
  query: string;
  kept: boolean;
  librarySourceId?: string | null;
}

export interface UsedKeyResult {
  id: string;
  text: string;
  refs: number[];
}

export interface AskPlanItemOut {
  id: string;
  text: string;
  state: "open" | "supported" | "contested" | "gap";
  refs: number[];
}

export interface ChecklistFailureOut {
  item: string;
  why: string;
}

export interface ConversationContext {
  /** True on mid-turn paused approval placeholder messages. */
  approvalOnly?: boolean;
  /** The saved answer is visible in history but excluded from the active source scope. */
  excludedFromContext?: boolean;
  checklistFailures?: ChecklistFailureOut[] | null;
  planItems?: AskPlanItemOut[] | null;
  rebuiltNotice?: string | null;
  verificationStatus?: "complete" | "partial" | "unchecked" | "skipped" | null;
  toolsEnabled?: boolean;
  toolRuns?: Array<Record<string, unknown>>;
  deliverables?: Array<Record<string, unknown>>;
  pendingApproval?: Record<string, unknown> | null;
  knowledgeBaseIds?: string[] | null;
  sourcesConsidered: number;
  assertionsConsidered: number;
  verifiedAssertions: number;
  retrievalMode: "selected" | "all";
  /** "model": a language model wrote it; "local": the quotes themselves. Older answers say "deepseek". */
  responderMode: "local" | "model" | "deepseek";
  /** The model asked ("deepseek/deepseek-flash") and its name, even when it failed. */
  model?: string | null;
  modelLabel?: string | null;
  effort?: Effort | null;
  /** The level the model was sent, in its own words ("High", "On"); null when it has none. */
  effortLabel?: string | null;
  /** What the answer admits to, e.g. a level the model does not have. */
  notes?: string[];
  reasoning?: string | null;
  /** Why the model could not answer, on a failed question or a historical local reply. */
  modelError?: string | null;
  /** How the answer was worded (a style preset). */
  style?: string | null;
  /** Only on answers from before the source pool. */
  intent?: "chat" | "followup" | "library" | "web" | "both" | "clarify" | null;
  /** What it did to answer: the searches it ran, in order. */
  steps?: AgentStep[];
  webSearched?: boolean;
  searched?: SearchedHit[];
  keyResultsUsed?: UsedKeyResult[];
  /** The checker ran on this answer. */
  checked?: boolean;
  /** One note per `[p:n]` (partly supported) in the text, in order: what that source does not cover. */
  supportNotes?: string[];
  coverage?: {
    status: "complete" | "partial" | "skipped" | "unavailable" | "failed";
    considered: number;
    checked: number;
    unchecked: number;
    answerHash?: string;
    claims: Array<{ id: string; n: number; text: string; refs: number[]; verdict: string; reason: string; computed?: boolean }>;
  } | null;
  budgetUsage?: {
    used: { searches: number; reads: number; modelCalls: number; gatheringCalls: number };
    limits: { searches: number; reads: number; modelCalls: number; gatheringCalls: number };
    exhausted: string[];
  } | null;
  /** What the question found: its sub-questions and what each source said. `ref` is the number in the answer's text; a source the answer does not cite has its `title` instead. */
  work?: {
    subQuestions: Array<{ id: string; text: string; query: string }>;
    findings: Array<{ ref?: number; title?: string; serves: string; says: string }>;
  } | null;
  /** The skill the answer followed; `auto` when Ask picked it from the message. */
  skill?: { name: string; version: number; title: string; auto: boolean } | null;
  /** Deep research. `asking`: the answer is questions for the user and nothing was searched. `stoppedEarly`: written from what was found when the reader pressed Stop. */
  research?: ResearchRun | null;
  rework?: boolean;
  /** On a question that got no answer: stopped by the reader, or failed. */
  interrupted?: "stopped" | "failed" | null;
  askFailure?: { needsModel: boolean; hasTrace: boolean; options: AskRetryOptions } | null;
}

/** How much of a research budget a step has used so far: [used, allowed]. */
export interface ResearchUsed {
  searches: [number, number];
  reads: [number, number];
}

export interface ResearchRun {
  state: "asking" | "done" | "stopped_early";
  budget: "standard" | "deep" | "";
  used: { searches: number; reads: number };
  limits: { searches: number; reads: number };
  coreQuestion: string;
  doneWhen: string;
}

/** A method Ask can follow, chosen with `/` in the composer. */
export interface AskSkill {
  command: string;
  title: string;
  description: string;
  budgets: string[];
}

export interface AgentStep {
  callId?: string;
  note?: string | null;
  tool: string;
  label: string;
  query: string;
  found: number;
  error: string | null;
}

export type AnswerEvent =
  | { type: "text"; text: string; draftId?: string; seq?: number;
      phase?: "commentary" | "final_answer" | "unknown" }
  | { type: "draft_to_step"; draftId: string; stepId: string; callId?: string; text?: string }
  | { type: "plan_update"; items: AskPlanItemOut[] }
  | { type: "checking"; state: "running" | "done" }
  | ({ type: "step"; state: "running" | "done"; stepId?: string; tool: string; label: string }
      & Partial<AgentStep>);

export type KeyResultOriginKind = "answer" | "output" | "saved_answer";

export interface KeyResultJob {
  id: string;
  originKind: KeyResultOriginKind;
  originId: string;
  state: "queued" | "running" | "done" | "needs_model" | "failed";
  error: string | null;
  keptCount: number;
  keptIds: string[];
}

export interface KeyResultOrigin {
  kind: KeyResultOriginKind;
  id: string;
  title: string | null;
  sessionId: string | null;
  createdAt: string;
}

export interface KeyResultEvidence {
  id: string;
  sourceId: string;
  revisionId: string;
  blockId: string;
  regionIds: string[];
  sourceTitle: string | null;
  locator: string | null;
  quote: string;
}

export interface KeyResult {
  id: string;
  text: string;
  origin: KeyResultOrigin;
  evidence: KeyResultEvidence[];
}

export interface PendingSavedAnswer {
  id: string;
  title: string;
  content: string;
}

export interface SessionMessage {
  id: string;
  sessionId: string;
  role: "user" | "assistant";
  content: string;
  citations: ConversationCitation[];
  context: ConversationContext;
  createdAt: string;
  keyResults?: KeyResultJob | null;
}

export interface KnowledgeSessionSummary {
  id: string;
  knowledgeBaseId: string;
  title: string;
  summary: string;
  focusChapterId: string | null;
  selectedSourceIds: string[];
  pinned: boolean;
  archived: boolean;
  parentSessionId: string | null;
  branchedFromMessageId: string | null;
  messageCount: number;
  createdAt: string;
  updatedAt: string;
}

/** One settled conclusion: by the user's word (`because` quotes it) or by sources (`refs`). */
export interface BriefSettled {
  text: string;
  refs: number[];
  by: "you" | "sources";
  because: string;
  /** Assistant message that settled this line (null for older briefs or manual additions). */
  messageId?: string | null;
}

export interface BriefChange {
  messageId: string;
  goalChanged: boolean;
  added: { constraints: string[]; settled: string[]; open: string[] };
  removed: { constraints: string[]; open: string[] };
}

/** What the conversation is for. `edited` names lines the user wrote ("goal", "open:<text>"…); `error` is why the last update failed. */
export interface ConversationBrief {
  goal: string;
  constraints: string[];
  settled: BriefSettled[];
  open: string[];
  edited: string[];
  error: string | null;
  throughMessageId?: string | null;
  lastChange?: BriefChange | null;
}

export type ConversationBriefInput = Pick<ConversationBrief, "goal" | "constraints" | "settled" | "open">;

export interface KnowledgeSession extends KnowledgeSessionSummary {
  messages: SessionMessage[];
  brief?: ConversationBrief;
}

export const createKnowledgeSessionSchema = z.object({
  title: z.string().trim().min(1).max(160).optional(),
  focusChapterId: z.string().max(160).nullable().optional(),
  selectedSourceIds: z.array(z.string()).max(200).default([]),
});
export type CreateKnowledgeSessionInput = z.infer<typeof createKnowledgeSessionSchema>;

export const updateKnowledgeSessionSchema = z.object({
  title: z.string().trim().min(1).max(160).optional(),
  focusChapterId: z.string().max(160).nullable().optional(),
  selectedSourceIds: z.array(z.string()).max(200).optional(),
  pinned: z.boolean().optional(),
  archived: z.boolean().optional(),
});
export type UpdateKnowledgeSessionInput = z.infer<typeof updateKnowledgeSessionSchema>;

/** One thinking-effort scale for every model; each model maps it to its own setting. */
export const EFFORTS = ["off", "low", "medium", "high", "max"] as const;
export type ApprovalMode = "ask" | "auto";
export type Effort = (typeof EFFORTS)[number];

export const createSessionMessageSchema = z.object({
  approvalMode: z.enum(["ask", "auto"]).optional(),
  fixMessageId: z.string().nullable().optional(),
  useTools: z.boolean().optional(),
  attachedFolderIds: z.array(z.string()).optional(),
  enabledMcpServerIds: z.array(z.string()).optional(),
  content: z.string().trim().min(1).max(20_000),
  selectedSourceIds: z.array(z.string()).max(200).optional(),
  focusChapterId: z.string().max(160).nullable().optional(),
  /** The model and effort for this answer; the Ask job's defaults when left out. */
  model: z.string().max(300).optional(),
  effort: z.enum(EFFORTS).optional(),
  /** Let the agent search the web for this question. */
  web: z.boolean().optional(),
  /** Search all local feeds unless a group selection is provided. */
  feeds: z.boolean().optional(),
  feedGroupIds: z.array(z.string().trim().min(1).max(40)).min(1).max(20).nullable().optional(),
  /** Home only: read just these libraries; none means all of them. */
  knowledgeBaseIds: z.array(z.string()).max(20).optional(),
  style: z.string().max(40).optional(),
  /** A skill's command, e.g. "compare". */
  skill: z.string().max(40).optional(),
  /** Which of the skill's budgets to use; its first when left out. */
  budget: z.enum(["standard", "deep"]).optional(),
  /** Server-built untrusted feed excerpts and related links (never enters given_urls). */
  feedContext: z.string().max(16_000).nullable().optional(),
}).superRefine(({ feeds, feedGroupIds }, ctx) => {
  if (feedGroupIds == null) return;
  if (feeds !== true) {
    ctx.addIssue({ code: "custom", path: ["feedGroupIds"], message: "Enable Feeds to select feed groups." });
  }
  if (new Set(feedGroupIds).size !== feedGroupIds.length) {
    ctx.addIssue({ code: "custom", path: ["feedGroupIds"], message: "Select each feed group only once." });
  }
});
export type CreateSessionMessageInput = z.infer<typeof createSessionMessageSchema>;
export type AskRetryOptions = Omit<CreateSessionMessageInput, "content" | "model" | "effort">;

export interface ConversationTurn {
  session: KnowledgeSessionSummary;
  userMessage: SessionMessage;
  assistantMessage: SessionMessage;
}

export type KnowledgeProposalStatus = "pending" | "accepted" | "held" | "rejected";

export interface KnowledgeProposal {
  id: string;
  knowledgeBaseId: string;
  sessionId: string;
  messageId: string;
  targetChapterId: string | null;
  kind: "knowledge_unit";
  title: string;
  content: string;
  status: KnowledgeProposalStatus;
  decisionReason: string | null;
  knowledgeUnitId: string | null;
  sourceSessionTitle: string;
  createdAt: string;
  updatedAt: string;
}

export interface KnowledgeUnit {
  id: string;
  knowledgeBaseId: string;
  title: string;
  kind: "knowledge_unit";
  status: "provisional" | "trusted" | "deprecated";
  content: string;
  revisionCount: number;
  sourceProposalId: string;
  sourceSessionId: string;
  sourceMessageId: string;
  targetChapterId: string | null;
  evidenceCount: number;
  createdAt: string;
  updatedAt: string;
}

/** What the old builder made (versions from before agents keep it); new versions are a "report" or "slides". */
export type ArtifactFormat = "field_guide" | "teaching_path" | "decision_brief" | OutputKind;
export const artifactAudiences = ["scientist", "student", "collaborator"] as const;
export type ArtifactAudience = typeof artifactAudiences[number];

export interface ArtifactUnitSnapshot {
  unitId: string;
  revisionId: string;
  revisionNumber: number;
  title: string;
  content: string;
  contentHash: string;
  sourceProposalId: string;
  sourceSessionId: string;
  sourceMessageId: string;
  evidenceCount: number;
}

/** The saved document shapes supported by the output readers. */
export const outputKinds = ["report", "slides", "cards", "map", "audio"] as const;
export type OutputKind = (typeof outputKinds)[number];
export const outputTypeIds = ["report", "briefing", "study_guide", "faq", "timeline", "slides", "flashcards", "quiz", "mind_map", "audio_overview"] as const;
export type OutputTypeId = (typeof outputTypeIds)[number];
/** A Studio type ID or a style accepted from earlier clients. */
export const outputStyles = [...outputTypeIds, "auto", "overview", "field_guide", "teaching_path", "decision_brief"] as const;
export type OutputStyle = (typeof outputStyles)[number];
export type OutputLength = "short" | "standard" | "long";
export type OutputOption = "focus" | "audience" | "length" | "language" | "use" | "voices";
export type OutputExport = "markdown" | "pdf" | "docx" | "pptx" | "wav";

/** A and B, in speaker order. */
export type VoicePair = [string, string];

export interface OutputVoices {
  choices: { value: string; label: string }[];
  defaults: VoicePair | null;
  allowCustom: boolean;
}

export interface OutputCapabilities {
  unitLabel: string;
  outline: boolean;
  design: boolean;
  exports: OutputExport[];
}

export interface OutputType {
  id: OutputTypeId;
  label: string;
  shape: OutputKind;
  description: string;
  icon: string;
  options: OutputOption[];
  partLimit?: number;
  minParts?: number;
  firstPartRole?: string | null;
  outlineLayouts?: string[];
  /** Stored styles from earlier versions that use this catalog type. */
  legacyStyles?: string[];
  capabilities: OutputCapabilities;
  voices?: OutputVoices | null;
}

/** How a version came about. "legacy" is a version from before agents wrote them. */
export type OutputOrigin = "legacy" | "build" | "rebuild" | "edit" | "revise";

export interface OutputModel {
  ref: string;
  label: string;
  effort: string | null;
}

export interface ArtifactProvenance {
  schemaVersion: number;
  generator: string;
  workspaceId: string;
  knowledgeBaseId: string;
  knowledgeBaseQuestion: string;
  acceptedOnly: boolean;
  acceptedUnitIds: string[];
  revisionIds: string[];
  /** Version 2 (agents) only: what was asked, and which model wrote it (none for typed edits). */
  kind?: OutputKind;
  style?: string | null;
  audience?: ArtifactAudience;
  brief?: string;
  origin?: OutputOrigin;
  model?: OutputModel | null;
  /** Made by a skill: which, the approach it followed, and a deck's use. */
  skill?: SkillRun | null;
  approach?: OutputApproach | null;
  use?: DeckUse | null;
  length?: OutputLength | null;
  language?: string | null;
  conversationId?: string | null;
  conversationTitle?: string | null;
  /** The instruction which produced this version. */
  request?: string | null;
  /** Made by the Artifacts agent: what it told the user, and the parts this version changed. */
  reply?: string | null;
  changes?: ArtifactChange[] | null;
  searched?: SearchedHit[];
  keyResultsUsed?: UsedKeyResult[];
  creationPlan?: ApprovedCreationPlan | null;
  creationVersionId?: string | null;
  preferences?: PlanPreferences | null;
}

/** What a deck is for: a talk (few words, speaker notes) or reading on its own. */
export type DeckUse = "talk" | "read";

/** A web result a skill added to the chosen material, and what for. */
export interface OutputSupplement {
  title: string;
  url: string;
  /** background, comparison, update or third_party. */
  role: string;
  why: string;
  sourceId?: string | null;
  origin?: "library_supplement" | "web_supplement";
}

/** What a skill decided before planning: shown above the outline, and editable. */
export interface OutputApproach {
  question: string;
  answer: string;
  /** Who it is for, and what they should be able to do after. */
  purpose: string;
  /** How it unfolds (what, why, how, guide, which, change, learn). */
  structure: string;
  structureReason: string;
  /** A deck's number of slides. */
  pages: number | null;
  supplements: OutputSupplement[];
  /** What the material cannot answer. */
  gaps: string[];
  /** "studio": made by the studio method, which also keeps what it understood and planned. */
  method?: "studio" | string;
  memo?: StudioMemo | null;
  storyline?: { title: string; subtitle?: string; slides?: Array<{ title: string; layout?: string; job?: string }>; sections?: Array<{ heading: string; job?: string }> } | null;
  reviews?: StudioReview[] | null;
  /** The memo's source numbers (as a string) -> the number the text cites them by. */
  refMap?: Record<string, number> | null;
  /** A deck made to explain a study ("explain_study" in purpose): why, and its argument. */
  purposeReason?: string | null;
  studyMap?: StudyMap | null;
  figureReadings?: FigureReading[] | null;
  /** What this deck could not check or still has open, in plain words. */
  limitations?: string[] | null;
  /** The scientific review's outcome: ready, delivered with open problems, or not reviewed. */
  reviewStatus?: "ready" | "open_problems" | "unavailable" | null;
}

/** The study's argument, as the studio understood it before planning a scientific deck. */
export interface StudyMap {
  title?: string;
  question: string;
  prior_gap?: string;
  contribution: string;
  study_type?: string;
  claims: Array<{ claim: string; central?: boolean; refs: number[]; limits?: string[] }>;
  limitations?: string[];
  open_questions?: string[];
}

/** What a vision model read in one source figure's pixels. */
export interface FigureReading {
  asset_id: string;
  shows: string;
  key_observation?: string;
  legible: boolean;
  uncertain?: string[];
}

/** What the studio found worth saying, before it planned. */
export interface StudioMemo {
  answer: string;
  insights: Array<{ claim: string; so_what?: string; refs: number[] }>;
  facts?: Array<{ fact: string; value?: string; compared_to?: string; refs: number[] }>;
  tensions?: Array<{ issue: string; refs: number[] }>;
  questions?: string[];
  title?: string;
}

/** The critic's look at a storyline. */
export interface StudioReview {
  round?: number;
  understood: string;
  verdict: string;
  problems: Array<{ where?: string; problem: string; fix?: string }>;
}

/** The skill a version was made by, and the steps that failed and were skipped. */
export interface SkillRun {
  name: string;
  version: number;
  skipped: Array<{ step: string; label: string; reason: string }>;
  /** The studio's steps, in order, with how long each took. */
  trail?: Array<{ step: string; state: string; detail: string; seconds: number }>;
  renderCheck?: SlideRenderCheck | null;
  visualReview?: SlideVisualReview | null;
  outlineReview?: {
    outlineFingerprint: string;
    status?: string;
    repaired?: boolean;
    requirements?: Array<{ requirement: string; basis: "brief" | "inferred"; cards: number[]; slides: number[]; reason: string }>;
    issues: Array<{ section: number; problem: string; fix: string; severity: string }>;
    coverage: Array<{ card: number; claim: string; refs: number[]; scope: string; slides: number[]; reason: string }>;
  } | null;
}

export interface SlideRenderCheck {
  version: number; status: "captured" | "unavailable" | "stale";
  candidateHash: string; id?: string; reason?: string; contact?: string; pdf?: string;
  slides?: Array<{ id: string; index: number; image: string; fit: number; overflow: boolean; resolvedFonts: string[] }>;
  pdfCheck?: { status: string; pages: number };
}
export interface SlideVisualFinding {
  slideId: string; blockId: string | null; severity: "error" | "advice";
  problem: string; correction: string; route: "layout" | "write" | "plan";
}
export interface SlideVisualReview {
  version: number; candidateHash: string;
  status: "clean" | "repaired" | "needs_review" | "unavailable" | "stale";
  imageReview: string; reason?: string; calls: number; repairCycles: number;
  repairedSlides: string[]; findings: SlideVisualFinding[];
  history: Array<{ snapshotId: string; candidateHash: string }>;
}

/** What an output is built from: the whole library, or a hand-picked mix. */
export interface OutputScope {
  mode: "library" | "selection";
  sourceIds: string[];
  unitIds: string[];
  sessionIds: string[];
}

export interface SlideDesign {
  intent: string;
  visual: string;
  composition: "standard" | "split" | "spotlight";
  emphasis: string;
  notes: string;
  layout?: string | null;
}

export interface OutlineItem {
  heading: string;
  goal: string;
  id?: string;
  notes?: string;
  message?: string;
  question?: string;
  requires?: string[];
  /** A slide's layout, when a skill planned it (compare, flow, bar_chart, …). */
  layout?: string | null;
  /** How this slide follows the preceding slide, when planned. */
  link?: string | null;
  /** A page's editable content design, when one has been prepared. */
  design?: SlideDesign | null;
  /** True when the person chose this layout explicitly. */
  layoutLocked?: boolean;
  /** True when the person chose this page design explicitly. */
  designLocked?: boolean;
  /** True after one design attempt, including a recorded failure. */
  designAttempted?: boolean;
}

/** What the Checker found in a sentence. */
export interface OutputIssue {
  claim: string;
  /** "unsupported": its passages do not state it. "unverified": from the model's own knowledge, no source found. "unsourced": no source cited. "contradicted": left out because sources disagree. */
  verdict: "unsupported" | "unverified" | "unsourced" | "contradicted" | "unchecked";
  note: string;
}

export interface OutputSection {
  index: number;
  heading: string;
  /** The Checker has looked at the section as it reads now. */
  checked: boolean;
  issues: OutputIssue[];
  coverage?: {
    status: string;
    considered: number;
    checked: number;
    unchecked: number;
    audit?: { status: string };
    support?: { status: string; unchecked: number };
  } | null;
}

export interface ArtifactSummary {
  id: string;
  workspaceId: string;
  knowledgeBaseId: string;
  lineageId: string;
  versionNumber: number;
  supersedesArtifactId: string | null;
  format: ArtifactFormat;
  audience: ArtifactAudience;
  title: string;
  contentHash: string;
  manifestHash: string;
  acceptedUnitIds: string[];
  unitCount: number;
  createdAt: string;
  kind: OutputKind;
  /** Stored type ID or legacy style. */
  style: string | null;
  /** Display label resolved by the service. */
  outputType: string;
  origin: OutputOrigin;
  conversationId?: string | null;
  conversationTitle?: string | null;
  clientRequestId?: string | null;
  request?: string | null;
}

export interface AudioTiming {
  line: number;
  speaker: "A" | "B";
  start: number;
  end: number;
}

export interface ArtifactAudio {
  status: "pending" | "needs_tts" | "error" | "ready";
  contentHash: string;
  audioAssetId: string | null;
  voices: VoicePair | null;
  timings: AudioTiming[];
  error: string | null;
}

export interface Artifact extends ArtifactSummary {
  /** Markdown. A deck's slides are separated by lines that are only "---". */
  content: string;
  unitSnapshots: ArtifactUnitSnapshot[];
  provenance: ArtifactProvenance;
  brief: string;
  outline: OutlineItem[];
  /** The sources the text cites, numbered 1, 2, 3 in the order it first cites them. */
  citations: ConversationCitation[];
  /** What it was built from, as asked; none for a version from the old builder. */
  scope: OutputScope | null;
  inputs: { sources: number; units: number; sessions: number };
  modelLabel: string | null;
  sections: OutputSection[];
  keyResults?: KeyResultJob | null;
  audio?: ArtifactAudio | null;
}

export interface BuildOutputRequest {
  clientRequestId: string;
  model?: string;
  effort?: Effort;
  conversationId?: string;
  conversationTitle?: string;
  kind: OutputKind;
  /** Output type. A report rebuild inherits an omitted style. */
  style?: OutputStyle | null;
  /** Slides only: the visual theme to retain when rebuilding an existing deck. */
  theme?: "classic" | "briefing" | "editorial" | "keynote" | "paper" | "ink" | "brand";
  designVersion?: 0 | 1;
  audience: ArtifactAudience;
  brief?: string;
  length?: OutputLength | null;
  language?: string | null;
  title?: string;
  scope: OutputScope;
  /** The headings, goals and order for a Studio rebuild. */
  outline?: Pick<OutlineItem, "id" | "heading" | "goal">[];
  /** Makes it the next version of an existing output. */
  supersedesArtifactId?: string;
  /** A deck's use. New decks default to a talk. */
  use?: "auto" | DeckUse;
  /** The web may be searched to add to the chosen material (when it is set up). */
  web?: boolean;
}

/** Draw every slide of a deck again in another style (the words stay as they are). Streams like a visual review and ends with the next version. */
export interface RestyleSlidesRequest {
  clientRequestId: string;
  style: "light" | "dark" | "bold";
  model?: string;
  effort?: string;
  conversationId?: string;
  conversationTitle?: string;
}

export interface EditOutputRequest {
  clientRequestId: string;
  content: string;
}

/** The Artifacts agent's conversations, kept on the backend. Whose a line of the brief is: "you" said it in a message, "edited" was typed in the panel, "guessed" is the agent's. */
export type ArtifactMark = "you" | "guessed" | "edited";

export interface ArtifactLine {
  text: string;
  mark: ArtifactMark;
}

/** What the conversation is for. */
export interface ArtifactBrief extends PlanPreferences {
  goal: ArtifactLine | null;
  audience: ArtifactLine | null;
  constraints: ArtifactLine[];
  open: ArtifactLine[];
}

/** What the brief says about one artifact. */
export interface ArtifactSpec {
  kind: OutputKind;
  /** A deck's: "talk" or "read". */
  use: ArtifactLine | null;
  length: ArtifactLine | null;
  outputType: ArtifactLine | null;
}

/** The brief, and the spec of the artifact being worked on (none before there is one). */
export interface ArtifactBriefState {
  brief: ArtifactBrief;
  spec: ArtifactSpec | null;
}

/** Where a part stands. Out of date is computed from what the part was written from, never remembered. */
export type ArtifactPartState = "ok" | "not_written" | "out_of_date" | "not_checked";
export type ArtifactStepState = "ok" | "not_written" | "out_of_date";

export interface ArtifactPart {
  /** Counted from 1. */
  position: number;
  itemId: string;
  heading: string;
  layout: string;
  state: ArtifactPartState;
  /** Why it is out of date, in words. */
  why: string;
}

export interface ArtifactStep {
  state: ArtifactStepState;
  why: string;
}

/** One artifact of a conversation: its version, spec, and what is out of date in it. */
export interface ArtifactWork {
  /** The lineage id ("draft_…" before the first save). */
  key: string;
  kind: OutputKind;
  title: string;
  versionId: string | null;
  spec: ArtifactSpec;
  approach: ArtifactStep;
  outline: ArtifactStep;
  parts: ArtifactPart[];
  pending?: ArtifactPending | null;
  /** The stored Setup inputs for an interrupted work from before plans. */
  options?: PlanOptions | null;
  plan?: WorkPlan | null;
}

export interface ArtifactConversationMessage {
  id: string;
  role: "user" | "assistant";
  /** user: message | answer | start | continue | rebuild. assistant: question | answer | result | reply | paused | stopped | failed. */
  kind: string;
  text: string;
  /** The user's focus; the agent's options, changes, steps or error. "imported": the turn came from a device or an earlier version. */
  payload: Record<string, unknown>;
  artifactId: string | null;
  clientRequestId: string | null;
  createdAt: string;
}

/** A question the agent asked and is waiting on. */
export interface ArtifactPending {
  question: string;
  options: string[];
  messageId: string;
}

export interface ArtifactConversationSummary {
  id: string;
  title: string;
  updatedAt: string;
  artifactCount: number;
  /** The agent asked a question and has not had its answer. */
  waiting: boolean;
  outputType: string | null;
  shape: OutputKind | null;
  lineageId: string | null;
  lastTurn: ArtifactLastTurn | null;
  studioWorks?: StudioWorkSummary[];
}

export interface ArtifactConversationDetail extends ArtifactConversationSummary {
  scope: OutputScope;
  refinementScopes?: Record<string, OutputScope>;
  brief: ArtifactBrief;
  messages: ArtifactConversationMessage[];
  works: ArtifactWork[];
  /** The key of the work being worked on. */
  active: string | null;
  pending: ArtifactPending | null;
  archived: boolean;
  createdAt: string;
  editVersion?: number;
}

export interface CreateArtifactConversationRequest {
  /** A device's conversation keeps its id; asking again for an id that exists returns it. */
  id?: string;
  title?: string;
  scope?: OutputScope;
}

export interface UpdateArtifactConversationRequest {
  title?: string;
  scope?: OutputScope;
  targetLineageId?: string;
  archived?: boolean;
}

/** What the user typed in the Brief panel. A field left out stays, empty text clears it, a list is the whole new list. */
export interface EditArtifactBriefRequest {
  goal?: string;
  audience?: string;
  constraints?: string[];
  open?: string[];
  emphasize?: PlanLine[];
  avoid?: PlanLine[];
  /** Belongs to the artifact being worked on. */
  spec?: { use?: string; length?: string; outputType?: OutputTypeId | "" };
}

/** One turn of a conversation a device kept: what was asked and how it ended. */
export interface ImportedArtifactTurn {
  id?: string;
  instruction: string;
  status: "running" | "saved" | "failed" | "stopped" | "interrupted";
  artifactId?: string | null;
  createdAt?: string;
  error?: string | null;
}

export interface ImportedArtifactConversation {
  id: string;
  title?: string;
  scope?: OutputScope;
  createdAt?: string;
  turns: ImportedArtifactTurn[];
}

export interface ImportArtifactConversationsRequest {
  conversations: ImportedArtifactConversation[];
}

/** What the user points at in a message to the Artifacts agent. */
export interface ArtifactFocus {
  /** The part, counted from 1 as the map shows it. */
  section?: number;
  /** Text selected in it. */
  quote?: string;
  /** False: the part is only the one on screen. */
  selected?: boolean;
}

export interface BuildTurnInput {
  type: OutputTypeId;
  focus?: string;
  audience?: ArtifactAudience;
  length?: OutputLength | null;
  language?: string | null;
  voices?: VoicePair;
  use?: DeckUse | null;
  theme?: "classic" | "briefing" | "editorial" | "keynote" | "paper" | "ink" | "brand" | null;
  web?: boolean;
  title?: string | null;
  scope?: OutputScope;
  outline?: OutlineItem[] | null;
  designVersion?: 0 | 1 | null;
}

export interface ArtifactLastTurn {
  kind: string;
  error: string | null;
  build: BuildTurnInput | null;
  createdAt: string;
}

/** One conversation turn. A build goes straight to Studio with its explicit options. */
export interface SavedArtifactTurnInput {
  clientRequestId: string;
  kind?: "message" | "answer" | "start" | "continue" | "rebuild" | "build";
  /** Optional for structured actions. */
  text?: string;
  focus?: ArtifactFocus;
  rebuild?: { artifactId: string; outline: OutlineItem[] };
  build?: BuildTurnInput;
  targetLineageId?: string;
  model?: string;
  effort?: Effort;
  /** The web may be searched for this message (when it is set up). */
  web?: boolean;
}

export type PlanLine = { id: string; text: string };
export type PreferenceLine = PlanLine & { mark: ArtifactMark };
export type PlanPreferences = { emphasize: PreferenceLine[]; avoid: PreferenceLine[] };

export type PlanPartEdit = {
  id: string;
  heading: string;
  goal: string;
  layout: string | null;
  notes: string;
};

export type PlanPart = Omit<OutlineItem, keyof PlanPartEdit> & PlanPartEdit & {
  refs?: number[];
  requiredRefs?: number[];
  editedFields?: Array<"heading" | "goal" | "layout" | "notes">;
};

export type PlanCountEdit = { mode: "auto" } | { mode: "target" | "exact"; value: number };
export type PlanCount = { mode: "auto" | "target" | "exact"; value: number };

export interface PlanOptions {
  type: OutputTypeId;
  scope: OutputScope;
  focus: string;
  title: string | null;
  audience: ArtifactAudience;
  length: OutputLength | null;
  language: string | null;
  use: DeckUse | null;
  theme: NonNullable<BuildTurnInput["theme"]> | null;
  designVersion: 0 | 1 | null;
  voices: VoicePair | null;
  web: boolean;
  model: string | null;
  effort: Effort | null;
}

export type PlanSetup = Pick<PlanOptions, "type" | "scope">
  & Partial<Omit<PlanOptions, "type" | "scope">>
  & { emphasize?: PlanLine[]; avoid?: PlanLine[] };

export interface PlanProposal {
  title: string;
  summary: string;
  angle: string;
  coverage: PlanLine[];
  count: PlanCount;
  targetMinutes: number | null;
}

export interface PlanDraft { proposal: PlanProposal; outline: PlanPart[] | null }

export type PlanStatus = "planning" | "needs_answer" | "ready" | "generating" | "failed" | "saved";
export type PlanQuestion = ArtifactPending & { planId: string; planRevision: string };

export type PlanAttempt = {
  requestId: string;
  phase: "plan" | "generate";
  state: "running" | "stopped" | "failed" | "interrupted";
  detail: string | null;
};

export interface WorkPlan {
  planId: string;
  planRevision: string;
  planStatus: PlanStatus;
  basis: "assistant" | "user_edited";
  blocker: string | null;
  options: PlanOptions;
  preferences: PlanPreferences;
  proposal: PlanProposal | null;
  outline: PlanPart[] | null;
  pending: PlanQuestion | null;
  attempt: PlanAttempt | null;
  approvedRevision: string | null;
}

export interface StudioWorkSummary {
  workKey: string;
  planId: string | null;
  planRevision: string | null;
  type: OutputTypeId;
  title: string;
  status: PlanStatus;
  basis: WorkPlan["basis"];
  versionId: string | null;
  lineageId: string | null;
  updatedAt: string;
  attempt: PlanAttempt | null;
}

export interface WorkPlanPatch {
  baseEditVersion: number;
  options?: Partial<Omit<PlanOptions, "type">>;
  emphasize?: PlanLine[];
  avoid?: PlanLine[];
  outline?: PlanPartEdit[];
  coverage?: PlanLine[];
  count?: PlanCountEdit;
}

export type PlanAnswer =
  | { type: "choice"; index: number }
  | { type: "text"; text: string }
  | { type: "use_settings" };

export type CreationTurn = { clientRequestId: string; planId: string } & (
  | { kind: "plan"; setup: PlanSetup; initialOutline?: PlanPartEdit[] }
  | { kind: "plan"; planRevision: string; text?: string }
  | { kind: "answer"; planRevision: string; questionMessageId: string; answer: PlanAnswer }
  | { kind: "approve"; planRevision: string }
);

type IndexedCreationTurn<T = CreationTurn> = T extends CreationTurn
  ? T & { [Key in Exclude<keyof SavedArtifactTurnInput, keyof T>]?: never }
  : never;

// Round 1's saved sender spreads an Omit before attaching its request ID.
type SavedTurnEnvelope = Omit<SavedArtifactTurnInput, "kind"> & {
  kind?: SavedArtifactTurnInput["kind"] | CreationTurn["kind"];
};

export type ArtifactTurnInput = SavedTurnEnvelope | IndexedCreationTurn;

export interface ApprovedCreationPlan extends PlanDraft {
  planId: string;
  revision: string;
  approvalMessageId: string;
  approvedAt: string;
  materialKey: string;
  options: PlanOptions;
  preferences: PlanPreferences;
}

/** One thing a saved version changed. `position` is in the new version (null for a part that was removed), `was` in the one before (null for a new part). */
export interface ArtifactChange {
  position: number | null;
  was: number | null;
  heading: string;
  what: "added" | "rewritten" | "edited" | "deleted" | "moved";
  note: string;
}

export interface ArtifactQuestion {
  text: string;
  options: string[];
}

/** How a turn ended: the `done` event of a message. */
export interface ArtifactTurnOut {
  outcome: "asked" | "answered" | "saved" | "replied" | "paused" | "planned";
  reply: string;
  question: ArtifactQuestion | null;
  /** The version a turn saved. */
  artifact: Artifact | null;
  changes: ArtifactChange[];
  /** The stored reply, if this version has one. */
  message: ArtifactConversationMessage | null;
  plan?: WorkPlan | null;
  editVersion?: number | null;
}

/** What the agent reports while it works on a message (besides the skill's own events: outline, section, text, step, stage and approach). */
export type ArtifactAgentEvent =
  | { type: "turn"; conversationId: string; messageId: string }
  | { type: "plan"; conversationId: string; workKey: string; editVersion: number; plan: WorkPlan }
  | ({ type: "brief" } & ArtifactBriefState)
  | { type: "decision"; actions: Array<{ id: string; do: string; label: string }> }
  | { type: "action"; id: string; state: "running" | "done" | "failed" | "skipped"; label: string; note: string }
  | { type: "question"; text: string; options: string[] }
  /** Pieces of an answer as it is written. */
  | { type: "reply"; text: string };

export interface KnowledgeSearchResult {
  id: string;
  knowledgeBaseId: string | null;
  kind: "knowledge_unit" | "source" | "session" | "note";
  title: string;
  snippet: string;
  meta: string;
  updatedAt: string;
  sourceSessionId: string | null;
  sourceMessageId: string | null;
}

export type HomeRowKind =
  | "chat"
  | "output"
  | "capture"
  | "key_result"
  | "library"
  | "saved_answer";

export type HomeSearchKind =
  | "all"
  | "library"
  | "source"
  | "note"
  | "chat"
  | "output"
  | "key_result"
  | "saved_answer";

export interface HomeLibraryRef {
  id: string;
  title: string;
}

export type HomeTarget =
  | { kind: "home_chat"; sessionId: string; messageId?: string | null }
  | { kind: "library_chat"; libraryId: string; sessionId: string; answerId?: string | null }
  | {
      kind: "output";
      libraryId: string;
      conversationId?: string | null;
      typeId?: string | null;
      lineageId?: string | null;
      artifactId?: string | null;
      planId?: string | null;
    }
  | { kind: "item"; itemType: "source" | "note"; id: string }
  | { kind: "key_result"; libraryId: string; resultId: string }
  | { kind: "library"; libraryId: string }
  | {
      kind: "saved_answer";
      libraryId: string;
      unitId: string;
      sessionId?: string | null;
      answerId?: string | null;
    };

export interface HomeRow {
  kind: HomeRowKind;
  id: string;
  title: string;
  preview: string;
  previewKind: "summary" | "excerpt" | "status";
  at: string;
  libraries: HomeLibraryRef[];
  detail: string;
  state?: string | null;
  sourceKind?: SourceKind | null;
  meta?: string | null;
  target: HomeTarget;
}

export interface HomeInboxSummary {
  unfiled: number;
  needsReview: number;
  total: number;
  latestTitle: string | null;
}

export interface HomeSectionIssue {
  section: "chats" | "outputs" | "captures" | "key_results" | "inbox" | "feeds";
  message: string;
}

export interface HomeSummary {
  workspaceId: string;
  asOf: string;
  chats: HomeRow[];
  outputs: HomeRow[];
  captures: HomeRow[];
  keyResults: HomeRow[];
  inbox: HomeInboxSummary;
  issues: HomeSectionIssue[];
  feedsUnread: number;
  feedsSubscribed: number;
}

export interface HomeMatchSegment {
  text: string;
  match: boolean;
}

export interface HomeSearchMatch {
  field: "title" | "body" | "passage" | "summary" | "plan" | "sentence";
  method: "exact" | "keyword" | "semantic" | "hybrid";
  locator: string | null;
  segments: HomeMatchSegment[];
}

export interface HomeSearchHit {
  row: HomeRow;
  match: HomeSearchMatch;
}

export interface HomeSearchResponse {
  query: string;
  items: HomeSearchHit[];
  hasMore: boolean;
  indexState: "ready" | "indexing" | "lexical_only";
  countsByKind: Partial<Record<Exclude<HomeSearchKind, "all">, number>>;
}

export type FeedAdapterKind =
  | "rss_atom"
  | "page_links"
  | "sitemap"
  | "rsshub"
  | "arxiv"
  | "pubmed"
  | "web_watch"
  | "europe_pmc"
  | "openalex"
  | "sec_edgar"
  | "google_news"
  | "trending";
export type FeedPreviewAdapterKind = "auto" | FeedAdapterKind;
export type FeedCategory =
  | "articles"
  | "news"
  | "papers"
  | "trending"
  | "media"
  | "discussions"
  | "releases";
export type FeedItemState = "unread" | "read" | "dismissed";
export type FeedLanguage = "zh" | "en" | "other";
export type FeedTargetLanguage = "zh" | "en";
export type FeedDisplayMode = "original" | "bilingual" | "translated";
export type FeedViewMode = "magazine" | "split";
export type FeedRetryKind = "publisher" | "automatic";
export type FeedHeatKind = "points" | "comments" | "replies" | "upvotes" | "searches" | "views";
export type FeedDepth = "unknown" | "link" | "snippet" | "summary" | "abstract" | "body" | "record";
export type FeedReaderCapability = "none" | "web" | "arxiv_html" | "pmc_jats";
export type FeedReaderPolicy = "manual" | "on_open";
export type FeedDomain =
  | "medicine"
  | "research_ai"
  | "finance_macro"
  | "chinese_finance_tech"
  | "trending";
export type FeedAuthority = "primary" | "journal" | "index" | "newsroom";
export type FeedRunMark = "strong" | "em" | "code" | "sub" | "sup";

export interface FeedInlineLinkOut {
  text: string;
  url: string;
}

/** Half-open Unicode scalar offsets in the containing text or list item. */
export interface FeedInlineRunOut {
  start: number;
  end: number;
  marks: FeedRunMark[];
  href: string | null;
}

export interface FeedContentBlockOut {
  kind: "heading" | "paragraph" | "quote" | "list" | "code" | "image" | "table";
  text: string;
  level: number | null;
  items: string[];
  ordered: boolean;
  runs: FeedInlineRunOut[];
  itemRuns: FeedInlineRunOut[][];
  caption: string | null;
  headers: string[];
  rows: string[][];
  url: string | null;
  alt: string | null;
  links: FeedInlineLinkOut[];
}

export interface FeedTranslatedBlockOut {
  index: number;
  text: string | null;
  items: string[] | null;
  caption: string | null;
  headers: string[] | null;
  rows: string[][] | null;
}

export interface FeedTranslationOut {
  itemId: string;
  sourceDigest?: string | null;
  scope: "card" | "article";
  targetLanguage: FeedTargetLanguage;
  sourceLanguage: FeedLanguage | null;
  title: string | null;
  summary: string | null;
  blocks: FeedTranslatedBlockOut[];
  model: string;
  truncated: boolean;
  cached: boolean;
  createdAt: string;
}

export interface FeedCardTranslationBatchInput {
  itemIds: string[];
  targetLanguage: FeedTargetLanguage;
  expectedDigests?: Record<string, string>;
}

export interface FeedCardTranslationBatchOut {
  translations: FeedTranslationOut[];
  skippedIds: string[];
}

export interface FeedArticleTranslationInput {
  source?: "feed" | "reader";
  targetLanguage: FeedTargetLanguage;
  expectedVersion?: string | null;
  expectedContentDigest?: string | null;
}

export interface FeedPreferencesOut {
  readingLanguage: FeedTargetLanguage | null;
  displayMode: FeedDisplayMode;
  viewMode: FeedViewMode;
}

export interface FeedPreferencesInput {
  readingLanguage?: FeedTargetLanguage | null;
  displayMode?: FeedDisplayMode | null;
  viewMode?: FeedViewMode | null;
  clearReadingLanguage?: boolean;
}

export interface FeedGroupOut {
  id: string;
  name: string;
  position: number;
  knowledgeBaseId: string | null;
  libraryTitle: string | null;
  focus: string | null;
  subscriptionCount: number;
  unreadCount: number;
  errorCount: number;
  createdAt: string;
}

export interface FeedGroupCreateInput {
  name: string;
  knowledgeBaseId?: string | null;
  focus?: string | null;
}

export interface FeedGroupUpdateInput {
  name?: string | null;
  position?: number | null;
  knowledgeBaseId?: string | null;
  clearKnowledgeBase?: boolean;
  focus?: string | null;
  clearFocus?: boolean;
}

export interface FeedTrendingOut {
  rank: number | null;
  heatLabel: string | null;
  heatValue: number | null;
  heatKind: FeedHeatKind | null;
  discussionUrl: string | null;
  relatedLinks: FeedInlineLinkOut[];
}

export interface FeedCatalogEntryOut {
  id: string;
  domain: FeedDomain;
  authority: FeedAuthority;
  category: FeedCategory;
  language: FeedLanguage;
  title: string;
  titleZh: string;
  publisher: string;
  description: string;
  descriptionZh: string;
  reason: string;
  expectedDepth: FeedDepth;
  adapter: FeedAdapterKind;
  config: Record<string, unknown>;
  requiresBridge: boolean;
  verifiedAt: string | null;
  refreshIntervalMinutes: number;
}

export interface FeedCatalogOut {
  entries: FeedCatalogEntryOut[];
  bridgeConfigured: boolean;
}

export interface FeedMediaOut {
  kind: "audio" | "video";
  url: string;
  mimeType: string | null;
  durationSeconds: number | null;
  title: string | null;
}

export interface FeedLibraryMatchOut {
  sourceId: string;
  knowledgeBaseId: string | null;
  libraryTitle: string | null;
  inInbox: boolean;
}

export interface FeedPreviewInput {
  adapter?: FeedPreviewAdapterKind;
  config: Record<string, unknown>;
  includeCommonPaths?: boolean;
  allowBridgeRadar?: boolean;
}

export interface FeedSubscriptionInput {
  adapter: FeedAdapterKind;
  config: Record<string, unknown>;
  catalogId?: string | null;
  domain?: FeedDomain | null;
  groupId?: string | null;
  createGroup?: FeedGroupCreateInput | null;
  readerPolicy?: FeedReaderPolicy;
  title?: string | null;
  category?: FeedCategory | null;
  knowledgeBaseId?: string | null;
  refreshIntervalMinutes?: number;
}

export interface FeedSubscriptionUpdateInput {
  title?: string | null;
  readerPolicy?: FeedReaderPolicy | null;
  category?: FeedCategory | null;
  groupId?: string | null;
  clearGroup?: boolean;
  knowledgeBaseId?: string | null;
  clearKnowledgeBase?: boolean;
  config?: Record<string, unknown> | null;
  expectedRevision?: number | null;
  confirmReplace?: boolean;
  refreshIntervalMinutes?: number | null;
  enabled?: boolean | null;
}

export interface FeedSubscriptionOut {
  id: string;
  adapter: FeedAdapterKind;
  category: FeedCategory;
  catalogId: string | null;
  domain: FeedDomain | null;
  groupId: string | null;
  groupName: string | null;
  language: FeedLanguage | null;
  readerPolicy: FeedReaderPolicy;
  title: string;
  config: Record<string, unknown>;
  siteUrl: string | null;
  finalUrl: string | null;
  knowledgeBaseId: string | null;
  libraryTitle: string | null;
  refreshIntervalMinutes: number;
  lastFetchedAt: string | null;
  retryAfter: string | null;
  retryKind: FeedRetryKind | null;
  editVersion: number;
  lastStatus: "idle" | "ok" | "error";
  lastError: string | null;
  skippedEntriesCount: number;
  unreadCount: number;
  enabled: boolean;
  createdAt: string;
  updatedAt: string;
}

export interface FeedDiscoveredLinkOut {
  title: string;
  url: string;
  mediaType: string;
  adapter: FeedAdapterKind;
  category: FeedCategory | null;
  method: string | null;
  note: string | null;
  bridgeOrigin: string | null;
}

export interface FeedPreviewEntryOut {
  title: string;
  url: string;
  language: FeedLanguage | null;
  depth: FeedDepth;
  authors: string[];
  venue: string | null;
  summary: string;
  publishedAt: string | null;
  publishedText: string | null;
  identifiers: string[];
  media: FeedMediaOut[];
  readingMinutes: number | null;
  trending?: FeedTrendingOut | null;
}

export interface FeedPreviewOut {
  adapter: FeedAdapterKind;
  suggestedTitle: string;
  suggestedCategory: FeedCategory;
  discoveryMethod: string | null;
  warning: string | null;
  siteUrl: string | null;
  finalUrl: string | null;
  resolvedConfig: Record<string, unknown>;
  discoveredFeeds: FeedDiscoveredLinkOut[];
  entries: FeedPreviewEntryOut[];
  skippedCount: number;
}

export interface FeedItemSourceOut {
  subscriptionId: string;
  title: string;
  adapter: FeedAdapterKind;
  category: FeedCategory;
  knowledgeBaseId: string | null;
}

export interface FeedItemOut extends FeedPreviewEntryOut {
  id: string;
  canonicalUrl: string;
  host: string;
  pdfUrl: string | null;
  firstSeenAt: string;
  state: FeedItemState;
  bookmarked: boolean;
  versionDigest: string;
  subscriptionIds: string[];
  sources: FeedItemSourceOut[];
  categories: FeedCategory[];
  blocks: FeedContentBlockOut[];
  images: FeedContentBlockOut[];
  hasReaderCache: boolean;
  readerCapability: FeedReaderCapability;
  autoReaderEligible?: boolean;
  autoReaderSubscriptionId?: string | null;
  translation: FeedTranslationOut | null;
  libraryMatches: FeedLibraryMatchOut[];
  extra: Record<string, unknown>;
  confirmedLanguage?: string | null;
}

export interface FeedCountsOut {
  unread: number;
  saved: number;
  all: number;
  byCategory: Partial<Record<FeedCategory, number>>;
}

export interface FeedItemsPageOut {
  items: FeedItemOut[];
  nextCursor: string | null;
  counts: FeedCountsOut;
  hasModel: boolean;
}

export interface FeedRefreshResultOut {
  subscriptionId: string;
  title: string;
  status: "ok" | "unchanged" | "waiting" | "error";
  added: number;
  newUnread: number;
  error: string | null;
  retryAfter: string | null;
  retryKind?: FeedRetryKind | null;
}

export interface FeedRefreshOut {
  refreshed: number;
  added: number;
  newUnread: number;
  updated: number;
  unchanged: number;
  failed: number;
  results: FeedRefreshResultOut[];
}

export interface FeedReaderInput {
  expectedVersion?: string | null;
  mode?: "manual" | "cache_only" | "on_open";
  subscriptionId?: string | null;
}

export interface FeedReaderOut {
  itemId: string;
  contentDigest?: string | null;
  sourceKind: "web" | "arxiv_html" | "pmc_jats";
  language: FeedLanguage | null;
  confirmedLanguage?: string | null;
  url: string;
  finalUrl: string;
  host: string;
  title: string;
  byline: string | null;
  blocks: FeedContentBlockOut[];
  images: FeedContentBlockOut[];
  truncated: boolean;
  cached: boolean;
  wordCount: number;
  readingMinutes: number;
}

export interface FeedItemStateInput {
  itemIds: string[];
  state?: FeedItemState | null;
  bookmarked?: boolean | null;
}

export interface FeedItemImportInput {
  knowledgeBaseId?: string | null;
  expectedVersion?: string | null;
}

export interface FeedItemImportOut {
  itemId: string;
  sourceId: string;
  knowledgeBaseId: string | null;
  status: "imported" | "filed" | "existing";
  note: string | null;
}

export interface FeedItemsAskInput {
  itemIds: string[];
  knowledgeBaseId?: string | null;
  subscriptionId?: string | null;
  groupId?: string | null;
  mode?: "summarize" | "investigate";
  fromBrief?: boolean;
  prompt?: string | null;
  expectedVersions?: Record<string, string> | null;
}

export interface FeedItemsAskOut {
  knowledgeBaseId: string | null;
  prompt: string;
  sourceIds: string[];
  urls: string[];
  feedContext?: string | null;
}

export interface FeedOpmlImportInput {
  xml: string;
  knowledgeBaseId?: string | null;
  refreshIntervalMinutes?: number;
}

export interface FeedOpmlImportOut {
  added: number;
  existing: number;
  skipped: number;
  errors: string[];
}

export type FeedImportFormat = "gunther.feeds.pack" | "opml";

export interface FeedImportGroupOut {
  name: string;
  focus: string | null;
  status: "new" | "existing";
  existingHasFocus: boolean;
  existingFocus: string | null;
}

export interface FeedImportItemOut {
  index: number;
  adapter: string;
  title: string;
  group: string | null;
  category: string | null;
  domain: string | null;
  catalogId: string | null;
  readerPolicy: FeedReaderPolicy;
  refreshIntervalMinutes: number;
  enabled: boolean;
  config: Record<string, unknown>;
  status: "add" | "added" | "existing" | "invalid";
  reason: string | null;
  notice: string | null;
  needsBridge: boolean;
  duplicateOfIndex?: number | null;
}

export interface FeedExportOut {
  content: string;
  omittedCount: number;
  redactedCount: number;
}

export interface FeedImportPreviewInput {
  content: string;
  knowledgeBaseId?: string | null;
}

export interface FeedImportPreviewOut {
  format: FeedImportFormat;
  groups: FeedImportGroupOut[];
  items: FeedImportItemOut[];
  addCount: number;
  existingCount: number;
  invalidCount: number;
  rsshubConfigured: boolean;
  bridgeRevision: string | null;
  warnings: string[];
}

export interface FeedImportCommitInput {
  content: string;
  selectedIndices?: number[] | null;
  knowledgeBaseId?: string | null;
  bridgeRevision?: string | null;
}

export interface FeedImportCommitOut {
  format: FeedImportFormat;
  added: number;
  existing: number;
  skipped: number;
  groupsCreated: number;
  items: FeedImportItemOut[];
  warnings: string[];
}

export interface FeedBridgeSettingsOut {
  url: string;
  hasAccessKey: boolean;
  accessKeyHint: string | null;
  radarEnabled: boolean;
}

export interface FeedBridgeSettingsInput {
  url?: string;
  accessKey?: string | null;
  clearAccessKey?: boolean;
  radarEnabled?: boolean;
}

export interface FeedBridgeTestOut {
  ok: boolean;
  message: string;
  radarAvailable: boolean;
}

export type FeedSignalLevel = "high" | "normal" | "low";

export interface FeedGroupBriefInput {
  language?: FeedTargetLanguage;
  force?: boolean;
}

export interface FeedBriefClusterOut {
  id: string;
  headline: string;
  summary: string;
  whyItMatters: string;
  itemIds: string[];
}

export interface FeedBriefCitationOut {
  id: string;
  title: string;
  publisher: string | null;
  url: string;
  publishedAt: string | null;
  versionDigest?: string | null;
}

export interface FeedGroupBriefOut {
  groupId: string;
  generatedAt: string;
  fromCache: boolean;
  model: string;
  language: FeedTargetLanguage;
  itemCount: number;
  overview: string;
  clusters: FeedBriefClusterOut[];
  citations: FeedBriefCitationOut[];
}

export interface FeedSetupPlanInput {
  goal: string;
  language?: FeedTargetLanguage;
}

export interface FeedSetupPlanItemOut {
  kind: "catalog" | "watch";
  catalogId: string | null;
  adapter: FeedAdapterKind;
  config: Record<string, unknown>;
  title: string;
  category: FeedCategory;
  reason: string;
  alreadyFollowed: boolean;
}

export interface FeedSetupPlanOut {
  model: string;
  groupName: string;
  groupFocus: string | null;
  items: FeedSetupPlanItemOut[];
}

export interface FeedGroupTriageInput {
  itemIds: string[];
  language?: FeedTargetLanguage;
  cachedOnly?: boolean;
}

export interface FeedItemSignalOut {
  itemId: string;
  signal: FeedSignalLevel;
  reason: string;
  fromCache: boolean;
}

export interface FeedGroupTriageOut {
  groupId: string;
  model: string | null;
  scoredAt: string | null;
  scores: FeedItemSignalOut[];
}

export interface LectureSummary {
  overview: string;
  keyPoints: string[];
  actionItems: string[];
  openQuestions: string[];
  terms: string[];
  /** The model that wrote it, e.g. "DeepSeek · Flash". */
  engine: string;
}

export interface CreateLectureSummaryInput {
  title: string;
  transcript: string;
  durationSeconds: number;
}

export interface RecordingAsset {
  id: string;
  fileName: string;
  contentType: string;
  sizeBytes: number;
  storedAt: string;
}

/** Transcribing a recording again from its saved audio (`GET`/`POST /recordings/{id}/transcribe-again`). */
export interface TranscribeAgainStatus {
  /** `idle` until the button is pressed; `waiting` while another recording is being transcribed; `stopped` after Stop. */
  state: "idle" | "waiting" | "running" | "done" | "failed" | "stopped";
  heardMs: number;
  totalMs: number;
  error: string | null;
}

/** What Gunther is working on in the background (`GET /activity`), shown in the top bar. */
export type ActivityKind = "transcribe" | "output" | "answer" | "overview" | "key_results";
export type ActivityState = "waiting" | "running" | "done" | "failed";

/** The page an activity row opens. */
export interface OutputActivityOpen {
  view: "library";
  libraryId: string;
  tab: "outputs";
  conversationId?: string | null;
  typeId?: string | null;
  lineageId?: string | null;
  artifactId?: string | null;
  planId?: string | null;
}

export type ActivityOpen =
  | { view: "item"; itemType: "source"; id: string }
  | { view: "library"; libraryId: string; tab: "ask"; sessionId?: string | null }
  | OutputActivityOpen
  | { view: "home"; sessionId: string };

export interface ActivityItem {
  /** `transcribe:<recording id>` | `output-conv:<conversation id>` | `output-lineage:<lineage id>` | `answer:<session id>` */
  id: string;
  kind: ActivityKind;
  /** The words for its state: "Building slides" → "Slides ready" / "Couldn't build slides". */
  title: string;
  /** What it is about: the recording's title, the library's title, the question. */
  about: string;
  state: ActivityState;
  /** 0..1 for measured progress. Output runs use stage labels in detail. */
  progress: number | null;
  /** One line such as "5:02 of 12:00 heard" or "Checking every claim · 3 of 7 slides checked". */
  detail: string;
  /** Plain words, only when failed. */
  error: string | null;
  /** ISO 8601 UTC. */
  startedAt: string;
  endedAt: string | null;
  open: ActivityOpen | null;
  /** True only while waiting/running and a stop exists. */
  canStop: boolean;
}

export interface ActivityList {
  version: number;
  items: ActivityItem[];
}

export type RecordingStatus = "capturing" | "completed" | "failed";
export type RecordingContext = "lecture" | "meeting" | "memo";

export interface RecordingMoment {
  seconds: number;
  label: string;
}

export interface RecordingCheckpointInput {
  expectedRevision: number;
  transcript: string;
  /** The desktop's live transcript (sentences, check windows, paragraphs); at most 2 MB. */
  transcriptSegments?: Record<string, unknown> | null;
  durationSeconds: number;
  moments: RecordingMoment[];
  recordingContext: RecordingContext;
  knowledgeBaseId: string | null;
}

export interface RecordingRecoveryMetadata {
  canResume: boolean;
  audioAvailable: boolean;
  nextExpectedSequence: number;
  checkpointRevision: number;
  checkpointedAt: string | null;
}

/** Durable server-side state returned by recording session endpoints. */
export interface RecordingSession extends RecordingAsset {
  title: string;
  status: RecordingStatus;
  nextExpectedSequence: number;
  transcript: string;
  /** Null for recordings made before paragraphs were kept. */
  transcriptSegments: Record<string, unknown> | null;
  durationSeconds: number;
  moments: RecordingMoment[];
  recordingContext: RecordingContext;
  knowledgeBaseId: string | null;
  checkpointRevision: number;
  checkpointedAt: string | null;
  recovery: RecordingRecoveryMetadata;
  createdAt: string;
  updatedAt: string;
  completedAt: string | null;
}

/** Metadata a client sends alongside one idempotent audio chunk. */
export interface RecordingChunkIdentity {
  sequence: number;
  checksum: string;
}

export const createKnowledgeProposalSchema = z.object({
  title: z.string().trim().min(1).max(160).optional(),
  targetChapterId: z.string().max(160).nullable().optional(),
});
export type CreateKnowledgeProposalInput = z.infer<typeof createKnowledgeProposalSchema>;

export const updateKnowledgeProposalSchema = z.object({
  status: z.enum(["pending", "accepted", "held", "rejected"]),
  reason: z.string().trim().max(500).optional(),
});
export type UpdateKnowledgeProposalInput = z.infer<typeof updateKnowledgeProposalSchema>;

export interface ToolRuntimeStatusOut {
  available: boolean;
  runnerPath: string | null;
  runnerAvailable: boolean;
  uvPath: string | null;
  pythonPath: string | null;
  runtimeDir: string;
  starterReady: boolean;
  starterPackages: string[];
  containmentMode: string;
  containmentOk: boolean;
  detail: string;
  diskBytes: number;
}

export interface ToolDeliverableOut {
  artifactId?: string | null;
  runId: string;
  name: string;
  mediaType: string;
  sizeBytes: number;
  sha256: string;
  downloadUrl: string;
  preview: Record<string, unknown> | null;
}

export interface ToolRunOut {
  id: string;
  sessionId: string | null;
  messageId: string | null;
  knowledgeBaseId: string | null;
  toolName: string;
  originKind: "python" | "web" | "folder" | "command" | "mcp" | "organize" | "save";
  status: "running" | "paused" | "completed" | "failed" | "stopped" | "uncertain";
  inputManifest: Array<Record<string, unknown>>;
  codeText: string | null;
  codeHash: string | null;
  lockHash: string | null;
  args: Record<string, unknown>;
  receipt: Record<string, unknown>;
  stdoutExcerpt: string;
  stderrExcerpt: string;
  outputManifest: Array<Record<string, unknown>>;
  wallMs: number;
  parentRunId: string | null;
  createdAt: string;
  finishedAt: string | null;
}

export type ToolApprovalKind =
  | "packages" | "packages_lookup" | "save_library" | "export_folder"
  | "web_url" | "web_search" | "command" | "mcp_call" | "organize";

export interface ToolApprovalOut {
  id: string;
  sessionId: string | null;
  knowledgeBaseId: string | null;
  runId: string | null;
  kind: ToolApprovalKind;
  status: "pending" | "approved" | "rejected" | "expired" | "consumed";
  title: string;
  summary: string;
  payload: Record<string, unknown>;
  payloadDigest: string;
  batchId: string | null;
  createdAt: string;
  resolvedAt: string | null;
}

export interface ToolApprovalDecisionInput {
  approvedQueries?: string[] | null;
  decision: "approve" | "reject";
  expectedDigest: string;
  switchToAuto?: boolean;
}

export interface ReproduceResultOut {
  status: "reproduced" | "differs";
  diffs: Array<Record<string, unknown>>;
  newRunId: string;
}

export interface AuthorizedFolderInput {
  alias: string;
  rootPath: string;
  readOnly?: boolean;
}

export interface AuthorizedFolderOut extends AuthorizedFolderInput {
  id: string;
  createdAt: string;
}

export interface RegisteredCommandInput {
  name: string;
  description?: string;
  executablePath: string;
  argvTemplate?: Array<Record<string, unknown>>;
  allowWriteExport?: boolean;
}

export interface RegisteredCommandOut extends RegisteredCommandInput {
  id: string;
  executableSha256: string;
  createdAt: string;
}

export interface McpServerInput {
  id?: string | null;
  name: string;
  transport: "stdio" | "http";
  command?: string[];
  url?: string | null;
  envKeys?: string[];
  authMode?: string;
  enabled?: boolean;
  policy?: Record<string, unknown>;
}

export interface McpServerOut extends McpServerInput {
  id: string;
  pinnedSchemaDigest: string | null;
  lastCheckedAt: string | null;
  createdAt: string;
}

export interface McpTestOut {
  ok: boolean;
  tools: Array<Record<string, unknown>>;
  schemaDigest: string | null;
  schemaDrifted: boolean;
  detail: string;
}

export interface CustomSkillOut {
  command: string;
  title: string;
  description: string;
  budgets: string[];
  reach: string[];
  tools: string[];
  custom: boolean;
  error: string | null;
}

export interface MediaTicketOut {
  ticket: string;
  expiresAt: string;
}
