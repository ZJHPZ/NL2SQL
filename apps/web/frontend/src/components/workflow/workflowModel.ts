/**
 * 工作流画布的纯函数模型层（一期可视化编辑器）。
 *
 * 设计要点：
 * - 正文仍是 {"steps":[{"key","task_id","depends_on","ui"?}]}；
 *   `depends_on` 是唯一事实来源，画布连线只是它的视图投影（不做"边表"双写）。
 * - `ui` 只是画布坐标，后端 parse_workflow 会忽略未知字段，零后端改动。
 * - 这里全部是纯函数，画布与列表模式共用，也便于单独验证。
 */
import type { TaskSummary, WorkflowStep } from '../../types'

export const WORKFLOW_MAX_STEPS = 20
export const STEP_KEY_MAX = 40
const STEP_KEY_RE = /^[A-Za-z0-9_-]{1,40}$/

export interface WorkflowIssue {
  level: 'error' | 'warn'
  stepKey?: string
  message: string
}

export interface ParsedWorkflow {
  steps: WorkflowStep[]
  invalid: string
}

function asPosition(raw: unknown): WorkflowStep['ui'] | undefined {
  if (!raw || typeof raw !== 'object') return undefined
  const obj = raw as Record<string, unknown>
  const x = Number(obj.x)
  const y = Number(obj.y)
  if (!Number.isFinite(x) || !Number.isFinite(y)) return undefined
  return { x: Math.round(x), y: Math.round(y) }
}

/** 解析任务正文；旧工作流没有 ui 时自动补一套分层布局（不写回，保存时才落库）。 */
export function parseWorkflow(value: string): ParsedWorkflow {
  const text = (value || '').trim()
  if (!text) return { steps: [], invalid: '' }
  try {
    const data = JSON.parse(text) as { steps?: unknown }
    if (!data || typeof data !== 'object' || !Array.isArray(data.steps)) {
      return { steps: [], invalid: '正文不是 { "steps": [...] } 结构' }
    }
    const steps: WorkflowStep[] = []
    for (const raw of data.steps) {
      if (!raw || typeof raw !== 'object') continue
      const item = raw as Record<string, unknown>
      const key = typeof item.key === 'string' ? item.key.trim() : ''
      const taskId = typeof item.task_id === 'string' ? item.task_id.trim() : ''
      const depends = Array.isArray(item.depends_on)
        ? item.depends_on
            .filter((d): d is string => typeof d === 'string')
            .map((d) => d.trim())
            .filter(Boolean)
        : []
      const ui = asPosition(item.ui)
      steps.push(
        ui
          ? { key, task_id: taskId, depends_on: depends, ui }
          : { key, task_id: taskId, depends_on: depends },
      )
    }
    return { steps: ensureLayout(steps), invalid: '' }
  } catch {
    return { steps: [], invalid: '正文不是合法 JSON' }
  }
}

/** 序列化：ui 始终写出（用户一保存就把布局固化下来）。 */
export function serializeWorkflow(steps: WorkflowStep[]): string {
  const clean = steps.map((step) => {
    const out: WorkflowStep = {
      key: step.key,
      task_id: step.task_id,
      depends_on: [...step.depends_on],
    }
    if (step.ui) out.ui = { x: Math.round(step.ui.x), y: Math.round(step.ui.y) }
    return out
  })
  return JSON.stringify({ steps: clean }, null, 2)
}

/**
 * 自动布局：按依赖分层（最长路径深度 = 行），同层水平居中排开。
 * 步骤 ≤ 20，用简单的分层网格即可，不引入额外布局依赖。
 */
export function autoLayoutSteps(steps: WorkflowStep[]): WorkflowStep[] {
  const byKey = new Map(steps.filter((s) => s.key).map((s) => [s.key, s]))
  const depth = new Map<string, number>()
  const visiting = new Set<string>()
  const getDepth = (key: string): number => {
    if (depth.has(key)) return depth.get(key) ?? 0
    if (visiting.has(key)) return 0 // 有环时兜底，不无限递归
    visiting.add(key)
    const step = byKey.get(key)
    let d = 0
    if (step) {
      for (const dep of step.depends_on) {
        if (byKey.has(dep)) d = Math.max(d, getDepth(dep) + 1)
      }
    }
    visiting.delete(key)
    depth.set(key, d)
    return d
  }
  const layers: WorkflowStep[][] = []
  for (const step of steps) {
    const d = step.key ? getDepth(step.key) : 0
    while (layers.length <= d) layers.push([])
    layers[d].push(step)
  }
  const xGap = 240
  const yGap = 150
  const startX = 80
  const startY = 50
  const maxCount = Math.max(1, ...layers.map((layer) => layer.length))
  const totalWidth = maxCount * xGap
  const positions = new Map<string, { x: number; y: number }>()
  layers.forEach((layer, row) => {
    const rowWidth = layer.length * xGap
    const offset = startX + Math.max(0, (totalWidth - rowWidth) / 2)
    layer.forEach((step, index) => {
      positions.set(
        step.key || `#${row}-${index}`,
        {
          x: Math.round(offset + index * xGap),
          y: Math.round(startY + row * yGap),
        },
      )
    })
  })
  return steps.map((step, index) => ({
    ...step,
    ui: step.ui ?? positions.get(step.key || `#${index}`) ?? {
      x: startX,
      y: startY + index * yGap,
    },
  }))
}

