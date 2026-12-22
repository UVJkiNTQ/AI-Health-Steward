import { useCallback, useEffect, useRef, useState } from 'react'
import * as pdfjsLib from 'pdfjs-dist'
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'

pdfjsLib.GlobalWorkerOptions.workerSrc = pdfWorkerUrl

const MAX_LONG_EDGE = 2048
const JPEG_QUALITY = 0.88
const TOP_MASK_HEIGHT = 0.15

type ToolMode = 'rect' | 'brush'
type MaskStyle = 'black' | 'mosaic'
type BrushSize = 'sm' | 'md' | 'lg'

const BRUSH_WIDTHS: Record<BrushSize, number> = {
  sm: 0.025,
  md: 0.045,
  lg: 0.08,
}

interface Point {
  x: number
  y: number
}

interface RectShape {
  kind: 'rect'
  style: MaskStyle
  x: number
  y: number
  w: number
  h: number
}

interface BrushShape {
  kind: 'brush'
  style: MaskStyle
  size: number
  points: Point[]
}

type RedactShape = RectShape | BrushShape

interface RenderedPage {
  width: number
  height: number
  canvas: HTMLCanvasElement
}

export interface RedactionModalProps {
  file: File
  onCancel: () => void
  onConfirm: (originalFile: File, redactedFiles: File[]) => void
}

function buildMosaicCanvas(base: HTMLCanvasElement): HTMLCanvasElement {
  const { width, height } = base
  const blockSize = Math.max(8, Math.round(Math.min(width, height) / 42))
  const smallW = Math.max(1, Math.round(width / blockSize))
  const smallH = Math.max(1, Math.round(height / blockSize))

  const small = document.createElement('canvas')
  small.width = smallW
  small.height = smallH
  const sCtx = small.getContext('2d')
  if (sCtx) {
    sCtx.imageSmoothingEnabled = true
    sCtx.drawImage(base, 0, 0, smallW, smallH)
  }

  const out = document.createElement('canvas')
  out.width = width
  out.height = height
  const oCtx = out.getContext('2d')
  if (oCtx) {
    oCtx.imageSmoothingEnabled = false
    oCtx.drawImage(small, 0, 0, smallW, smallH, 0, 0, width, height)
  }
  return out
}

function traceBrushPath(ctx: CanvasRenderingContext2D, shape: BrushShape, w: number, h: number) {
  const lineWidth = Math.max(4, shape.size * w)
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'
  ctx.lineWidth = lineWidth
  ctx.beginPath()
  if (shape.points.length === 1) {
    const p = shape.points[0]
    ctx.arc(p.x * w, p.y * h, lineWidth / 2, 0, Math.PI * 2)
    return 'fill' as const
  }
  ctx.moveTo(shape.points[0].x * w, shape.points[0].y * h)
  for (let i = 1; i < shape.points.length; i++) {
    ctx.lineTo(shape.points[i].x * w, shape.points[i].y * h)
  }
  return 'stroke' as const
}

function drawShapes(
  ctx: CanvasRenderingContext2D,
  page: RenderedPage,
  shapes: RedactShape[],
  getMosaic: () => HTMLCanvasElement,
) {
  const { width: w, height: h } = page
  for (const shape of shapes) {
    if (shape.kind === 'rect') {
      const rx = Math.min(shape.x, shape.x + shape.w) * w
      const ry = Math.min(shape.y, shape.y + shape.h) * h
      const rw = Math.abs(shape.w) * w
      const rh = Math.abs(shape.h) * h
      if (rw < 1 || rh < 1) continue

      if (shape.style === 'black') {
        ctx.fillStyle = '#0f172a'
        ctx.fillRect(rx, ry, rw, rh)
      } else {
        const mosaic = getMosaic()
        ctx.save()
        ctx.beginPath()
        ctx.rect(rx, ry, rw, rh)
        ctx.clip()
        ctx.drawImage(mosaic, 0, 0, w, h)
        ctx.restore()
      }
    } else if (shape.points.length > 0) {
      if (shape.style === 'black') {
        ctx.save()
        const mode = traceBrushPath(ctx, shape, w, h)
        if (mode === 'fill') {
          ctx.fillStyle = '#0f172a'
          ctx.fill()
        } else {
          ctx.strokeStyle = '#0f172a'
          ctx.stroke()
        }
        ctx.restore()
      } else {
        // Mask the mosaic layer onto a scratch canvas so overlapping strokes fully replace pixels.
        const maskCanvas = document.createElement('canvas')
        maskCanvas.width = w
        maskCanvas.height = h
        const mCtx = maskCanvas.getContext('2d')
        if (!mCtx) continue
        const mode = traceBrushPath(mCtx, shape, w, h)
        if (mode === 'fill') {
          mCtx.fillStyle = '#000'
          mCtx.fill()
        } else {
          mCtx.strokeStyle = '#000'
          mCtx.stroke()
        }
        mCtx.globalCompositeOperation = 'source-in'
        mCtx.drawImage(getMosaic(), 0, 0, w, h)
        ctx.drawImage(maskCanvas, 0, 0, w, h)
      }
    }
  }
}

