import { randomBytes } from 'node:crypto';

/**
 * The slice of the `muse serve` MSP (Muse Session Protocol) v1 JSON-RPC
 * protocol this adapter speaks, derived from `muse schema generate-ts` for
 * Muse Code 1.4.28. Only the methods, notifications and fields the adapter
 * reads or sends are typed here.
 */

export const MUSE_CLIENT_METHODS = {
  initialize: 'initialize',
  sessionStart: 'session/start',
  sessionResume: 'session/resume',
  sessionLeave: 'session/leave',
  sessionRead: 'session/read',
  sessionSetModel: 'session/setModel',
  sessionSetReasoningEffort: 'session/setReasoningEffort',
  sessionSetApprovalMode: 'session/setApprovalMode',
  sessionCompact: 'session/compact',
  modelList: 'model/list',
  turnStart: 'turn/start',
  turnSteer: 'turn/steer',
  turnInterrupt: 'turn/interrupt',
  turnCancel: 'turn/cancel',
  approvalDecide: 'approval/decide',
  userInputAnswer: 'userInput/answer',
  userInputCancel: 'userInput/cancel',
} as const;

export const MUSE_CLIENT_NOTIFICATIONS = {
  initialized: 'initialized',
} as const;

export const MUSE_SERVER_NOTIFICATIONS = {
  sessionStarted: 'session/started',
  sessionClosed: 'session/closed',
  sessionStatusChanged: 'session/statusChanged',
  sessionTokenUsage: 'session/tokenUsage',
  sessionContextUsage: 'session/contextUsage',
  turnStarted: 'turn/started',
  turnCompleted: 'turn/completed',
  itemStarted: 'item/started',
  itemUpdated: 'item/updated',
  itemDelta: 'item/delta',
  itemCompleted: 'item/completed',
  approvalRequested: 'approval/requested',
  approvalUpdated: 'approval/updated',
  approvalResolved: 'approval/resolved',
  userInputRequested: 'userInput/requested',
  userInputSettled: 'userInput/settled',
} as const;

export const MUSE_SERVER_REQUESTS = {
  approvalRequest: 'approval/request',
  userInputRequest: 'userInput/request',
} as const;

export type MuseApprovalMode = 'allowAll' | 'promptUnmatched' | 'onRequest' | 'denyUnmatched';

export type MuseReasoningEffort =
  | 'none'
  | 'minimal'
  | 'low'
  | 'medium'
  | 'high'
  | 'xhigh'
  | 'max'
  | 'ultra';

export const MUSE_REASONING_EFFORTS: ReadonlySet<string> = new Set<MuseReasoningEffort>([
  'none',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
  'ultra',
]);

export type MuseSessionMcpServerConfig =
  | {
      transport: 'stdio';
      command: string;
      args?: string[];
      env?: Record<string, string>;
      mode?: 'required' | 'optional';
    }
  | {
      transport: 'streamableHttp';
      url: string;
      headers?: Record<string, string>;
      mode?: 'required' | 'optional';
    };

export interface MuseSessionConfig {
  developerPrompt?: string | null;
  mcpServers?: Record<string, MuseSessionMcpServerConfig>;
}

export interface MuseInitializeParams {
  clientInfo: { name: string; title?: string; version: string };
  capabilities?: {
    experimentalApi?: boolean;
    requestedCapabilities?: string[];
    userInputDialogs?: boolean;
  };
}

export interface MuseInitializeResult {
  experimentalApi: boolean;
  grantedCapabilities: string[];
  museHome: string;
  serverInfo: { name: string; version: string };
}

export interface MuseSession {
  sessionId: string;
  activeTurnId: string | null;
  modelId: string | null;
  providerId: string | null;
  status: string;
  workspaceRoot: string | null;
}

export interface MuseSessionStartParams {
  commandId: string;
  workspaceRoot?: string;
  approvalMode?: MuseApprovalMode | null;
  permissionProfile?: string;
  modelId?: string;
  config?: MuseSessionConfig;
}

