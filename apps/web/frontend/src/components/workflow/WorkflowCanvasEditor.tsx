/**
 * 工作流可视化拖拽编辑器（一期）：画布 / 列表双视图。
 *
 * 设计边界（见 docs/21）：
 * - 一期只可视化现有「只读 SQL 任务 DAG」；节点类型按项目实际情况展示：
 *   只有本项目存在可引用的只读 SQL 任务时，左侧才出现「SQL 查询」节点组件。
 * - 正文仍是 {"steps":[{"key","task_id","depends_on","ui"?}]}；
 *   depends_on 是唯一事实来源，画布连线只是它的视图投影。
 * - ui 只是画布坐标，后端 parse_workflow 忽略未知字段，一期零后端改动。
 * - 校验规则与服务端对齐，但服务端仍是最终裁决；列表模式保留为可切换视图。
 */
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
} from 'react'
import {
  Background,
  BackgroundVariant,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Connection,
  type Edge,
  type Node,
  type NodeProps,
  type NodeTypes,
  type OnEdgesChange,
  type OnNodeDrag,
  type OnNodesChange,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { api } from '../../api'
import type { TaskSummary, WorkflowStep } from '../../types'
import WorkflowEditor from '../WorkflowEditor'
import {
  WORKFLOW_MAX_STEPS,
  autoLayoutSteps,
  connectSteps,
  createStep,
  extractPlaceholders,
  isBuiltinParam,
  isValidStepKey,
  parseWorkflow,
  removeDependency,
  removeStep,
  renameStepKey,
  serializeWorkflow,
  updateStepPosition,
  updateStepTask,
  validateWorkflow,
} from './workflowModel'

interface Props {
  value: string
  onChange: (next: string) => void
  candidates: TaskSummary[]
  currentTaskId: string
  projectId: string
  disabled?: boolean
}

const errText = (r: { error: { error: string; detail: string } }) =>
  `${r.error.error}: ${r.error.detail}`

type SqlNodeData = {
  step: WorkflowStep
  taskName: string
  taskFolder: string
  bound: boolean
  issues: string[]
}

type SqlFlowNode = Node<SqlNodeData, 'sqlNode'>

/** 自定义节点：标题 + 类型 + 引用任务名；上下各一个连接手柄（上=前置，下=后置）。 */
function SqlTaskNode({ data, selected }: NodeProps<SqlFlowNode>) {
  const { step, taskName, taskFolder, bound, issues } = data
  return (
    <div
      className={
        'wf-node' +
        (selected ? ' is-selected' : '') +
        (issues.length > 0 ? ' has-issue' : '') +
        (!bound ? ' is-unbound' : '')
      }
    >
      <Handle type="target" position={Position.Top} className="wf-handle" />
      <div className="wf-node-top">
        <span className="wf-node-key mono">{step.key || '—'}</span>
        <span className="wf-node-kind mono">SQL 查询</span>
      </div>
      <div className="wf-node-title">
        {bound ? taskName : step.task_id ? '任务已失效' : '未选择任务'}
      </div>
      <div className="wf-node-sub mono">
        {taskFolder || (step.task_id ? step.task_id : '在右侧属性里选择任务')}
      </div>
      {issues.length > 0 && <div className="wf-node-issue">{issues[0]}</div>}
      <Handle type="source" position={Position.Bottom} className="wf-handle" />
    </div>
  )
}

const NODE_TYPES = { sqlNode: SqlTaskNode } as unknown as NodeTypes

function WorkflowCanvasInner({
  value,
  onChange,
  candidates,
  currentTaskId,
  projectId,
  disabled = false,
}: Props) {
  const { screenToFlowPosition, fitView } = useReactFlow()
  const wrapperRef = useRef<HTMLDivElement | null>(null)

  const parsed = useMemo(() => parseWorkflow(value), [value])
  const steps = parsed.steps
  const options = useMemo(
    () =>
      (candidates ?? []).filter(
        (t) => t.kind === 'sql' && t.task_id !== currentTaskId,
      ),
    [candidates, currentTaskId],
  )
  const taskMap = useMemo(
    () => new Map((candidates ?? []).map((t) => [t.task_id, t])),
    [candidates],
  )
  const issues = useMemo(
    () => validateWorkflow(steps, { candidates: candidates ?? [], currentTaskId }),
    [steps, candidates, currentTaskId],
  )
  const issuesByStep = useMemo(() => {
    const map = new Map<string, string[]>()
    for (const issue of issues) {
      if (!issue.stepKey) continue
      const list = map.get(issue.stepKey) ?? []
      list.push(issue.message)
      map.set(issue.stepKey, list)
    }
    return map
  }, [issues])
  const errorCount = issues.filter((i) => i.level === 'error').length

  const [view, setView] = useState<'canvas' | 'list'>('canvas')
  const [selectedKey, setSelectedKey] = useState<string | null>(null)
  const [selectedEdge, setSelectedEdge] = useState<{
    source: string
    target: string
  } | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [paletteQuery, setPaletteQuery] = useState('')
  const [keyDraft, setKeyDraft] = useState('')
  const [keyError, setKeyError] = useState<string | null>(null)

  // 占位符只读预览：按任务缓存完整 SQL（列表接口只带 sql_preview）
  const placeholderCache = useRef(new Map<string, string[]>())
  const [placeholderState, setPlaceholderState] = useState<{
    taskId: string
    list: string[]
    loading: boolean
    error: string | null
  } | null>(null)

  // 撤销/重做：本地历史栈（最多 50 步）
  const undoStack = useRef<string[]>([])
  const redoStack = useRef<string[]>([])
  const lastEmitted = useRef<string>(value)
  const [history, setHistory] = useState({ undo: 0, redo: 0 })
  const syncHistory = useCallback(() => {
    setHistory({ undo: undoStack.current.length, redo: redoStack.current.length })
  }, [])

  useEffect(() => {
    if (value !== lastEmitted.current) {
      // 外部切换任务 / 保存回填 / 回滚：历史不再适用
      lastEmitted.current = value
      undoStack.current = []
      redoStack.current = []
      syncHistory()
    }
  }, [value, syncHistory])

  const commitSteps = useCallback(
    (next: WorkflowStep[]) => {
      const nextValue = serializeWorkflow(next)
      if (nextValue === value) return
      undoStack.current.push(value)
      if (undoStack.current.length > 50) undoStack.current.shift()
      redoStack.current = []
      lastEmitted.current = nextValue
      onChange(nextValue)
      syncHistory()
    },
    [value, onChange, syncHistory],
  )

  const undo = () => {
    if (disabled) return
    const prev = undoStack.current.pop()
    if (prev === undefined) return
    redoStack.current.push(value)
    lastEmitted.current = prev
    onChange(prev)
    syncHistory()
    setSelectedEdge(null)
    if (selectedKey && !parseWorkflow(prev).steps.some((s) => s.key === selectedKey)) {
      setSelectedKey(null)
    }
  }

  const redo = () => {
    if (disabled) return
    const next = redoStack.current.pop()
    if (next === undefined) return
    undoStack.current.push(value)
    lastEmitted.current = next
    onChange(next)
    syncHistory()
    setSelectedEdge(null)
    if (selectedKey && !parseWorkflow(next).steps.some((s) => s.key === selectedKey)) {
      setSelectedKey(null)
    }
  }

  const buildNodes = useCallback((): SqlFlowNode[] => {
    return steps.map((step) => {
      const task = taskMap.get(step.task_id)
      const bound = Boolean(task && task.kind === 'sql')
      return {
        id: step.key,
        type: 'sqlNode',
        position: step.ui ?? { x: 0, y: 0 },
        data: {
          step,
          taskName: task?.name ?? '',
          taskFolder: task?.folder ?? '',
          bound,
          issues: issuesByStep.get(step.key) ?? [],
        },
        selected: selectedKey === step.key,
        draggable: !disabled,
        connectable: !disabled,
        deletable: !disabled,
      }
    })
  }, [steps, taskMap, issuesByStep, selectedKey, disabled])

  const buildEdges = useCallback((): Edge[] => {
    const keys = new Set(steps.map((s) => s.key))
    const out: Edge[] = []
    for (const step of steps) {
      for (const dep of step.depends_on) {
        if (!keys.has(dep)) continue
        const selected =
          selectedEdge?.source === dep && selectedEdge?.target === step.key
        out.push({
          id: `${dep}->${step.key}`,
          source: dep,
          target: step.key,
          type: 'default',
          selected,
          className: `wf-edge${selected ? ' is-selected' : ''}`,
          markerEnd: {
            type: MarkerType.ArrowClosed,
            width: 16,
            height: 16,
            color: selected ? '#4a5a3a' : '#9a917d',
          },
          style: {
            stroke: selected ? '#4a5a3a' : '#a39a86',
            strokeWidth: selected ? 2 : 1.5,
          },
          deletable: !disabled,
          selectable: !disabled,
        })
      }
    }
    return out
  }, [steps, selectedEdge, disabled])

  const [nodes, setNodes] = useState<SqlFlowNode[]>(() => buildNodes())
  const [edges, setEdges] = useState<Edge[]>(() => buildEdges())
  const firstSync = useRef(true)
  useEffect(() => {
    // 首次渲染的 nodes/edges 已由 useState 初始化；跳过首个 effect，
    // 避免把节点换新导致 React Flow 重新测量、初始 fitView 偏移裁切。
    if (firstSync.current) {
      firstSync.current = false
      return
    }
    setNodes(buildNodes())
    setEdges(buildEdges())
  }, [buildNodes, buildEdges])

  const onNodesChange = useCallback<OnNodesChange<SqlFlowNode>>((changes) => {
    // @xyflow/react v13：onNodesChange 收到的是 NodeChangeset，用 applyTo 应用
    setNodes((nds) => changes.applyTo(nds))
  }, [])

  const onEdgesChange = useCallback<OnEdgesChange<Edge>>((changes) => {
    setEdges((eds) => changes.applyTo(eds))
  }, [])

  const addNode = useCallback(
    (taskId: string, position?: { x: number; y: number }) => {
      if (disabled) return
      if (steps.length >= WORKFLOW_MAX_STEPS) {
        setNotice(`最多 ${WORKFLOW_MAX_STEPS} 个节点，请拆成多个工作流`)
        return
      }
      let pos = position
      if (!pos) {
        const rect = wrapperRef.current?.getBoundingClientRect()
        if (rect) {
          const center = screenToFlowPosition({
            x: rect.left + rect.width / 2,
            y: rect.top + rect.height / 2,
          })
          let base = { x: center.x - 95, y: center.y - 34 }
          // 落点避让：与已有节点重叠时依次向右下错开
          for (let i = 0; i < 8; i++) {
            const candidate = { x: base.x + i * 36, y: base.y + i * 30 }
            const clash = steps.some(
              (s) =>
                s.ui &&
                Math.abs(s.ui.x - candidate.x) < 120 &&
                Math.abs(s.ui.y - candidate.y) < 70,
            )
            if (!clash) {
              base = candidate
              break
            }
          }
          pos = base
        } else {
          pos = { x: 80, y: 60 }
        }
      }
      const step = createStep(steps, taskId, pos)
      commitSteps([...steps, step])
      setSelectedKey(step.key)
      setSelectedEdge(null)
      setNotice(null)
    },
    [disabled, steps, screenToFlowPosition, commitSteps],
  )

  const onConnect = useCallback(
    (connection: Connection) => {
      if (disabled) return
      const { source, target } = connection
      if (!source || !target) return
      const result = connectSteps(steps, source, target)
      if (result.error) {
        setNotice(result.error)
        return
      }
      setNotice(null)
      setSelectedEdge({ source, target })
      setSelectedKey(null)
      commitSteps(result.steps)
    },
    [disabled, steps, commitSteps],
  )

  const handleNodeDragStop: OnNodeDrag<SqlFlowNode> = useCallback(
    (_event, node) => {
      if (disabled) return
      commitSteps(updateStepPosition(steps, node.id, node.position))
    },
    [disabled, steps, commitSteps],
  )

  const handleNodesDelete = useCallback(
    (deleted: SqlFlowNode[]) => {
      if (disabled || deleted.length === 0) return
      let next = steps
      for (const node of deleted) next = removeStep(next, node.id)
      setSelectedKey(null)
      setSelectedEdge(null)
      commitSteps(next)
    },
    [disabled, steps, commitSteps],
  )

  const handleEdgesDelete = useCallback(
    (deleted: Edge[]) => {
      if (disabled || deleted.length === 0) return
      let next = steps
      for (const edge of deleted) next = removeDependency(next, edge.source, edge.target)
      setSelectedEdge(null)
      commitSteps(next)
    },
    [disabled, steps, commitSteps],
  )

  const onDragOver = (e: DragEvent) => {
    if (disabled) return
    e.preventDefault()
    e.dataTransfer.dropEffect = 'move'
  }

  const onDrop = (e: DragEvent) => {
    if (disabled) return
    e.preventDefault()
    const raw = e.dataTransfer.getData('application/x-wf-node')
    if (!raw) return
    try {
      const payload = JSON.parse(raw) as { taskId?: string }
      const pos = screenToFlowPosition({ x: e.clientX, y: e.clientY })
      addNode(payload.taskId || '', { x: pos.x - 95, y: pos.y - 32 })
    } catch {
      /* 忽略非法拖拽数据 */
    }
  }

  const handleAutoLayout = () => {
    if (disabled) return
    commitSteps(autoLayoutSteps(steps))
    window.setTimeout(() => {
      void fitView({ padding: 0.25, duration: 200 })
    }, 80)
  }

  // 选中节点 → 同步 key 草稿
  const selectedStep = selectedKey
    ? steps.find((s) => s.key === selectedKey) ?? null
    : null
  const selectedTask = selectedStep
    ? taskMap.get(selectedStep.task_id)
    : undefined

  useEffect(() => {
    setKeyDraft(selectedStep?.key ?? '')
    setKeyError(null)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedKey])

  // 选中节点的任务占位符预览（懒加载完整 SQL，按任务缓存）
  useEffect(() => {
    const taskId = selectedStep?.task_id || ''
    if (!taskId || !selectedTask || selectedTask.kind !== 'sql') {
      setPlaceholderState(null)
      return
    }
    const cached = placeholderCache.current.get(taskId)
    if (cached) {
      setPlaceholderState({ taskId, list: cached, loading: false, error: null })
      return
    }
    let cancelled = false
    setPlaceholderState({ taskId, list: [], loading: true, error: null })
    void api.getTask(projectId, taskId).then((r) => {
      if (cancelled) return
      if (!r.ok) {
        setPlaceholderState({
          taskId,
          list: [],
          loading: false,
          error: errText(r),
        })
        return
      }
      const list = extractPlaceholders(r.data.task.sql || '')
      placeholderCache.current.set(taskId, list)
      setPlaceholderState({ taskId, list, loading: false, error: null })
    })
    return () => {
      cancelled = true
    }
  }, [selectedStep?.task_id, selectedTask, projectId])

  const commitRename = () => {
    if (!selectedStep || disabled) return
    const nextKey = keyDraft.trim()
    if (nextKey === selectedStep.key) {
      setKeyError(null)
      return
    }
    if (!isValidStepKey(nextKey)) {
      setKeyError('只允许字母/数字/下划线/短横，1–40 字符')
      return
    }
    if (steps.some((s) => s.key === nextKey)) {
      setKeyError('该标识已被其他节点使用')
      return
    }
    setKeyError(null)
    const next = renameStepKey(steps, selectedStep.key, nextKey)
    commitSteps(next)
    setSelectedKey(nextKey)
    setSelectedEdge(null)
  }

  const dependents = selectedStep
    ? steps.filter((s) => s.depends_on.includes(selectedStep.key))
    : []
  const edgeCount = steps.reduce(
    (sum, s) => sum + s.depends_on.filter((d) => steps.some((o) => o.key === d)).length,
    0,
  )
  const filteredOptions = options.filter((t) => {
    const q = paletteQuery.trim().toLowerCase()
    if (!q) return true
    return (
      t.name.toLowerCase().includes(q) ||
      (t.folder || '').toLowerCase().includes(q)
    )
  })
  const selectedSourceName = selectedEdge
    ? taskMap.get(
        steps.find((s) => s.key === selectedEdge.source)?.task_id || '',
      )?.name || '—'
    : ''
  const selectedTargetName = selectedEdge
    ? taskMap.get(
        steps.find((s) => s.key === selectedEdge.target)?.task_id || '',
      )?.name || '—'
    : ''

  const toolbar = (
    <div className="wf-toolbar">
      <div className="wf-view-switch" role="tablist" aria-label="工作流编辑视图">
        <button
          type="button"
          role="tab"
          aria-selected={view === 'canvas'}
          className={view === 'canvas' ? 'wf-view-btn active' : 'wf-view-btn'}
          onClick={() => setView('canvas')}
        >
          画布
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={view === 'list'}
          className={view === 'list' ? 'wf-view-btn active' : 'wf-view-btn'}
          onClick={() => setView('list')}
        >
          列表
        </button>
      </div>
      <span className="meta wf-toolbar-hint">
        {view === 'canvas'
          ? '拖入任务节点 · 拖动节点底部圆点到另一节点顶部建立依赖 · 选中连线按 Delete 删除'
          : '表单列表模式：与服务端校验规则一致，适合键盘操作与快速改依赖'}
      </span>
      <span className="spacer" />
      {view === 'canvas' && (
        <>
          <button
            type="button"
            className="btn btn-ghost btn-tiny"
            disabled={disabled || history.undo === 0}
            onClick={undo}
            title="撤销（Ctrl+Z）"
          >
            撤销
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-tiny"
            disabled={disabled || history.redo === 0}
            onClick={redo}
            title="重做（Ctrl+Shift+Z）"
          >
            重做
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-tiny"
            disabled={disabled || steps.length === 0}
            onClick={handleAutoLayout}
            title="按依赖分层重新排列节点"
          >
            自动布局
          </button>
        </>
      )}
      <span
        className={
          'wf-valid-badge mono' + (errorCount > 0 ? ' is-error' : '')
        }
      >
        {errorCount > 0
          ? `${errorCount} 项待修正`
          : steps.length === 0
            ? '空工作流'
            : '校验通过'}
      </span>
    </div>
  )

  if (view === 'list') {
    return (
      <div className="wf-shell">
        {toolbar}
        <div className="wf-list-wrap">
          <WorkflowEditor
            value={value}
            onChange={onChange}
            candidates={candidates}
            currentTaskId={currentTaskId}
            disabled={disabled}
          />
        </div>
      </div>
    )
  }

  return (
    <div className="wf-shell">
      {toolbar}
      <div className="wf-body">
        {/* ------------------------------------------------ 左侧：节点面板 */}
        <aside className="wf-palette" aria-label="节点组件">
          <div className="wf-palette-title mono">节点组件</div>
          {options.length === 0 ? (
            <div className="wf-palette-empty meta">
              本项目暂无可引用的只读 SQL 任务。请先在左侧文件夹里新建 SQL
              任务，再回来编排工作流。
            </div>
          ) : (
            <>
              <div
                className="wf-palette-type"
                draggable={!disabled}
                role="button"
                tabIndex={0}
                title="拖到画布创建节点（再在右侧选择任务），或点击添加"
                onDragStart={(e) => {
                  if (disabled) {
                    e.preventDefault()
                    return
                  }
                  e.dataTransfer.setData(
                    'application/x-wf-node',
                    JSON.stringify({ taskId: '' }),
                  )
                  e.dataTransfer.effectAllowed = 'move'
                }}
                onClick={() => addNode('')}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    addNode('')
                  }
                }}
              >
                <span className="wf-palette-type-name">SQL 查询</span>
                <span className="wf-palette-type-sub meta">
                  只读 · 可用 {options.length} 个任务
                </span>
              </div>
              <div className="wf-palette-sub mono">本项目可引用任务</div>
              <input
                className="wf-palette-search"
                placeholder="搜索任务…"
                aria-label="搜索可引用任务"
                value={paletteQuery}
                onChange={(e) => setPaletteQuery(e.target.value)}
              />
              <div className="wf-palette-list">
                {filteredOptions.map((task) => (
                  <button
                    type="button"
                    key={task.task_id}
                    className="wf-palette-task"
                    draggable={!disabled}
                    disabled={disabled}
                    title={`拖入画布或点击添加：${task.folder ? task.folder + ' / ' : ''}${task.name}`}
                    onDragStart={(e) => {
                      e.dataTransfer.setData(
                        'application/x-wf-node',
                        JSON.stringify({ taskId: task.task_id }),
                      )
                      e.dataTransfer.effectAllowed = 'move'
                    }}
                    onClick={() => addNode(task.task_id)}
                  >
                    <span className="wf-palette-task-name">{task.name}</span>
                    <span className="wf-palette-task-folder mono">
                      {task.folder || '根目录'}
                    </span>
                  </button>
                ))}
                {filteredOptions.length === 0 && (
                  <p className="meta wf-palette-none">没有匹配的任务</p>
                )}
              </div>
            </>
          )}
        </aside>

        {/* ------------------------------------------------ 中间：画布 */}
        <div
          className="wf-canvas-area"
          ref={wrapperRef}
          onDragOver={onDragOver}
          onDrop={onDrop}
        >
          {parsed.invalid && (
            <div className="alert alert-bad wf-canvas-alert">
              正文无法解析：{parsed.invalid}
            </div>
          )}
          {notice && (
            <div className="alert alert-warn wf-canvas-alert">
              {notice}
              <button
                type="button"
                className="linkbtn wf-canvas-alert-close"
                onClick={() => setNotice(null)}
              >
                关闭
              </button>
            </div>
          )}
          <ReactFlow
            nodes={nodes}
            edges={edges}
            nodeTypes={NODE_TYPES}
            onNodesChange={onNodesChange}
            onEdgesChange={onEdgesChange}
            onConnect={onConnect}
            onNodeDragStop={handleNodeDragStop}
            onNodeClick={(_event, node) => {
              setSelectedKey(node.id)
              setSelectedEdge(null)
              setNotice(null)
            }}
            onEdgeClick={(_event, edge) => {
              setSelectedEdge({ source: edge.source, target: edge.target })
              setSelectedKey(null)
              setNotice(null)
            }}
            onPaneClick={() => {
              setSelectedKey(null)
              setSelectedEdge(null)
            }}
            onNodesDelete={handleNodesDelete}
            onEdgesDelete={handleEdgesDelete}
            deleteKeyCode={disabled ? null : ['Delete', 'Backspace']}
            nodesDraggable={!disabled}
            nodesConnectable={!disabled}
            elementsSelectable={!disabled}
            fitView
            fitViewOptions={{ padding: 0.28, maxZoom: 1.1 }}
            minZoom={0.4}
            maxZoom={1.8}
            connectionLineStyle={{ stroke: '#4a5a3a', strokeWidth: 1.5 }}
          >
            <Background
              variant={BackgroundVariant.Dots}
              gap={18}
              size={1}
              color="#c9c0ad"
            />
            <Controls position="bottom-left" showInteractive={false} />
          </ReactFlow>
          {steps.length === 0 && !parsed.invalid && (
            <div className="wf-canvas-empty">
              <div className="wf-canvas-empty-title">画布还是空的</div>
              <p className="meta">
                从左侧拖入 SQL 任务节点，或点击「SQL 查询」添加节点；
                <br />
                拖动节点底部圆点到另一节点顶部即可建立依赖。
              </p>
            </div>
          )}
        </div>

        {/* ------------------------------------------------ 右侧：属性面板 */}
        <aside className="wf-inspector" aria-label="节点属性">
          {selectedStep ? (
            <>
              <div className="wf-insp-section">
                <div className="wf-insp-title mono">基础属性</div>
                <label className="field">
                  <span>节点标识（key）</span>
                  <input
                    className="mono"
                    value={keyDraft}
                    disabled={disabled}
                    onChange={(e) => setKeyDraft(e.target.value)}
                    onBlur={commitRename}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') e.currentTarget.blur()
                      if (e.key === 'Escape') {
                        setKeyDraft(selectedStep.key)
                        setKeyError(null)
                      }
                    }}
                  />
                </label>
                {keyError && <div className="wf-insp-error">{keyError}</div>}
                <label className="field">
                  <span>引用任务（只读 SQL）</span>
                  <select
                    value={selectedStep.task_id}
                    disabled={disabled}
                    onChange={(e) =>
                      commitSteps(
                        updateStepTask(steps, selectedStep.key, e.target.value),
                      )
                    }
                  >
                    <option value="">选择只读 SQL 任务…</option>
                    {options.map((t) => (
                      <option key={t.task_id} value={t.task_id}>
                        {t.folder ? `${t.folder} / ` : ''}
                        {t.name}
                      </option>
                    ))}
                    {selectedStep.task_id &&
                      !options.some((t) => t.task_id === selectedStep.task_id) && (
                        <option value={selectedStep.task_id}>
                          （不可用或已删除：{selectedStep.task_id}）
                        </option>
                      )}
                  </select>
                </label>
                <p className="meta">节点类型：SQL 查询（只读）</p>
                {selectedTask && selectedTask.kind === 'sql' && (
                  <p className="meta">
                    所属目录：{selectedTask.folder || '根目录'}
                  </p>
                )}
              </div>

              <div className="wf-insp-section">
                <div className="wf-insp-title mono">任务参数（只读预览）</div>
                {!selectedStep.task_id || !selectedTask ? (
                  <p className="meta">
                    选择任务后显示它 SQL 里的 {'${占位符}'}。
                  </p>
                ) : placeholderState?.loading ? (
                  <p className="meta">正在读取任务 SQL…</p>
                ) : placeholderState?.error ? (
                  <div className="wf-insp-error">{placeholderState.error}</div>
                ) : (placeholderState?.list?.length ?? 0) === 0 ? (
                  <p className="meta">该任务 SQL 未使用 {'${...}'} 占位符。</p>
                ) : (
                  <div className="wf-placeholders">
                    {placeholderState!.list.map((name) => (
                      <span
                        key={name}
                        className={
                          'wf-ph mono' + (isBuiltinParam(name) ? ' is-builtin' : '')
                        }
                        title={isBuiltinParam(name) ? '内置日期变量' : '自定义参数'}
                      >
                        {'${' + name + '}'}
                      </span>
                    ))}
                  </div>
                )}
                <p className="meta">
                  运行/补数时在顶部「运行参数」统一填写（一期为工作流级参数）。
                </p>
              </div>

              <div className="wf-insp-section">
                <div className="wf-insp-title mono">依赖视图</div>
                <div className="wf-insp-sub mono">前置依赖（depends_on）</div>
                {selectedStep.depends_on.length === 0 ? (
                  <p className="meta">无（作为起始节点）</p>
                ) : (
                  selectedStep.depends_on.map((dep) => (
                    <div className="wf-dep-row" key={dep}>
                      <button
                        type="button"
                        className="linkbtn mono"
                        onClick={() => {
                          setSelectedKey(dep)
                          setSelectedEdge(null)
                        }}
                      >
                        {dep}
                      </button>
                      <span className="meta wf-dep-name">
                        {taskMap.get(
                          steps.find((s) => s.key === dep)?.task_id || '',
                        )?.name || '—'}
                      </span>
                      <button
                        type="button"
                        className="linkbtn wf-dep-remove"
                        disabled={disabled}
                        onClick={() =>
                          commitSteps(
                            removeDependency(steps, dep, selectedStep.key),
                          )
                        }
                      >
                        移除
                      </button>
                    </div>
                  ))
                )}
                <div className="wf-insp-sub mono">后置步骤</div>
                {dependents.length === 0 ? (
                  <p className="meta">无</p>
                ) : (
                  dependents.map((dep) => (
                    <div className="wf-dep-row" key={dep.key}>
                      <button
                        type="button"
                        className="linkbtn mono"
                        onClick={() => {
                          setSelectedKey(dep.key)
                          setSelectedEdge(null)
                        }}
                      >
                        {dep.key}
                      </button>
                      <span className="meta wf-dep-name">
                        {taskMap.get(dep.task_id)?.name || '—'}
                      </span>
                    </div>
                  ))
                )}
                <button
                  type="button"
                  className="btn btn-ghost btn-tiny wf-insp-danger"
                  disabled={disabled}
                  onClick={() => {
                    commitSteps(removeStep(steps, selectedStep.key))
                    setSelectedKey(null)
                    setSelectedEdge(null)
                  }}
                >
                  删除该节点
                </button>
              </div>
            </>
          ) : selectedEdge ? (
            <div className="wf-insp-section">
              <div className="wf-insp-title mono">依赖关系</div>
              <p className="meta mono">
                {selectedEdge.source} → {selectedEdge.target}
              </p>
              <p className="meta">
                「{selectedSourceName}」是「{selectedTargetName}」的前置步骤
              </p>
              <button
                type="button"
                className="btn btn-ghost btn-tiny wf-insp-danger"
                disabled={disabled}
                onClick={() => {
                  commitSteps(
                    removeDependency(
                      steps,
                      selectedEdge.source,
                      selectedEdge.target,
                    ),
                  )
                  setSelectedEdge(null)
                }}
              >
                删除这条依赖
              </button>
              <p className="meta">也可以选中连线后按 Delete 删除。</p>
            </div>
          ) : (
            <div className="wf-insp-section">
              <div className="wf-insp-title mono">工作流概览</div>
              <p className="meta">
                节点 {steps.length} 个 · 依赖 {edgeCount} 条
              </p>
              {issues.length === 0 ? (
                <p className="wf-insp-ok">校验通过，可以保存并运行</p>
              ) : (
                <ul className="wf-issue-list">
                  {issues.map((issue, idx) => (
                    <li
                      key={idx}
                      className={
                        issue.level === 'error'
                          ? 'wf-issue-error'
                          : 'wf-issue-warn'
                      }
                    >
                      {issue.stepKey && (
                        <button
                          type="button"
                          className="linkbtn mono"
                          onClick={() => {
                            setSelectedKey(issue.stepKey || null)
                            setSelectedEdge(null)
                          }}
                        >
                          {issue.stepKey}
                        </button>
                      )}{' '}
                      {issue.message}
                    </li>
                  ))}
                </ul>
              )}
              <p className="meta">
                操作提示：从左侧拖入任务生成节点；拖节点底部圆点到另一节点顶部建立依赖；选中连线按
                Delete 删除；拖动节点调整位置；点选节点后在右侧改标识、换任务、看依赖与占位符。
              </p>
            </div>
          )}
        </aside>
      </div>
    </div>
  )
}

export default function WorkflowCanvasEditor(props: Props) {
  return (
    <ReactFlowProvider>
      <WorkflowCanvasInner {...props} />
    </ReactFlowProvider>
  )
}
