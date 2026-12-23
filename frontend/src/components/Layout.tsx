import { useEffect, useState } from 'react'
import { NavLink, Outlet } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import Sidebar from './Sidebar'
import MemberSwitcher from './MemberSwitcher'
import { membersApi } from '@/lib/api'
import { useMemberStore } from '@/stores/memberStore'

const MOBILE_TABS = [
  { to: '/home', label: '速览', icon: 'home' },
  { to: '/chat', label: '咨询', icon: 'forum' },
  { to: '/reports', label: '报告', icon: 'description' },
  { to: '/metric-input', label: '指标', icon: 'monitoring' },
]

export default function Layout() {
  const setMembers = useMemberStore((s) => s.setMembers)
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false)

  // Global member fetch — ensures sidebar has members on any page entry
  const { data: members = [], isSuccess } = useQuery({
    queryKey: ['members'],
    queryFn: membersApi.list,
  })

  useEffect(() => {
    if (isSuccess) setMembers(members)
  }, [isSuccess, members, setMembers])

  return (
    <div className="flex h-[100dvh] flex-col bg-bg-secondary md:flex-row">
      {/* Mobile top bar */}
      <header className="flex h-12 shrink-0 items-center justify-between border-b border-slate-200 bg-bg-primary px-3 md:hidden">
        <div className="flex min-w-0 items-center gap-2">
          <button
            type="button"
            onClick={() => setMobileMenuOpen(true)}
            className="flex h-9 w-9 shrink-0 items-center justify-center rounded-field text-slate-600 hover:bg-slate-100"
            aria-label="打开菜单"
          >
            <span className="material-symbols-rounded text-2xl">menu</span>
          </button>
          <span className="truncate text-sm font-semibold text-slate-800">健康管家</span>
        </div>
        <MemberSwitcher compact />
      </header>

      <Sidebar mobileOpen={mobileMenuOpen} onClose={() => setMobileMenuOpen(false)} />

      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <main className="flex-1 overflow-y-auto">
          <Outlet />
        </main>
      </div>

      {/* Mobile bottom quick navigation */}
      <nav className="flex shrink-0 items-stretch border-t border-slate-200 bg-white pb-[env(safe-area-inset-bottom)] md:hidden">
        {MOBILE_TABS.map((tab) => (
          <NavLink
            key={tab.to}
            to={tab.to}
            className={({ isActive }) =>
              `flex flex-1 flex-col items-center justify-center gap-0.5 py-1.5 text-[11px] font-medium transition-colors ${
                isActive ? 'text-primary' : 'text-slate-500'
              }`
            }
          >
            <span className="material-symbols-rounded text-[20px] leading-none">{tab.icon}</span>
            <span>{tab.label}</span>
          </NavLink>
        ))}
        <button
          type="button"
          onClick={() => setMobileMenuOpen(true)}
          className="flex flex-1 flex-col items-center justify-center gap-0.5 py-1.5 text-[11px] font-medium text-slate-500"
        >
          <span className="material-symbols-rounded text-[20px] leading-none">apps</span>
          <span>更多</span>
        </button>
      </nav>
    </div>
  )
}
