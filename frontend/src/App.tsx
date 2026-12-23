import { Routes, Route, Navigate } from 'react-router-dom'
import { useMemberStore } from '@/stores/memberStore'
import Layout from './components/Layout'

import { lazy, Suspense } from 'react'

const Home = lazy(() => import('./pages/Home'))
const Dashboard = lazy(() => import('./pages/Dashboard'))
const Chat = lazy(() => import('./pages/Chat'))
const Reports = lazy(() => import('./pages/Reports'))
const LabCompare = lazy(() => import('./pages/LabCompare'))
const Members = lazy(() => import('./pages/Members'))
const MetricInput = lazy(() => import('./pages/MetricInput'))
const Settings = lazy(() => import('./pages/Settings'))
const CheckupRecommend = lazy(() => import('./pages/CheckupRecommend'))
const Summaries = lazy(() => import('./pages/Summaries'))
const Assess = lazy(() => import('./pages/Assess'))
const AssessResult = lazy(() => import('./pages/AssessResult'))

export default function App() {
  const member = useMemberStore(state => state.currentMemberId)
  return (
    <Suspense fallback={<p className="p-5">加载中…</p>}>
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<Home />} />
        <Route path="/home" element={<Home />} />
        <Route path="/dashboard" element={<Dashboard key={member} />} />
        <Route path="/chat" element={<Chat />} />
        <Route path="/reports" element={<Reports key={member} />} />
        <Route path="/reports/compare" element={<LabCompare key={member} />} />
        <Route path="/members" element={<Members />} />
        <Route path="/metric-input" element={<MetricInput key={member} />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/checkup" element={<CheckupRecommend key={member} />} />
        <Route path="/summaries" element={<Summaries key={member} />} />
        <Route path="/assess" element={<Assess key={member} />} />
        <Route path="/assess/result/:id" element={<AssessResult key={member} />} />
        <Route path="*" element={<Navigate to="/dashboard" replace />} />
      </Route>
    </Routes>
    </Suspense>
  )
}
