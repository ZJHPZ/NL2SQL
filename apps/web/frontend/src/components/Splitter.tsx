/**
 * 可拖拽分栏手柄（IDE 风格）。
 *
 * - `axis="x"`：竖直分隔条，左右拖动调整左侧栏宽度；
 * - `axis="y"`：水平分隔条，上下拖动调整底部面板高度（`sign=-1` 表示向上拖变大）；
 * - Pointer Events 支持鼠标与触控；方向键 ±16px（Shift ±48px）、Home/End 到边界；
 * - 双击复位（由父组件传入 onReset）；拖动时给 body 加 cursor/user-select 锁。
 *
 * 数值范围与持久化由父组件负责：这里只做「拖拽 → clamp → onChange」。
 */
import { useEffect, useRef, useState } from 'react'
import type {
  KeyboardEvent as ReactKeyboardEvent,
  PointerEvent as ReactPointerEvent,
} from 'react'

interface SplitterProps {
  axis: 'x' | 'y'
  /** 当前值（px）；axis='y' 时约定为底部面板高度 */
  value: number
  min: number
  max: number
  /** 指针位移方向：1 = 向右/下使 value 增大；-1 = 向上使 value 增大（底部面板） */
  sign?: 1 | -1
  onChange: (next: number) => void
  onReset?: () => void
  label: string
}

const clamp = (value: number, min: number, max: number) =>
  Math.min(Math.max(value, min), Math.max(min, max))

export default function Splitter({
  axis,
  value,
  min,
  max,
  sign = 1,
  onChange,
  onReset,
  label,
}: SplitterProps) {
  const [dragging, setDragging] = useState(false)
  const dragRef = useRef<{ start: number; value: number } | null>(null)

  // 拖动期间锁住全局光标与文本选择，避免拖过编辑器时选中文字
  useEffect(() => {
    if (!dragging) return
    const cls = axis === 'x' ? 'pane-resizing-x' : 'pane-resizing-y'
    document.body.classList.add(cls)
    return () => document.body.classList.remove(cls)
  }, [dragging, axis])

  const onPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return
    event.preventDefault()
    try {
      event.currentTarget.setPointerCapture(event.pointerId)
    } catch {
      /* 某些环境不支持 pointer capture：退化为普通事件流 */
    }
    dragRef.current = {
      start: axis === 'x' ? event.clientX : event.clientY,
      value,
    }
    setDragging(true)
  }

  const onPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current
    if (!drag) return
    const pos = axis === 'x' ? event.clientX : event.clientY
    const next = drag.value + sign * (pos - drag.start)
    onChange(clamp(next, min, max))
  }

  const endDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragRef.current) return
    dragRef.current = null
    setDragging(false)
    try {
      event.currentTarget.releasePointerCapture(event.pointerId)
    } catch {
      /* 已释放则忽略 */
    }
  }

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const step = event.shiftKey ? 48 : 16
    if (event.key === 'Home') {
      event.preventDefault()
      onChange(min)
      return
    }
    if (event.key === 'End') {
      event.preventDefault()
      onChange(max)
      return
    }
    const forward = event.key === 'ArrowRight' || event.key === 'ArrowDown'
    const backward = event.key === 'ArrowLeft' || event.key === 'ArrowUp'
    if (!forward && !backward) return
    event.preventDefault()
    onChange(clamp(value + sign * (forward ? step : -step), min, max))
  }

  return (
    <div
      className={`pane-splitter pane-splitter-${axis}${dragging ? ' is-dragging' : ''}`}
      role="separator"
      aria-orientation={axis === 'x' ? 'vertical' : 'horizontal'}
      aria-label={label}
      aria-valuenow={Math.round(value)}
      aria-valuemin={Math.round(min)}
      aria-valuemax={Math.round(max)}
      tabIndex={0}
      title={`${label}（拖拽调整，双击复位）`}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onDoubleClick={() => onReset?.()}
      onKeyDown={onKeyDown}
    >
      <span className="pane-splitter-grip" aria-hidden="true" />
    </div>
  )
}
