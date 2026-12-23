import type { ChatResponse,
  ApiResponse,
  FamilyMember,
  FamilyMemberInput,
  MetricRecord,
  MetricRecordInput,
} from '@/types'

export const BASE_URL = import.meta.env.VITE_API_BASE_URL ?? '/api/v1'

export class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

function authHeaders(extra?: HeadersInit): Record<string, string> {
  const headers: Record<string, string> = {}
  if (extra) {
    new Headers(extra).forEach((v, k) => {
      headers[k] = v
    })
  }
  try {
    const token = sessionStorage.getItem('auth_token')
    if (token && !headers['authorization'] && !headers['Authorization']) {
      headers['Authorization'] = `Bearer ${token}`
    }
  } catch {
    // ignore storage access errors in private browsing
  }
  return headers
}

export async function apiFetch(url: string, options: RequestInit = {}) {
  const response = await fetch(url, { ...options, headers: authHeaders(options.headers) })
  if (response.status === 401) window.dispatchEvent(new Event('session-expired'))
  return response
}

// Generic fetch wrapper with JSON handling and error normalization
async function request<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const url = `${BASE_URL}${path}`
  const { headers: optHeaders, ...rest } = options
  const res = await apiFetch(url, {
    ...rest,
    headers: { 'Content-Type': 'application/json', ...authHeaders(optHeaders) },
  })

  if (!res.ok) {
    let message = `HTTP ${res.status}`
    try {
      const body = await res.json()
      message = Array.isArray(body.detail)
        ? body.detail.map((d: { msg: string }) => d.msg).join('，')
        : body.detail ?? body.message ?? message
    } catch {
      // response body not JSON, use default message
    }
    throw new ApiError(message, res.status)
  }

  if (res.status === 204) return undefined as T
  return res.json() as Promise<T>
}

// ---- Family Members ----