/** 缺 ui 的步骤补坐标：全缺 → 自动布局；部分缺 → 只补缺的。 */
function ensureLayout(steps: WorkflowStep[]): WorkflowStep[] {
  const hasUi = (s: WorkflowStep) => Boolean(s.ui)
  if (steps.every(hasUi)) return steps
  if (steps.every((s) => !hasUi(s))) return autoLayoutSteps(steps)
  const layout = new Map(
    autoLayoutSteps(steps).map((s) => [s.key, s.ui as { x: number; y: number }]),
  )
  return steps.map((step) => {
    if (step.ui) return step
    const pos = layout.get(step.key)
    return pos ? { ...step, ui: pos } : step
  })
}

export function nextStepKey(steps: WorkflowStep[]): string {
  const used = new Set(steps.map((s) => s.key))
  let index = steps.length + 1
  while (used.has(`s${index}`)) index += 1
  return `s${index}`
}

/** 新建节点（不校验任务，交给校验层提示）。 */
export function createStep(
  steps: WorkflowStep[],
  taskId: string,
  position: { x: number; y: number },
): WorkflowStep {
  return {
    key: nextStepKey(steps),
    task_id: taskId,
    depends_on: [],
    ui: { x: Math.round(position.x), y: Math.round(position.y) },
  }
}

/** source 是否（直接或间接）依赖 target —— 用于判断新增 target 依赖 source 是否成环。 */
export function dependsOnTransitively(
  steps: WorkflowStep[],
  source: string,
  target: string,
): boolean {
  const byKey = new Map(steps.map((s) => [s.key, s]))
  const seen = new Set<string>()
  const stack = [source]
  while (stack.length > 0) {
    const key = stack.pop() as string
    if (key === target) return true
    if (seen.has(key)) continue
    seen.add(key)
    const step = byKey.get(key)
    if (!step) continue
    for (const dep of step.depends_on) stack.push(dep)
  }
  return false
}

export interface ConnectResult {
  steps: WorkflowStep[]
  error: string | null
}

/**
 * 建立依赖：source（前置）→ target（后置，即 target.depends_on 追加 source）。
 * 拒绝自依赖、重复依赖与成环。
 */
export function connectSteps(
  steps: WorkflowStep[],
  sourceKey: string,
  targetKey: string,
): ConnectResult {
  if (sourceKey === targetKey) {
    return { steps, error: '不能把节点连到自己' }
  }
  const source = steps.find((s) => s.key === sourceKey)
  const target = steps.find((s) => s.key === targetKey)
  if (!source || !target) {
    return { steps, error: '连线的节点不存在' }
  }
  if (target.depends_on.includes(sourceKey)) {
    return { steps, error: '这两个节点之间已经存在依赖' }
  }
  if (dependsOnTransitively(steps, sourceKey, targetKey)) {
    return {
      steps,
      error: `不能这样连：${sourceKey} 已经依赖 ${targetKey}，会形成循环依赖`,
    }
  }
  return {
    steps: steps.map((step) =>
      step.key === targetKey
        ? { ...step, depends_on: [...step.depends_on, sourceKey] }
        : step,
    ),
    error: null,
  }
}

export function removeDependency(
  steps: WorkflowStep[],
  sourceKey: string,
  targetKey: string,
): WorkflowStep[] {
  return steps.map((step) =>
    step.key === targetKey
      ? {
          ...step,
          depends_on: step.depends_on.filter((d) => d !== sourceKey),
        }
      : step,
  )
}

export function removeStep(steps: WorkflowStep[], key: string): WorkflowStep[] {
  return steps
    .filter((step) => step.key !== key)
    .map((step) => ({
      ...step,
      depends_on: step.depends_on.filter((d) => d !== key),
    }))
}

export function renameStepKey(
  steps: WorkflowStep[],
  oldKey: string,
  newKey: string,
): WorkflowStep[] {
  return steps.map((step) => {
    const next: WorkflowStep = {
      ...step,
      key: step.key === oldKey ? newKey : step.key,
      depends_on: step.depends_on.map((d) => (d === oldKey ? newKey : d)),
    }
    return next
  })
}

export function updateStepTask(
  steps: WorkflowStep[],
  key: string,
  taskId: string,
): WorkflowStep[] {
  return steps.map((step) =>
    step.key === key ? { ...step, task_id: taskId } : step,
  )
}

export function updateStepPosition(
  steps: WorkflowStep[],
  key: string,
  position: { x: number; y: number },
): WorkflowStep[] {
  return steps.map((step) =>
    step.key === key
      ? { ...step, ui: { x: Math.round(position.x), y: Math.round(position.y) } }
      : step,
  )
}