async function renderImageToPage(file: File): Promise<RenderedPage> {
  const url = URL.createObjectURL(file)
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image()
      el.onload = () => resolve(el)
      el.onerror = () => reject(new Error('图片加载失败'))
      el.src = url
    })
    const longEdge = Math.max(img.naturalWidth, img.naturalHeight)
    const scale = longEdge > MAX_LONG_EDGE ? MAX_LONG_EDGE / longEdge : 1
    const width = Math.max(1, Math.round(img.naturalWidth * scale))
    const height = Math.max(1, Math.round(img.naturalHeight * scale))
    const canvas = document.createElement('canvas')
    canvas.width = width
    canvas.height = height
    const ctx = canvas.getContext('2d')
    if (!ctx) throw new Error('无法初始化画布')
    ctx.fillStyle = '#ffffff'
    ctx.fillRect(0, 0, width, height)
    ctx.drawImage(img, 0, 0, width, height)
    return { width, height, canvas }
  } finally {
    URL.revokeObjectURL(url)
  }
}

function canvasToJpegFile(canvas: HTMLCanvasElement, filename: string): Promise<File> {
  return new Promise((resolve, reject) => {
    canvas.toBlob(
      (blob) => {
        if (!blob) {
          reject(new Error('导出打码图片失败'))
          return
        }
        resolve(new File([blob], filename, { type: 'image/jpeg' }))
      },
      'image/jpeg',
      JPEG_QUALITY,
    )
  })
}

