import { useState, useEffect, type ReactNode } from 'react'
import { BASE_URL } from '@/lib/api'

export default function Login({ children }: { children: ReactNode }) {
  const [active, setActive] = useState(!!sessionStorage.getItem('auth_token'))
  const [pair, setPair] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    function logout() {
      sessionStorage.removeItem('auth_token')
      window.location.reload()
    }
    window.addEventListener('session-expired', logout)
    return () => window.removeEventListener('session-expired', logout)
  }, [])
  if (active) return <>{children}<button className="fixed right-2 top-1 z-50 rounded bg-white p-1 text-xs text-slate-600"
    onClick={() => window.dispatchEvent(new Event('session-expired'))}>退出登录</button></>
  return <main className="mx-auto max-w-sm px-5 pt-24">
    <h1 className="text-xl font-bold">家庭健康管家</h1>
    <form className="mt-6 space-y-4" onSubmit={async event => {
      event.preventDefault()
      let token = String(new FormData(event.currentTarget).get('token')).trim()
      setBusy(true)
      setError('')
      try {
        if (pair) {
          const res = await fetch(`${BASE_URL}/pair/redeem`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ code: token, platform: 'web', device_name: '浏览器' }),
          })
          if (!res.ok) throw new Error('配对失败，请检查配对码或稍后再试')
          token = (await res.json()).token
        }
        const res = await fetch(`${BASE_URL}/members`, { headers: { Authorization: `Bearer ${token}` } })
        if (!res.ok) throw new Error(res.status === 401 ? '访问令牌无效' : '无法读取成员，请检查服务和权限')
        sessionStorage.setItem('auth_token', token)
        setActive(true)
      } catch (e) {
        setError(e instanceof TypeError ? '连接失败，请检查服务地址和网络' : String(e))
      } finally { setBusy(false) }
    }}>
      <label className="block">{pair ? '一次性配对码' : '管理员访问令牌'}
        <input key={String(pair)} className="mt-2 w-full rounded border p-3" required type="password" name="token" autoComplete="off" />
      </label>
      <p className="text-sm text-slate-600">{pair ? '请管理员在设置中生成配对码。' : '首次使用请在 backend/.env 中设置 AUTH_TOKEN 并重启后端。'}登录仅在当前标签页会话内有效。</p>
      {error && <p role="alert" className="text-red-700">{error}</p>}
      <button disabled={busy} className="w-full rounded bg-teal-700 p-3 text-white">{busy ? '验证中…' : '登录'}</button>
      <button type="button" disabled={busy} onClick={() => { setPair(!pair); setError('') }}>
        {pair ? '使用管理员令牌' : '使用配对码'}
      </button>
    </form>
  </main>
}
