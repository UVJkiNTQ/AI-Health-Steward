import { useEffect, useRef, type ReactNode } from 'react'
import type { LabCell, LabComparison, LabReportColumn, LabResult } from '@/lib/api'

const FLAG_LABELS = { high: '偏高', low: '偏低', abnormal: '异常' }

/** 入档时刻按浏览器时区显示，带时分以区分同一天入档的几份。报告日期不能走这里，它是纯日期。 */
function archivedOn(report: LabReportColumn): string {
  const time = new Date(report.archived_at).toLocaleString('zh-CN', {
    year: 'numeric', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  })
  return `${time} 入档`
}

export function reportLabel(report: LabReportColumn): string {
  if (!report.report_date) return `未识别日期（${archivedOn(report)}）`
  return report.same_day_no ? `${report.report_date} 第 ${report.same_day_no} 份` : report.report_date
}

function referenceText({ value, reference_lower: lower, reference_upper: upper }: LabResult): string | null {
  if (lower != null && upper != null) return `参考 ${lower}–${upper}`
  if (lower != null) return `参考 ≥ ${lower}`
  if (upper != null) return `参考 ≤ ${upper}`
  return value != null ? '无参考范围' : null
}

const signed = (n: number) => (n > 0 ? `+${n}` : String(n))

/** 一格里的变化说明。baseline 是「上次」或具体哪一份报告。 */
function changeText({ change, results }: LabCell, baseline: ReactNode): ReactNode {
  if (!change) return null
  const { delta, percent, reason } = change
  switch (reason) {
    case 'unit_mismatch':
      return <>单位与{baseline}不同，不能直接比较</>
    case 'unit_missing':
      return <>{results[0].unit ? baseline : '本次'}没写单位，不能直接比较</>
    case 'multiple':
      return <>本次或{baseline}有多个结果，未计算变化</>
    case 'qualitative':
      // 本次就是文字结果时，没有人会期待看到差值，不必解释
      return results[0].value != null ? <>{baseline}是文字结果，未计算变化</> : null
  }
  if (delta == null) return null
  if (delta === 0) return <>与{baseline}相同</>
  const share = percent == null ? '' : ` (${percent === 0 ? '不足 0.1' : signed(percent)}%)`
  return (
    <>
      <span className="whitespace-nowrap">较{baseline}</span>{' '}
      <span className="whitespace-nowrap">{signed(delta) + share}</span>
    </>
  )
}

function Cell({ cell, baseline, showUnit }: { cell: LabCell; baseline: ReactNode; showUnit: boolean }) {
  const text = changeText(cell, baseline)
  const change = text && <div className="text-xs text-slate-600">{text}</div>
  const single = cell.results.length === 1
  return (
    <>
      {cell.results.map((r, i) => {
        const reference = referenceText(r)
        return (
          <div key={i} className={i > 0 ? 'mt-1.5 border-t border-dashed border-slate-200 pt-1.5' : ''}>
            <div className="flex flex-wrap items-baseline gap-x-1.5">
              <span className={`text-base ${r.flag ? 'font-semibold text-amber-700' : 'text-slate-800'}`}>
                {r.text ?? r.value}
              </span>
              {showUnit && (r.unit || r.value != null) && (
                <span className="text-xs text-slate-500">{r.unit ?? '没写单位'}</span>
              )}
              {r.flag && (
                <span className="rounded-full bg-amber-100 px-1.5 py-0.5 text-xs text-amber-700">
                  {FLAG_LABELS[r.flag]}
                </span>
              )}
            </div>
            {single && change}
            {reference && <div className="text-xs text-slate-400">{reference}</div>}
          </div>
        )
      })}
      {!single && change}
    </>
  )
}

/**
 * 行 = 检验项目，列 = 各次报告（旧 → 新）。横竖都在这个容器里滚动，表头和项目名固定。
 * 固定用 -1px 而不是 0：滚动位置带小数时，边缘会漏出底下的文字。
 */
export default function LabComparisonTable({ table }: { table: LabComparison }) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const columns = table.reports.filter((r) => r.selected)

  // 列多时先看到最近的报告，往左滑看更早的
  useEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollLeft = scrollRef.current.scrollWidth
  }, [])

  const baselineLabel = (cell: LabCell, column: LabReportColumn): ReactNode => {
    const index = table.reports.findIndex((r) => r.key === cell.change?.baseline_key)
    if (index < 0) return null
    const baseline = table.reports[index]
    // 只有紧邻的前一份才叫「上次」。跨过了别的报告，或那天有好几份，就写明是哪一份
    if (table.reports[index + 1].key === column.key && !baseline.same_day_no) return '上次'
    return <> <span className="whitespace-nowrap">{reportLabel(baseline)}</span> </>
  }

  return (
    <div
      ref={scrollRef}
      tabIndex={0}
      role="region"
      aria-label={`${table.report_name}历次对比表，可横向滚动`}
      className="min-h-0 overflow-auto"
    >
      <table className="min-w-full border-separate border-spacing-0 text-sm">
        <thead>
          <tr>
            <th
              scope="col"
              className="sticky -left-px -top-px z-20 w-28 min-w-28 border-b border-r border-slate-200 bg-slate-50 px-3 py-2 text-left align-top text-xs font-medium text-slate-500 sm:w-44 sm:min-w-44 sm:px-4"
            >
              检验项目
            </th>
            {columns.map((r) => (
              <th
                key={r.key}
                scope="col"
                className="sticky -top-px z-10 min-w-[8.25rem] border-b border-slate-200 bg-slate-50 px-3 py-2 text-left align-top font-medium text-slate-700 sm:min-w-[10rem] sm:px-4"
              >
                {r.report_date ?? '未识别日期'}
                {r.same_day_no && (
                  <div className="text-xs font-normal text-slate-500">当天第 {r.same_day_no} 份</div>
                )}
                {!r.report_date && (
                  <div className="text-xs font-normal text-slate-500">{archivedOn(r)}，不计算变化</div>
                )}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {table.rows.map((row) => (
            <tr key={row.name}>
              <th
                scope="row"
                className="sticky -left-px z-10 w-28 min-w-28 break-words border-b border-r border-slate-200 bg-white px-3 py-2 text-left align-top font-medium text-slate-700 sm:w-44 sm:min-w-44 sm:px-4"
              >
                {row.name}
                {(row.unit || !row.unit_consistent) && (
                  <div className="text-xs font-normal text-slate-500">{row.unit ?? '各次单位不一致'}</div>
                )}
                {row.aliases.length > 0 && (
                  <div className="text-xs font-normal text-slate-400">也写作 {row.aliases.join('、')}</div>
                )}
              </th>
              {columns.map((column) => {
                const cell = row.cells[column.key]
                return (
                  <td
                    key={column.key}
                    className={`border-b border-slate-100 px-3 py-2 align-top sm:px-4 ${
                      cell?.results.some((r) => r.flag) ? 'bg-amber-50' : ''
                    }`}
                  >
                    {cell ? (
                      <Cell cell={cell} baseline={baselineLabel(cell, column)} showUnit={!row.unit_consistent} />
                    ) : (
                      // 不用「—」：尿检的「-」是阴性，两者太像
                      <span className="text-xs text-slate-400">无结果</span>
                    )}
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
