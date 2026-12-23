import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import LabComparisonTable, { reportLabel } from '@/components/LabComparisonTable'
import { labComparisonApi } from '@/lib/api'
import { useMemberStore } from '@/stores/memberStore'

const RECENT_PRESETS = [3, 5]

function Notice({ icon, title, children, spin }: { icon: string; title?: string; children?: ReactNode; spin?: boolean }) {
  return (
    <div className="flex flex-1 flex-col items-center justify-center px-6 py-16 text-center">
      <span className={`material-symbols-rounded text-5xl text-slate-300 ${spin ? 'animate-spin' : ''}`}>{icon}</span>
      {title && <p className="mt-3 text-slate-600">{title}</p>}
      {children && <div className="mt-2 max-w-md text-sm text-slate-500">{children}</div>}
    </div>
  )
}

function LoadError({ error, onRetry }: { error: Error; onRetry: () => void }) {
  return (
    <Notice icon="cloud_off" title="加载失败">
      <p>{error.message}</p>
      <button
        onClick={() => onRetry()}
        className="mt-4 rounded-field bg-primary px-4 py-2 text-sm text-white transition hover:bg-primary-hover"
      >
        重试
      </button>
    </Notice>
  )
}

function UploadLink() {
  return (
    <Link
      to="/reports"
      className="mt-4 inline-block rounded-field bg-primary px-4 py-2 text-sm text-white transition hover:bg-primary-hover"
    >
      去上传报告
    </Link>
  )
}

function ReadingGuide() {
  return (
    <details className="shrink-0 border-t border-slate-200 px-4 py-2 text-xs leading-5 text-slate-500">
      <summary className="cursor-pointer">
        琥珀色 = 那次结果异常，变化不代表好坏。
        <span className="whitespace-nowrap text-primary">更多说明</span>
      </summary>
      <ul className="mt-1 max-h-40 list-disc space-y-1 overflow-y-auto pl-4">
        <li>「偏高」「偏低」按那次报告写的参考范围判断，不同医院的范围可能不同。参考范围判断不了时，沿用报告自己标的「异常」。</li>
        <li>变化是和更早一次有这个项目的报告相比的数值差。单位不同、只有一次写了单位，或结果是文字时不计算，也不会替你换算单位。</li>
        <li>同一天的几份报告分不清先后，互相不比较，各自和更早日期的报告比。</li>
        <li>没识别到日期的报告按入档时间排列，不计算变化。</li>
        <li>「无结果」表示那次没做这个项目、没识别出来，或入档时没有勾选。</li>
        <li>同一个项目在不同医院叫法不同时会分成几行。系统不会猜着合并，以免把两个项目混成一个。</li>
        <li>本页只做数据对照，不是诊断。对结果有疑问请咨询医生。</li>
      </ul>
    </details>
  )
}

/** selection 为 null 时对比全部报告。 */
function useComparison(memberId: number, reportName: string, selection: string[] | null) {
  return useQuery({
    // 'metrics' 开头：新报告入档后会随其他指标一起刷新
    queryKey: ['metrics', memberId, 'lab-comparison', reportName, selection],
    queryFn: () => labComparisonApi.get(memberId, reportName, selection),
    enabled: selection === null || selection.length >= 2,
    placeholderData: keepPreviousData,
  })
}

/** 一种检验的对比。切换成员或检验类型时由 key 重建，选择的报告随之重置。 */
function Comparison({ memberId, reportName }: { memberId: number; reportName: string }) {
  const [selection, setSelection] = useState<string[] | null>(null)
  // 选择按钮来自全部报告，改选后加载失败时仍然可用
  const all = useComparison(memberId, reportName, null)
  const { data: table, error, isPlaceholderData, refetch } = useComparison(memberId, reportName, selection)

  if (!all.data) {
    return all.error ? <LoadError error={all.error} onRetry={all.refetch} /> : <Notice icon="progress_activity" spin />
  }

  const { reports, aliases } = all.data
  if (reports.length < 2) {
    return (
      <Notice icon="compare_arrows" title={`「${reportName}」只有 1 次报告，还没法对比`}>
        {reports[0] && <p>已入档：{reportLabel(reports[0])}，共 {reports[0].item_count} 项。</p>}
        <p>下次同类检验入档后，这里会按日期并排显示，并算出每一项变了多少。</p>
        <UploadLink />
      </Notice>
    )
  }

  const allKeys = reports.map((r) => r.key)
  const selected = selection ?? allKeys
  const select = (keys: string[]) => setSelection(keys.length === allKeys.length ? null : keys)
  const presets = [
    { label: '全部', keys: allKeys },
    ...RECENT_PRESETS.filter((n) => n < allKeys.length).map((n) => ({
      label: `最近 ${n} 次`,
      keys: allKeys.slice(-n),
    })),
  ]

  return (
    <>
      <div className="shrink-0 border-b border-slate-200 bg-white px-4 py-2.5 sm:px-6">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
          <span>
            参与对比 {selected.length}/{allKeys.length} 次
          </span>
          {presets.map((p) => (
            <button key={p.label} onClick={() => select(p.keys)} className="py-1 text-primary hover:underline">
              {p.label}
            </button>
          ))}
          {aliases.length > 0 && <span>包含写作「{aliases.join('」「')}」的报告</span>}
        </div>
        {/* 放不下时露出半行，提示还能往下滑 */}
        <div className="mt-1.5 flex max-h-[5.25rem] flex-wrap gap-1.5 overflow-y-auto">
          {reports.map((r) => {
            const active = selected.includes(r.key)
            return (
              <button
                key={r.key}
                aria-pressed={active}
                onClick={() =>
                  select(allKeys.filter((k) => (k === r.key ? !active : selected.includes(k))))
                }
                className={`flex items-center gap-1 rounded-full border px-2.5 py-1.5 text-xs transition ${
                  active
                    ? 'border-primary bg-primary-light text-primary-active'
                    : 'border-slate-200 text-slate-500 hover:border-primary hover:text-primary'
                }`}
              >
                {/* 图标字体的样式后加载，字号不加 ! 会被它盖过 */}
                <span className="material-symbols-rounded !text-base !leading-none">{active ? 'check' : 'add'}</span>
                {reportLabel(r)}
              </button>
            )
          })}
        </div>
      </div>

      {selected.length < 2 ? (
        <Notice icon="checklist" title="请至少选择 2 次报告" />
      ) : !table ? (
        error ? <LoadError error={error} onRetry={refetch} /> : <Notice icon="progress_activity" spin />
      ) : (
        <div
          className={`flex min-h-[14rem] flex-col overflow-hidden border-b border-slate-200 bg-white transition-opacity sm:m-6 sm:rounded-card sm:border ${
            isPlaceholderData ? 'opacity-60' : ''
          }`}
        >
          <LabComparisonTable table={table} />
          <ReadingGuide />
        </div>
      )}
    </>
  )
}

