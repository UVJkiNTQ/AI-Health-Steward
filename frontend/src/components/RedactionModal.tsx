import { useCallback, useEffect, useRef, useState } from 'react'
import type * as pdfjsLib from 'pdfjs-dist'
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'


const MAX_LONG_EDGE = 2048
const JPEG_QUALITY = 0.88
const TOP_MASK_HEIGHT = 0.15
const MAX_CACHED_PDF_PAGES = 2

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

function isPdfFile(file: File): boolean {
  return file.type === 'application/pdf' || file.name.toLowerCase().endsWith('.pdf')
}

function releaseCanvas(c: HTMLCanvasElement | null | undefined) {
  if (!c) return
  c.width = 0
  c.height = 0
}

function buildMosaicCanvas(base: HTMLCanvasElement): HTMLCanvasElement {
  const { width, height } = base
  const blockSize = Math.max(24, Math.round(Math.min(width, height) / 18))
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
  releaseCanvas(small)
  return out
}

function traceBrushPath(ctx: CanvasRenderingContext2D, shape: BrushShape, w: number, h: number) {
  const lineWidth = Math.max(4, shape.size * Math.min(w, h))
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
  scratchMaskCanvas: HTMLCanvasElement,
) {
  const { width: w, height: h } = page
  for (const shape of [...shapes].sort((a, b) => Number(a.style === "black") - Number(b.style === "black"))) {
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
        // Reuse a single scratch canvas across frames/strokes to avoid GPU/RAM churn.
        if (scratchMaskCanvas.width !== w) scratchMaskCanvas.width = w
        if (scratchMaskCanvas.height !== h) scratchMaskCanvas.height = h
        const mCtx = scratchMaskCanvas.getContext('2d')
        if (!mCtx) continue
        mCtx.globalCompositeOperation = 'source-over'
        mCtx.clearRect(0, 0, w, h)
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
        ctx.drawImage(scratchMaskCanvas, 0, 0, w, h)
      }
    }
  }
}