export const membersApi = {
  memory: (id: number) => request<{ summary: string }>(`/members/${id}/memory`),
  clearMemory: (id: number) => request(`/members/${id}/memory`, { method: 'DELETE' }),
  list: () => request<FamilyMember[]>('/members'),

  get: (id: number) => request<FamilyMember>(`/members/${id}`),

  create: (data: FamilyMemberInput) =>
    request<FamilyMember>('/members', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  update: (id: number, data: Partial<FamilyMemberInput>) =>
    request<FamilyMember>(`/members/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  delete: (id: number) =>
    request<void>(`/members/${id}`, { method: 'DELETE' }),
}

// ---- Metric Records ----

export const metricsApi = {
  createGroup: (id: number, entries: unknown[], height?: number) =>
    request<MetricRecord[]>(`/members/${id}/metrics/batch`, {
      method: 'POST', body: JSON.stringify({ entries, height }),
    }),
  editGroup: (id: number, entries: unknown[]) =>
    request<MetricRecord[]>(`/members/${id}/metrics/batch`, {
      method: 'PUT', body: JSON.stringify(entries),
    }),
  list: async (memberId: number, latest = false) => {
    const rows: MetricRecord[] = []
    while (true) {
      const page = await request<MetricRecord[]>(`/members/${memberId}/metrics?offset=${rows.length}&limit=500&latest=${latest}`)
      rows.push(...page)
      if (page.length < 500) return rows
    }
  },

  getByName: (memberId: string, metricName: string) =>
    request<MetricRecord[]>(`/members/${memberId}/metrics/${encodeURIComponent(metricName)}`),

  create: (memberId: string, data: MetricRecordInput) =>
    request<MetricRecord>(`/members/${memberId}/metrics`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  delete: (id: number) =>
    request<void>(`/members/metrics/${id}`, { method: 'DELETE' }),

  update: (id: number, data: Partial<MetricRecordInput>) =>
    request<MetricRecord>(`/members/metrics/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
}

// ---- Exported types for convenience ----
export type { ApiResponse, FamilyMember, MetricRecord }

// ===== Chat API =====

interface HistoryMessage {
  id: number
  role: string
  content: string
  created_at: string
  source?: string
  message_type?: string
  metadata?: Record<string, unknown> | null
}

interface ChatHistoryResponse {
  messages: HistoryMessage[]
  has_more: boolean
}

export const chatApi = {
  confirmDraft: (id: number, draft: string, items: unknown[]) => request(`/members/${id}/chat/confirm?draft_id=${encodeURIComponent(draft)}`, {
    method: 'POST', body: JSON.stringify(items),
  }),
  getHistory: async (memberId: number, limit?: number, beforeId?: number): Promise<ChatHistoryResponse> => {
    const params = new URLSearchParams()
    if (limit) params.set('limit', String(limit))
    if (beforeId) params.set('before_id', String(beforeId))
    const qs = params.toString() ? `?${params}` : ''
    const res = await apiFetch(`${BASE_URL}/members/${memberId}/chat/history${qs}`)
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      throw new ApiError(body.detail ?? `HTTP ${res.status}`, res.status)
    }
    const data = await res.json()
    return { messages: data.messages ?? [], has_more: data.has_more ?? false }
  },

  send: async (
    memberId: number,
    message: string,
    file?: File,
    redactedFiles?: File[],
  ): Promise<ChatResponse> => {
    const formData = new FormData()
    formData.append('message', message)
    if (file) formData.append('file', file)
    if (redactedFiles && redactedFiles.length > 0) {
      redactedFiles.forEach((rf) => formData.append('redacted_files', rf))
    }
    const res = await apiFetch(`${BASE_URL}/members/${memberId}/chat`, {
      method: 'POST',
      headers: authHeaders(),
      body: formData,
    })
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      throw new ApiError(body.detail ?? `HTTP ${res.status}`, res.status)
    }
    return res.json()
  },

  stream: async function* (
    memberId: number,
    message: string,
    file?: File,
    redactedFiles?: File[],
  ): AsyncGenerator<{ type: 'delta' | 'report' | 'error' | 'intent' | 'risk'; data: string }> {
    const formData = new FormData()
    formData.append('message', message)
    if (file) formData.append('file', file)
    if (redactedFiles && redactedFiles.length > 0) {
      redactedFiles.forEach((rf) => formData.append('redacted_files', rf))
    }
    const res = await apiFetch(`${BASE_URL}/members/${memberId}/chat/stream`, {
      method: 'POST',
      headers: authHeaders(),
      body: formData,
    })
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      throw new ApiError(body.detail ?? `HTTP ${res.status}`, res.status)
    }

    const reader = res.body?.getReader()
    if (!reader) throw new Error('No response body')

    const decoder = new TextDecoder()
    let buffer = ''
    try {
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split(/\r?\n/)
        buffer = lines.pop() ?? ''
        for (const line of lines) {
          if (line.startsWith('data: ')) {
            const raw = line.slice(6).trim()
            if (raw === '[DONE]') return
            try {
              const parsed = JSON.parse(raw)
              if (parsed.delta) {
                yield { type: 'delta', data: parsed.delta }
              } else if (parsed.report) {
                yield { type: 'report', data: parsed.report }
              } else if (parsed.intent) {
                yield { type: 'intent', data: parsed.intent }
              } else if (parsed.risk) {
                yield { type: 'risk', data: parsed.risk }
              } else if (parsed.error) {
                yield { type: 'error', data: parsed.error }
              }
            } catch {
              // Not JSON, skip
            }
          }
        }
      }
    } finally {
      reader.releaseLock()
    }
 },
}

// ---- Health Profile (diagnoses, medications, allergies) ----

// ===== Proactive Agent API =====

export interface ProactiveMessage {
  id: number
  content: string
  priority: string
  created_at: string
  metadata: Record<string, unknown> | null
  collected: boolean
}