export interface MuseSessionStartResult {
  session: MuseSession;
  viewCursor: string;
}

export interface MuseSessionResumeParams {
  commandId: string;
  sessionId: string;
  excludeItems?: boolean;
  permissionProfile?: string;
  modelId?: string;
  config?: MuseSessionConfig;
}

export interface MuseSessionResumeResult {
  session: MuseSession;
  viewCursor: string;
}

export interface MuseModelCatalogEntry {
  modelId: string;
  displayLabel: string;
  description: string | null;
  isDefault: boolean;
  isActive: boolean;
  providerId: string;
  profileId: string | null;
  defaultReasoningEffort?: MuseReasoningEffort;
  variants?: MuseReasoningEffort[] | 'unknown';
  reasoningEffortVariants?: Array<{
    effort: MuseReasoningEffort;
    label?: string;
    description?: string;
  }>;
}

export interface MuseModelListResult {
  models: MuseModelCatalogEntry[];
  providerId: string;
  profileId: string | null;
}

export interface MuseTurnInputPart {
  type: 'text' | 'image';
  text?: string;
  base64Data?: string;
  mediaType?: string;
}

export interface MuseTurnStartParams {
  commandId: string;
  sessionId: string;
  input: MuseTurnInputPart[];
  ifBusy?: 'queue' | 'steer' | 'replace';
  reasoningEffort?: MuseReasoningEffort;
}

export interface MuseTurnStartResult {
  commandId: string;
  disposition: 'started' | 'queued' | 'steered' | (string & {});
  startedNewTurn: boolean;
  status: string;
  turnId: string;
}

export interface MuseTurnSteerParams {
  commandId: string;
  sessionId: string;
  expectedTurnId: string;
  input: MuseTurnInputPart[];
  reasoningEffort?: MuseReasoningEffort;
}

export interface MuseTurnSteerResult {
  commandId: string;
  status: string;
  turnId: string;
}

export interface MuseTurnInterruptParams {
  commandId: string;
  sessionId: string;
  turnId?: string;
}

export interface MuseTurnStartedNotification {
  sessionId: string;
  turnId: string;
  commandId: string;
}

export interface MuseTokenUsage {
  inputTokens: number;
  outputTokens: number;
  cachedTokens: number;
  cacheReadTokens?: number;
  cacheWriteTokens?: number;
  reasoningTokens: number;
}

export interface MuseTurnError {
  kind: string;
  message: string;
  retryable: boolean;
  quota?: {
    resetsAtMs?: number;
  };
}

export interface MuseTurnCompletedNotification {
  sessionId: string;
  turnId: string;
  terminal: 'completed' | 'failed' | 'cancelled' | (string & {});
  reason?: string;
  error?: MuseTurnError;
  usage?: MuseTokenUsage;
}

export interface MuseSessionTokenUsageNotification {
  sessionId: string;
  turnId: string;
  modelId: string | null;
  promptTokens: number;
  totalTokens: number;
  usage: MuseTokenUsage;
}

export interface MuseSessionContextUsageNotification {
  sessionId: string;
  usedTokens: number;
  windowTokens?: number;
}

export interface MuseItem {
  itemId: string;
  kind: string;
  status: string;
  revision: number;
  turnId?: string;
  text?: string;
  summary?: string[];
  tool?: string;
  toolName?: string;
  callId?: string;
  args?: string;
  visibleOutput?: string;
  output?: string;
  patchSummary?: unknown;
  patchRef?: unknown;
  displayLabel?: { title?: string; subtitle?: string } | string;
  bashTitle?: string;
  fallbackText?: string;
  failureReason?: string;
  failureKind?: string;
  commandText?: string;
  childSessionId?: string;
  subagentId?: string;
  role?: string;
  objective?: string;
  result?: { summary?: string; text?: string } | string;
  outcome?: string;
  reason?: string;
}

export interface MuseItemNotification {
  sessionId: string;
  item: MuseItem;
}