/** 找环，返回环上的 key 序列（无环返回 null）。 */
export function findCycle(steps: WorkflowStep[]): string[] | null {
  const byKey = new Map(steps.filter((s) => s.key).map((s) => [s.key, s]))
  const state = new Map<string, 0 | 1 | 2>()
  const stack: string[] = []
  const visit = (key: string): string[] | null => {
    const mark = state.get(key) ?? 0
    if (mark === 1) {
      const start = stack.indexOf(key)
      return [...stack.slice(start), key]
    }
    if (mark === 2) return null
    state.set(key, 1)
    stack.push(key)
    const step = byKey.get(key)
    if (step) {
      for (const dep of step.depends_on) {
        if (!byKey.has(dep)) continue
        const hit = visit(dep)
        if (hit) return hit
      }
    }
    stack.pop()
    state.set(key, 2)
    return null
  }
  for (const step of steps) {
    if (!step.key) continue
    const hit = visit(step.key)
    if (hit) return hit
  }
  return null
}

export interface ValidateOptions {
  candidates: TaskSummary[]
  currentTaskId: string
}

/** 校验规则与后端 parse_workflow / resolve_steps 对齐；服务端仍是最终裁决。 */
export function validateWorkflow(
  steps: WorkflowStep[],
  options: ValidateOptions,
): WorkflowIssue[] {
  const issues: WorkflowIssue[] = []
  if (steps.length === 0) {
    issues.push({ level: 'warn', message: '还没有节点：从左侧拖入 SQL 任务节点开始编排' })
    return issues
  }
  if (steps.length > WORKFLOW_MAX_STEPS) {
    issues.push({
      level: 'error',
      message: `节点太多（${steps.length} 个，上限 ${WORKFLOW_MAX_STEPS} 个）；请拆成多个工作流`,
    })
  }
  const tasksById = new Map(options.candidates.map((t) => [t.task_id, t]))
  const seen = new Set<string>()
  for (const step of steps) {
    if (!step.key) {
      issues.push({ level: 'error', message: '有节点缺少标识（key）' })
    } else if (!STEP_KEY_RE.test(step.key)) {
      issues.push({
        level: 'error',
        stepKey: step.key,
        message: `节点标识「${step.key}」不合法：只允许字母/数字/下划线/短横，1–${STEP_KEY_MAX} 字符`,
      })
    } else if (seen.has(step.key)) {
      issues.push({
        level: 'error',
        stepKey: step.key,
        message: `节点标识重复：${step.key}`,
      })
    }
    if (step.key) seen.add(step.key)

    if (!step.task_id) {
      issues.push({
        level: 'error',
        stepKey: step.key,
        message: `节点 ${step.key || '(未命名)'} 还没有选择任务`,
      })
    } else if (step.task_id === options.currentTaskId) {
      issues.push({
        level: 'error',
        stepKey: step.key,
        message: `节点 ${step.key} 不能引用工作流自身`,
      })
    } else {
      const task = tasksById.get(step.task_id)
      if (!task) {
        issues.push({
          level: 'error',
          stepKey: step.key,
          message: `节点 ${step.key} 引用的任务不存在或已删除（${step.task_id}）`,
        })
      } else if (task.kind !== 'sql') {
        issues.push({
          level: 'error',
          stepKey: step.key,
          message: `节点 ${step.key} 引用的「${task.name}」不是只读 SQL 任务，不能放进工作流`,
        })
      }
    }
  }
  const keys = new Set(steps.map((s) => s.key).filter(Boolean))
  for (const step of steps) {
    if (!step.key) continue
    for (const dep of step.depends_on) {
      if (dep === step.key) {
        issues.push({
          level: 'error',
          stepKey: step.key,
          message: `节点 ${step.key} 不能依赖自己`,
        })
      } else if (!keys.has(dep)) {
        issues.push({
          level: 'error',
          stepKey: step.key,
          message: `节点 ${step.key} 依赖的节点不存在：${dep}`,
        })
      }
    }
  }
  const cycle = findCycle(steps)
  if (cycle) {
    issues.push({
      level: 'error',
      message: `检测到循环依赖：${cycle.join(' → ')}`,
    })
  }
  return issues
}

/** 从 SQL 里提取 ${name} 占位符（去重，保持出现顺序）。 */
export function extractPlaceholders(sql: string): string[] {
  const out: string[] = []
  const re = /\$\{([A-Za-z0-9_]+)\}/g
  let match: RegExpExecArray | null
  while ((match = re.exec(sql || '')) !== null) {
    if (!out.includes(match[1])) out.push(match[1])
  }
  return out
}

export function isBuiltinParam(name: string): boolean {
  return [
    'bizdate',
    'yyyyMMdd',
    'yyyymmdd',
    'yyyyMM',
    'yyyy',
    'MM',
    'dd',
  ].includes(name)
}

export function isValidStepKey(key: string): boolean {
  return STEP_KEY_RE.test(key)
}