export default function RedactionModal({ file, onCancel, onConfirm }: RedactionModalProps) {
  const [pages, setPages] = useState<RenderedPage[]>([])
  const [currentPage, setCurrentPage] = useState(0)
  const [shapesByPage, setShapesByPage] = useState<Record<number, RedactShape[]>>({})
  const [loading, setLoading] = useState(true)
  const [loadProgress, setLoadProgress] = useState<{ current: number; total: number } | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [exporting, setExporting] = useState(false)

  const [toolMode, setToolMode] = useState<ToolMode>('rect')
  const [maskStyle, setMaskStyle] = useState<MaskStyle>('black')
  const [brushSize, setBrushSize] = useState<BrushSize>('md')
  const [draftShape, setDraftShape] = useState<RedactShape | null>(null)

  const canvasRef = useRef<HTMLCanvasElement>(null)
  const mosaicCacheRef = useRef<Map<number, HTMLCanvasElement>>(new Map())
  const drawingPointerIdRef = useRef<number | null>(null)
  const rectStartRef = useRef<Point | null>(null)

  const getMosaicForPage = useCallback((pageIdx: number, page: RenderedPage): HTMLCanvasElement => {
    const cached = mosaicCacheRef.current.get(pageIdx)
    if (cached) return cached
    const mosaic = buildMosaicCanvas(page.canvas)
    mosaicCacheRef.current.set(pageIdx, mosaic)
    return mosaic
  }, [])

  // Load image or PDF pages locally in browser
  useEffect(() => {
    let cancelled = false
    let loadingTask: pdfjsLib.PDFDocumentLoadingTask | null = null
    let pdfDoc: pdfjsLib.PDFDocumentProxy | null = null
    mosaicCacheRef.current.clear()
    setLoading(true)
    setLoadError(null)
    setLoadProgress(null)
    setPages([])
    setShapesByPage({})
    setCurrentPage(0)
    setDraftShape(null)

    const load = async () => {
      try {
        if (file.type === 'application/pdf') {
          const buf = await file.arrayBuffer()
          if (cancelled) return
          loadingTask = pdfjsLib.getDocument({ data: buf })
          pdfDoc = await loadingTask.promise
          if (cancelled) {
            await loadingTask.destroy()
            loadingTask = null
            pdfDoc = null
            return
          }
          const numPages = pdfDoc.numPages
          const rendered: RenderedPage[] = []
          for (let pageNum = 1; pageNum <= numPages; pageNum++) {
            if (cancelled) break
            setLoadProgress({ current: pageNum, total: numPages })
            const pdfPage = await pdfDoc.getPage(pageNum)
            const baseViewport = pdfPage.getViewport({ scale: 1 })
            const longEdge = Math.max(baseViewport.width, baseViewport.height)
            const targetScale = Math.min(2, MAX_LONG_EDGE / Math.max(1, longEdge))
            const viewport = pdfPage.getViewport({ scale: Math.max(0.5, targetScale) })
            const canvas = document.createElement('canvas')
            canvas.width = Math.max(1, Math.round(viewport.width))
            canvas.height = Math.max(1, Math.round(viewport.height))
            const ctx = canvas.getContext('2d')
            if (!ctx) throw new Error('无法初始化 PDF 画布')
            ctx.fillStyle = '#ffffff'
            ctx.fillRect(0, 0, canvas.width, canvas.height)
            await pdfPage.render({ canvas, viewport }).promise
            pdfPage.cleanup()
            rendered.push({ width: canvas.width, height: canvas.height, canvas })
          }
          if (!cancelled) {
            setPages(rendered)
            setLoading(false)
          }
        } else {
          const page = await renderImageToPage(file)
          if (!cancelled) {
            setPages([page])
            setLoading(false)
          }
        }
      } catch (err) {
        if (!cancelled) {
          setLoadError(err instanceof Error ? err.message : '文件解析失败，请重试')
          setLoading(false)
        }
      } finally {
        if (pdfDoc) {
          pdfDoc.cleanup().catch(() => undefined)
        }
        if (loadingTask) {
          loadingTask.destroy().catch(() => undefined)
        }
      }
    }

    load()
    return () => {
      cancelled = true
    }
  }, [file])

  // Redraw active canvas whenever page, shapes, or draft changes
  useEffect(() => {
    const canvas = canvasRef.current
    const page = pages[currentPage]
    if (!canvas || !page) return
    if (canvas.width !== page.width) canvas.width = page.width
    if (canvas.height !== page.height) canvas.height = page.height
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    ctx.clearRect(0, 0, page.width, page.height)
    ctx.drawImage(page.canvas, 0, 0)
    const saved = shapesByPage[currentPage] ?? []
    const allShapes = draftShape ? [...saved, draftShape] : saved
    if (allShapes.length > 0) {
      drawShapes(ctx, page, allShapes, () => getMosaicForPage(currentPage, page))
    }
  }, [pages, currentPage, shapesByPage, draftShape, getMosaicForPage])

  const handleUndo = useCallback(() => {
    setShapesByPage((prev) => {
      const list = prev[currentPage]
      if (!list || list.length === 0) return prev
      return { ...prev, [currentPage]: list.slice(0, -1) }
    })
  }, [currentPage])

  // Ctrl+Z / Cmd+Z undo shortcut
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
        e.preventDefault()
        handleUndo()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [handleUndo])

  const getNormalizedPoint = (e: React.PointerEvent<HTMLCanvasElement>): Point | null => {
    const rect = e.currentTarget.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return null
    return {
      x: Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width)),
      y: Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height)),
    }
  }

  const handlePointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (loading || exporting || !pages[currentPage]) return
    if (drawingPointerIdRef.current !== null) return
    const pt = getNormalizedPoint(e)
    if (!pt) return
    e.preventDefault()
    e.currentTarget.setPointerCapture(e.pointerId)
    drawingPointerIdRef.current = e.pointerId

    if (toolMode === 'rect') {
      rectStartRef.current = pt
      setDraftShape({ kind: 'rect', style: maskStyle, x: pt.x, y: pt.y, w: 0, h: 0 })
    } else {
      setDraftShape({
        kind: 'brush',
        style: maskStyle,
        size: BRUSH_WIDTHS[brushSize],
        points: [pt],
      })
    }
  }

  const handlePointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (drawingPointerIdRef.current !== e.pointerId) return
    const pt = getNormalizedPoint(e)
    if (!pt) return
    e.preventDefault()

    setDraftShape((prev) => {
      if (!prev) return null
      if (prev.kind === 'rect') {
        const start = rectStartRef.current ?? { x: prev.x, y: prev.y }
        return {
          ...prev,
          x: start.x,
          y: start.y,
          w: pt.x - start.x,
          h: pt.y - start.y,
        }
      }
      return { ...prev, points: [...prev.points, pt] }
    })
  }

  const commitDraft = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (drawingPointerIdRef.current !== e.pointerId) return
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
    drawingPointerIdRef.current = null
    rectStartRef.current = null

    setDraftShape((prev) => {
      if (!prev) return null
      const valid =
        prev.kind === 'rect'
          ? Math.abs(prev.w) > 0.005 && Math.abs(prev.h) > 0.005
          : prev.points.length > 0
      if (valid) {
        setShapesByPage((map) => ({
          ...map,
          [currentPage]: [...(map[currentPage] ?? []), prev],
        }))
      }
      return null
    })
  }

  const handleMaskTopCurrent = () => {
    const topMask: RedactShape = { kind: 'rect', style: maskStyle, x: 0, y: 0, w: 1, h: TOP_MASK_HEIGHT }
    setShapesByPage((prev) => ({
      ...prev,
      [currentPage]: [...(prev[currentPage] ?? []), topMask],
    }))
  }

  const handleMaskTopAll = () => {
    const topMask: RedactShape = { kind: 'rect', style: maskStyle, x: 0, y: 0, w: 1, h: TOP_MASK_HEIGHT }
    setShapesByPage((prev) => {
      const next: Record<number, RedactShape[]> = { ...prev }
      for (let i = 0; i < pages.length; i++) {
        next[i] = [...(next[i] ?? []), topMask]
      }
      return next
    })
  }

  const handleClearPage = () => {
    setShapesByPage((prev) => ({ ...prev, [currentPage]: [] }))
  }

  const handleConfirm = async () => {
    if (pages.length === 0 || exporting) return
    setExporting(true)
    setLoadError(null)
    try {
      const exported: File[] = []
      for (let i = 0; i < pages.length; i++) {
        const page = pages[i]
        const outCanvas = document.createElement('canvas')
        outCanvas.width = page.width
        outCanvas.height = page.height
        const ctx = outCanvas.getContext('2d')
        if (!ctx) throw new Error('无法创建导出画布')
        ctx.drawImage(page.canvas, 0, 0)
        const shapes = shapesByPage[i] ?? []
        if (shapes.length > 0) {
          drawShapes(ctx, page, shapes, () => getMosaicForPage(i, page))
        }
        const jpgFile = await canvasToJpegFile(outCanvas, `redacted_page_${i + 1}.jpg`)
        exported.push(jpgFile)
      }
      onConfirm(file, exported)
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '导出失败，请重试')
      setExporting(false)
    }
  }

  const totalMaskCount = Object.values(shapesByPage).reduce((sum, list) => sum + list.length, 0)
  const currentMaskCount = (shapesByPage[currentPage] ?? []).length

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/60 p-0 sm:p-4"
      onClick={exporting ? undefined : onCancel}
    >
      <div
        className="flex h-[100dvh] w-full max-w-4xl flex-col overflow-hidden rounded-none bg-white shadow-xl sm:h-auto sm:max-h-[95vh] sm:rounded-card"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex shrink-0 items-center justify-between border-b border-slate-200 px-3 py-2 sm:px-4 sm:py-3">
          <div className="flex min-w-0 items-center gap-1.5 sm:gap-2">
            <span className="material-symbols-rounded text-lg text-primary sm:text-xl">shield</span>
            <h2 className="truncate text-sm font-medium text-slate-800 sm:text-base">脱敏遮挡</h2>
            <span className="hidden truncate text-xs text-slate-400 sm:inline">{file.name}</span>
          </div>
          <button
            onClick={onCancel}
            disabled={exporting}
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-slate-400 hover:bg-slate-100 hover:text-slate-600 disabled:opacity-50"
            title="取消"
          >
            <span className="material-symbols-rounded">close</span>
          </button>
        </div>

        {/* Privacy notice */}
        <div className="flex shrink-0 items-center gap-1.5 border-b border-amber-100 bg-amber-50 px-3 py-1 text-[11px] text-amber-800 sm:gap-2 sm:px-4 sm:py-2 sm:text-xs">
          <span className="material-symbols-rounded shrink-0 text-sm text-amber-600 sm:text-base">info</span>
          <span className="truncate sm:hidden">原图仅存本地，仅打码图发 AI</span>
          <span className="hidden sm:inline">原文件仅保存在本地硬盘用于归档查看，仅将遮挡后的图片发送给 AI 解析（含后续重试解析）。</span>
        </div>

        {/* Toolbar (single scrollable row on mobile) */}
        <div className="flex shrink-0 flex-nowrap items-center gap-1.5 overflow-x-auto border-b border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs sm:flex-wrap sm:gap-2 sm:overflow-visible sm:px-3 sm:py-2">
          {/* Tool mode */}
          <div className="flex shrink-0 overflow-hidden rounded-field border border-slate-200 bg-white">
            <button
              type="button"
              onClick={() => setToolMode('rect')}
              className={`flex min-h-[32px] shrink-0 items-center gap-1 whitespace-nowrap px-2 transition sm:min-h-[34px] sm:px-2.5 ${toolMode === 'rect' ? 'bg-primary text-white' : 'text-slate-600 hover:bg-slate-50'}`}
            >
              <span className="material-symbols-rounded text-base">crop_square</span>
              框选
            </button>
            <button
              type="button"
              onClick={() => setToolMode('brush')}
              className={`flex min-h-[32px] shrink-0 items-center gap-1 whitespace-nowrap border-l border-slate-200 px-2 transition sm:min-h-[34px] sm:px-2.5 ${toolMode === 'brush' ? 'bg-primary text-white' : 'text-slate-600 hover:bg-slate-50'}`}
            >
              <span className="material-symbols-rounded text-base">brush</span>
              画笔
            </button>
          </div>

          {/* Mask style */}
          <div className="flex shrink-0 overflow-hidden rounded-field border border-slate-200 bg-white">
            <button
              type="button"
              onClick={() => setMaskStyle('black')}
              className={`min-h-[32px] shrink-0 whitespace-nowrap px-2 transition sm:min-h-[34px] sm:px-2.5 ${maskStyle === 'black' ? 'bg-slate-800 text-white' : 'text-slate-600 hover:bg-slate-50'}`}
            >
              涂黑
            </button>
            <button
              type="button"
              onClick={() => setMaskStyle('mosaic')}
              className={`min-h-[32px] shrink-0 whitespace-nowrap border-l border-slate-200 px-2 transition sm:min-h-[34px] sm:px-2.5 ${maskStyle === 'mosaic' ? 'bg-slate-800 text-white' : 'text-slate-600 hover:bg-slate-50'}`}
            >
              马赛克
            </button>
          </div>

          {/* Brush size */}
          {toolMode === 'brush' && (
            <div className="flex shrink-0 overflow-hidden rounded-field border border-slate-200 bg-white">
              {(['sm', 'md', 'lg'] as BrushSize[]).map((sz, i) => (
                <button
                  key={sz}
                  type="button"
                  onClick={() => setBrushSize(sz)}
                  className={`min-h-[32px] shrink-0 whitespace-nowrap px-2 transition sm:min-h-[34px] sm:px-2.5 ${i > 0 ? 'border-l border-slate-200' : ''} ${brushSize === sz ? 'bg-primary-light font-medium text-primary' : 'text-slate-600 hover:bg-slate-50'}`}
                >
                  {sz === 'sm' ? '细' : sz === 'md' ? '中' : '粗'}
                </button>
              ))}
            </div>
          )}

          {/* Quick masks */}
          <button
            type="button"
            onClick={handleMaskTopCurrent}
            disabled={loading || pages.length === 0}
            className="min-h-[32px] shrink-0 whitespace-nowrap rounded-field border border-slate-200 bg-white px-2 text-slate-700 hover:bg-slate-100 disabled:opacity-40 sm:min-h-[34px] sm:px-2.5"
          >
            遮挡本页顶部
          </button>
          {pages.length > 1 && (
            <button
              type="button"
              onClick={handleMaskTopAll}
              disabled={loading}
              className="min-h-[32px] shrink-0 whitespace-nowrap rounded-field border border-slate-200 bg-white px-2 text-slate-700 hover:bg-slate-100 disabled:opacity-40 sm:min-h-[34px] sm:px-2.5"
            >
              所有页顶部遮挡
            </button>
          )}

          {/* Undo & Clear */}
          <div className="flex shrink-0 items-center gap-1.5 sm:ml-auto">
            <button
              type="button"
              onClick={handleUndo}
              disabled={currentMaskCount === 0 || loading}
              className="flex min-h-[32px] shrink-0 items-center gap-1 whitespace-nowrap rounded-field border border-slate-200 bg-white px-2 text-slate-700 hover:bg-slate-100 disabled:opacity-40 sm:min-h-[34px] sm:px-2.5"
            >
              <span className="material-symbols-rounded text-base">undo</span>
              撤销
            </button>
            <button
              type="button"
              onClick={handleClearPage}
              disabled={currentMaskCount === 0 || loading}
              className="flex min-h-[32px] shrink-0 items-center gap-1 whitespace-nowrap rounded-field border border-slate-200 bg-white px-2 text-slate-700 hover:bg-slate-100 disabled:opacity-40 sm:min-h-[34px] sm:px-2.5"
            >
              <span className="material-symbols-rounded text-base">delete_sweep</span>
              清空本页
            </button>
          </div>
        </div>

        {/* Canvas area */}
        <div className="relative flex min-h-0 flex-1 items-center justify-center overflow-auto bg-slate-200/70 p-1.5 sm:min-h-[280px] sm:p-4">
          {loading ? (
            <div className="flex flex-col items-center gap-2 text-slate-500">
              <span className="material-symbols-rounded animate-spin text-3xl text-primary">progress_activity</span>
              <span className="text-sm">
                {loadProgress ? `正在渲染 PDF 第 ${loadProgress.current} / ${loadProgress.total} 页...` : '正在加载文件...'}
              </span>
            </div>
          ) : loadError && pages.length === 0 ? (
            <div className="text-center text-sm text-red-600">{loadError}</div>
          ) : (
            <canvas
              ref={canvasRef}
              onPointerDown={handlePointerDown}
              onPointerMove={handlePointerMove}
              onPointerUp={commitDraft}
              onPointerCancel={commitDraft}
              style={{ touchAction: 'none' }}
              className="max-h-full w-auto max-w-full cursor-crosshair select-none rounded bg-white shadow-md sm:max-h-[58vh]"
            />
          )}
        </div>

        {/* Pagination & Footer */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-slate-200 bg-white px-3 py-2 pb-[calc(0.5rem+env(safe-area-inset-bottom))] sm:px-4 sm:py-3">
          <div className="flex items-center gap-2 text-xs text-slate-500">
            {pages.length > 1 ? (
              <>
                <button
                  type="button"
                  onClick={() => setCurrentPage((p) => Math.max(0, p - 1))}
                  disabled={currentPage === 0 || exporting}
                  className="min-h-[32px] rounded-field border border-slate-200 px-2 text-slate-700 hover:bg-slate-50 disabled:opacity-40 sm:min-h-[34px] sm:px-2.5"
                >
                  上一页
                </button>
                <span className="min-w-[68px] text-center font-medium text-slate-700 sm:min-w-[80px]">
                  {currentPage + 1} / {pages.length} 页
                </span>
                <button
                  type="button"
                  onClick={() => setCurrentPage((p) => Math.min(pages.length - 1, p + 1))}
                  disabled={currentPage >= pages.length - 1 || exporting}
                  className="min-h-[32px] rounded-field border border-slate-200 px-2 text-slate-700 hover:bg-slate-50 disabled:opacity-40 sm:min-h-[34px] sm:px-2.5"
                >
                  下一页
                </button>
              </>
            ) : (
              <span className="hidden sm:inline">在画面上拖拽框选或涂抹需要隐藏的隐私区域</span>
            )}
            {totalMaskCount > 0 && (
              <span className="whitespace-nowrap rounded-full bg-primary-light px-2 py-0.5 text-primary">
                已遮挡 {totalMaskCount} 处
              </span>
            )}
          </div>

          {loadError && pages.length > 0 && (
            <span className="text-xs text-red-600">{loadError}</span>
          )}

          <div className="ml-auto flex items-center gap-2">
            <button
              type="button"
              onClick={onCancel}
              disabled={exporting}
              className="min-h-[34px] rounded-field border border-slate-200 px-3 text-sm text-slate-600 hover:bg-slate-50 disabled:opacity-50 sm:min-h-[36px] sm:px-4"
            >
              取消
            </button>
            <button
              type="button"
              onClick={handleConfirm}
              disabled={loading || pages.length === 0 || exporting}
              className="flex min-h-[34px] items-center gap-1.5 rounded-field bg-primary px-3 text-sm text-white hover:bg-primary-hover disabled:opacity-50 sm:min-h-[36px] sm:px-4"
            >
              {exporting && <span className="material-symbols-rounded animate-spin text-base">progress_activity</span>}
              {exporting ? '处理中...' : '确认并上传'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