export interface MuseItemDeltaNotification {
  sessionId: string;
  itemId: string;
  delta: string;
  field?: string;
}

export interface MuseApprovalChoice {
  choiceId: string;
  decision:
    | 'approved'
    | 'approvedForSession'
    | 'approvedPolicyAmendment'
    | 'denied'
    | 'deniedPolicyAmendment'
    | 'timedOut'
    | 'abort'
    | (string & {});
  label: string;
  scope: 'once' | 'session' | 'localPersistent' | (string & {});
  acceptsFeedback?: boolean;
  rulePreview?: string;
}

export interface MuseApprovalSubject {
  kind: string;
  access?: string;
  command?: string;
  host?: string;
  path?: string;
  port?: number;
  protocol?: string;
  target?: string;
  toolName?: string;
}

export interface MuseApprovalRequirementRef {
  kind?: string;
  sourceIndex?: number;
  [key: string]: unknown;
}

export interface MuseApprovalRequestParams {
  approvalId: string;
  sessionId: string;
  turnId: string;
  itemId: string;
  toolCallId: string;
  toolName?: string;
  rawArgs: string;
  subject: MuseApprovalSubject;
  availableChoices: MuseApprovalChoice[];
  currentRequirementId: MuseApprovalRequirementRef;
  judgeEscalated?: boolean;
  protectedWrite?: boolean;
  reviewerReason?: string;
}

export interface MuseApprovalDecideParams {
  commandId: string;
  sessionId: string;
  approvalId: string;
  choiceId: string;
  requirementId: MuseApprovalRequirementRef;
}

export interface MuseApprovalResolvedNotification {
  sessionId: string;
  approvalId: string;
  decision: string;
  policyResult: string;
  resolvedBy: string;
}

export interface MuseApprovalUpdatedNotification {
  sessionId: string;
  approvalId: string;
  availableChoices?: MuseApprovalChoice[];
  currentRequirementId?: MuseApprovalRequirementRef;
}

export interface MuseUserInputOption {
  label: string;
  description?: string;
}

export interface MuseUserInputQuestion {
  id: string;
  header: string;
  question: string;
  options: MuseUserInputOption[];
  selection:
    | { mode: 'single' }
    | { mode: 'multiple'; min?: number; max?: number }
    | 'single'
    | 'multiple'
    | Record<string, unknown>;
}

export interface MuseUserInputRequestParams {
  userInputId: string;
  sessionId: string;
  turnId: string;
  itemId: string;
  toolCallId: string;
  toolName: string;
  questions: MuseUserInputQuestion[];
}

export interface MuseUserInputAnswer {
  questionId: string;
  selectedLabel?: string;
  selectedLabels?: string[];
  freeText?: string;
}

export interface MuseUserInputAnswerParams {
  commandId: string;
  sessionId: string;
  userInputId: string;
  answers: MuseUserInputAnswer[];
}

export interface MuseUserInputCancelParams {
  commandId: string;
  sessionId: string;
  userInputId: string;
  reason?: string;
}

export interface MuseUserInputSettledNotification {
  sessionId: string;
  userInputId: string;
}

/**
 * Generates an RFC 9562 UUIDv7, which MSP requires for `commandId` handles.
 */
export function uuidv7(): string {
  const bytes = randomBytes(16);
  const ms = BigInt(Date.now());
  bytes[0] = Number((ms >> 40n) & 0xffn);
  bytes[1] = Number((ms >> 32n) & 0xffn);
  bytes[2] = Number((ms >> 24n) & 0xffn);
  bytes[3] = Number((ms >> 16n) & 0xffn);
  bytes[4] = Number((ms >> 8n) & 0xffn);
  bytes[5] = Number(ms & 0xffn);
  bytes[6] = ((bytes[6] ?? 0) & 0x0f) | 0x70;
  bytes[8] = ((bytes[8] ?? 0) & 0x3f) | 0x80;
  const hex = bytes.toString('hex');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
