import { NavLink } from 'react-router-dom'
import MemberSwitcher from './MemberSwitcher'

export interface NavItem {
  to: string
  label: string
  icon: string
}

export const NAV_ITEMS: NavItem[] = [
  { to: '/home', label: '家庭速览', icon: 'home' },
  { to: '/dashboard', label: '画像看板', icon: 'dashboard' },
  { to: '/chat', label: 'AI 咨询', icon: 'forum' },
  { to: '/reports', label: '报告管理', icon: 'description' },
  { to: '/checkup', label: '体检推荐', icon: 'monitor_heart' },
  { to: '/summaries', label: '健康小结', icon: 'summarize' },
  { to: '/assess', label: '风险自测', icon: 'monitor_heart' },
  { to: '/members', label: '成员管理', icon: 'group' },
  { to: '/metric-input', label: '健康指标', icon: 'monitoring' },
  { to: '/settings', label: '设置', icon: 'settings' },
]

interface SidebarProps {
  mobileOpen?: boolean
  onClose?: () => void
}

function SidebarContent({ onItemClick, showClose }: { onItemClick?: () => void; showClose?: boolean }) {
  return (
    <>
      {/* Logo / title */}
      <div className="flex h-16 shrink-0 items-center justify-between border-b border-slate-200 px-6">
        <div className="flex items-center gap-2">
          <span className="material-symbols-rounded text-2xl text-primary">
            health_and_safety
          </span>
          <span className="text-lg font-semibold text-slate-800">
            家庭健康管家
          </span>
        </div>
        {showClose && (
          <button
            type="button"
            onClick={onItemClick}
            className="flex h-8 w-8 items-center justify-center rounded-full text-slate-500 hover:bg-slate-100"
            aria-label="关闭菜单"
          >
            <span className="material-symbols-rounded">close</span>
          </button>
        )}
      </div>

      {/* Member switcher */}
      <div className="shrink-0 border-b border-slate-200 p-4">
        <MemberSwitcher />
      </div>

      {/* Navigation */}
      <nav className="flex-1 space-y-1 overflow-y-auto p-3">
        {NAV_ITEMS.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            onClick={onItemClick}
            className={({ isActive }) =>
              `flex items-center gap-3 rounded-field px-3 py-2.5 text-sm font-medium transition-colors ${
                isActive
                  ? 'bg-primary-light text-primary-active'
                  : 'text-slate-600 hover:bg-bg-tertiary'
              }`
            }
          >
            <span className="material-symbols-rounded text-xl">{item.icon}</span>
            {item.label}
          </NavLink>
        ))}
      </nav>
    </>
  )
}

export default function Sidebar({ mobileOpen = false, onClose }: SidebarProps) {
  return (
    <>
      {/* Desktop sidebar */}
      <aside className="hidden w-64 shrink-0 flex-col border-r border-slate-200 bg-bg-primary md:flex">
        <SidebarContent />
      </aside>

      {/* Mobile drawer */}
      {mobileOpen && (
        <div className="fixed inset-0 z-50 md:hidden">
          <div
            className="absolute inset-0 bg-black/40"
            onClick={onClose}
            aria-hidden="true"
          />
          <aside className="fixed inset-y-0 left-0 z-50 flex w-64 max-w-[80vw] flex-col bg-bg-primary shadow-xl">
            <SidebarContent onItemClick={onClose} showClose />
          </aside>
        </div>
      )}
    </>
  )
}