export const proactiveApi = {
  listMessages: async (memberId: number, limit = 20): Promise<ProactiveMessage[]> => {
    const res = await apiFetch(`${BASE_URL}/members/${memberId}/proactive/messages?limit=${limit}`)
    if (!res.ok) throw new ApiError(`HTTP ${res.status}`, res.status)
    const data = await res.json()
    return data.messages ?? []
  },

  triggerPatrol: async (memberId: number, trigger = 'manual'): Promise<{
    should_push: boolean
    message?: string
    priority?: string
    task_updates?: unknown[]
  }> => {
    return request(`/members/${memberId}/proactive/patrol`, {
      method: 'POST',
      body: JSON.stringify({ trigger }),
    })
  },

  reply: async (memberId: number, message: string): Promise<{
    sufficient: boolean
    followup: string | null
    task_action: Record<string, unknown> | null
    metrics_saved: number
  }> => {
    return request(`/members/${memberId}/proactive/reply`, {
      method: 'POST',
      body: JSON.stringify({ message }),
    })
  },

  dismiss: async (memberId: number, messageId: number): Promise<void> => {
    await request(`/members/${memberId}/proactive/dismiss`, {
      method: 'POST',
      body: JSON.stringify({ message_id: messageId }),
    })
  },

  postpone: async (memberId: number, messageId: number, days = 1): Promise<void> => {
    await request(`/members/${memberId}/proactive/postpone`, {
      method: 'POST',
      body: JSON.stringify({ message_id: messageId, days }),
    })
  },
}

// ---- Health Profile (diagnoses, medications, allergies) ----

export interface DiagnosisItem {
  id: number
  disease_name: string
  icd_code?: string
  diagnosed_date?: string
  severity?: string
  status: string
}

export interface MedicationItem {
  id: number
  drug_name: string
  generic_name?: string
  dosage: string
  frequency: string
  route: string
  start_date?: string
  end_date?: string
}

export interface AllergyItem {
  id: number
  type: string
  name: string
  severity: string
  recorded_at?: string
}

export interface LifestyleItem {
  id: number
  category: string
  status: string
  frequency?: string
  recorded_at?: string
}

export interface SurgeryItem {
  id: number
  surgery_name: string
  surgery_date?: string
  hospital?: string
  notes?: string
}

export interface VaccinationItem {
  id: number
  vaccine_name: string
  dose_no?: string
  vaccinated_date?: string
  facility?: string
}

export interface ProfileSummary {
  diagnoses: DiagnosisItem[]
  medications: MedicationItem[]
  allergies: AllergyItem[]
  lifestyles: LifestyleItem[]
  family_history: { id: number; relation: string; disease_name: string }[]
  surgeries: SurgeryItem[]
  vaccinations: VaccinationItem[]
}