async function renderImageToPage(file: File): Promise<RenderedPage> {
  // Prefer createImageBitmap with EXIF orientation support; fall back to HTMLImageElement.
  if (typeof createImageBitmap === 'function') {
    try {
      const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' })
      try {
        const longEdge = Math.max(bitmap.width, bitmap.height)
        const scale = longEdge > MAX_LONG_EDGE ? MAX_LONG_EDGE / longEdge : 1
        const width = Math.max(1, Math.round(bitmap.width * scale))
        const height = Math.max(1, Math.round(bitmap.height * scale))
        const canvas = document.createElement('canvas')
        canvas.width = width
        canvas.height = height
        const ctx = canvas.getContext('2d')
        if (!ctx) throw new Error('无法初始化画布')
        ctx.fillStyle = '#ffffff'
        ctx.fillRect(0, 0, width, height)
        ctx.drawImage(bitmap, 0, 0, width, height)
        return { width, height, canvas }
      } finally {
        bitmap.close()
      }
    } catch {
      // Fall through to HTMLImageElement
    }
  }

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

async function renderPdfPage(
  pdfDoc: pdfjsLib.PDFDocumentProxy,
  pageIndex: number,
): Promise<{ page: RenderedPage; renderTask: pdfjsLib.RenderTask } | RenderedPage> {
  const pdfPage = await pdfDoc.getPage(pageIndex + 1)
  const baseViewport = pdfPage.getViewport({ scale: 1 })
  const longEdge = Math.max(baseViewport.width, baseViewport.height)
  const targetScale = Math.min(2, MAX_LONG_EDGE / Math.max(1, longEdge))
  const viewport = pdfPage.getViewport({ scale: Math.max(0.5, targetScale) })
  const canvas = document.createElement('canvas')
  canvas.width = Math.max(1, Math.round(viewport.width))
  canvas.height = Math.max(1, Math.round(viewport.height))
  const ctx = canvas.getContext('2d')
  if (!ctx) {
    pdfPage.cleanup()
    throw new Error('无法初始化 PDF 画布')
  }
  ctx.fillStyle = '#ffffff'
  ctx.fillRect(0, 0, canvas.width, canvas.height)
  const renderTask = pdfPage.render({ canvas, viewport })
  try {
    await renderTask.promise
  } catch (err) {
    releaseCanvas(canvas)
    pdfPage.cleanup()
    throw err
  }
  pdfPage.cleanup()
  return { width: canvas.width, height: canvas.height, canvas }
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
  const [totalPages, setTotalPages] = useState(0)
  const [currentPage, setCurrentPage] = useState(0)
  const [activePageData, setActivePageData] = useState<RenderedPage | null>(null)
  const [shapesByPage, setShapesByPage] = useState<Record<number, RedactShape[]>>({})
  const [loading, setLoading] = useState(true)
  const [pageLoading, setPageLoading] = useState(false)
  const [exportProgress, setExportProgress] = useState<{ current: number; total: number } | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [exporting, setExporting] = useState(false)

  const [toolMode, setToolMode] = useState<ToolMode>('rect')
  const [maskStyle, setMaskStyle] = useState<MaskStyle>('black')
  const [brushSize, setBrushSize] = useState<BrushSize>('md')

  const canvasRef = useRef<HTMLCanvasElement>(null)
  const pdfDocRef = useRef<pdfjsLib.PDFDocumentProxy | null>(null)
  const loadingTaskRef = useRef<pdfjsLib.PDFDocumentLoadingTask | null>(null)
  const imagePageRef = useRef<RenderedPage | null>(null)
  const pageCacheRef = useRef<Map<number, RenderedPage>>(new Map())
  const mosaicCacheRef = useRef<Map<number, HTMLCanvasElement>>(new Map())
  const scratchMaskRef = useRef<HTMLCanvasElement | null>(null)

  const drawingPointerIdRef = useRef<number | null>(null)
  const rectStartRef = useRef<Point | null>(null)
  const draftShapeRef = useRef<RedactShape | null>(null)
  const rafIdRef = useRef<number | null>(null)

  const getScratchMask = useCallback(() => {
    if (!scratchMaskRef.current) {
      scratchMaskRef.current = document.createElement('canvas')
    }
    return scratchMaskRef.current
  }, [])

  const clearCaches = useCallback(() => {
    pageCacheRef.current.forEach((p) => releaseCanvas(p.canvas))
    pageCacheRef.current.clear()
    mosaicCacheRef.current.forEach((c) => releaseCanvas(c))
    mosaicCacheRef.current.clear()
    if (imagePageRef.current) {
      releaseCanvas(imagePageRef.current.canvas)
      imagePageRef.current = null
    }
    releaseCanvas(scratchMaskRef.current)
    scratchMaskRef.current = null
  }, [])

  const getMosaicForPage = useCallback((pageIdx: number, page: RenderedPage): HTMLCanvasElement => {
    const cached = mosaicCacheRef.current.get(pageIdx)
    if (cached) return cached
    // Keep mosaic cache bounded to current pages only
    if (mosaicCacheRef.current.size >= MAX_CACHED_PDF_PAGES) {
      const oldestKey = mosaicCacheRef.current.keys().next().value
      if (oldestKey !== undefined) {
        releaseCanvas(mosaicCacheRef.current.get(oldestKey))
        mosaicCacheRef.current.delete(oldestKey)
      }
    }
    const mosaic = buildMosaicCanvas(page.canvas)
    mosaicCacheRef.current.set(pageIdx, mosaic)
    return mosaic
  }, [])

  const redrawCanvas = useCallback(
    (page: RenderedPage | null, pageIdx: number, shapes: RedactShape[], draft: RedactShape | null) => {
      const canvas = canvasRef.current
      if (!canvas || !page) return
      if (canvas.width !== page.width) canvas.width = page.width
      if (canvas.height !== page.height) canvas.height = page.height
      const ctx = canvas.getContext('2d')
      if (!ctx) return

      ctx.clearRect(0, 0, page.width, page.height)
      ctx.drawImage(page.canvas, 0, 0)
      const allShapes = draft ? [...shapes, draft] : shapes
      if (allShapes.length > 0) {
        drawShapes(ctx, page, allShapes, () => getMosaicForPage(pageIdx, page), getScratchMask())
      }
    },
    [getMosaicForPage, getScratchMask],
  )

  // Open image or PDF document (lazy per-page rendering avoids large PDF OOM)
  useEffect(() => {
    let cancelled = false
    clearCaches()
    setLoading(true)
    setPageLoading(false)
    setLoadError(null)
    setTotalPages(0)
    setCurrentPage(0)
    setActivePageData(null)
    setShapesByPage({})
    draftShapeRef.current = null

    const loadDoc = async () => {
      try {
        if (isPdfFile(file)) {
          const buf = await file.arrayBuffer()
          if (cancelled) return
          const pdfjs = await import('pdfjs-dist')
          pdfjs.GlobalWorkerOptions.workerSrc = pdfWorkerUrl
          const task = pdfjs.getDocument({ data: buf })
          loadingTaskRef.current = task
          const doc = await task.promise
          if (cancelled) {
            await task.destroy().catch(() => undefined)
            return
          }
          pdfDocRef.current = doc
          setTotalPages(doc.numPages)
          setLoading(false)
        } else {
          const page = await renderImageToPage(file)
          if (cancelled) {
            releaseCanvas(page.canvas)
            return
          }
          imagePageRef.current = page
          setTotalPages(1)
          setActivePageData(page)
          setLoading(false)
        }
      } catch (err) {
        if (!cancelled) {
          setLoadError(err instanceof Error ? err.message : '文件解析失败，请重试')
          setLoading(false)
        }
      }
    }

    loadDoc()
    return () => {
      cancelled = true
      if (rafIdRef.current !== null) {
        cancelAnimationFrame(rafIdRef.current)
        rafIdRef.current = null
      }
      if (pdfDocRef.current) {
        pdfDocRef.current.cleanup().catch(() => undefined)
        pdfDocRef.current = null
      }
      if (loadingTaskRef.current) {
        loadingTaskRef.current.destroy().catch(() => undefined)
        loadingTaskRef.current = null
      }
      clearCaches()
    }
  }, [file, clearCaches])

  // Lazily render only the currently viewed PDF page (LRU cache size = 2)
  useEffect(() => {
    if (loading || totalPages === 0) return
    if (!isPdfFile(file)) return
    const pdfDoc = pdfDocRef.current
    if (!pdfDoc) return

    const cached = pageCacheRef.current.get(currentPage)
    if (cached) {
      setPageLoading(false)
      setActivePageData(cached)
      return
    }

    let cancelled = false
    setPageLoading(true)
    setLoadError(null)

    renderPdfPage(pdfDoc, currentPage)
      .then((rendered) => {
        const page = 'canvas' in rendered ? rendered : rendered.page
        if (cancelled) {
          releaseCanvas(page.canvas)
          return
        }
        // Evict oldest cached page if over limit
        if (pageCacheRef.current.size >= MAX_CACHED_PDF_PAGES) {
          const oldestKey = pageCacheRef.current.keys().next().value
          if (oldestKey !== undefined && oldestKey !== currentPage) {
            releaseCanvas(pageCacheRef.current.get(oldestKey)?.canvas)
            pageCacheRef.current.delete(oldestKey)
            releaseCanvas(mosaicCacheRef.current.get(oldestKey))
            mosaicCacheRef.current.delete(oldestKey)
          }
        }
        pageCacheRef.current.set(currentPage, page)
        setActivePageData(page)
        setPageLoading(false)
      })
      .catch((err) => {
        if (!cancelled) {
          setLoadError(err instanceof Error ? err.message : '页面渲染失败')
          setPageLoading(false)
        }
      })

    return () => {
      cancelled = true
    }
  }, [file, loading, totalPages, currentPage])

  // Redraw canvas whenever active page or saved shapes change
  useEffect(() => {
    if (!activePageData) return
    redrawCanvas(activePageData, currentPage, shapesByPage[currentPage] ?? [], draftShapeRef.current)
  }, [activePageData, currentPage, shapesByPage, redrawCanvas])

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

  const scheduleRedraw = useCallback(() => {
    if (rafIdRef.current !== null) return
    rafIdRef.current = requestAnimationFrame(() => {
      rafIdRef.current = null
      redrawCanvas(activePageData, currentPage, shapesByPage[currentPage] ?? [], draftShapeRef.current)
    })
  }, [activePageData, currentPage, shapesByPage, redrawCanvas])

  const handlePointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (loading || pageLoading || exporting || !activePageData) return
    if (drawingPointerIdRef.current !== null) return
    const pt = getNormalizedPoint(e)
    if (!pt) return
    e.preventDefault()
    e.currentTarget.setPointerCapture(e.pointerId)
    drawingPointerIdRef.current = e.pointerId

    if (toolMode === 'rect') {
      rectStartRef.current = pt
      draftShapeRef.current = { kind: 'rect', style: maskStyle, x: pt.x, y: pt.y, w: 0, h: 0 }
    } else {
      draftShapeRef.current = {
        kind: 'brush',
        style: maskStyle,
        size: BRUSH_WIDTHS[brushSize],
        points: [pt],
      }
    }
    scheduleRedraw()
  }

  const handlePointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (drawingPointerIdRef.current !== e.pointerId) return
    const pt = getNormalizedPoint(e)
    if (!pt) return
    e.preventDefault()

    const prev = draftShapeRef.current
    if (!prev) return
    if (prev.kind === 'rect') {
      const start = rectStartRef.current ?? { x: prev.x, y: prev.y }
      draftShapeRef.current = {
        ...prev,
        x: start.x,
        y: start.y,
        w: pt.x - start.x,
        h: pt.y - start.y,
      }
    } else {
      prev.points.push(pt)
    }
    scheduleRedraw()
  }

  const commitDraft = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (drawingPointerIdRef.current !== e.pointerId) return
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
    drawingPointerIdRef.current = null
    rectStartRef.current = null

    const committed = draftShapeRef.current
    draftShapeRef.current = null
    if (!committed) return

    const valid =
      committed.kind === 'rect'
        ? Math.abs(committed.w) > 0.005 && Math.abs(committed.h) > 0.005
        : committed.points.length > 0

    if (valid) {
      const targetPage = currentPage
      setShapesByPage((map) => ({
        ...map,
        [targetPage]: [...(map[targetPage] ?? []), committed],
      }))
    } else {
      scheduleRedraw()
    }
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
      for (let i = 0; i < totalPages; i++) {
        next[i] = [...(next[i] ?? []), topMask]
      }
      return next
    })
  }

  const handleClearPage = () => {
    setShapesByPage((prev) => ({ ...prev, [currentPage]: [] }))
  }

  const handleConfirm = async () => {
    if (totalPages === 0 || exporting) return
    const untouched = Array.from({ length: totalPages }, (_, i) => i).filter(i => !shapesByPage[i]?.length)
    if (untouched.length && !window.confirm('第 ' + untouched.map(i => i + 1).join('、') + ' 页没有遮挡，将发送可见内容。确认已检查隐私信息？')) return
    setExporting(true)
    setLoadError(null)
    try {
      const exported: File[] = []
      const pdfDoc = pdfDocRef.current
      const scratch = getScratchMask()

      for (let i = 0; i < totalPages; i++) {
        if (totalPages > 1) setExportProgress({ current: i + 1, total: totalPages })

        let page: RenderedPage
        let ownsCanvas = false
        if (pdfDoc) {
          const cached = pageCacheRef.current.get(i)
          if (cached) {
            page = cached
          } else {
            const rendered = await renderPdfPage(pdfDoc, i)
            page = 'canvas' in rendered ? rendered : rendered.page
            ownsCanvas = true
          }
        } else if (imagePageRef.current) {
          page = imagePageRef.current
        } else {
          throw new Error('图像数据已失效，请重新打开')
        }

        const outCanvas = document.createElement('canvas')
        outCanvas.width = page.width
        outCanvas.height = page.height
        let tempMosaic: HTMLCanvasElement | null = null
        try {
          const ctx = outCanvas.getContext('2d')
          if (!ctx) throw new Error('无法创建导出画布')
          ctx.drawImage(page.canvas, 0, 0)
          const shapes = shapesByPage[i] ?? []
          if (shapes.length > 0) {
            drawShapes(
              ctx,
              page,
              shapes,
              () => {
                if (!tempMosaic) tempMosaic = buildMosaicCanvas(page.canvas)
                return tempMosaic
              },
              scratch,
            )
          }
          const jpgFile = await canvasToJpegFile(outCanvas, `redacted_page_${i + 1}.jpg`)
          exported.push(jpgFile)
        } finally {
          releaseCanvas(outCanvas)
          releaseCanvas(tempMosaic)
          if (ownsCanvas) releaseCanvas(page.canvas)
        }
      }
      onConfirm(file, exported)
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '导出失败，请重试')
      setExporting(false)
      setExportProgress(null)
    }
  }

  const totalMaskCount = Object.values(shapesByPage).reduce((sum, list) => sum + list.length, 0)
  const currentMaskCount = (shapesByPage[currentPage] ?? []).length

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/60 p-0 sm:p-4"
      onClick={(e) => {
        e.stopPropagation()
        if (!exporting) onCancel()
      }}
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
            disabled={loading || totalPages === 0}
            className="min-h-[32px] shrink-0 whitespace-nowrap rounded-field border border-slate-200 bg-white px-2 text-slate-700 hover:bg-slate-100 disabled:opacity-40 sm:min-h-[34px] sm:px-2.5"
          >
            遮挡本页顶部
          </button>
          {totalPages > 1 && (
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
          {loading || pageLoading ? (
            <div className="flex flex-col items-center gap-2 text-slate-500">
              <span className="material-symbols-rounded animate-spin text-3xl text-primary">progress_activity</span>
              <span className="text-sm">
                {pageLoading ? `正在渲染第 ${currentPage + 1} / ${totalPages} 页...` : '正在加载文件...'}
              </span>
            </div>
          ) : loadError && !activePageData ? (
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
            {totalPages > 1 ? (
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
                  {currentPage + 1} / {totalPages} 页
                </span>
                <button
                  type="button"
                  onClick={() => setCurrentPage((p) => Math.min(totalPages - 1, p + 1))}
                  disabled={currentPage >= totalPages - 1 || exporting}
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

          {loadError && activePageData && (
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
              disabled={loading || pageLoading || totalPages === 0 || exporting}
              className="flex min-h-[34px] items-center gap-1.5 rounded-field bg-primary px-3 text-sm text-white hover:bg-primary-hover disabled:opacity-50 sm:min-h-[36px] sm:px-4"
            >
              {exporting && <span className="material-symbols-rounded animate-spin text-base">progress_activity</span>}
              {exporting
                ? exportProgress
                  ? `导出 ${exportProgress.current}/${exportProgress.total}...`
                  : '处理中...'
                : '确认并上传'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
