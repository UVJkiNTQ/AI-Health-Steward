import { ageAt, beijingDay, latestMetrics } from '@/lib/healthDates'
import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { membersApi, metricsApi, profileApi, tasksApi } from '@/lib/api'
import { useMemberStore } from '@/stores/memberStore'
import type { FamilyMember } from '@/types'

function relationshipLabel(rel?: string): string {
  const map: Record<string, string> = {
    self: '本人',
    spouse: '配偶',
    parent: '父母',
    child: '子女',
    sibling: '兄弟姐妹',
    grandparent: '祖父母',
    other: '其他',
    '': '成员',
  }
  return map[rel ?? ''] ?? rel ?? '成员'
}

function MemberCard({ member }: { member: FamilyMember }) {
  const navigate = useNavigate()
  const setCurrentMember = useMemberStore((s) => s.setCurrentMember)

  // 拉取该成员的指标与画像，聚合异常/危急/完整度
  const { data: metrics = [], status: status0 } = useQuery({
    queryKey: ['metrics', member.id],
    queryFn: () => metricsApi.list(member.id, true),
    enabled: !!member.id,
  })
  const { data: profile, status: status1 } = useQuery({
    queryKey: ['profile', member.id],
    queryFn: () => profileApi.get(member.id),
    enabled: !!member.id,
  })
  const { data: tasks = [], status: status2 } = useQuery({
    queryKey: ['tasks', member.id],
    queryFn: () => tasksApi.list(member.id, 'open'),
    enabled: !!member.id,
  })

  const states = [status0, status1, status2]
  if (states.includes('error')) return <p role="alert" className="p-5 text-red-700">健康数据加载失败，无法判断状态，请刷新重试。</p>
  if (states.includes('pending')) return <p className="p-5">正在加载健康数据…</p>
  const today = beijingDay()
  const overdueTasks = tasks.filter((t) => t.due_date && t.due_date < today)
  const criticalTasks = tasks.filter((t) => t.priority === 'critical')
  const taskCount = tasks.length
  void criticalTasks

  const recentLatest = latestMetrics(metrics)
  const critical = recentLatest.filter((r) => r.is_critical)
  const abnormal = recentLatest.filter((r) => r.is_abnormal && !r.is_critical)
  const hasProfileData =
    !!profile &&
    (profile.diagnoses.length > 0 ||
      profile.medications.length > 0 ||
      profile.allergies.length > 0 ||
      profile.lifestyles.length > 0 ||
      profile.family_history.length > 0 ||
      profile.surgeries.length > 0 ||
      profile.vaccinations.length > 0)

  const open = () => {
    setCurrentMember(member.id)
    navigate('/dashboard')
  }

  const age = ageAt(member.birth_date)

  return (
    <button
      onClick={open}
      className="group flex flex-col rounded-card border border-slate-200 bg-white p-5 text-left shadow-sm transition-shadow hover:shadow-md"
    >
      <div className="mb-3 flex items-center gap-3">
        <div className="flex h-11 w-11 items-center justify-center rounded-full bg-primary-light text-lg font-bold text-primary">
          {member.name.slice(0, 1)}
        </div>
        <div>
          <div className="text-base font-semibold text-slate-800">{member.name}</div>
          <div className="text-xs text-slate-500">
            {relationshipLabel(member.relationship)}
            {age !== null && ` · ${age} 岁`}
          </div>
        </div>
        <span className="ml-auto material-symbols-rounded text-slate-300 transition-colors group-hover:text-primary">
          chevron_right
        </span>
      </div>

      {/* 状态统计 */}
      <div className="grid grid-cols-4 gap-2">
        <div
          className={`rounded-field px-3 py-2 text-center ${
            critical.length > 0 ? 'bg-red-50 ring-1 ring-red-200' : 'bg-bg-tertiary'
          }`}
        >
          <div className={`text-xl font-bold ${critical.length > 0 ? 'text-red-600' : 'text-slate-500'}`}>
            {critical.length}
          </div>
          <div className="text-[11px] text-slate-500">危急值</div>
        </div>
        <div className="rounded-field bg-bg-tertiary px-3 py-2 text-center">
          <div className={`text-xl font-bold ${abnormal.length > 0 ? 'text-amber-600' : 'text-slate-500'}`}>
            {abnormal.length}
          </div>
          <div className="text-[11px] text-slate-500">异常项</div>
        </div>
        <div className="rounded-field bg-bg-tertiary px-3 py-2 text-center">
          <div className="text-xl font-bold text-slate-600">{metrics.length}</div>
          <div className="text-[11px] text-slate-500">数据记录</div>
        </div>
        <div
          className={`rounded-field px-3 py-2 text-center ${
            taskCount > 0 ? 'bg-indigo-50 ring-1 ring-indigo-200' : 'bg-bg-tertiary'
          }`}
        >
          <div className={`text-xl font-bold ${taskCount > 0 ? 'text-indigo-600' : 'text-slate-500'}`}>
            {taskCount}
          </div>
          <div className="text-[11px] text-slate-500">待办</div>
        </div>
      </div>

      {/* 提醒文案 */}
      <div className="mt-3 min-h-[1.25rem] text-xs">
        {critical.length > 0 ? (
          <span className="font-medium text-red-600">⚠ 存在危急值，请尽快就医</span>
        ) : taskCount > 0 ? (
          <span className="font-medium text-indigo-600">
            📋 {taskCount} 项待办
            {overdueTasks.length > 0 && (
              <span className="text-red-600">（{overdueTasks.length} 项已逾期）</span>
            )}
          </span>
        ) : abnormal.length > 0 ? (
          <span className="text-amber-600">有 {abnormal.length} 项指标异常，建议关注</span>
        ) : !hasProfileData && metrics.length === 0 ? (
          <span className="text-slate-400">暂无数据，点击开始记录</span>
        ) : (
          <span className="text-emerald-600">最新记录未标记异常</span>
        )}
      </div>
    </button>
  )
}

export default function Home() {
  const navigate = useNavigate()
  const { data: members = [], status: status3 } = useQuery({
    queryKey: ['members'],
    queryFn: membersApi.list,
  })

  if (status3 !== 'success') return <p className="p-5">{status3 === 'error' ? '成员加载失败，请刷新重试' : '正在加载成员…'}</p>
  return (
    <div className="space-y-6 p-6">
      <header>
        <h1 className="text-2xl font-bold text-slate-800">家庭健康速览</h1>
        <p className="mt-1 text-sm text-slate-500">
          全家健康状态一屏掌握，点击任一成员进入详细画像。
        </p>
      </header>

      {members.length === 0 ? (
        <div className="rounded-card border border-slate-200 bg-white p-10 text-center">
          <p className="text-slate-500">还没有成员，先去「成员管理」添加家庭成员吧。</p>
          <button
            onClick={() => navigate('/members')}
            className="mt-4 rounded-field bg-primary px-4 py-2 text-sm font-medium text-white hover:bg-primary-dark"
          >
            前往成员管理
          </button>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {members.map((m) => (
            <MemberCard key={m.id} member={m} />
          ))}
        </div>
      )}
    </div>
  )
}