export const profileApi = {
  get: (memberId: number) =>
    request<ProfileSummary>(`/members/${memberId}/profile`),

  addDiagnosis: (memberId: number, data: { disease_name: string; severity?: string; diagnosed_date?: string; status?: string }) =>
    request<DiagnosisItem>(`/members/${memberId}/profile/diagnoses`, { method: 'POST', body: JSON.stringify(data) }),

  updateDiagnosis: (memberId: number, id: number, data: { status?: string; severity?: string; diagnosed_date?: string }) =>
    request<DiagnosisItem>(`/members/${memberId}/profile/diagnoses/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),

  addMedication: (memberId: number, data: { drug_name: string; dosage: string; frequency: string; start_date?: string }) =>
    request<MedicationItem>(`/members/${memberId}/profile/medications`, { method: 'POST', body: JSON.stringify(data) }),

  addAllergy: (memberId: number, data: { type: string; name: string; severity?: string }) =>
    request<AllergyItem>(`/members/${memberId}/profile/allergies`, { method: 'POST', body: JSON.stringify(data) }),

  addLifestyle: (memberId: number, data: { category: string; status: string; frequency?: string; recorded_at?: string }) =>
    request<LifestyleItem>(`/members/${memberId}/profile/lifestyles`, { method: 'POST', body: JSON.stringify(data) }),

  addFamilyHistory: (memberId: number, data: Record<string, unknown>) =>
    request(`/members/${memberId}/profile/family-history`, { method: 'POST', body: JSON.stringify(data) }),

  addSurgery: (memberId: number, data: { surgery_name: string; surgery_date?: string; hospital?: string; notes?: string }) =>
    request<SurgeryItem>(`/members/${memberId}/profile/surgeries`, { method: 'POST', body: JSON.stringify(data) }),

  addVaccination: (memberId: number, data: { vaccine_name: string; dose_no?: string; vaccinated_date?: string; facility?: string }) =>
    request<VaccinationItem>(`/members/${memberId}/profile/vaccinations`, { method: 'POST', body: JSON.stringify(data) }),

  // memberId is required so the server can scope the delete to its owner.
  deleteRecord: (memberId: number, recordType: string, recordId: number) =>
    request<void>(`/members/${memberId}/profile/records/${recordType}/${recordId}`, { method: 'DELETE' }),
}

// ---- Report Extraction ----

export interface ExtractedMetric {
  measured_at?: string
  is_critical?: boolean
  metric_name: string
  label: string
  value: number | string
  unit?: string
  reference_lower?: number
  reference_upper?: number
  is_abnormal: boolean
}

export interface ExtractedDiagnosis {
  disease_name: string
  severity?: string
  diagnosed_date?: string
}

export interface ExtractedMedication {
  drug_name: string
  dosage: string
  frequency: string
}

export interface ExtractedLabTest {
  measured_at?: string
  is_critical?: boolean
  report_name: string
  test_name: string
  value: number | string
  unit?: string
  reference_lower?: number
  reference_upper?: number
  is_abnormal: boolean
}

export interface ExtractedExamFinding {
  measured_at?: string
  is_critical?: boolean
  finding_category: string
  finding_desc: string
  value_num?: number | string | null
  unit?: string
  conclusion?: string
}

export interface ExtractionResult {
  patient_name?: string
  report_type?: string
  report_date?: string
  metrics: ExtractedMetric[]
  diagnoses: ExtractedDiagnosis[]
  medications: ExtractedMedication[]
  lab_tests: ExtractedLabTest[]
  exam_findings: ExtractedExamFinding[]
  summary?: string
}

export interface ReportRecord {
  id: number
  member_id: number
  file_name: string
  file_type: string
  file_size: number
  source: string
  status: string  // uploaded / extracting / pending / archived / rejected / cancelled
  extraction?: ExtractionResult | null
  report_type?: string | null
  report_date?: string | null
  summary?: string | null
  patient_name?: string | null
  saved_metrics: number
  saved_diagnoses: number
  saved_medications: number
  saved_lab_tests: number
  saved_exam_findings: number
  created_at: string
  updated_at: string
}

export const reportsApi = {
  list: (memberId: number) =>
    request<ReportRecord[]>(`/members/${memberId}/reports`),

  get: (memberId: number, reportId: number) =>
    request<ReportRecord>(`/members/${memberId}/reports/${reportId}`),

  upload: async (
    memberId: number,
    file: File,
    source: string = 'report_page',
    redactedFiles?: File[],
  ): Promise<ReportRecord> => {
    const formData = new FormData()
    formData.append('file', file)
    if (redactedFiles && redactedFiles.length > 0) {
      redactedFiles.forEach((rf) => formData.append('redacted_files', rf))
    }
    const params = new URLSearchParams({ source })
    const res = await apiFetch(`${BASE_URL}/members/${memberId}/reports/upload?${params}`, {
      method: 'POST',
      headers: authHeaders(),
      body: formData,
    })
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      throw new ApiError(body.detail ?? `HTTP ${res.status}`, res.status)
    }
    return res.json()
  },

  confirm: (memberId: number, reportId: number, data: {
    extraction: ExtractionResult
    keep_metric_indices?: number[]
    keep_diagnosis_indices?: number[]
    keep_medication_indices?: number[]
    keep_lab_test_indices?: number[]
    keep_exam_finding_indices?: number[]
  }) =>
    request<{ saved_metrics: number; saved_diagnoses: number; saved_medications: number; saved_lab_tests: number; saved_exam_findings: number }>(
      `/members/${memberId}/reports/${reportId}/confirm`,
      { method: 'POST', body: JSON.stringify(data) },
    ),

  delete: (memberId: number, reportId: number) =>
    request<{ ok: boolean }>(`/members/${memberId}/reports/${reportId}`, { method: 'DELETE' }),

  retry: (memberId: number, reportId: number) =>
    request<ReportRecord>(`/members/${memberId}/reports/${reportId}/retry`, { method: 'POST' }),

  cancel: (memberId: number, reportId: number) =>
    request<ReportRecord>(`/members/${memberId}/reports/${reportId}/cancel`, { method: 'POST' }),
}

// ---- Lab Report Comparison (历次检验对比) ----

export interface LabReportType {
  report_name: string
  aliases: string[]
  report_count: number
}

export interface LabReportColumn {
  key: string
  /** 报告上写的日期 YYYY-MM-DD，原样显示；经 new Date() 转换会因时区差一天。null = 未识别到 */
  report_date: string | null
  /** 同一天有多份报告时的序号 */
  same_day_no: number | null
  archived_at: string
  item_count: number
  selected: boolean
}

export interface LabResult {
  /** 数值结果；文字结果时为 null，内容在 text */
  value: number | null
  text: string | null
  unit: string | null
  reference_lower: number | null
  reference_upper: number | null
  flag: 'high' | 'low' | 'abnormal' | null
}

export interface LabChange {
  baseline_key: string
  delta: number | null
  percent: number | null
  /** 没有计算变化的原因 */
  reason: 'qualitative' | 'multiple' | 'unit_mismatch' | 'unit_missing' | null
}

export interface LabCell {
  results: LabResult[]
  change: LabChange | null
}

export interface LabRow {
  name: string
  aliases: string[]
  unit: string | null
  unit_consistent: boolean
  /** 以 LabReportColumn.key 为键，没有键表示那次没做 */
  cells: Record<string, LabCell>
}

export interface LabComparison {
  report_name: string
  aliases: string[]
  reports: LabReportColumn[]
  rows: LabRow[]
}

export const labComparisonApi = {
  types: (memberId: number) =>
    request<LabReportType[]>(`/members/${memberId}/lab-comparison/types`),

  /** reportKeys 为 null 时对比全部报告 */
  get: (memberId: number, reportName: string, reportKeys: string[] | null) => {
    const params = new URLSearchParams({ report_name: reportName })
    reportKeys?.forEach((key) => params.append('report_keys', key))
    return request<LabComparison>(`/members/${memberId}/lab-comparison?${params}`)
  },
}

// ---- Checkup Recommendation ----

export interface Completeness {
  score: number
  level: string
  missing_fields: string[]
}

export interface ProfileCheckResponse {
  completeness: Completeness
}

export interface SupplementResponse {
  updated: boolean
  completeness: Completeness
}

export interface RecommendResponse {
  content: string
  completeness: Completeness
}

export interface SupplementPayload {
  egfr?: number
  region?: string
  occupation?: string
  is_pregnant?: string
  is_preparing_pregnancy?: string
  has_sexual_history?: string
  contrast_allergy?: string
  has_pacemaker?: string
  has_metal_implant?: string
  on_anticoagulant?: string
  claustrophobia?: string
  is_breastfeeding?: string
  has_coagulopathy?: string
  has_heart_failure?: string
}

export const checkupApi = {
  profileCheck: (memberId: number) =>
    request<ProfileCheckResponse>(`/members/${memberId}/checkup-profile-check`),

  supplement: (memberId: number, data: SupplementPayload) =>
    request<SupplementResponse>(`/members/${memberId}/checkup-supplement`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),

 recommend: (memberId: number, budgetTier: string) =>
   request<RecommendResponse>(`/members/${memberId}/checkup-recommend`, {
     method: 'POST',
     body: JSON.stringify({ budget_tier: budgetTier }),
   }),
 
 getLatest: (memberId: number) =>
   request<RecommendResponse | null>(`/members/${memberId}/checkup-latest`),
}

// ---- Settings ----

export interface ProviderConfig {
  base_url: string
  api_key: string
  model: string
  is_configured: boolean
}

export interface ProviderConfigResponse {
  multimodal_api: ProviderConfig
  text_api: ProviderConfig
  local_llm: ProviderConfig
  text_provider_priority: string
}

export interface ProviderHealthResult {
  status: string
  latency_ms?: number
  error?: string
}

export const settingsApi = {
  getProviders: () =>
    request<ProviderConfigResponse>('/settings/providers'),

  checkHealth: () =>
    request<Record<string, ProviderHealthResult>>('/settings/providers/health'),

  exportData: () =>
    apiFetch(`${BASE_URL}/settings/export`).then(async (res) => {
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      return res.blob()
    }),

 wipeData: () =>
   request<{ deleted: boolean; message: string }>('/settings/data?confirm=DELETE', {
     method: 'DELETE',
   }),

  getUserdataConfig: () =>
    request<{ userdata_dir: string; exists: boolean }>('/settings/userdata'),

  updateUserdataPath: (newPath: string) =>
    request<{ updated: boolean; old_path: string; new_path: string; message: string }>('/settings/userdata', {
      method: 'PUT',
      body: JSON.stringify({ new_path: newPath }),
    }),

 updateProviders: (data: ProviderUpdatePayload) =>
    request<{ updated: boolean; fields: string[]; message: string }>('/settings/providers', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
}

export interface ProviderUpdatePayload {
  multimodal_api_base?: string
  multimodal_api_key?: string
  multimodal_api_model?: string
  text_api_base?: string
  text_api_key?: string
  text_api_model?: string
  local_llm_base?: string
  local_llm_model?: string
  text_provider_priority?: string
}

export interface FeishuChannel {
  id: number
  name: string
  app_id: string
  app_secret_masked: string
  member_id: number | null
  member_name: string | null
  is_active: boolean
  connected: boolean
}

export interface FeishuChannelCreate {
  name: string
  app_id: string
  app_secret: string
  member_id?: number | null
  is_active?: boolean
}

export interface FeishuChannelUpdate {
  name?: string
  app_id?: string
  app_secret?: string
  member_id?: number | null
  is_active?: boolean
}

export const feishuApi = {
  listChannels: () => request<FeishuChannel[]>('/feishu/channels'),
  createChannel: (data: FeishuChannelCreate) =>
    request<FeishuChannel>('/feishu/channels', { method: 'POST', body: JSON.stringify(data) }),
  updateChannel: (id: number, data: FeishuChannelUpdate) =>
    request<FeishuChannel>(`/feishu/channels/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteChannel: (id: number) =>
    request<{ deleted: boolean; id: number }>(`/feishu/channels/${id}`, { method: 'DELETE' }),
  reload: () => request<{ ok: boolean; connections: any[] }>('/feishu/reload', { method: 'POST' }),
}

// ---- Health Tasks ----

export interface HealthTask {
  id: number
  member_id: number
  task_type: string
  title: string
  description?: string | null
  priority: string
  due_date?: string | null
  status: string
  source_ref?: string | null
  auto_generated: boolean
  created_at: string
  completed_at?: string | null
  dismissed_at?: string | null
}

export interface TaskCreateInput {
  task_type?: string
  title: string
  description?: string
  priority?: string
  due_date?: string
}

export interface TaskUpdateInput {
  status?: string
  title?: string
  priority?: string
  due_date?: string
}

export interface TaskOverviewRow {
  member_id: number
  open: number
  overdue: number
  critical: number
}

export const tasksApi = {
  list: (memberId: number, status = 'open') =>
    request<HealthTask[]>(`/members/${memberId}/tasks?status=${status}`),
  overview: () => request<TaskOverviewRow[]>('/tasks/overview'),
  create: (memberId: number, data: TaskCreateInput) =>
    request<HealthTask>(`/members/${memberId}/tasks`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  update: (id: number, data: TaskUpdateInput) =>
    request<HealthTask>(`/tasks/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),
}
// ---- Health Summaries ----

export interface HealthSummary {
  id: number
  member_id: number
  summary_type: string
  period: string
  period_start: string
  period_end: string
  stats_json?: string | null
  abnormal_events?: string | null
  content: string
  created_at: string
}

export interface ScaleQuestion {
  id: string
  text: string
  options: { value: number; label: string }[]
}

export interface ScaleMeta {
  code: string
  name: string
  description: string
  question_count: number
  trigger_keywords: string[]
  caveat: string
  should_push: boolean
  reason?: string | null
}

export interface ScaleThreshold {
  min: number
  max: number
  level: string
  label: string
  advice: string
}

export interface ScaleLastResult {
  total_score: number
  risk_level: string
  risk_label: string
  created_at: string | null
}

export interface ScaleDetail extends ScaleMeta {
  questions: ScaleQuestion[]
  scoring: string
  thresholds?: ScaleThreshold[]
  last_result?: ScaleLastResult | null
}

export interface ScaleResult {
  id: number
  member_id: number
  scale_code: string
  scale_name?: string | null
  total_score: number
  risk_level: string
  risk_label?: string | null
  answers?: string | null
  advice?: string | null
  interpretation?: string | null
  created_at: string
}

export const scalesApi = {
  list: (memberId: number) => request<ScaleMeta[]>(`/scales?member_id=${memberId}`),
  detail: (memberId: number, code: string) =>
    request<ScaleDetail>(`/members/${memberId}/scales/${code}`),
  submit: (memberId: number, code: string, answers: Record<string, number>) =>
    request<ScaleResult>(`/members/${memberId}/scales/${code}/submit`, {
      method: 'POST',
      body: JSON.stringify({ answers }),
    }),
  results: (memberId: number) =>
    request<ScaleResult[]>(`/members/${memberId}/scales/results`),
}

export const summariesApi = {
  list: (memberId: number, period?: string) =>
    request<HealthSummary[]>(
      `/members/${memberId}/summaries${period ? `?period=${period}` : ''}`,
    ),
  latest: (memberId: number) =>
    request<HealthSummary | null>(`/members/${memberId}/summaries/latest`),
  generate: (memberId: number, period: string) =>
    request<HealthSummary>(`/members/${memberId}/summaries/generate`, {
      method: 'POST',
      body: JSON.stringify({ period }),
    }),
}

// ---- Visit Preparation ----

const _METRIC_LABELS: Record<string, string> = {
  systolic_blood_pressure: '收缩压',
  diastolic_blood_pressure: '舒张压',
  fasting_glucose: '空腹血糖',
  postmeal_glucose: '餐后2h血糖',
  postmeal_1h_glucose: '餐后1h血糖',
  random_glucose: '随机血糖',
  bedtime_glucose: '睡前血糖',
  heart_rate: '心率',
  total_cholesterol: '总胆固醇',
  triglycerides: '甘油三酯',
  ldl_cholesterol: 'LDL-C',
  hdl_cholesterol: 'HDL-C',
  weight: '体重',
  bmi: 'BMI',
}

export function metricLabel(name: string): string {
  return _METRIC_LABELS[name] ?? name
}

export interface VisitPrepChecklistItem {
  item: string
  count: number
  required: boolean
}

export interface MetricTrendRecord {
  date: string
  value: number
}

export interface MetricTrend {
  metric_name: string
  label: string
  unit: string
  records: MetricTrendRecord[]
  reference_lower: number | null
  reference_upper: number | null
  trend: 'up' | 'down' | 'flat'
  latest_value: number
  is_abnormal: boolean
}

export interface VisitPrepResponse {
  department: string
  chief_complaint: string
  questions: string[]
  checklist: VisitPrepChecklistItem[]
  summary: string
  metrics_trend: MetricTrend[]
}

export const visitPrepApi = {
  suggestDepartment: (memberId: number, complaint: string) =>
    request<{ department: string | null; reason: string }>(
      `/members/${memberId}/visit-prep/suggest-department`,
      { method: 'POST', body: JSON.stringify({ chief_complaint: complaint }) },
    ),
  generate: (
    memberId: number,
    data: { chief_complaint: string; department: string; selected_metrics: string[] },
  ) =>
    request<VisitPrepResponse>(`/members/${memberId}/visit-prep`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),
}