export default function LabCompare() {
  const { currentMemberId, members } = useMemberStore()
  const [searchParams, setSearchParams] = useSearchParams()
  const activeTabRef = useRef<HTMLButtonElement>(null)
  const currentMember = members.find((m) => m.id === currentMemberId)

  const { data: types, error, refetch } = useQuery({
    queryKey: ['metrics', currentMemberId, 'lab-comparison', 'types'],
    queryFn: () => labComparisonApi.types(Number(currentMemberId)),
    enabled: !!currentMemberId,
  })

  const requested = searchParams.get('type') ?? ''
  const active = types?.find((t) => t.report_name === requested || t.aliases.includes(requested)) ?? types?.[0]

  // 从健康指标页带着类型进来时，让选中的标签出现在可视范围内
  useEffect(() => {
    activeTabRef.current?.scrollIntoView({ block: 'nearest', inline: 'center' })
  }, [active?.report_name])

  if (!currentMemberId) {
    return (
      <div className="flex h-full">
        <Notice icon="person_add">请先选择家庭成员</Notice>
      </div>
    )
  }

  return (
    <div className="flex h-full flex-col">
      {/* Header */}
      <div className="flex shrink-0 items-center gap-2 border-b border-slate-200 bg-white px-4 py-2.5 sm:px-6 sm:py-3">
        <Link to="/reports" aria-label="返回报告管理" className="flex text-slate-400 hover:text-slate-600">
          <span className="material-symbols-rounded">arrow_back</span>
        </Link>
        <span className="material-symbols-rounded shrink-0 text-primary">compare_arrows</span>
        <h1 className="truncate text-base font-medium text-slate-800 sm:text-lg">历次检验对比</h1>
        {currentMember && (
          <span className="ml-1 hidden rounded-full bg-primary-light px-2 py-0.5 text-xs text-primary sm:ml-2 sm:inline">
            {currentMember.name}
          </span>
        )}
      </div>

      {!types ? (
        error ? <LoadError error={error} onRetry={refetch} /> : <Notice icon="progress_activity" spin />
      ) : !active ? (
        <Notice icon="science" title="还没有检验报告">
          <p>上传血常规、肝功能等检验单并确认入档后，可以在这里把历次结果按日期并排对比。</p>
          <UploadLink />
        </Notice>
      ) : (
        <>
          {/* Report type tabs */}
          <div className="flex shrink-0 gap-1 overflow-x-auto border-b border-slate-200 bg-white px-3 sm:px-6">
            {types.map((t) => {
              const isActive = t.report_name === active.report_name
              return (
                <button
                  key={t.report_name}
                  ref={isActive ? activeTabRef : undefined}
                  aria-pressed={isActive}
                  onClick={() => setSearchParams({ type: t.report_name }, { replace: true })}
                  className={`relative shrink-0 whitespace-nowrap px-3 py-2.5 text-sm font-medium transition sm:px-4 ${
                    isActive ? 'text-primary' : 'text-slate-500 hover:text-slate-700'
                  }`}
                >
                  {t.report_name}
                  <span className="ml-1 text-xs font-normal text-slate-400">{t.report_count} 次</span>
                  {isActive && <div className="absolute bottom-0 left-0 right-0 h-0.5 rounded-full bg-primary" />}
                </button>
              )
            })}
          </div>
          <Comparison
            key={`${currentMemberId}:${active.report_name}`}
            memberId={currentMemberId}
            reportName={active.report_name}
          />
        </>
      )}
    </div>
  )
}
