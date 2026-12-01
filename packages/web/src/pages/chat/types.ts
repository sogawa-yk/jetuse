/** chat/ 配下で共有する型定義(chat.tsx分割: review-validation.md §5) */

/** チャット添付(AGC-01)。POST /api/files の応答のうち画面とリクエストで使う分。 */
export type Attachment = { file_id: string; filename: string; media_type: string; bytes: number }

/** 製品カード(AGC-02)。文言はサーバの製品カタログの固定文。 */
export type ProductCard = {
  id: string
  label: string
  oci: boolean
  icon: string
  one_liner: string
  strengths: string[]
  doc_url: string
  demo_limits: string
  role: string
  duration_ms: number | null
}

/** 1 ターンの実行まとめ(SSE run_summary)。図とカードはトレースから決定的に作られる。 */
export type RunSummary = {
  run_id: string
  model: string
  products: string[]
  mermaid: string
  cards: ProductCard[]
  duration_ms: number | null
  steps: { step: number; tool: string; label: string; status: string; duration_ms: number | null }[]
}

export type Msg = {
  role: 'user' | 'assistant'
  content: string
  images?: string[]
  /** そのターンで添付したファイル(AGC-01)。以後のターンでも一覧として送り直す。 */
  attachments?: Attachment[]
  /** エージェント実行のまとめ(AGC-02)。assistant 発話にだけ付く。 */
  run?: RunSummary
}

export type ToolCall = {
  kind?: string
  name: string
  label: string
  arguments: string
  call_id?: string
  item?: Record<string, unknown>
  status?: string
  builtin?: boolean
}

export type ToolResultPair = { call: Record<string, unknown>; output: string }

export type ModelInfo = {
  key: string
  label: string
  default_temperature?: number
  api?: 'responses' | 'chat'
  reasoning?: boolean
  min_max_tokens?: number
  vision?: boolean
  multi_image?: boolean
}

export type ConvSummary = { id: string; title: string | null; model: string | null }

export type Preset = { id: string; name: string; content: string }

export type AgentDef = {
  id: string
  name: string
  icon?: string | null
  model: string
}

/** SSEストリームの data 行の形(/api/chat/stream)。 */
export type ChatStreamEvent = {
  delta?: string
  error?: string
  tool_call?: ToolCall
  tool_result?: { name: string }
  run_summary?: RunSummary
  sdk_approvals?: { call_id: string; name: string; label: string; arguments: string }[]
  sdk_state?: string
}
