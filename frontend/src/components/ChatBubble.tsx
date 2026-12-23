import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { chatApi } from '@/lib/api'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { ChatMessage } from '@/types'

const RISK_LABELS: Record<string, { label: string; color: string; bg: string }> = {
  S: { label: 'S级 禁止输出', color: 'text-red-600', bg: 'bg-red-50 border-red-300' },
  A: { label: 'A级 高风险', color: 'text-amber-600', bg: 'bg-amber-50 border-amber-300' },
  B: { label: 'B级 常规', color: 'text-green-600', bg: 'bg-green-50 border-green-300' },
}

const TOOL_LABELS: Record<string, string> = {
  query_reports: '已查询报告',
  assess_scale: '风险测评',
  query_metrics: '已查询健康指标',
  query_profile: '已查询诊断/用药记录',
  query_abnormal: '已查询异常指标',
  extract_and_save: '健康记录草稿',
}

interface ChatBubbleProps {
  member?: { id: number; name: string }
  message: ChatMessage
  isStreaming?: boolean
  onVisitPrep?: (complaint: string) => void
  onProactiveReply?: (message: string) => void
  onProactiveDismiss?: (messageId: number) => void
  onProactivePostpone?: (messageId: number, days: number) => void
}

export default function ChatBubble({ member, message, isStreaming, onVisitPrep, onProactiveReply, onProactiveDismiss, onProactivePostpone }: ChatBubbleProps) {
  const isUser = message.role === 'user'
  const risk = message.risk_level ? RISK_LABELS[message.risk_level] : null
  const isProactive = message.isProactive
  const proactiveMeta = message.metadata as { priority?: string; collected?: boolean; patrol_id?: string } | null
  const isCollected = proactiveMeta?.collected === true
  const priority = proactiveMeta?.priority || 'normal'

  return (
    <div className={`flex ${isUser ? 'justify-end' : 'justify-start'} mb-4`}>
      <div
        className={`max-w-[80%] rounded-card shadow-sm ${
          isUser
            ? 'bg-primary text-white px-4 py-3'
            : `bg-white border px-4 py-3 ${
                message.risk_level === 'S'
                  ? 'border-red-300'
                  : message.risk_level === 'A'
                    ? 'border-amber-300'
                    : 'border-slate-200'
              }`
        }`}
      >
        {/* Proactive message badge */}
        {isProactive && !isUser && (
          <div className={`mb-2 -mx-4 -mt-3 rounded-t-card px-4 py-1.5 text-sm font-medium flex items-center justify-between ${
            priority === 'critical' ? 'bg-red-500 text-white'
            : priority === 'high' ? 'bg-orange-400 text-white'
            : 'bg-blue-400 text-white'
          }`}>
            <span className="flex items-center gap-1">
              <span className="material-symbols-rounded text-sm">notifications_active</span>
              主动健康提醒
              {priority === 'critical' && ' · 紧急'}
              {priority === 'high' && ' · 重要'}
            </span>
            {isCollected && (
              <span className="flex items-center gap-1 text-xs opacity-80">
                <span className="material-symbols-rounded text-xs">check</span>
                已处理
              </span>
            )}
          </div>
        )}

        {/* High-risk alert banner */}
        {message.isHighRiskAlert && (
          <div className="mb-2 -mx-4 -mt-3 rounded-t-card bg-red-500 px-4 py-1.5 text-sm font-medium text-white">
            <span className="material-symbols-rounded text-sm align-middle mr-1">warning</span>
            建议立即就医
          </div>
        )}

        {/* Tool call badges */}
        {!isUser && message.tool_calls && message.tool_calls.length > 0 && (
          <div className="mb-2 flex flex-wrap gap-1.5">
            {message.tool_calls.map((tc, i) => (
              <span
                key={i}
                className="inline-flex items-center rounded-full bg-primary-light px-2 py-0.5 text-xs text-primary"
              >
                <span className="material-symbols-rounded text-xs mr-1">check_circle</span>
                {(tc.result as { error?: string })?.error ? '操作失败' : TOOL_LABELS[tc.name] || tc.name}
              </span>
            ))}
          </div>
        )}

        {!isUser && member && message.tool_calls && <Draft member={member} message={message} />}
        {/* Message content */}
        <div className={`text-sm leading-relaxed ${isUser ? 'text-white' : 'text-slate-800'}`}>
          {isUser ? (
            <p className="whitespace-pre-wrap">{message.content}</p>
          ) : (
            <div className="prose prose-sm max-w-none overflow-x-auto prose-headings:my-1 prose-p:my-1 prose-li:my-0 prose-table:text-xs prose-th:px-2 prose-th:py-1 prose-td:px-2 prose-td:py-1 prose-th:bg-slate-50 prose-pre:bg-slate-50 prose-pre:text-xs">
              <ReactMarkdown
                remarkPlugins={[remarkGfm]}
                components={{
                  img: () => null,
                  a: ({ href, children }) => (
                    <a href={href} target="_blank" rel="noopener noreferrer">
                      {children}
                    </a>
                  ),
                }}
              >
                {message.content}
              </ReactMarkdown>
              {isStreaming && <span className="inline-block w-1.5 h-4 ml-0.5 bg-primary animate-pulse" />}
            </div>
          )}
        </div>

        {/* Risk label */}
        {!isUser && risk && message.risk_level !== 'B' && (
          <div className={`mt-2 inline-flex items-center rounded-full border px-2 py-0.5 text-xs ${risk.bg} ${risk.color}`}>
            <span className="material-symbols-rounded text-xs mr-1">
              {message.risk_level === 'S' ? 'block' : 'warning'}
            </span>
            {risk.label}
          </div>
        )}

        {/* Disclaimer for AI messages */}
        {!isUser && !isStreaming && (
          <div className="mt-1.5 text-xs text-slate-400">
            本建议仅供健康参考，不替代医生诊断，请遵医嘱
          </div>
        )}

        {/* Visit preparation trigger button */}
        {!isUser && !isStreaming && message.visit_intent && onVisitPrep && (
          <button
            onClick={() => onVisitPrep(message.visit_complaint || '')}
            className="mt-2 flex items-center gap-1.5 rounded-field border border-primary bg-primary-light px-3 py-1.5 text-sm text-primary transition hover:bg-primary hover:text-white"
          >
            <span className="material-symbols-rounded text-base">medical_information</span>
            生成就医指导
          </button>
        )}

        {/* Timestamp */}
        <div className={`mt-1 text-xs ${isUser ? 'text-primary-disabled' : 'text-slate-400'}`}>
          {new Date(message.timestamp).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}
        </div>

        {/* Proactive message action buttons */}
        {isProactive && !isUser && !isStreaming && !isCollected && onProactiveReply && message.id != null && (
          <div className="mt-2 flex flex-wrap gap-2">
            <button
              onClick={() => onProactiveReply(message.content)}
              className="flex items-center gap-1 rounded-field bg-primary px-3 py-1.5 text-xs text-white transition hover:bg-primary-hover"
            >
              <span className="material-symbols-rounded text-sm">reply</span>
              回复
            </button>
            {onProactivePostpone && (
              <button
                onClick={() => message.id != null && onProactivePostpone(message.id, 1)}
                className="flex items-center gap-1 rounded-field border border-slate-200 px-3 py-1.5 text-xs text-slate-600 transition hover:bg-slate-50"
              >
                <span className="material-symbols-rounded text-sm">schedule</span>
                明天再说
              </button>
            )}
            {onProactiveDismiss && (
              <button
                onClick={() => message.id != null && onProactiveDismiss(message.id)}
                className="flex items-center gap-1 rounded-field border border-slate-200 px-3 py-1.5 text-xs text-slate-400 transition hover:bg-slate-50"
              >
                <span className="material-symbols-rounded text-sm">close</span>
                忽略
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  )
}

function Draft({ member, message }: { member: { id: number; name: string }; message: ChatMessage }) {
  const [state, setState] = useState('')
  const client = useQueryClient()
  const calls = message.tool_calls?.filter(tc => {
    const result = tc.result as { pending?: boolean; member_id?: number }
    return tc.name === 'extract_and_save' && result?.pending && result.member_id === member.id
  })
  const draft = (calls?.[0]?.result as { draft_id?: string })?.draft_id
  const items = [...new Set(calls?.map(tc => tc.arguments || ''))]
  if (!items.length || !draft) return null
  return <div className="mb-3 rounded border p-3 text-sm">
    <strong>请核对归属和内容 · {member.name}</strong>
    {items.map((item, i) => <pre key={i} className="whitespace-pre-wrap break-all">{item}</pre>)}
    <button className="mt-2 text-teal-700" disabled={state === '已保存' || state === '保存中'} onClick={async () => {
      setState('保存中')
      try {
        await chatApi.confirmDraft(member.id, draft, items.map(item => JSON.parse(item)))
        setState('已保存')
        void client.invalidateQueries()
      } catch (e) { setState('保存失败，请核对后重试 ' + String(e)) }
    }}>{state || '确认全部入档'}</button>
  </div>
}
