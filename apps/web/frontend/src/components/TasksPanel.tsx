/** 任务面板（M9）。
 *
 * 任务 = 项目里保存的只读 SQL（或按规划中的 PySpark 文本），
 * 归属到项目内的文件夹树：首次进入自动有 ods / dwd / dwm / ads 四层。
 *
 * 交互按用户要求重做：
 *   1. **右键文件夹**弹菜单：新建任务 / 新建子文件夹 / 重命名 / 删除。
 *      右键不是唯一入口——顶栏与文件夹行都留了可键盘触达的按钮，
 *      否则纯鼠标右键的界面没法用键盘操作。
 *   2. 新建任务是**对话框**：名称、类型（SQL / PySpark）、说明、文件夹。
 *   3. 运行的是**已保存**的 SQL（run 接口不收 SQL 参数）；
 *      SQL 改过没保存时禁止运行，避免"我明明改了怎么还是旧结果"。
 *   4. PySpark 任务可以保存、留版本，但执行器尚未接入——界面如实标注，
 *      不假装它能跑。
 *   5. 每次保存 / agent 修改都会留下版本记录，author="ai" 必须有角标。
 */
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { api } from '../api'
import type {
  BackfillRecord,
  DataWriteSettings,
  ResultPayload,
  SourceOut,
  SyncCommitResponse,
  SyncDirtyEntry,
  SyncEventEntry,
  SyncPreviewResponse,
  SyncState,
  TableInfo,
  TaskDetailResponse,
  TaskFolder,
  TaskRunParams,
  TaskRunResponse,
  TaskRunResultPayload,
  TaskSummary,
  WorkflowRun,
  WorkflowSchedule,
  WriteAuditEntry,
  WriteDryRunResponse,
} from '../types'
import { ResultTable } from './ResultTable'
import Splitter from './Splitter'

/** CodeMirror 只在打开任务时才需要，单独拆 chunk 不拖慢首屏。 */
const SqlEditor = lazy(() => import('./SqlEditor'))
/** 工作流可视化编辑器（画布 + 列表切换）：只有打开工作流任务才加载。 */
const WorkflowCanvasEditor = lazy(() => import('./workflow/WorkflowCanvasEditor'))
/** 同步配置表单：只有打开同步任务才加载。 */
const SyncEditor = lazy(() => import('./SyncEditor'))

const errText = (r: { error: { error: string; detail: string } }) =>
  `${r.error.error}: ${r.error.detail}`

/**
 * 从服务端语法校验文案里提取行列（「…第 1 行第 25 列…」），
 * 供编辑器内联标红；解析不到（如引号未闭合这类无位置错误）返回 null。
 */
function parseSqlIssue(
  text: string,
): { line: number; col: number | null; message: string } | null {
  const match = /第\s*(\d+)\s*行(?:第\s*(\d+)\s*列)?/.exec(text)
  if (!match) return null
  return {
    line: Number(match[1]),
    col: match[2] ? Number(match[2]) : null,
    message: text,
  }
}

// ---------------------------------------------------------------- 可拖拽分栏
/** 工作台分栏尺寸记在 localStorage（按浏览器记忆，不写项目/任务库）。 */
const UI_TREE_WIDTH_KEY = 'talk-to-sql.ui.treeWidth'
const UI_BOTTOM_HEIGHT_KEY = 'talk-to-sql.ui.bottomHeight'
const TREE_DEFAULT_WIDTH = 264
const TREE_MIN_WIDTH = 200
const TREE_MAX_WIDTH = 720
/** 拖拽左侧任务树时至少给编辑区留出的宽度（px） */
const EDITOR_MIN_WIDTH = 440
const BOTTOM_DEFAULT_HEIGHT = 220
const BOTTOM_MIN_HEIGHT = 150
/** 拖拽底部面板时至少给编辑器留出的高度（px） */
const EDITOR_MIN_HEIGHT = 220

function readStoredSize(key: string): number | null {
  try {
    const raw = window.localStorage.getItem(key)
    if (!raw) return null
    const value = Number(raw)
    return Number.isFinite(value) && value > 0 ? value : null
  } catch {
    return null
  }
}

const KIND_LABEL: Record<string, string> = {
  sql: 'SQL 查询',
  pyspark: 'PySpark',
  write: '写入（受控写）',
  workflow: '工作流',
  sync: '数据同步',
}

const KIND_HINT: Record<string, string> = {
  sql: '只读 SELECT / WITH，可直接运行',
  pyspark: '可保存与版本管理，执行器尚未接入',
  write: '仅单表 INSERT / UPDATE / DELETE，必须带 WHERE；先预演，确认后提交',
  workflow:
    '按步骤依赖顺序执行只读 SQL 任务；支持手动触发与 cron 调度，失败即停',
  sync: '把源库一张表搬到项目写目标（SQLite 测试库或 MySQL 实验库）：全量或按水位列增量，可选字段映射/过滤/脏数据容错；先预演，确认后提交',
}

/** 实例状态 → 中文 / 徽标 */
const RUN_STATUS_LABEL: Record<string, string> = {
  running: '运行中',
  success: '成功',
  failed: '失败',
  pending: '等待',
  skipped: '跳过',
}

function runStatusLabel(status: string): string {
  return RUN_STATUS_LABEL[status] ?? status
}

function runStatusBadge(status: string): string {
  if (status === 'success') return 'badge badge-ok'
  if (status === 'failed') return 'badge badge-warn'
  if (status === 'running') return 'badge badge-write'
  return 'badge'
}

function triggerLabel(trigger: string): string {
  if (trigger === 'cron') return '定时'
  if (trigger === 'rerun') return '重跑'
  if (trigger === 'backfill') return '补数'
  return '手动'
}

/** 运行时长（实例还没结束时显示「进行中」） */
function runDuration(run: WorkflowRun): string {
  if (!run.started_at) return '—'
  const start = new Date(run.started_at).getTime()
  const end = run.finished_at ? new Date(run.finished_at).getTime() : Date.now()
  if (!Number.isFinite(start) || !Number.isFinite(end)) return '—'
  const ms = Math.max(0, end - start)
  if (ms < 1000) return `${ms}ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  return `${Math.round(ms / 60_000)}m`
}

function fmtWhen(raw: string): string {
  if (!raw) return '—'
  const date = new Date(raw)
  if (Number.isNaN(date.getTime())) return raw
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
    date.getDate(),
  )} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function todayStr(): string {
  const d = new Date()
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

const BACKFILL_STATUS_LABEL: Record<string, string> = {
  running: '执行中',
  success: '成功',
  failed: '失败',
  partial: '部分失败',
  pending: '等待',
}

function backfillBadge(status: string): string {
  if (status === 'success') return 'badge badge-ok'
  if (status === 'failed') return 'badge badge-warn'
  if (status === 'partial') return 'badge badge-write'
  return 'badge'
}

/** 一次补数记录：区间 + 逐日结果明细（Taier FillData 启发）。 */
function BackfillRecordView({ record }: { record: BackfillRecord }) {
  return (
    <div className="backfill-record">
      <div className="backfill-record-head">
        <span className={backfillBadge(record.status)}>
          {BACKFILL_STATUS_LABEL[record.status] ?? record.status}
        </span>
        <span className="mono">
          {record.start_date} ~ {record.end_date}
        </span>
        <span className="meta mono">
          {record.succeeded}/{record.total} 天成功
          {record.failed > 0 ? ` · ${record.failed} 天失败` : ''}
        </span>
        <span className="spacer" />
        <span className="meta mono">
          {fmtWhen(record.created_at)} · {record.backfill_id}
        </span>
      </div>
      <div className="write-diff-scroll">
        <table className="write-audit-table">
          <thead>
            <tr>
              <th>业务日期</th>
              <th>状态</th>
              <th>行数</th>
              <th>耗时</th>
              <th>实例 / 原因</th>
            </tr>
          </thead>
          <tbody>
            {record.items.map((item) => (
              <tr key={item.bizdate}>
                <td className="mono">{item.bizdate}</td>
                <td>
                  <span className={backfillBadge(item.status)}>
                    {BACKFILL_STATUS_LABEL[item.status] ?? item.status}
                  </span>
                </td>
                <td className="mono">{item.rows}</td>
                <td className="mono">
                  {item.elapsed_ms ? `${item.elapsed_ms} ms` : '—'}
                </td>
                <td
                  className="mono write-audit-sql"
                  title={item.error || item.run_id}
                >
                  {item.error || item.run_id || '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
/** 任务返回值补成 ResultTable 认识的 ResultPayload。 */
function toResultPayload(r: TaskRunResultPayload): ResultPayload {
  const rows = r.rows ?? []
  return {
    columns: r.columns ?? [],
    rows,
    row_count: r.row_count ?? rows.length,
    truncated: r.truncated ?? false,
    elapsed_ms: r.elapsed_ms ?? 0,
    data_time: null,
    cached: false,
    warnings: [],
  }
}

function authorLabel(author: string): string {
  if (author === 'ai') return 'AI'
  if (author === 'user') return '手动'
  return author || '未知'
}

const AUDIT_LABEL: Record<string, string> = {
  preview: '预演',
  committed: '已提交',
  rejected: '被拒绝',
  failed: '失败',
}

function auditLabel(status: string): string {
  return AUDIT_LABEL[status] ?? status
}

function auditBadge(status: string): string {
  if (status === 'committed') return 'badge badge-ok'
  if (status === 'preview') return 'badge badge-write'
  return 'badge badge-warn'
}

function joinFolder(parent: string, name: string): string {
  return parent ? `${parent}/${name}` : name
}

function kindDotClass(kind: string): string {
  if (kind === 'pyspark') return 'kind-dot kind-pyspark'
  if (kind === 'write') return 'kind-dot kind-write'
  if (kind === 'workflow') return 'kind-dot kind-workflow'
  if (kind === 'sync') return 'kind-dot kind-sync'
  return 'kind-dot'
}

function kindTag(kind: string): string {
  if (kind === 'pyspark') return 'py'
  if (kind === 'write') return 'wr'
  if (kind === 'workflow') return 'wf'
  if (kind === 'sync') return 'sy'
  return 'sql'
}

/** 受控写预演的前后样本表：before/after 的列可能不同，按并集渲染。 */
function WriteSampleTable({ rows }: { rows: Record<string, unknown>[] }) {
  if (!rows.length) return <p className="meta write-diff-empty">没有样本行</p>
  const cols: string[] = []
  for (const row of rows) {
    for (const key of Object.keys(row)) {
      if (!cols.includes(key)) cols.push(key)
    }
  }
  return (
    <div className="write-diff-scroll">
      <table className="write-diff-table mono">
        <thead>
          <tr>
            {cols.map((col) => (
              <th key={col}>{col}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.slice(0, 10).map((row, idx) => (
            <tr key={idx}>
              {cols.map((col) => (
                <td key={col}>
                  {row[col] === null || row[col] === undefined ? '—' : String(row[col])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function folderName(path: string): string {
  const segs = path.split('/')
  return segs[segs.length - 1] || path
}

// ---------------------------------------------------------------- 文件夹树
interface TreeNode {
  path: string
  name: string
  children: TreeNode[]
  tasks: TaskSummary[]
}

function buildTree(folders: TaskFolder[], tasks: TaskSummary[]): TreeNode[] {
  const map = new Map<string, TreeNode>()
  const roots: TreeNode[] = []

  const ensure = (path: string): TreeNode | null => {
    if (!path) return null
    const hit = map.get(path)
    if (hit) return hit
    const segs = path.split('/')
    const parentPath = segs.slice(0, -1).join('/')
    const node: TreeNode = {
      path,
      name: segs[segs.length - 1],
      children: [],
      tasks: [],
    }
    map.set(path, node)
    const parent = parentPath ? ensure(parentPath) : null
    if (parent) parent.children.push(node)
    else roots.push(node)
    return node
  }

  for (const f of folders) ensure(f.path)
  for (const t of tasks) {
    if (t.folder) ensure(t.folder)?.tasks.push(t)
  }
  return roots
}

/** 搜索时按任务名 / 文件夹名过滤树；文件夹名命中就整棵留下。 */
function filterTree(nodes: TreeNode[], query: string): TreeNode[] {
  const needle = query.toLowerCase()
  return nodes.flatMap((node) => {
    const selfHit = node.path.toLowerCase().includes(needle)
    if (selfHit) return [node]
    const children = filterTree(node.children, query)
    const tasks = node.tasks.filter(
      (t) => t.name.toLowerCase().includes(needle) || t.kind.includes(needle),
    )
    if (children.length || tasks.length) return [{ ...node, children, tasks }]
    return []
  })
}

// ---------------------------------------------------------------- 右键菜单
interface MenuItem {
  label: string
  hint?: string
  danger?: boolean
  onSelect: () => void
}

function ContextMenu({
  x,
  y,
  title,
  items,
  onClose,
}: {
  x: number
  y: number
  title: string
  items: MenuItem[]
  onClose: () => void
}) {
  const ref = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose()
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [onClose])

  // 贴边时向内收，避免菜单掉出视口
  const left = Math.min(x, Math.max(8, window.innerWidth - 232))
  const top = Math.min(y, Math.max(8, window.innerHeight - 8 - items.length * 36 - 44))

  return (
    <div
      className="ctx-menu"
      role="menu"
      aria-label={`${title} 操作`}
      ref={ref}
      style={{ left, top }}
    >
      <div className="ctx-title mono">{title}</div>
      {items.map((item) => (
        <button
          key={item.label}
          role="menuitem"
          className={item.danger ? 'ctx-item ctx-danger' : 'ctx-item'}
          onClick={() => {
            onClose()
            item.onSelect()
          }}
        >
          <span>{item.label}</span>
          {item.hint && <span className="ctx-hint mono">{item.hint}</span>}
        </button>
      ))}
    </div>
  )
}

// ---------------------------------------------------------------- 对话框
function Dialog({
  title,
  children,
  onClose,
}: {
  title: string
  children: React.ReactNode
  onClose: () => void
}) {
  const ref = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    ref.current?.querySelector<HTMLElement>('input, select, textarea')?.focus()
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div
      className="modal-backdrop"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        ref={ref}
      >
        <div className="modal-head">
          <b>{title}</b>
          <span className="spacer" />
          <button className="btn btn-ghost btn-tiny" onClick={onClose}>
            关闭
          </button>
        </div>
        {children}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- 树节点
function TreeFolder({
  node,
  expanded,
  activeFolder,
  selectedTaskId,
  onToggle,
  onSelectFolder,
  onSelectTask,
  onMenu,
}: {
  node: TreeNode
  expanded: Set<string>
  activeFolder: string
  selectedTaskId: string | null
  onToggle: (path: string) => void
  onSelectFolder: (path: string) => void
  onSelectTask: (taskId: string) => void
  onMenu: (x: number, y: number, folder: string) => void
}) {
  const open = expanded.has(node.path)
  const total =
    node.tasks.length + node.children.reduce((acc, c) => acc + c.tasks.length, 0)

  return (
    <li className="tree-node">
      <div
        className={
          activeFolder === node.path ? 'tree-folder-row active' : 'tree-folder-row'
        }
        onContextMenu={(e) => {
          e.preventDefault()
          onSelectFolder(node.path)
          onMenu(e.clientX, e.clientY, node.path)
        }}
      >
        <button
          className="tree-caret"
          aria-expanded={open}
          aria-label={open ? `收起 ${node.name}` : `展开 ${node.name}`}
          onClick={() => onToggle(node.path)}
        >
          <span aria-hidden="true">{open ? '▾' : '▸'}</span>
        </button>
        <button
          className="tree-name"
          onClick={() => {
            onSelectFolder(node.path)
            onToggle(node.path)
          }}
          title={node.path}
        >
          <span className="mono">{node.name}</span>
          <span className="tree-count mono">{total}</span>
        </button>
        <button
          className="folder-menu-btn"
          aria-label={`${node.name} 文件夹操作`}
          onClick={(e) => {
            const r = e.currentTarget.getBoundingClientRect()
            onSelectFolder(node.path)
            onMenu(r.left, r.bottom + 4, node.path)
          }}
        >
          ⋯
        </button>
      </div>
      {open && (
        <ul className="tree-children">
          {node.children.map((child) => (
            <TreeFolder
              key={child.path}
              node={child}
              expanded={expanded}
              activeFolder={activeFolder}
              selectedTaskId={selectedTaskId}
              onToggle={onToggle}
              onSelectFolder={onSelectFolder}
              onSelectTask={onSelectTask}
              onMenu={onMenu}
            />
          ))}
          {node.tasks.map((t) => (
            <li key={t.task_id}>
              <button
                className={
                  selectedTaskId === t.task_id ? 'tree-task active' : 'tree-task'
                }
                onClick={() => onSelectTask(t.task_id)}
                title={t.name}
              >
                <span className={kindDotClass(t.kind)} aria-hidden="true" />
                <span className="tree-task-name">{t.name}</span>
                <span className="tree-task-meta mono">
                  {kindTag(t.kind)} · v{t.revision}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </li>
  )
}

// ---------------------------------------------------------------- 主组件
/** 切换 tab / 关 tab / 回概览的去向：有未保存 SQL 时先确认再走。 */
type NavIntent =
  | { kind: 'overview' }
  | { kind: 'task'; id: string }
  | { kind: 'close'; id: string }

export function TasksPanel({
  projectId,
  projectName,
  projectDescription,
  isDefaultProject,
  onOpenOverview,
}: {
  projectId: string
  /** 只用于对话框里显示上下文 */
  projectName?: string
  projectDescription?: string
  /** 默认项目没有任务库：不请求任务接口，直接给引导 */
  isDefaultProject: boolean
  /** 跳到项目概览（数据源 / 语义口径 / 表快照）。 */
  onOpenOverview?: () => void
}) {
  // ------------------------------------------------------------ 列表
  const [folders, setFolders] = useState<TaskFolder[] | null>(null)
  const [folderError, setFolderError] = useState<string | null>(null)
  const [tasks, setTasks] = useState<TaskSummary[] | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const [listBusy, setListBusy] = useState(false)

  // ------------------------------------------------------------ IDE 外壳
  /** 打开的任务 tab；概览 tab 用 selectedId === null 表示。 */
  const [tabs, setTabs] = useState<{ id: string; name: string }[]>([])
  const [sideQuery, setSideQuery] = useState('')
  /** 底部面板：null = 收起。 */
  const [bottom, setBottom] = useState<
    'run' | 'history' | 'info' | 'audit' | 'schedule' | 'backfill' | null
  >('run')
  /** 编辑器补全用的数据源表结构（引擎默认库，与任务执行同一源）。 */
  const [editorTables, setEditorTables] = useState<TableInfo[]>([])
  /** 有未保存 SQL 时点了别的 tab：先弹确认，别默默丢改动。 */
  const [pendingNav, setPendingNav] = useState<NavIntent | null>(null)

  // ------------------------------------------------------------ 树状态
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const [activeFolder, setActiveFolder] = useState('')
  const [menu, setMenu] = useState<{ x: number; y: number; folder: string } | null>(
    null,
  )

  // ------------------------------------------------------------ 详情
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<TaskDetailResponse | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState<string | null>(null)

  // 工作台分栏：左侧任务树宽度（null = 用 CSS 默认值）与底部面板高度（px）
  const ideBodyRef = useRef<HTMLDivElement | null>(null)
  const editorShellRef = useRef<HTMLDivElement | null>(null)
  const [treeWidth, setTreeWidth] = useState<number | null>(() =>
    readStoredSize(UI_TREE_WIDTH_KEY),
  )
  const [bottomHeight, setBottomHeight] = useState<number>(() =>
    readStoredSize(UI_BOTTOM_HEIGHT_KEY) ?? BOTTOM_DEFAULT_HEIGHT,
  )

  const handleTreeResize = useCallback((next: number) => {
    const bodyWidth = ideBodyRef.current?.clientWidth ?? 0
    const max = Math.max(
      TREE_MIN_WIDTH,
      Math.min(TREE_MAX_WIDTH, bodyWidth - EDITOR_MIN_WIDTH),
    )
    setTreeWidth(Math.min(Math.max(next, TREE_MIN_WIDTH), max))
  }, [])

  const resetTreeWidth = useCallback(() => {
    setTreeWidth(null)
    try {
      window.localStorage.removeItem(UI_TREE_WIDTH_KEY)
    } catch {
      /* 隐私模式等不可写场景忽略 */
    }
  }, [])

  const handleBottomResize = useCallback((next: number) => {
    const shellHeight = editorShellRef.current?.clientHeight ?? 0
    const max = Math.max(BOTTOM_MIN_HEIGHT, shellHeight - EDITOR_MIN_HEIGHT)
    setBottomHeight(Math.min(Math.max(next, BOTTOM_MIN_HEIGHT), max))
  }, [])

  const resetBottomHeight = useCallback(() => {
    setBottomHeight(BOTTOM_DEFAULT_HEIGHT)
  }, [])

  // 分栏尺寸持久化（拖拽过程 setState 频繁，effect 合并写一次即可）
  useEffect(() => {
    if (treeWidth == null) return
    try {
      window.localStorage.setItem(UI_TREE_WIDTH_KEY, String(Math.round(treeWidth)))
    } catch {
      /* 忽略 */
    }
  }, [treeWidth])

  useEffect(() => {
    try {
      window.localStorage.setItem(
        UI_BOTTOM_HEIGHT_KEY,
        String(Math.round(bottomHeight)),
      )
    } catch {
      /* 忽略 */
    }
  }, [bottomHeight])

  // 窗口缩小时把分栏尺寸夹回合法范围，避免把编辑区挤没
  useEffect(() => {
    const onResize = () => {
      setTreeWidth((prev) => {
        if (prev == null) return prev
        const bodyWidth = ideBodyRef.current?.clientWidth ?? 0
        if (!bodyWidth) return prev
        const max = Math.max(
          TREE_MIN_WIDTH,
          Math.min(TREE_MAX_WIDTH, bodyWidth - EDITOR_MIN_WIDTH),
        )
        return Math.min(Math.max(prev, TREE_MIN_WIDTH), max)
      })
      setBottomHeight((prev) => {
        const shellHeight = editorShellRef.current?.clientHeight ?? 0
        if (!shellHeight) return prev
        const max = Math.max(BOTTOM_MIN_HEIGHT, shellHeight - EDITOR_MIN_HEIGHT)
        return Math.min(Math.max(prev, BOTTOM_MIN_HEIGHT), max)
      })
    }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  // 编辑器
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [sql, setSql] = useState('')
  const [sqlDirty, setSqlDirty] = useState(false)
  const [note, setNote] = useState('')
  const [saveBusy, setSaveBusy] = useState(false)
  const [saveMsg, setSaveMsg] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  /** 服务端 L1 语法解析报回的行列位置：编辑器内联标红用 */
  const [saveIssue, setSaveIssue] = useState<{
    line: number
    col: number | null
    message: string
  } | null>(null)
  const [moveBusy, setMoveBusy] = useState(false)

  // 运行
  const [runBusy, setRunBusy] = useState(false)
  const [runResult, setRunResult] = useState<TaskRunResponse | null>(null)
  const [runError, setRunError] = useState<string | null>(null)

  // 受控写（P1）：预演 → 确认提交
  const [writeResult, setWriteResult] = useState<WriteDryRunResponse | null>(null)
  const [writeBusy, setWriteBusy] = useState(false)
  const [commitBusy, setCommitBusy] = useState(false)
  // 写入审计
  const [audit, setAudit] = useState<WriteAuditEntry[] | null>(null)
  const [auditBusy, setAuditBusy] = useState(false)
  const [auditError, setAuditError] = useState<string | null>(null)

  // 调度编排（P1）：工作流实例 + cron 配置
  const [wfRuns, setWfRuns] = useState<WorkflowRun[] | null>(null)
  const [wfBusy, setWfBusy] = useState(false)
  const [wfRunning, setWfRunning] = useState(false)
  const [wfError, setWfError] = useState<string | null>(null)
  const [wfOpenRun, setWfOpenRun] = useState<string | null>(null)
  const [schedule, setSchedule] = useState<WorkflowSchedule | null>(null)
  const [schedCron, setSchedCron] = useState('')
  const [schedEnabled, setSchedEnabled] = useState(false)
  const [schedBusy, setSchedBusy] = useState(false)
  const [schedMsg, setSchedMsg] = useState<string | null>(null)
  const [schedError, setSchedError] = useState<string | null>(null)

  // 原生同步（P1）：预演 → 确认提交 + 水位线状态 + 同步审计
  const [projectMeta, setProjectMeta] = useState<{
    sources: SourceOut[]
    data_write?: DataWriteSettings
  } | null>(null)
  const [syncResult, setSyncResult] = useState<SyncPreviewResponse | null>(null)
  const [syncBusy, setSyncBusy] = useState(false)
  const [syncCommitBusy, setSyncCommitBusy] = useState(false)
  const [syncState, setSyncState] = useState<SyncState | null>(null)
  const [syncEvents, setSyncEvents] = useState<SyncEventEntry[] | null>(null)
  const [syncInfoBusy, setSyncInfoBusy] = useState(false)
  const [syncInfoError, setSyncInfoError] = useState<string | null>(null)
  const [syncDirty, setSyncDirty] = useState<SyncDirtyEntry[]>([])
  const [syncCommitResult, setSyncCommitResult] =
    useState<SyncCommitResponse | null>(null)

  // 运行参数（${bizdate} / ${name} 占位符）与补数（Taier 启发）
  const [runParams, setRunParams] = useState('')
  const [runBizdate, setRunBizdate] = useState('')
  const [bfOpen, setBfOpen] = useState(false)
  const [bfStart, setBfStart] = useState('')
  const [bfEnd, setBfEnd] = useState('')
  const [bfBusy, setBfBusy] = useState(false)
  const [bfError, setBfError] = useState<string | null>(null)
  const [bfResult, setBfResult] = useState<BackfillRecord | null>(null)
  const [backfillHistory, setBackfillHistory] = useState<
    BackfillRecord[] | null
  >(null)
  const [backfillHistBusy, setBackfillHistBusy] = useState(false)
  const [backfillHistError, setBackfillHistError] = useState<string | null>(
    null,
  )

  // 新建任务对话框
  const [newTask, setNewTask] = useState<{ folder: string } | null>(null)
  const [ntName, setNtName] = useState('')
  const [ntKind, setNtKind] = useState<
    'sql' | 'pyspark' | 'write' | 'workflow' | 'sync'
  >('sql')
  const [ntDesc, setNtDesc] = useState('')
  const [ntSql, setNtSql] = useState('')
  const [ntBusy, setNtBusy] = useState(false)
  const [ntError, setNtError] = useState<string | null>(null)

  // 新建文件夹对话框
  const [newFolder, setNewFolder] = useState<{ parent: string } | null>(null)
  const [nfName, setNfName] = useState('')
  const [nfBusy, setNfBusy] = useState(false)
  const [nfError, setNfError] = useState<string | null>(null)

  // 重命名文件夹对话框
  const [renameFolder, setRenameFolder] = useState<{ path: string } | null>(null)
  const [rfName, setRfName] = useState('')
  const [rfBusy, setRfBusy] = useState(false)
  const [rfError, setRfError] = useState<string | null>(null)

  // 删除确认
  const [deleteFolder, setDeleteFolder] = useState<{ path: string } | null>(null)
  const [deleteTask, setDeleteTask] = useState<{ taskId: string; name: string } | null>(
    null,
  )
  const [deleteBusy, setDeleteBusy] = useState(false)

  // ------------------------------------------------------------ 加载
  const loadFolders = useCallback(async () => {
    const r = await api.taskFolders(projectId)
    if (!r.ok) {
      setFolderError(errText(r))
      return
    }
    setFolderError(null)
    const list = r.data.folders ?? []
    setFolders(list)
    // 首次进来把四层默认目录展开，让人一眼看到树
    setExpanded((prev) => {
      if (prev.size > 0) return prev
      return new Set(list.filter((f) => !f.path.includes('/')).map((f) => f.path))
    })
  }, [projectId])

  const loadList = useCallback(async () => {
    setListBusy(true)
    const r = await api.listTasks(projectId)
    setListBusy(false)
    if (!r.ok) {
      setListError(errText(r))
      return
    }
    setListError(null)
    setTasks(r.data.tasks ?? [])
  }, [projectId])

  const refreshAll = useCallback(async () => {
    await Promise.all([loadFolders(), loadList()])
  }, [loadFolders, loadList])

  useEffect(() => {
    if (isDefaultProject) return
    setFolders(null)
    setTasks(null)
    setSelectedId(null)
    setDetail(null)
    setRunResult(null)
    setActiveFolder('')
    setTabs([])
    setSideQuery('')
    setBottom('run')
    setWriteResult(null)
    setAudit(null)
    setWfRuns(null)
    setWfRunning(false)
    setWfError(null)
    setWfOpenRun(null)
    setSchedule(null)
    setSchedCron('')
    setSchedEnabled(false)
    setSchedMsg(null)
    setSchedError(null)
    setSyncResult(null)
    setSyncState(null)
    setSyncEvents(null)
    setSyncDirty([])
    setSyncCommitResult(null)
    setRunParams('')
    setRunBizdate('')
    setBfOpen(false)
    setBfStart('')
    setBfEnd('')
    setBfError(null)
    setBfResult(null)
    setBackfillHistory(null)
    setBackfillHistError(null)
    setSyncInfoError(null)
    void refreshAll()
  }, [isDefaultProject, projectId, refreshAll])

  // 项目详情：同步编辑器要选读源/写目标；SQL 编辑器要按任务绑定的数据源取表结构。
  useEffect(() => {
    let alive = true
    void api.getProject(projectId).then((r) => {
      if (!alive || !r.ok) return
      setProjectMeta({
        sources: r.data.sources ?? [],
        data_write: r.data.data_write,
      })
    })
    return () => {
      alive = false
    }
  }, [projectId])

  // 补全/lint 数据：按当前任务绑定的数据源取表结构（source_id 为空 = 默认源），
  // 与运行任务时后端选择的源一致；失败静默降级成只补关键字/只做结构 lint。
  const taskSourceId = detail?.task.source_id || ''
  useEffect(() => {
    if (!detail) {
      setEditorTables([])
      return
    }
    let alive = true
    setEditorTables([])
    void api.tables(taskSourceId || undefined).then((r) => {
      if (!alive || !r.ok) return
      setEditorTables(r.data)
    })
    return () => {
      alive = false
    }
    // detail 只在打开/保存/切换任务时整体变化；这里按任务身份与来源源刷新
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, detail?.task.task_id, detail?.task.kind, taskSourceId])

  // 切换任务时清掉上一个任务留下的服务端语法标红，避免标到新任务文本上。
  useEffect(() => {
    setSaveIssue(null)
  }, [detail?.task.task_id])

  // ------------------------------------------------------------ 调度编排数据
  /** 拉实例列表；返回 running 让调用方决定继续轮询还是收手。 */
  const loadWfRuns = useCallback(
    async (taskId: string) => {
      const r = await api.workflowRuns(projectId, taskId, 20)
      if (!r.ok) {
        setWfError(errText(r))
        return null
      }
      setWfError(null)
      setWfRuns(r.data.runs ?? [])
      setWfRunning(r.data.running)
      return r.data
    },
    [projectId],
  )

  /** 拉 cron 配置（进入工作流时同步一次）。 */
  const loadSchedule = useCallback(
    async (taskId: string) => {
      const r = await api.workflowSchedule(projectId, taskId)
      if (!r.ok) {
        setSchedError(errText(r))
        return null
      }
      setSchedError(null)
      setSchedule(r.data)
      setSchedCron(r.data.cron ?? '')
      setSchedEnabled(r.data.enabled ?? false)
      return r.data
    },
    [projectId],
  )

  // 原生同步：水位线状态 + 同步审计（进入同步任务时拉一次）。
  const loadSyncInfo = useCallback(
    async (taskId: string) => {
      setSyncInfoBusy(true)
      setSyncInfoError(null)
      const r = await api.syncInfo(projectId, taskId)
      setSyncInfoBusy(false)
      if (!r.ok) {
        setSyncInfoError(errText(r))
        return null
      }
      setSyncState(r.data.state)
      setSyncEvents(r.data.events ?? [])
      setSyncDirty(r.data.dirty ?? [])
      return r.data
    },
    [projectId],
  )

  // 补数历史（进入「补数」标签时拉一次）。
  const loadBackfills = useCallback(
    async (taskId: string) => {
      setBackfillHistBusy(true)
      setBackfillHistError(null)
      const r = await api.backfills(projectId, taskId, 20)
      setBackfillHistBusy(false)
      if (!r.ok) {
        setBackfillHistError(errText(r))
        return
      }
      setBackfillHistory(r.data.backfills ?? [])
    },
    [projectId],
  )

  // 实例在跑时轮询：每一步都是只读 SQL，通常几秒结束。
  useEffect(() => {
    if (!wfRunning || !selectedId) return
    const timer = window.setInterval(() => {
      void loadWfRuns(selectedId)
    }, 1200)
    return () => window.clearInterval(timer)
  }, [wfRunning, selectedId, loadWfRuns])

  const openTask = useCallback(
    async (taskId: string) => {
      setSelectedId(taskId)
      setDetail(null)
      setDetailLoading(true)
      setDetailError(null)
      setRunResult(null)
      setRunError(null)
      setWriteResult(null)
      setAudit(null)
      setWfRuns(null)
      setWfRunning(false)
      setWfError(null)
      setWfOpenRun(null)
      setSchedule(null)
      setSchedCron('')
      setSchedEnabled(false)
      setSchedMsg(null)
      setSchedError(null)
      setSyncResult(null)
      setSyncState(null)
      setSyncEvents(null)
      setSyncDirty([])
      setSyncCommitResult(null)
      setSyncInfoError(null)
      setRunParams('')
      setRunBizdate('')
      setBfOpen(false)
      setBfError(null)
      setBfResult(null)
      setBackfillHistory(null)
      setBackfillHistError(null)
      setBottom('run')
      setSaveMsg(null)
      setSaveError(null)
      const r = await api.getTask(projectId, taskId)
      setDetailLoading(false)
      if (!r.ok) {
        setDetailError(errText(r))
        return
      }
      setDetail(r.data)
      setName(r.data.task.name)
      setDescription(r.data.task.description ?? '')
      setSql(r.data.task.sql)
      setSqlDirty(false)
      setNote('')
      setActiveFolder(r.data.task.folder ?? '')
      setTabs((prev) =>
        prev.some((t) => t.id === taskId)
          ? prev.map((t) => (t.id === taskId ? { ...t, name: r.data.task.name } : t))
          : [...prev, { id: taskId, name: r.data.task.name }],
      )
      if (r.data.task.kind === 'workflow') {
        void loadWfRuns(taskId)
        void loadSchedule(taskId)
      }
      if (r.data.task.kind === 'sync') {
        void loadSyncInfo(taskId)
      }
    },
    [projectId, loadWfRuns, loadSchedule, loadSyncInfo],
  )

  /** 关闭 tab：关掉当前 tab 就切到最后一个；没有任务了回概览。 */
  const closeTab = (taskId: string) => {
    setTabs((prev) => {
      const next = prev.filter((t) => t.id !== taskId)
      if (selectedId === taskId) {
        const fallback = next[next.length - 1]
        if (fallback) void openTask(fallback.id)
        else {
          setSelectedId(null)
          setDetail(null)
          setRunResult(null)
        }
      }
      return next
    })
  }

  /** 真正执行切换（已确认或无未保存改动）。 */
  const applyNav = (intent: NavIntent) => {
    setPendingNav(null)
    setSqlDirty(false)
    if (intent.kind === 'overview') {
      setSelectedId(null)
      setDetail(null)
      setDetailError(null)
      setRunResult(null)
      setDetailLoading(false)
    } else if (intent.kind === 'task') {
      if (intent.id !== selectedId) void openTask(intent.id)
    } else {
      closeTab(intent.id)
    }
  }

  /** 切换前拦一道：有未保存 SQL 先问，避免切 tab 丢改动。 */
  const askNav = (intent: NavIntent) => {
    if (intent.kind === 'task' && intent.id === selectedId) return
    if (!sqlDirty) {
      applyNav(intent)
      return
    }
    setPendingNav(intent)
  }

  // 刷新 / 关窗口时也提醒（组件内切换由 askNav 处理）。
  useEffect(() => {
    if (!sqlDirty) return
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ''
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [sqlDirty])

  const reloadDetail = useCallback(async () => {
    if (!selectedId) return
    const r = await api.getTask(projectId, selectedId)
    if (!r.ok) {
      setDetailError(errText(r))
      return
    }
    setDetail(r.data)
  }, [projectId, selectedId])

  // ------------------------------------------------------------ 树操作
  const toggleFolder = (path: string) => {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  }

  const openMenu = (x: number, y: number, folder: string) => {
    setMenu({ x, y, folder })
  }

  const defaultFolder = (): string => {
    if (activeFolder) return activeFolder
    const root = folders?.find((f) => !f.path.includes('/'))
    return root?.path ?? ''
  }

  const openNewTask = (folder: string) => {
    setNtName('')
    setNtKind('sql')
    setNtDesc('')
    setNtSql('')
    setNtError(null)
    setNewTask({ folder })
  }

  const openNewFolder = (parent: string) => {
    setNfName('')
    setNfError(null)
    setNewFolder({ parent })
  }

  const openRenameFolder = (path: string) => {
    setRfName(folderName(path))
    setRfError(null)
    setRenameFolder({ path })
  }

  // ------------------------------------------------------------ 任务动作
  const saveTask = async (): Promise<boolean> => {
    if (!detail) return false
    const tid = detail.task.task_id
    if (!name.trim()) {
      setSaveError('任务名称不能为空')
      return false
    }
    setSaveBusy(true)
    setSaveError(null)
    setSaveIssue(null)
    setSaveMsg(null)
    const payload: {
      name: string
      description: string
      note: string
      sql?: string
    } = {
      name: name.trim(),
      description: description.trim(),
      note: note.trim() || '手动保存',
    }
    if (sqlDirty) payload.sql = sql
    const r = await api.updateTask(projectId, tid, payload)
    setSaveBusy(false)
    if (!r.ok) {
      const message = errText(r)
      setSaveError(message)
      setSaveIssue(parseSqlIssue(message))
      return false
    }
    setSaveIssue(null)
    setSaveMsg(`已保存为 v${r.data.revision}`)
    setSqlDirty(false)
    setNote('')
    setTabs((prev) =>
      prev.map((t) => (t.id === tid ? { ...t, name: name.trim() } : t)),
    )
    await reloadDetail()
    await loadList()
    return true
  }

  /** 解析「运行参数」输入：自定义 JSON 参数 + 业务日期。 */
  const buildRunParams = (): { payload: TaskRunParams; error: string | null } => {
    const payload: TaskRunParams = {}
    const text = runParams.trim()
    if (text) {
      try {
        const parsed = JSON.parse(text) as unknown
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          return {
            payload,
            error: '运行参数必须是 JSON 对象，例如 {"city": "北京"}',
          }
        }
        payload.params = parsed as Record<string, unknown>
      } catch (err) {
        return {
          payload,
          error: `运行参数不是合法 JSON：${err instanceof Error ? err.message : String(err)}`,
        }
      }
    }
    if (runBizdate.trim()) payload.bizdate = runBizdate.trim()
    return { payload, error: null }
  }

  const runTask = async () => {
    if (!detail) return
    if (detail.task.kind !== 'sql') {
      setRunError(
        detail.task.kind === 'write'
          ? '写入任务不直接运行：请先「预演写入」，确认影响行数后再提交'
          : detail.task.kind === 'workflow'
            ? '工作流请用「运行工作流」触发：按步骤依赖顺序执行，并记录一次运行实例'
            : 'PySpark 任务执行器尚未接入，当前只能保存与版本管理',
      )
      return
    }
    if (sqlDirty) {
      setRunError('SQL 改动还没保存，运行的是已保存的版本')
      return
    }
    const parsed = buildRunParams()
    if (parsed.error) {
      setRunError(parsed.error)
      return
    }
    setRunBusy(true)
    setRunError(null)
    setRunResult(null)
    const r = await api.runTask(projectId, detail.task.task_id, parsed.payload)
    setRunBusy(false)
    if (!r.ok) {
      setRunError(errText(r))
      return
    }
    setRunResult(r.data)
    setBottom('run')
    // 服务端运行前语法闸拒绝时给出同样的内联标红（其他错误解析不到行列则清除）
    setSaveIssue(parseSqlIssue(r.data.message || ''))
    await loadList()
  }

  /** 写入任务的「预演」：事务里真执行再回滚，拿前后样本与一次性凭据。 */
  const previewWrite = async () => {
    if (!detail) return
    if (sqlDirty) {
      setRunError('SQL 改动还没保存，预演的是已保存的版本')
      return
    }
    setWriteBusy(true)
    setRunError(null)
    setWriteResult(null)
    const r = await api.writeDryRun(projectId, detail.task.task_id)
    setWriteBusy(false)
    if (!r.ok) {
      setRunError(errText(r))
      return
    }
    setWriteResult(r.data)
    setBottom('run')
    // 预演被守门拒绝或执行失败也要落审计，顺手刷新
    void loadAudit()
  }

  /** 凭预演凭据确认提交（一次性；任务或 SQL 变过会 409）。 */
  const commitWrite = async () => {
    if (!detail || !writeResult?.dry_run_id) return
    setCommitBusy(true)
    setRunError(null)
    const r = await api.writeCommit(
      projectId,
      detail.task.task_id,
      writeResult.dry_run_id,
    )
    setCommitBusy(false)
    if (!r.ok) {
      setRunError(errText(r))
      setWriteResult(null)
      void loadAudit()
      return
    }
    if (r.data.status === 'committed') {
      setSaveMsg(`已提交写入：${r.data.rows ?? 0} 行受影响`)
      setWriteResult(null)
      await reloadDetail()
      await loadList()
    } else {
      setRunError(r.data.reason ?? '写入提交失败')
      setWriteResult(null)
    }
    void loadAudit()
  }

  const loadAudit = useCallback(async () => {
    setAuditBusy(true)
    setAuditError(null)
    const r = await api.writeAudit(projectId, 50)
    setAuditBusy(false)
    if (!r.ok) {
      setAuditError(errText(r))
      return
    }
    setAudit(r.data.audit ?? [])
  }, [projectId])

  // 打开「写入审计 / 同步审计」时按需拉取（不拖慢任务打开）。
  useEffect(() => {
    if (bottom !== 'audit' || !detail) return
    if (detail.task.kind === 'write' && audit === null) void loadAudit()
    if (detail.task.kind === 'sync' && syncEvents === null) {
      void loadSyncInfo(detail.task.task_id)
    }
  }, [bottom, detail, audit, syncEvents, loadAudit, loadSyncInfo])

  /** 同步任务的「预演」：读源表算行数与样本，不写目标库。 */
  const previewSync = async () => {
    if (!detail) return
    if (sqlDirty) {
      setRunError('同步配置改动还没保存，预演的是已保存的版本')
      return
    }
    const parsed = buildRunParams()
    if (parsed.error) {
      setRunError(parsed.error)
      return
    }
    setSyncBusy(true)
    setRunError(null)
    setSyncResult(null)
    setSyncCommitResult(null)
    const r = await api.syncPreview(
      projectId,
      detail.task.task_id,
      parsed.payload,
    )
    setSyncBusy(false)
    if (!r.ok) {
      setRunError(errText(r))
      return
    }
    setSyncResult(r.data)
    setBottom('run')
    void loadSyncInfo(detail.task.task_id)
  }

  /** 凭预演凭据确认执行：重读源表，行数/水位一致才写目标库。 */
  const commitSync = async () => {
    if (!detail || !syncResult?.preview_id) return
    const parsed = buildRunParams()
    if (parsed.error) {
      setRunError(parsed.error)
      return
    }
    setSyncCommitBusy(true)
    setRunError(null)
    const r = await api.syncCommit(
      projectId,
      detail.task.task_id,
      syncResult.preview_id,
      parsed.payload,
    )
    setSyncCommitBusy(false)
    if (!r.ok) {
      setRunError(errText(r))
      setSyncResult(null)
      void loadSyncInfo(detail.task.task_id)
      return
    }
    if (r.data.status === 'committed') {
      const dirtyRows = r.data.dirty_rows ?? 0
      setSaveMsg(
        `已同步 ${r.data.rows ?? 0} 行到 ${r.data.target_table ?? '目标表'}` +
          (r.data.created_table ? '（自动建表）' : '') +
          (dirtyRows > 0 ? `，跳过脏数据 ${dirtyRows} 行` : ''),
      )
      setSyncResult(null)
      setSyncCommitResult(r.data)
      await reloadDetail()
      await loadList()
    } else {
      setRunError(r.data.reason ?? '同步提交失败')
      setSyncResult(null)
    }
    void loadSyncInfo(detail.task.task_id)
  }

  /** 补数：按业务日期区间逐日执行（每个业务日期自动注入 bizdate）。 */
  const runBackfill = async () => {
    if (!detail) return
    if (sqlDirty) {
      setBfError('改动还没保存，补数执行的是已保存的版本')
      return
    }
    if (!bfStart || !bfEnd) {
      setBfError('请填写起始与结束业务日期')
      return
    }
    const parsed = buildRunParams()
    if (parsed.error) {
      setBfError(parsed.error)
      return
    }
    setBfBusy(true)
    setBfError(null)
    setBfResult(null)
    const r = await api.backfillTask(projectId, detail.task.task_id, {
      start_date: bfStart,
      end_date: bfEnd,
      params: parsed.payload.params,
    })
    setBfBusy(false)
    if (!r.ok) {
      setBfError(errText(r))
      return
    }
    setBfResult(r.data.backfill)
    setBackfillHistory(null)
    void loadBackfills(detail.task.task_id)
    await loadList()
  }

  /** 手动触发工作流（后台线程执行，前端轮询实例状态）。 */
  const triggerWf = async () => {
    if (!detail) return
    if (sqlDirty) {
      setRunError('工作流改动还没保存，运行的是已保存的版本')
      return
    }
    const parsed = buildRunParams()
    if (parsed.error) {
      setRunError(parsed.error)
      return
    }
    setWfBusy(true)
    setWfError(null)
    setRunError(null)
    const r = await api.runWorkflow(
      projectId,
      detail.task.task_id,
      parsed.payload,
    )
    setWfBusy(false)
    if (!r.ok) {
      setWfError(errText(r))
      setBottom('run')
      return
    }
    setBottom('run')
    setWfRunning(true)
    await loadWfRuns(detail.task.task_id)
    await loadList()
  }

  /** 重跑某次实例：用当前保存的工作流定义再跑一遍（trigger=rerun）。 */
  const rerunWf = async (runId: string) => {
    if (!detail) return
    const parsed = buildRunParams()
    if (parsed.error) {
      setWfError(parsed.error)
      return
    }
    setWfBusy(true)
    setWfError(null)
    const r = await api.rerunWorkflow(
      projectId,
      detail.task.task_id,
      runId,
      parsed.payload,
    )
    setWfBusy(false)
    if (!r.ok) {
      setWfError(errText(r))
      return
    }
    setWfRunning(true)
    await loadWfRuns(detail.task.task_id)
  }

  /** 展开某次实例的步骤明细（首次展开时拉一次详情，列表接口不带步骤）。 */
  const toggleRun = async (runId: string) => {
    if (wfOpenRun === runId) {
      setWfOpenRun(null)
      return
    }
    setWfOpenRun(runId)
    const existing = wfRuns?.find((r) => r.run_id === runId)
    if (existing?.steps || !detail) return
    const r = await api.workflowRun(projectId, detail.task.task_id, runId)
    if (!r.ok) {
      setWfError(errText(r))
      return
    }
    setWfRuns((prev) =>
      (prev ?? []).map((item) =>
        item.run_id === runId ? { ...item, steps: r.data.run.steps } : item,
      ),
    )
  }
  const saveSchedule = async () => {
    if (!detail) return
    setSchedBusy(true)
    setSchedMsg(null)
    setSchedError(null)
    const r = await api.updateWorkflowSchedule(projectId, detail.task.task_id, {
      cron: schedCron.trim(),
      enabled: schedEnabled,
    })
    setSchedBusy(false)
    if (!r.ok) {
      setSchedError(errText(r))
      return
    }
    setSchedule(r.data)
    setSchedCron(r.data.cron ?? '')
    setSchedEnabled(r.data.enabled ?? false)
    setSchedMsg(
      r.data.enabled && r.data.next_run_at
        ? `已启用：下次 ${fmtWhen(r.data.next_run_at)}`
        : r.data.enabled
          ? '已启用（等待排期）'
          : '已关闭自动调度',
    )
  }

  // 当前任务绑定的数据源 → 方言 / 表结构 / 格式化语言（source_id 空 = 默认源）
  const editorSource =
    (projectMeta?.sources ?? []).find(
      (s) => s.source_id === (detail?.task.source_id || ''),
    ) ?? (projectMeta?.sources ?? [])[0]
  const editorAdapter = editorSource?.adapter || 'sqlite'
  const editorDialect: 'sqlite' | 'mysql' | 'postgres' | 'standard' =
    editorAdapter === 'mysql'
      ? 'mysql'
      : editorAdapter === 'postgres'
        ? 'postgres'
        : editorAdapter === 'sqlite'
          ? 'sqlite'
          : 'standard'
  const editorTaskKind: 'sql' | 'write' | 'pyspark' =
    detail?.task.kind === 'write'
      ? 'write'
      : detail?.task.kind === 'pyspark'
        ? 'pyspark'
        : 'sql'
  const formatterLanguage =
    editorDialect === 'mysql'
      ? 'mysql'
      : editorDialect === 'postgres'
        ? 'postgresql'
        : editorDialect === 'sqlite'
          ? 'sqlite'
          : 'sql'

  /** 二期：格式化 SQL（按需懒加载 sql-formatter，不拖慢首屏）。 */
  const formatSql = async () => {
    if (!detail || !sql.trim()) return
    if (detail.task.kind !== 'sql' && detail.task.kind !== 'write') {
      setRunError(
        detail.task.kind === 'workflow'
          ? '工作流定义是步骤 JSON，不支持 SQL 格式化'
          : detail.task.kind === 'sync'
            ? '同步任务是搬运配置，不支持 SQL 格式化'
            : 'PySpark 代码暂不支持格式化',
      )
      return
    }
    try {
      setSaveError(null)
      setRunError(null)
      const { format } = await import('sql-formatter')
      const next = format(sql, {
        language: formatterLanguage,
        keywordCase: 'upper',
        tabWidth: 2,
        useTabs: false,
        expressionWidth: 56,
        linesBetweenQueries: 2,
      })
      if (next === sql) {
        setSaveMsg('SQL 已经是格式化状态')
        return
      }
      setSql(next)
      setSqlDirty(true)
      setSaveMsg('已格式化，保存后生效')
    } catch (err) {
      setSaveError(
        `格式化失败：${err instanceof Error ? err.message : String(err)}`,
      )
    }
  }

  const submitDeleteTask = async () => {
    if (!deleteTask) return
    setDeleteBusy(true)
    const r = await api.deleteTask(projectId, deleteTask.taskId)
    setDeleteBusy(false)
    if (!r.ok) {
      setSaveError(errText(r))
      setDeleteTask(null)
      return
    }
    setDeleteTask(null)
    if (selectedId === deleteTask.taskId) {
      setSelectedId(null)
      setDetail(null)
      setRunResult(null)
    }
    setTabs((prev) => prev.filter((t) => t.id !== deleteTask.taskId))
    await refreshAll()
  }

  const moveTask = async (folder: string) => {
    if (!detail) return
    setMoveBusy(true)
    setSaveMsg(null)
    setSaveError(null)
    const r = await api.moveTask(projectId, detail.task.task_id, folder)
    setMoveBusy(false)
    if (!r.ok) {
      setSaveError(errText(r))
      return
    }
    setSaveMsg(`已移动到「${folder || '根目录'}」`)
    await reloadDetail()
    await loadList()
  }

  /** 切换任务绑定的数据源（生成新版本并刷新编辑器表结构/方言）。 */
  const updateTaskSource = async (sourceId: string) => {
    if (!detail) return
    setSaveBusy(true)
    setSaveError(null)
    setSaveMsg(null)
    const r = await api.updateTask(projectId, detail.task.task_id, {
      source_id: sourceId,
      note: `数据源改为 ${sourceId || '默认数据源'}`,
    })
    setSaveBusy(false)
    if (!r.ok) {
      setSaveError(errText(r))
      return
    }
    await reloadDetail()
    await loadList()
  }

  // ------------------------------------------------------------ 文件夹动作
  const createFolder = async () => {
    if (!newFolder) return
    const seg = nfName.trim()
    if (!seg) {
      setNfError('文件夹名称不能为空')
      return
    }
    const full = joinFolder(newFolder.parent, seg)
    setNfBusy(true)
    setNfError(null)
    const r = await api.createTaskFolder(projectId, full)
    setNfBusy(false)
    if (!r.ok) {
      setNfError(errText(r))
      return
    }
    setFolders(r.data.folders ?? [])
    setExpanded((prev) => new Set(prev).add(newFolder.parent).add(full))
    setActiveFolder(full)
    setNewFolder(null)
  }

  const submitRename = async () => {
    if (!renameFolder) return
    const seg = rfName.trim()
    if (!seg) {
      setRfError('文件夹名称不能为空')
      return
    }
    const parent = renameFolder.path.split('/').slice(0, -1).join('/')
    const next = joinFolder(parent, seg)
    if (next === renameFolder.path) {
      setRenameFolder(null)
      return
    }
    setRfBusy(true)
    setRfError(null)
    const r = await api.renameTaskFolder(projectId, renameFolder.path, next)
    setRfBusy(false)
    if (!r.ok) {
      setRfError(errText(r))
      return
    }
    setFolders(r.data.folders ?? [])
    setRenameFolder(null)
    setActiveFolder(next)
    if (detail && (detail.task.folder === renameFolder.path || detail.task.folder.startsWith(renameFolder.path + '/'))) {
      await openTask(detail.task.task_id)
    }
    await loadList()
  }

  const submitDeleteFolder = async () => {
    if (!deleteFolder) return
    setDeleteBusy(true)
    const r = await api.deleteTaskFolder(projectId, deleteFolder.path)
    setDeleteBusy(false)
    if (!r.ok) {
      setFolderError(errText(r))
      setDeleteFolder(null)
      return
    }
    setFolders(r.data.folders ?? [])
    setDeleteFolder(null)
    if (detail && detail.task.folder.startsWith(deleteFolder.path)) {
      setSelectedId(null)
      setDetail(null)
    }
    await loadList()
  }

  const submitNewTask = async () => {
    if (!newTask) return
    if (!ntName.trim()) {
      setNtError('任务名称不能为空')
      return
    }
    // 工作流初始正文允许为空步骤（{"steps": []}），保存后用可视化步骤编辑器加点；
    // 同步任务允许空配置（保存后在表单里选源表），运行时才要求完整。
    // 运行时会要求至少 1 步 / 完整的同步配置。
    const content =
      ntKind === 'workflow' && !ntSql.trim()
        ? '{"steps": []}'
        : ntKind === 'sync' && !ntSql.trim()
          ? '{"mode": "full"}'
          : ntSql
    if (!content.trim()) {
      setNtError(
        ntKind === 'sql'
          ? 'SQL 不能为空'
          : ntKind === 'write'
            ? '写入 SQL 不能为空'
            : 'PySpark 代码不能为空',
      )
      return
    }
    setNtBusy(true)
    setNtError(null)
    const r = await api.createTask(projectId, {
      name: ntName.trim(),
      sql: content,
      description: ntDesc.trim(),
      folder: newTask.folder,
      kind: ntKind,
    })
    setNtBusy(false)
    if (!r.ok) {
      setNtError(errText(r))
      return
    }
    const tid = r.data.task.task_id
    setNewTask(null)
    setActiveFolder(r.data.task.folder)
    await refreshAll()
    await openTask(tid)
  }

  // ------------------------------------------------------------ 构建树
  const tree = buildTree(folders ?? [], tasks ?? [])
  const rootTasks = (tasks ?? []).filter((t) => !t.folder)
  const menuFolder = menu?.folder ?? ''

  const menuItems: MenuItem[] = menu
    ? [
        { label: '新建任务', hint: 'SQL / 写入 / PySpark / 工作流', onSelect: () => openNewTask(menuFolder) },
        { label: '新建子文件夹', onSelect: () => openNewFolder(menuFolder) },
        { label: '重命名文件夹', onSelect: () => openRenameFolder(menuFolder) },
        { label: '删除文件夹', danger: true, onSelect: () => setDeleteFolder({ path: menuFolder }) },
      ]
    : []

  // ------------------------------------------------------------ 渲染
  if (isDefaultProject) {
    return (
      <div className="notice-box">
        <div className="notice-title">默认项目没有任务库</div>
        默认项目由环境变量构造（向后兼容），不启用任务库。新建一个项目并进入它，
        就能用 ods / dwd / dwm / ads 文件夹管理只读 SQL 与 PySpark 任务。
      </div>
    )
  }

  const taskFolderOptions = ['', ...(folders ?? []).map((f) => f.path)]

  // ------------------------------------------------------------ 渲染用派生值
  const lineCount = Math.max(1, sql.split('\n').length)
  const filteredTree = sideQuery.trim() ? filterTree(tree, sideQuery.trim()) : tree
  const filteredRootTasks = sideQuery.trim()
    ? rootTasks.filter((t) => t.name.toLowerCase().includes(sideQuery.trim().toLowerCase()))
    : rootTasks
  const recentTasks = (tasks ?? []).slice(0, 6)
  const stats = {
    folders: folders?.length ?? 0,
    tasks: tasks?.length ?? 0,
    sql: (tasks ?? []).filter((t) => t.kind === 'sql').length,
    write: (tasks ?? []).filter((t) => t.kind === 'write').length,
    pyspark: (tasks ?? []).filter((t) => t.kind === 'pyspark').length,
    workflow: (tasks ?? []).filter((t) => t.kind === 'workflow').length,
    sync: (tasks ?? []).filter((t) => t.kind === 'sync').length,
  }

  return (
    <div className="ide-workspace">
      <div className="ide-tabs">
        <button
          type="button"
          aria-current={!selectedId ? 'page' : undefined}
          className={!selectedId ? 'ide-tab active' : 'ide-tab'}
          onClick={() => askNav({ kind: 'overview' })}
        >
          <span className="ide-tab-name">概览</span>
        </button>
        {tabs.map((t) => (
          <span key={t.id} className={selectedId === t.id ? 'ide-tab active' : 'ide-tab'}>
            <button
              type="button"
              aria-current={selectedId === t.id ? 'page' : undefined}
              className="ide-tab-label"
              title={t.name}
              onClick={() => askNav({ kind: 'task', id: t.id })}
            >
              {t.name}
            </button>
            <button
              type="button"
              className="ide-tab-close"
              aria-label={`关闭 ${t.name}`}
              onClick={() => askNav({ kind: 'close', id: t.id })}
            >
              ×
            </button>
          </span>
        ))}
        <span className="spacer" />
        <span className="ide-meta mono">
          {stats.folders} 个文件夹 · {stats.tasks} 个任务
        </span>
        <button
          className="btn btn-ghost btn-tiny"
          disabled={listBusy}
          onClick={() => void refreshAll()}
        >
          {listBusy ? '刷新中…' : '刷新'}
        </button>
        <button
          className="btn btn-primary btn-tiny"
          onClick={() => openNewTask(defaultFolder())}
        >
          ＋ 新建任务
        </button>
      </div>

      {folderError && <div className="alert alert-bad">{folderError}</div>}
      {listError && <div className="alert alert-bad">{listError}</div>}

      <div
        className="ide-body"
        ref={ideBodyRef}
        style={
          treeWidth != null
            ? ({ '--tree-w': `${Math.round(treeWidth)}px` } as CSSProperties)
            : undefined
        }
      >
        <aside className="task-side" aria-label="任务导航">
          <div className="task-side-head">
            <input
              className="task-search"
              value={sideQuery}
              onChange={(e) => setSideQuery(e.target.value)}
              placeholder="搜索任务 / 文件夹"
              aria-label="搜索任务或文件夹"
            />
          </div>
          {folders === null && <div className="side-empty">正在加载文件夹…</div>}
          {folders !== null && folders.length === 0 && (
            <div className="side-empty">还没有文件夹，点「＋ 新建子文件夹」建一层。</div>
          )}
          <div className="task-side-scroll">
            <ul className="task-tree">
              {filteredTree.map((node) => (
                <TreeFolder
                  key={node.path}
                  node={node}
                  expanded={expanded}
                  activeFolder={activeFolder}
                  selectedTaskId={selectedId}
                  onToggle={toggleFolder}
                  onSelectFolder={setActiveFolder}
                  onSelectTask={(tid) => askNav({ kind: 'task', id: tid })}
                  onMenu={openMenu}
                />
              ))}
              {filteredRootTasks.length > 0 && (
                <li className="tree-node">
                  <div className="tree-folder-row tree-root-row">
                    <span className="tree-caret" aria-hidden="true">
                      ·
                    </span>
                    <span className="tree-name">
                      <span className="mono">未归类</span>
                      <span className="tree-count mono">{filteredRootTasks.length}</span>
                    </span>
                  </div>
                  <ul className="tree-children">
                    {filteredRootTasks.map((t) => (
                      <li key={t.task_id}>
                        <button
                          className={selectedId === t.task_id ? 'tree-task active' : 'tree-task'}
                          onClick={() => askNav({ kind: 'task', id: t.task_id })}
                        >
                          <span className={kindDotClass(t.kind)} aria-hidden="true" />
                          <span className="tree-task-name">{t.name}</span>
                          <span className="tree-task-meta mono">
                            {kindTag(t.kind)} · v{t.revision}
                          </span>
                        </button>
                      </li>
                    ))}
                  </ul>
                </li>
              )}
            </ul>
            <div className="meta tree-hint">
              右键文件夹可新建任务或子文件夹；也可以点文件夹行的 ⋯。
            </div>
            <button
              className="linkbtn task-side-more"
              onClick={() => openNewFolder(activeFolder)}
            >
              ＋ 新建子文件夹
            </button>
          </div>
        </aside>

        <Splitter
          axis="x"
          value={treeWidth ?? TREE_DEFAULT_WIDTH}
          min={TREE_MIN_WIDTH}
          max={TREE_MAX_WIDTH}
          sign={1}
          onChange={handleTreeResize}
          onReset={resetTreeWidth}
          label="调整任务导航宽度"
        />

        <section className="task-main" aria-live="polite">
          {detailLoading && <div className="loading">正在加载任务…</div>}
          {detailError && (
            <div className="alert alert-bad">
              <strong>任务加载失败</strong>
              {detailError}
            </div>
          )}

          {!detailLoading && !detail && !detailError && (
            <div className="ide-overview">
              <div className="ide-overview-head">
                <div>
                  <div className="ide-kicker mono">项目 · 概览</div>
                  <h2 className="ide-title">{projectName || '当前项目'}</h2>
                  {projectDescription && <p className="ide-desc">{projectDescription}</p>}
                </div>
              </div>
              <div className="ide-stats">
                <div className="ide-stat">
                  <b>{stats.folders}</b>
                  <span>文件夹</span>
                </div>
                <div className="ide-stat">
                  <b>{stats.tasks}</b>
                  <span>任务</span>
                </div>
                <div className="ide-stat">
                  <b>{stats.sql}</b>
                  <span>SQL 查询</span>
                </div>
                <div className="ide-stat">
                  <b>{stats.write}</b>
                  <span>写入任务</span>
                </div>
                <div className="ide-stat">
                  <b>{stats.pyspark}</b>
                  <span>PySpark</span>
                </div>
                <div className="ide-stat">
                  <b>{stats.workflow}</b>
                  <span>工作流</span>
                </div>
                <div className="ide-stat">
                  <b>{stats.sync}</b>
                  <span>数据同步</span>
                </div>
              </div>
              <div className="ide-overview-cols">
                <section className="ide-card">
                  <div className="ide-card-title">最近任务</div>
                  {recentTasks.length === 0 ? (
                    <p className="meta">
                      还没有任务。右键 ods / dwd / dwm / ads 文件夹，或点右上「＋ 新建任务」。
                    </p>
                  ) : (
                    <ul className="ide-recent">
                      {recentTasks.map((t) => (
                        <li key={t.task_id}>
                          <button
                            className="linkbtn"
                            title={t.name}
                            onClick={() => askNav({ kind: 'task', id: t.task_id })}
                          >
                            {t.name}
                          </button>
                          <span className="meta mono">
                            {t.folder || '根目录'} · v{t.revision}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
                <section className="ide-card">
                  <div className="ide-card-title">项目资料</div>
                  <p className="meta">
                    数据源、表快照与语义口径在「概览」页维护；任务这里只保存只读 SQL 与版本。
                  </p>
                  <button className="btn btn-tiny" onClick={() => onOpenOverview?.()}>
                    打开项目概览 →
                  </button>
                </section>
              </div>
            </div>
          )}

          {detail && (
            <div className="editor-shell" ref={editorShellRef}>
              <div className="editor-bar">
                <input
                  className="editor-name"
                  value={name}
                  aria-label="任务名称"
                  onChange={(e) => setName(e.target.value)}
                />
                <span
                  className={
                    detail.task.kind === 'pyspark'
                      ? 'badge badge-warn'
                      : detail.task.kind === 'write'
                        ? 'badge badge-write'
                        : 'badge'
                  }
                >
                  {KIND_LABEL[detail.task.kind] ?? detail.task.kind}
                </span>
                <span className="chip mono" title="所属文件夹">
                  {detail.task.folder || '根目录'}
                </span>
                <span className="chip mono" title="当前版本">
                  v{detail.task.revision}
                </span>
                <span className="spacer" />
                <button
                  className="btn btn-ghost btn-tiny"
                  disabled={
                    detail.task.kind === 'pyspark' ||
                    detail.task.kind === 'workflow' ||
                    detail.task.kind === 'sync' ||
                    !sql.trim()
                  }
                  title={
                    detail.task.kind === 'pyspark'
                      ? 'PySpark 代码暂不支持格式化'
                      : detail.task.kind === 'workflow'
                        ? '工作流定义是步骤 JSON，不支持 SQL 格式化'
                        : detail.task.kind === 'sync'
                          ? '同步任务是搬运配置，不支持 SQL 格式化'
                          : '格式化 SQL（Ctrl+Shift+F）'
                  }
                  onClick={() => void formatSql()}
                >
                  格式化
                </button>
                <button
                  className="btn btn-ghost btn-tiny"
                  onClick={() =>
                    setDeleteTask({ taskId: detail.task.task_id, name: detail.task.name })
                  }
                >
                  删除
                </button>
                {detail.task.kind === 'write' ? (
                  <button
                    className="btn btn-tiny"
                    disabled={writeBusy || sqlDirty}
                    title={
                      sqlDirty
                        ? '先保存再预演'
                        : '在事务里真执行一次、回滚，看看影响哪些行'
                    }
                    onClick={() => void previewWrite()}
                  >
                    {writeBusy ? '预演中…' : '预演写入'}
                  </button>
                ) : detail.task.kind === 'workflow' ? (
                  <button
                    className="btn btn-tiny"
                    disabled={wfBusy || wfRunning || sqlDirty}
                    title={
                      sqlDirty
                        ? '先保存工作流再运行'
                        : wfRunning
                          ? '已有实例在运行'
                          : '按步骤依赖顺序执行只读 SQL，并记录一次运行实例'
                    }
                    onClick={() => void triggerWf()}
                  >
                    {wfBusy ? '触发中…' : wfRunning ? '运行中…' : '运行工作流'}
                  </button>
                ) : detail.task.kind === 'sync' ? (
                  <button
                    className="btn btn-tiny"
                    disabled={syncBusy || syncCommitBusy || sqlDirty}
                    title={
                      sqlDirty
                        ? '先保存同步配置再预演'
                        : '读源表算行数与样本，不写目标库；确认后在下方「确认提交」'
                    }
                    onClick={() => void previewSync()}
                  >
                    {syncBusy ? '预演中…' : '预演同步'}
                  </button>
                ) : (
                  <button
                    className="btn btn-tiny"
                    disabled={runBusy || sqlDirty || detail.task.kind !== 'sql'}
                    title={
                      detail.task.kind !== 'sql'
                        ? 'PySpark 执行器尚未接入'
                        : sqlDirty
                          ? '先保存再运行'
                          : '运行已保存的 SQL'
                    }
                    onClick={() => void runTask()}
                  >
                    {runBusy ? '运行中…' : '运行'}
                  </button>
                )}
                {(detail.task.kind === 'sql' ||
                  detail.task.kind === 'workflow') && (
                  <button
                    className="btn btn-tiny"
                    disabled={bfBusy || sqlDirty}
                    title={
                      sqlDirty
                        ? '先保存再补数'
                        : '按业务日期区间逐日执行（每个业务日期自动注入 bizdate，最多 31 天）'
                    }
                    onClick={() => {
                      setBfError(null)
                      if (!bfStart) setBfStart(todayStr())
                      if (!bfEnd) setBfEnd(todayStr())
                      setBfOpen(true)
                    }}
                  >
                    {bfBusy ? '补数中…' : '补数'}
                  </button>
                )}
                <button
                  className="btn btn-primary btn-tiny"
                  disabled={saveBusy || !name.trim()}
                  onClick={() => void saveTask()}
                >
                  {saveBusy ? '保存中…' : '保存'}
                </button>
              </div>

              {(saveMsg || saveError || runError) && (
                <div
                  className={saveError || runError ? 'editor-note editor-note-bad' : 'editor-note'}
                  role="status"
                >
                  {saveError || runError || saveMsg}
                </div>
              )}

              {(detail.task.kind === 'sql' ||
                detail.task.kind === 'workflow' ||
                detail.task.kind === 'sync') && (
                <div className="run-params">
                  <label className="field">
                    <span>业务日期 bizdate（可空 = 今天）</span>
                    <input
                      type="date"
                      className="mono"
                      value={runBizdate}
                      disabled={saveBusy}
                      onChange={(e) => setRunBizdate(e.target.value)}
                    />
                  </label>
                  <label className="field">
                    <span>自定义参数（JSON 对象，可空）</span>
                    <input
                      className="mono"
                      value={runParams}
                      placeholder='例如 {"city": "北京"}'
                      disabled={saveBusy}
                      onChange={(e) => setRunParams(e.target.value)}
                    />
                  </label>
                  <span className="meta">
                    正文里的 {'${bizdate}'} / {'${yyyyMMdd}'} 等内置变量与{' '}
                    {'${name}'} 自定义占位符会在运行时替换；补数按天自动注入
                    bizdate。
                  </span>
                </div>
              )}

              <div
                className={
                  detail.task.kind === 'workflow' ||
                  detail.task.kind === 'sync'
                    ? 'editor-cols editor-cols-form'
                    : 'editor-cols'
                }
              >
                <Suspense
                  fallback={
                    <div className="editor-loading mono">正在加载编辑器…</div>
                  }
                >
                  {detail.task.kind === 'workflow' ? (
                    <WorkflowCanvasEditor
                      value={sql}
                      onChange={(next) => {
                        setSql(next)
                        setSqlDirty(true)
                      }}
                      candidates={tasks ?? []}
                      currentTaskId={detail.task.task_id}
                      projectId={projectId}
                      disabled={saveBusy}
                    />
                  ) : detail.task.kind === 'sync' ? (
                    <SyncEditor
                      value={sql}
                      onChange={(next) => {
                        setSql(next)
                        setSqlDirty(true)
                      }}
                      sources={projectMeta?.sources ?? []}
                      dataWrite={projectMeta?.data_write}
                      disabled={saveBusy}
                    />
                  ) : (
                    <SqlEditor
                      value={sql}
                      onChange={(next) => {
                        setSql(next)
                        setSqlDirty(true)
                      }}
                      tables={detail.task.kind === 'pyspark' ? [] : editorTables}
                      language={
                        detail.task.kind === 'pyspark' ? 'python' : 'sql'
                      }
                      dialect={editorDialect}
                      taskKind={editorTaskKind}
                      ariaLabel={
                        detail.task.kind === 'pyspark' ? 'PySpark 代码' : 'SQL 代码'
                      }
                      onSave={() => void saveTask()}
                      serverIssue={saveIssue}
                      onFormat={
                        detail.task.kind === 'sql' ||
                        detail.task.kind === 'write'
                          ? () => void formatSql()
                          : undefined
                      }
                    />
                  )}
                </Suspense>
              </div>

              <div className="editor-foot">
                <span className="meta">
                  {detail.task.kind === 'pyspark'
                    ? KIND_HINT.pyspark
                    : detail.task.kind === 'write'
                      ? KIND_HINT.write
                      : detail.task.kind === 'workflow'
                        ? KIND_HINT.workflow
                        : detail.task.kind === 'sync'
                          ? KIND_HINT.sync
                          : `只读 ${KIND_HINT.sql}`}
                </span>
                <span className="spacer" />
                {sqlDirty ? (
                  <span className="editor-dirty mono">● 未保存</span>
                ) : (
                  <span className="meta mono">{lineCount} 行 · 已保存</span>
                )}
                <span className="meta mono">
                  {detail.task.kind === 'workflow'
                    ? '保存后可在底部「运行实例 / 调度」里触发与排期'
                    : detail.task.kind === 'sync'
                      ? '保存后点「预演同步」看行数与样本，再在底部确认提交'
                      : detail.task.kind === 'pyspark'
                        ? 'Ctrl+Enter 保存 · Tab 缩进 · 仅保存与版本管理（执行器未接入）'
                        : `Ctrl+Enter 保存 · Tab 缩进 · Ctrl+Space 补全 · Ctrl+Shift+F 格式化（${editorAdapter} 方言）`}
                </span>
              </div>

              {bottom && (
                <Splitter
                  axis="y"
                  value={bottomHeight}
                  min={BOTTOM_MIN_HEIGHT}
                  max={Math.max(
                    BOTTOM_MIN_HEIGHT,
                    (editorShellRef.current?.clientHeight ?? 720) - EDITOR_MIN_HEIGHT,
                  )}
                  sign={-1}
                  onChange={handleBottomResize}
                  onReset={resetBottomHeight}
                  label="调整结果面板高度"
                />
              )}

              <div
                className="bottom-panel"
                style={bottom ? { height: Math.round(bottomHeight) } : undefined}
              >
                <div className="bottom-tabs" role="tablist" aria-label="运行与版本">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={bottom === 'run'}
                    className={bottom === 'run' ? 'bottom-tab active' : 'bottom-tab'}
                    onClick={() => setBottom(bottom === 'run' ? null : 'run')}
                  >
                    {detail.task.kind === 'workflow'
                      ? '运行实例'
                      : detail.task.kind === 'sync'
                        ? '同步记录'
                        : '运行记录'}
                    {(runResult ||
                      writeResult ||
                      syncResult ||
                      syncCommitResult ||
                      (detail.task.kind === 'workflow' && (wfRuns?.length ?? 0) > 0)) && (
                      <span className="bottom-dot" aria-hidden="true" />
                    )}
                  </button>
                  {(detail.task.kind === 'sql' ||
                    detail.task.kind === 'workflow') && (
                    <button
                      type="button"
                      role="tab"
                      aria-selected={bottom === 'backfill'}
                      className={
                        bottom === 'backfill' ? 'bottom-tab active' : 'bottom-tab'
                      }
                      onClick={() => {
                        const next = bottom === 'backfill' ? null : 'backfill'
                        setBottom(next)
                        if (next === 'backfill' && detail) {
                          void loadBackfills(detail.task.task_id)
                        }
                      }}
                    >
                      补数
                      {backfillHistory && backfillHistory.length > 0 && (
                        <span className="bottom-count mono">
                          {backfillHistory.length}
                        </span>
                      )}
                    </button>
                  )}
                  {detail.task.kind === 'workflow' && (
                    <button
                      type="button"
                      role="tab"
                      aria-selected={bottom === 'schedule'}
                      className={
                        bottom === 'schedule' ? 'bottom-tab active' : 'bottom-tab'
                      }
                      onClick={() =>
                        setBottom(bottom === 'schedule' ? null : 'schedule')
                      }
                    >
                      调度
                      {schedule?.enabled && (
                        <span className="bottom-dot" aria-hidden="true" />
                      )}
                    </button>
                  )}
                  <button
                    type="button"
                    role="tab"
                    aria-selected={bottom === 'history'}
                    className={bottom === 'history' ? 'bottom-tab active' : 'bottom-tab'}
                    onClick={() => setBottom(bottom === 'history' ? null : 'history')}
                  >
                    版本历史 <span className="bottom-count mono">{detail.revisions.length}</span>
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={bottom === 'info'}
                    className={bottom === 'info' ? 'bottom-tab active' : 'bottom-tab'}
                    onClick={() => setBottom(bottom === 'info' ? null : 'info')}
                  >
                    任务信息
                  </button>
                  {(detail.task.kind === 'write' || detail.task.kind === 'sync') && (
                    <button
                      type="button"
                      role="tab"
                      aria-selected={bottom === 'audit'}
                      className={bottom === 'audit' ? 'bottom-tab active' : 'bottom-tab'}
                      onClick={() => setBottom(bottom === 'audit' ? null : 'audit')}
                    >
                      {detail.task.kind === 'sync' ? '同步审计' : '写入审计'}
                      {detail.task.kind === 'sync'
                        ? syncEvents &&
                          syncEvents.length > 0 && (
                            <span className="bottom-count mono">{syncEvents.length}</span>
                          )
                        : audit &&
                          audit.length > 0 && (
                            <span className="bottom-count mono">{audit.length}</span>
                          )}
                    </button>
                  )}
                  <span className="spacer" />
                  <span className="meta mono">
                    {bottom ? '点当前标签收起' : '点标签展开'}
                  </span>
                </div>

                {bottom && (
                  <div className="bottom-body">
                    {bottom === 'run' && (
                      <>
                        {detail.task.kind === 'workflow' ? (
                          <>
                            {wfError && (
                              <div className="alert alert-bad">{wfError}</div>
                            )}
                            {(!wfRuns || wfRuns.length === 0) && !wfRunning && (
                              <p className="meta bottom-empty">
                                还没有运行实例。保存后点「运行工作流」：会按依赖顺序执行只读
                                SQL，失败即停；也可以在「调度」里配置 cron 自动触发。
                              </p>
                            )}
                            {wfRunning && (
                              <p className="meta">
                                正在运行（按依赖顺序串行执行，失败即停）…
                              </p>
                            )}
                            {wfRuns && wfRuns.length > 0 && (
                              <ul className="wf-run-list">
                                {wfRuns.map((run) => (
                                  <li key={run.run_id} className="wf-run">
                                    <button
                                      type="button"
                                      className="wf-run-row"
                                      aria-expanded={wfOpenRun === run.run_id}
                                      onClick={() => void toggleRun(run.run_id)}
                                    >
                                      <span className={runStatusBadge(run.status)}>
                                        {runStatusLabel(run.status)}
                                      </span>
                                      <span className="wf-run-trigger mono">
                                        {triggerLabel(run.trigger)}
                                      </span>
                                      {run.params &&
                                        Object.keys(run.params).length > 0 && (
                                          <span
                                            className="meta mono"
                                            title={JSON.stringify(run.params)}
                                          >
                                            参数{' '}
                                            {JSON.stringify(run.params).slice(
                                              0,
                                              60,
                                            )}
                                          </span>
                                        )}
                                      <span className="mono">
                                        {fmtWhen(run.started_at)}
                                      </span>
                                      <span className="mono">{runDuration(run)}</span>
                                      <span className="meta mono">
                                        {run.succeeded_steps}/{run.total_steps} 步成功
                                        {run.failed_steps > 0
                                          ? ` · ${run.failed_steps} 失败`
                                          : ''}
                                      </span>
                                      <span className="spacer" />
                                      <span className="meta mono">{run.run_id}</span>
                                      <span className="linkbtn mono">
                                        {wfOpenRun === run.run_id ? '收起' : '步骤'}
                                      </span>
                                    </button>
                                    {run.error && (
                                      <div className="meta wf-run-error">{run.error}</div>
                                    )}
                                    {wfOpenRun === run.run_id && (
                                      <div className="wf-run-steps">
                                        {(run.steps ?? []).map((step) => (
                                          <div
                                            className="wf-run-step"
                                            key={step.step_key}
                                          >
                                            <span className="mono wf-run-step-key">
                                              {step.step_key}
                                            </span>
                                            <span className={runStatusBadge(step.status)}>
                                              {runStatusLabel(step.status)}
                                            </span>
                                            <span className="wf-run-step-name">
                                              {step.task_name || step.task_id}
                                            </span>
                                            <span className="meta mono">
                                              {step.rows > 0 ? `${step.rows} 行` : '—'}
                                            </span>
                                          </div>
                                        ))}
                                        {(run.steps ?? []).length === 0 && (
                                          <p className="meta">正在读取步骤明细…</p>
                                        )}
                                        <div className="wf-run-actions">
                                          <button
                                            type="button"
                                            className="linkbtn"
                                            disabled={wfBusy || wfRunning}
                                            onClick={() => void rerunWf(run.run_id)}
                                          >
                                            重跑这次实例
                                          </button>
                                        </div>
                                      </div>
                                    )}
                                  </li>
                                ))}
                              </ul>
                            )}
                          </>
                        ) : detail.task.kind === 'write' ? (
                          <>
                            {!writeResult && !writeBusy && (
                              <p className="meta bottom-empty">
                                还没有预演记录。保存后点「预演写入」：服务端会在事务里真执行一次、统计影响行数，然后回滚；确认后才真正写入测试库。
                              </p>
                            )}
                            {writeBusy && (
                              <p className="meta">正在预演（事务内执行后回滚）…</p>
                            )}
                            {writeResult && writeResult.status === 'preview' && (
                              <>
                                <div className="bottom-run-head">
                                  <span className="badge badge-write">预演通过</span>
                                  <span className="meta mono">
                                    {(writeResult.kind ?? '').toUpperCase()}{' '}
                                    {writeResult.table} · 将影响 {writeResult.rows ?? 0} 行
                                    · 上限 {writeResult.max_affected ?? '—'}
                                  </span>
                                  <span className="spacer" />
                                  <button
                                    className="btn btn-cancel btn-tiny"
                                    disabled={commitBusy}
                                    onClick={() => void commitWrite()}
                                  >
                                    {commitBusy ? '提交中…' : '确认提交'}
                                  </button>
                                </div>
                                <p className="meta bottom-history-hint">
                                  预演已回滚，数据未改。确认提交才会真正写入测试库；凭据 5
                                  分钟内有效，期间任务被修改并保存后需重新预演。
                                </p>
                                <div className="write-diff">
                                  <div className="write-diff-col">
                                    <div className="write-diff-title mono">
                                      执行前样本（最多 20 行）
                                    </div>
                                    <WriteSampleTable rows={writeResult.before ?? []} />
                                  </div>
                                  <div className="write-diff-col">
                                    <div className="write-diff-title mono">
                                      执行后样本（事务内，已回滚）
                                    </div>
                                    <WriteSampleTable rows={writeResult.after ?? []} />
                                  </div>
                                </div>
                              </>
                            )}
                            {writeResult && writeResult.status !== 'preview' && (
                              <div className="alert alert-bad">
                                <strong>
                                  {writeResult.status === 'blocked'
                                    ? '被守门拒绝'
                                    : '执行失败'}
                                </strong>
                                {writeResult.reason}
                                {writeResult.rule && (
                                  <span className="meta mono">规则：{writeResult.rule}</span>
                                )}
                              </div>
                            )}
                          </>
                        ) : detail.task.kind === 'sync' ? (
                          <>
                            {!syncResult &&
                              !syncBusy &&
                              !syncCommitResult && (
                                <p className="meta bottom-empty">
                                  还没有预演记录。保存后点「预演同步」：服务端只读源表、
                                  统计行数与样本，不写目标库；确认后才执行搬运。
                                </p>
                              )}
                            {syncBusy && (
                              <p className="meta">正在预演（只读源表，不写目标库）…</p>
                            )}
                            {syncCommitResult &&
                              syncCommitResult.status === 'committed' && (
                                <div className="alert alert-info">
                                  <div className="bottom-run-head">
                                    <span className="badge badge-ok">提交成功</span>
                                    <span className="meta mono">
                                      写入 {syncCommitResult.rows ?? 0} 行 · 读取{' '}
                                      {syncCommitResult.read_rows ??
                                        syncCommitResult.rows ??
                                        0}{' '}
                                      行 · 跳过脏数据{' '}
                                      {syncCommitResult.dirty_rows ?? 0} 行 · 目标表{' '}
                                      {syncCommitResult.target_rows ?? 0} 行 ·{' '}
                                      {syncCommitResult.elapsed_ms ?? 0} ms
                                      {syncCommitResult.created_table
                                        ? ' · 自动建表'
                                        : ''}
                                    </span>
                                  </div>
                                  {syncCommitResult.dirty &&
                                  syncCommitResult.dirty.length > 0 ? (
                                    <div className="write-diff-scroll">
                                      <table className="write-audit-table">
                                        <thead>
                                          <tr>
                                            <th>脏数据行</th>
                                            <th>失败原因</th>
                                          </tr>
                                        </thead>
                                        <tbody>
                                          {syncCommitResult.dirty.map(
                                            (item, idx) => (
                                              <tr key={idx}>
                                                <td
                                                  className="mono"
                                                  title={JSON.stringify(item.row)}
                                                >
                                                  {JSON.stringify(item.row).slice(
                                                    0,
                                                    160,
                                                  )}
                                                </td>
                                                <td className="mono">{item.error}</td>
                                              </tr>
                                            ),
                                          )}
                                        </tbody>
                                      </table>
                                    </div>
                                  ) : (
                                    <p className="meta">
                                      本次没有跳过任何脏数据行。
                                    </p>
                                  )}
                                </div>
                              )}
                            {syncResult && syncResult.status === 'preview' && (
                              <>
                                <div className="bottom-run-head">
                                  <span className="badge badge-write">预演通过</span>
                                  <span className="meta mono">
                                    {syncResult.source_table} → {syncResult.target_table}{' '}
                                    · 将同步 {syncResult.rows ?? 0} 行
                                    {syncResult.read_rows !== undefined
                                      ? `（读取 ${syncResult.read_rows} 行）`
                                      : ''}{' '}
                                    ·{' '}
                                    {syncResult.mode === 'incremental'
                                      ? '增量'
                                      : '全量'}
                                    {syncResult.mode === 'incremental' &&
                                    syncResult.watermark_after
                                      ? `（水位 ${syncResult.watermark_before || '空'} → ${syncResult.watermark_after}）`
                                      : ''}
                                    {syncResult.elapsed_ms !== undefined
                                      ? ` · ${syncResult.elapsed_ms} ms`
                                      : ''}
                                  </span>
                                  <span className="spacer" />
                                  <button
                                    className="btn btn-cancel btn-tiny"
                                    disabled={syncCommitBusy}
                                    onClick={() => void commitSync()}
                                  >
                                    {syncCommitBusy ? '提交中…' : '确认提交'}
                                  </button>
                                </div>
                                <p className="meta bottom-history-hint">
                                  {syncResult.target_exists
                                    ? `目标表已有 ${syncResult.target_rows ?? 0} 行；全量模式会先清空再写入。`
                                    : '目标表尚不存在，提交时按源表列自动建表。'}{' '}
                                  {(syncResult.dirty_limit ?? 0) > 0
                                    ? `已配置脏数据容错：最多跳过 ${syncResult.dirty_limit} 行，超出上限整体回滚。`
                                    : '脏数据上限为 0：任一行写入失败都会整体回滚。'}{' '}
                                  凭据 5 分钟内有效，期间任务被修改并保存后需重新预演。
                                </p>
                                {syncResult.mapping &&
                                  syncResult.mapping.length > 0 && (
                                    <p className="meta mono bottom-history-hint">
                                      字段映射：
                                      {syncResult.mapping
                                        .map((m) =>
                                          m.const !== undefined
                                            ? `${m.target}=常量(${String(m.const)})`
                                            : m.source && m.source !== m.target
                                              ? `${m.source}→${m.target}`
                                              : m.target,
                                        )
                                        .join(' · ')}
                                    </p>
                                  )}
                                <div className="write-diff">
                                  <div className="write-diff-col">
                                    <div className="write-diff-title mono">
                                      源表样本（最多 20 行）
                                    </div>
                                    <WriteSampleTable rows={syncResult.sample ?? []} />
                                  </div>
                                  <div className="write-diff-col">
                                    <div className="write-diff-title mono">
                                      目标库当前状态
                                    </div>
                                    <p className="meta">
                                      {syncResult.source_id} ·{' '}
                                      {syncResult.target_exists
                                        ? `已有 ${syncResult.target_rows ?? 0} 行`
                                        : '目标表不存在'}
                                      {syncState?.watermark
                                        ? ` · 上次水位 ${syncState.watermark}`
                                        : ''}
                                    </p>
                                  </div>
                                </div>
                              </>
                            )}
                            {syncResult && syncResult.status !== 'preview' && (
                              <div className="alert alert-bad">
                                <strong>执行失败</strong>
                                {syncResult.reason}
                                {syncResult.rule && (
                                  <span className="meta mono">规则：{syncResult.rule}</span>
                                )}
                              </div>
                            )}
                          </>
                        ) : (
                          <>
                            {!runResult && !runBusy && (
                              <p className="meta bottom-empty">
                                还没有运行记录。保存后点「运行」，结果与耗时显示在这里。
                              </p>
                            )}
                            {runBusy && <p className="meta">正在运行已保存的 SQL…</p>}
                            {runResult && (
                              <>
                                <div className="bottom-run-head">
                                  <span
                                    className={
                                      runResult.ok ? 'badge badge-ok' : 'badge badge-warn'
                                    }
                                  >
                                    {runResult.ok ? '成功' : runResult.status}
                                  </span>
                                  <span className="meta mono">
                                    {runResult.result
                                      ? `${runResult.result.row_count ?? 0} 行 · ${runResult.result.elapsed_ms ?? 0} ms`
                                      : '未返回结果集'}
                                  </span>
                                  <span className="spacer" />
                                  <span className="meta mono">{runResult.sql}</span>
                                </div>
                                {runResult.result ? (
                                  <ResultTable result={toResultPayload(runResult.result)} />
                                ) : (
                                  <div className="alert alert-warn">
                                    <strong>{runResult.status}</strong>
                                    {runResult.message}
                                  </div>
                                )}
                              </>
                            )}
                          </>
                        )}
                      </>
                    )}

                    {bottom === 'history' && (
                      <div className="bottom-history">
                        <div className="meta bottom-history-hint">
                          历史只增不改；回滚 = 用旧内容生成新版本
                        </div>
                        <ul className="rev-list">
                          {detail.revisions
                            .slice()
                            .sort((a, b) => b.revision - a.revision)
                            .map((rev) => (
                              <li key={rev.revision} className="rev-item">
                                <div className="rev-head">
                                  <span className="badge mono">v{rev.revision}</span>
                                  {rev.author === 'ai' && (
                                    <span className="badge badge-ai">AI 修改</span>
                                  )}
                                  <span className="meta">{authorLabel(rev.author)}</span>
                                  <span className="meta mono">{rev.created_at}</span>
                                  <span className="spacer" />
                                  <button
                                    className="linkbtn"
                                    onClick={() => {
                                      setSql(rev.sql)
                                      setSqlDirty(true)
                                      setSaveMsg(`已载入 v${rev.revision}，保存后成为新版本`)
                                    }}
                                  >
                                    载入编辑器
                                  </button>
                                  <button
                                    className="linkbtn"
                                    onClick={() => {
                                      void (async () => {
                                        setSaveBusy(true)
                                        const r = await api.restoreTaskRevision(
                                          projectId,
                                          detail.task.task_id,
                                          rev.revision,
                                        )
                                        setSaveBusy(false)
                                        if (!r.ok) {
                                          setSaveError(errText(r))
                                          return
                                        }
                                        setSaveMsg(
                                          `已回滚到 v${rev.revision}（新版本 v${r.data.revision}）`,
                                        )
                                        await reloadDetail()
                                        await loadList()
                                      })()
                                    }}
                                  >
                                    回滚
                                  </button>
                                </div>
                                {rev.note && <div className="rev-note">{rev.note}</div>}
                              </li>
                            ))}
                        </ul>
                      </div>
                    )}

                    {bottom === 'info' && (
                      <div className="field-grid info-grid">
                        <label className="field">
                          <span>所在文件夹（移动不生成版本）</span>
                          <select
                            value={detail.task.folder}
                            disabled={moveBusy}
                            onChange={(e) => void moveTask(e.target.value)}
                          >
                            {taskFolderOptions.map((f) => (
                              <option key={f || '__root__'} value={f}>
                                {f || '根目录'}
                              </option>
                            ))}
                          </select>
                        </label>
                        <label className="field">
                          <span>任务类型</span>
                          <select
                            value={detail.task.kind}
                            onChange={(e) => {
                              const kind = e.target.value as
                                | 'sql'
                                | 'pyspark'
                                | 'write'
                                | 'workflow'
                                | 'sync'
                              if (kind === detail.task.kind) return
                              void (async () => {
                                setSaveBusy(true)
                                setSaveError(null)
                                const r = await api.updateTask(projectId, detail.task.task_id, {
                                  kind,
                                  note: `任务类型改为 ${KIND_LABEL[kind] ?? kind}`,
                                })
                                setSaveBusy(false)
                                if (!r.ok) {
                                  setSaveError(errText(r))
                                  return
                                }
                                await reloadDetail()
                                await loadList()
                              })()
                            }}
                          >
                            <option value="sql">SQL 查询</option>
                            <option value="pyspark">PySpark</option>
                            <option value="write">写入（受控写）</option>
                            <option value="workflow">工作流（调度编排）</option>
                            <option value="sync">数据同步（表级全量/增量）</option>
                          </select>
                        </label>
                        <label className="field">
                          <span>查询数据源（补全 / lint / 运行使用）</span>
                          <select
                            value={detail.task.source_id || ''}
                            disabled={saveBusy || isDefaultProject}
                            title={
                              isDefaultProject
                                ? '默认项目的数据源由环境变量定义'
                                : 'SQL / 写入任务运行与编辑器补全使用的数据源'
                            }
                            onChange={(e) => void updateTaskSource(e.target.value)}
                          >
                            <option value="">默认数据源</option>
                            {(projectMeta?.sources ?? []).map((s) => (
                              <option key={s.source_id} value={s.source_id}>
                                {s.label || s.source_id} · {s.adapter}
                              </option>
                            ))}
                          </select>
                        </label>
                        <label className="field span2">
                          <span>说明</span>
                          <input
                            value={description}
                            onChange={(e) => setDescription(e.target.value)}
                            placeholder="可选：这个任务做什么"
                          />
                        </label>
                        <label className="field span2">
                          <span>保存备注（可选）</span>
                          <input
                            value={note}
                            onChange={(e) => setNote(e.target.value)}
                            placeholder="例如：口径改成含退款"
                          />
                        </label>
                      </div>
                    )}

                    {bottom === 'audit' && detail.task.kind !== 'sync' && (
                      <div className="bottom-audit">
                        <div className="meta bottom-history-hint">
                          预演 / 提交 / 被拦都会留审计；写入只作用于项目绑定的 SQLite
                          测试库或 MySQL 实验库。
                          <button
                            className="linkbtn"
                            disabled={auditBusy}
                            onClick={() => void loadAudit()}
                          >
                            {auditBusy ? '刷新中…' : '刷新'}
                          </button>
                        </div>
                        {auditError && <div className="alert alert-bad">{auditError}</div>}
                        {auditBusy && !audit && <p className="meta">正在载入审计…</p>}
                        {audit && audit.length === 0 && (
                          <p className="meta bottom-empty">还没有写入记录。</p>
                        )}
                        {audit && audit.length > 0 && (
                          <div className="write-diff-scroll">
                            <table className="write-audit-table">
                              <thead>
                                <tr>
                                  <th>时间</th>
                                  <th>状态</th>
                                  <th>操作</th>
                                  <th>表</th>
                                  <th>行数</th>
                                  <th>任务</th>
                                  <th>SQL / 原因</th>
                                </tr>
                              </thead>
                              <tbody>
                                {audit.map((entry) => (
                                  <tr key={entry.audit_id}>
                                    <td className="mono">{entry.created_at}</td>
                                    <td>
                                      <span className={auditBadge(entry.status)}>
                                        {auditLabel(entry.status)}
                                      </span>
                                    </td>
                                    <td className="mono">{entry.kind}</td>
                                    <td className="mono">{entry.table_name}</td>
                                    <td className="mono">{entry.rows}</td>
                                    <td>
                                      {entry.task_name}{' '}
                                      <span className="meta mono">v{entry.revision}</span>
                                    </td>
                                    <td
                                      className="mono write-audit-sql"
                                      title={entry.error || entry.sql}
                                    >
                                      {entry.error || entry.sql}
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        )}
                      </div>
                    )}

                    {bottom === 'audit' && detail.task.kind === 'sync' && (
                      <div className="bottom-audit">
                        <div className="meta bottom-history-hint">
                          预演 / 提交 / 失败都会留审计；同步只把源表数据写入项目绑定的
                          写目标（SQLite 测试库或 MySQL 实验库）。
                          <button
                            className="linkbtn"
                            disabled={syncInfoBusy}
                            onClick={() => void loadSyncInfo(detail.task.task_id)}
                          >
                            {syncInfoBusy ? '刷新中…' : '刷新'}
                          </button>
                        </div>
                        {syncInfoError && (
                          <div className="alert alert-bad">{syncInfoError}</div>
                        )}
                        {syncInfoBusy && !syncEvents && (
                          <p className="meta">正在载入同步记录…</p>
                        )}
                        {syncEvents && syncEvents.length === 0 && (
                          <p className="meta bottom-empty">还没有同步记录。</p>
                        )}
                        {syncEvents && syncEvents.length > 0 && (
                          <div className="write-diff-scroll">
                            <table className="write-audit-table">
                              <thead>
                                <tr>
                                  <th>时间</th>
                                  <th>状态</th>
                                  <th>模式</th>
                                  <th>源表</th>
                                  <th>目标表</th>
                                  <th>行数</th>
                                  <th>读取</th>
                                  <th>脏数据</th>
                                  <th>耗时</th>
                                  <th>水位</th>
                                  <th>任务 / 原因</th>
                                </tr>
                              </thead>
                              <tbody>
                                {syncEvents.map((entry) => (
                                  <tr key={entry.event_id}>
                                    <td className="mono">{entry.created_at}</td>
                                    <td>
                                      <span className={auditBadge(entry.status)}>
                                        {auditLabel(entry.status)}
                                      </span>
                                    </td>
                                    <td className="mono">
                                      {entry.mode === 'incremental' ? '增量' : '全量'}
                                    </td>
                                    <td className="mono">{entry.source_table}</td>
                                    <td className="mono">{entry.target_table}</td>
                                    <td className="mono">{entry.rows}</td>
                                    <td className="mono">
                                      {entry.read_rows ?? '—'}
                                    </td>
                                    <td className="mono">
                                      {entry.dirty_rows ?? 0}
                                    </td>
                                    <td className="mono">
                                      {entry.elapsed_ms
                                        ? `${entry.elapsed_ms} ms`
                                        : '—'}
                                    </td>
                                    <td className="mono">
                                      {entry.watermark_before || '—'} →{' '}
                                      {entry.watermark_after || '—'}
                                    </td>
                                    <td
                                      className="mono write-audit-sql"
                                      title={entry.error || entry.task_name}
                                    >
                                      {entry.error || entry.task_name}{' '}
                                      <span className="meta mono">v{entry.revision}</span>
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        )}
                        {syncDirty.length > 0 && (
                          <>
                            <div className="meta bottom-history-hint">
                              脏数据记录（提交时被跳过、未写入目标表的行）：
                            </div>
                            <div className="write-diff-scroll">
                              <table className="write-audit-table">
                                <thead>
                                  <tr>
                                    <th>时间</th>
                                    <th>目标表</th>
                                    <th>行数据</th>
                                    <th>失败原因</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {syncDirty.map((entry) => (
                                    <tr key={entry.dirty_id}>
                                      <td className="mono">{entry.created_at}</td>
                                      <td className="mono">{entry.target_table}</td>
                                      <td
                                        className="mono write-audit-sql"
                                        title={entry.row_json}
                                      >
                                        {entry.row_json.slice(0, 160)}
                                      </td>
                                      <td className="mono">{entry.error}</td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          </>
                        )}
                      </div>
                    )}

                    {bottom === 'backfill' && (
                      <div className="bottom-audit">
                        <div className="meta bottom-history-hint">
                          补数 = 按业务日期区间逐日执行（最多 31 天），每个业务日期自动注入
                          bizdate；逐日记录结果，单日失败不影响其他日期。
                          <button
                            className="linkbtn"
                            disabled={backfillHistBusy}
                            onClick={() =>
                              detail && void loadBackfills(detail.task.task_id)
                            }
                          >
                            {backfillHistBusy ? '刷新中…' : '刷新'}
                          </button>
                        </div>
                        {backfillHistError && (
                          <div className="alert alert-bad">{backfillHistError}</div>
                        )}
                        {backfillHistBusy && backfillHistory === null && (
                          <p className="meta">正在载入补数记录…</p>
                        )}
                        {backfillHistory && backfillHistory.length === 0 && (
                          <p className="meta bottom-empty">
                            还没有补数记录。点上方「补数」选择日期区间开始。
                          </p>
                        )}
                        {backfillHistory &&
                          backfillHistory.map((record) => (
                            <BackfillRecordView
                              key={record.backfill_id}
                              record={record}
                            />
                          ))}
                      </div>
                    )}

                    {bottom === 'schedule' && (
                      <div className="wf-schedule">
                        <div className="meta bottom-history-hint">
                          5 段 cron（分 时 日 月 周，本地时区）到点自动触发；同一工作流同一时间
                          只会跑一个实例，失败即停。关闭调度不影响手动运行。
                        </div>
                        <div className="wf-schedule-form">
                          <label className="field">
                            <span>cron 表达式</span>
                            <input
                              className="mono"
                              value={schedCron}
                              placeholder="0 2 * * *（每天 02:00）"
                              onChange={(e) => setSchedCron(e.target.value)}
                            />
                          </label>
                          <label className="wf-check">
                            <input
                              type="checkbox"
                              checked={schedEnabled}
                              onChange={(e) => setSchedEnabled(e.target.checked)}
                            />
                            <span>启用自动调度</span>
                          </label>
                          <button
                            type="button"
                            className="btn btn-tiny"
                            disabled={schedBusy || !schedCron.trim()}
                            onClick={() => void saveSchedule()}
                          >
                            {schedBusy ? '保存中…' : '保存调度'}
                          </button>
                        </div>
                        {schedMsg && <div className="meta wf-schedule-msg">{schedMsg}</div>}
                        {schedError && <div className="alert alert-bad">{schedError}</div>}
                        {schedule && (
                          <div className="meta mono wf-schedule-meta">
                            状态：{schedule.enabled ? '已启用' : '已关闭'} · 下次触发：
                            {fmtWhen(schedule.next_run_at)} · 上次触发：
                            {fmtWhen(schedule.last_run_at)}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          )}
        </section>
      </div>

      {menu && (
        <ContextMenu
          x={menu.x}
          y={menu.y}
          title={menu.folder}
          items={menuItems}
          onClose={() => setMenu(null)}
        />
      )}

      {/* -------------------------------------------------- 补数（按日期区间逐日执行） */}
      {bfOpen && detail && (
        <Dialog
          title={`${projectName ? projectName + ' · ' : ''}补数：${detail.task.name}`}
          onClose={() => setBfOpen(false)}
        >
          <div className="backfill-body">
            <div className="meta">
              按业务日期区间逐日执行（最多 31 天），每个业务日期自动注入 bizdate 与
              yyyyMMdd 等派生变量；自定义参数取上方「自定义参数」输入框。
            </div>
            <div className="backfill-form">
              <label className="field">
                <span>起始业务日期</span>
                <input
                  type="date"
                  className="mono"
                  value={bfStart}
                  disabled={bfBusy}
                  onChange={(e) => setBfStart(e.target.value)}
                />
              </label>
              <label className="field">
                <span>结束业务日期（含）</span>
                <input
                  type="date"
                  className="mono"
                  value={bfEnd}
                  disabled={bfBusy}
                  onChange={(e) => setBfEnd(e.target.value)}
                />
              </label>
              <button
                type="button"
                className="btn btn-primary btn-tiny"
                disabled={bfBusy}
                onClick={() => void runBackfill()}
              >
                {bfBusy ? '补数执行中…' : '开始补数'}
              </button>
            </div>
            {bfError && <div className="alert alert-bad">{bfError}</div>}
            {bfBusy && (
              <p className="meta">
                正在逐日执行（每个业务日期一条记录，请稍候）…
              </p>
            )}
            {bfResult && <BackfillRecordView record={bfResult} />}
          </div>
        </Dialog>
      )}

      {/* -------------------------------------------------- 新建任务 */}
      {newTask && (
        <Dialog
          title={`${projectName ? projectName + ' · ' : ''}在「${newTask.folder || '根目录'}」新建任务`}
          onClose={() => setNewTask(null)}
        >
          <div className="field-grid">
            <label className="field">
              <span>任务名称</span>
              <input
                value={ntName}
                placeholder="例如：各渠道实收金额"
                onChange={(e) => setNtName(e.target.value)}
              />
            </label>
            <label className="field">
              <span>任务类型</span>
              <select
                value={ntKind}
                onChange={(e) =>
                  setNtKind(
                    e.target.value as 'sql' | 'pyspark' | 'write' | 'workflow' | 'sync',
                  )
                }
              >
                <option value="sql">SQL 查询（可运行）</option>
                <option value="pyspark">PySpark（可保存，执行器未接入）</option>
                <option value="write">写入（受控写，先预演再提交）</option>
                <option value="workflow">工作流（调度编排，先加步骤）</option>
                <option value="sync">数据同步（表级全量/增量）</option>
              </select>
            </label>
            <label className="field span2">
              <span>说明（可选）</span>
              <input value={ntDesc} onChange={(e) => setNtDesc(e.target.value)} />
            </label>
            <label className="field span2">
              <span>
                {ntKind === 'pyspark'
                  ? 'PySpark 代码'
                  : ntKind === 'write'
                    ? '写入 SQL（单条 INSERT / UPDATE / DELETE，必须带 WHERE）'
                    : ntKind === 'workflow'
                      ? '工作流定义（可留空，创建后用步骤编辑器维护）'
                      : ntKind === 'sync'
                        ? '同步配置（可留空，创建后用表单维护；默认 {"mode": "full"}）'
                        : 'SQL（只读）'}
              </span>
              <textarea
                className="sql-editor mono"
                rows={ntKind === 'workflow' ? 5 : ntKind === 'sync' ? 8 : 10}
                value={ntSql}
                spellCheck={false}
                placeholder={
                  ntKind === 'pyspark'
                    ? '例如：df = spark.read...'
                    : ntKind === 'write'
                      ? 'UPDATE probe_order SET status = \'paid\' WHERE order_id = 1'
                      : ntKind === 'workflow'
                        ? '留空即可（创建后默认 {"steps": []}）；也可以直接粘贴 {"steps": [...]} 结构'
                        : ntKind === 'sync'
                          ? '留空即可（创建后默认 {"mode": "full"}）；也可以粘贴 {"source_id":"src","table":"probe_item","mode":"full"}'
                          : 'SELECT ...'
                }
                onChange={(e) => setNtSql(e.target.value)}
              />
            </label>
            <div className="span2 meta">{KIND_HINT[ntKind]}</div>
          </div>
          {ntError && <div className="alert alert-bad">{ntError}</div>}
          <div className="modal-actions">
            <button
              className="btn btn-primary"
              disabled={
                ntBusy ||
                !ntName.trim() ||
                (ntKind !== 'workflow' && ntKind !== 'sync' && !ntSql.trim())
              }
              onClick={() => void submitNewTask()}
            >
              {ntBusy ? '创建中…' : '创建任务'}
            </button>
            <button className="btn btn-ghost" onClick={() => setNewTask(null)}>
              取消
            </button>
          </div>
        </Dialog>
      )}

      {/* -------------------------------------------------- 新建文件夹 */}
      {newFolder && (
        <Dialog
          title={`在「${newFolder.parent || '项目根目录'}」新建文件夹`}
          onClose={() => setNewFolder(null)}
        >
          <div className="field-grid">
            <label className="field span2">
              <span>文件夹名称</span>
              <input
                value={nfName}
                placeholder="例如：dwd_order"
                onChange={(e) => setNfName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') void createFolder()
                }}
              />
            </label>
            <div className="span2 meta mono">
              将创建：{joinFolder(newFolder.parent, nfName.trim() || '…')}
            </div>
          </div>
          {nfError && <div className="alert alert-bad">{nfError}</div>}
          <div className="modal-actions">
            <button
              className="btn btn-primary"
              disabled={nfBusy || !nfName.trim()}
              onClick={() => void createFolder()}
            >
              {nfBusy ? '创建中…' : '创建文件夹'}
            </button>
            <button className="btn btn-ghost" onClick={() => setNewFolder(null)}>
              取消
            </button>
          </div>
        </Dialog>
      )}

      {/* -------------------------------------------------- 重命名文件夹 */}
      {renameFolder && (
        <Dialog title={`重命名「${renameFolder.path}」`} onClose={() => setRenameFolder(null)}>
          <div className="field-grid">
            <label className="field span2">
              <span>新名称</span>
              <input
                value={rfName}
                onChange={(e) => setRfName(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') void submitRename()
                }}
              />
            </label>
            <div className="span2 meta">
              子文件夹与任务会一起搬到新路径；任务版本不受影响。
            </div>
          </div>
          {rfError && <div className="alert alert-bad">{rfError}</div>}
          <div className="modal-actions">
            <button
              className="btn btn-primary"
              disabled={rfBusy || !rfName.trim()}
              onClick={() => void submitRename()}
            >
              {rfBusy ? '重命名中…' : '重命名'}
            </button>
            <button className="btn btn-ghost" onClick={() => setRenameFolder(null)}>
              取消
            </button>
          </div>
        </Dialog>
      )}

      {/* -------------------------------------------------- 删除确认 */}
      {deleteFolder && (
        <Dialog title={`删除文件夹「${deleteFolder.path}」`} onClose={() => setDeleteFolder(null)}>
          <div className="alert alert-warn">
            只有空文件夹（没有任务、也没有子文件夹）能删除。任务请先挪走或删除。
          </div>
          <div className="modal-actions">
            <button
              className="btn"
              disabled={deleteBusy}
              onClick={() => void submitDeleteFolder()}
            >
              {deleteBusy ? '删除中…' : '确认删除文件夹'}
            </button>
            <button className="btn btn-ghost" onClick={() => setDeleteFolder(null)}>
              取消
            </button>
          </div>
        </Dialog>
      )}

      {pendingNav && (
        <Dialog title="有未保存的 SQL 改动" onClose={() => setPendingNav(null)}>
          <p className="modal-text">
            任务「{detail?.task.name ?? '当前任务'}」的 SQL 改动还没保存。切换到别处会丢失这次修改。
          </p>
          <div className="modal-actions">
            <button
              className="btn btn-primary"
              disabled={saveBusy}
              onClick={() => {
                if (!pendingNav) return
                const nav = pendingNav
                void (async () => {
                  const ok = await saveTask()
                  if (ok) applyNav(nav)
                })()
              }}
            >
              {saveBusy ? '保存中…' : '保存并切换'}
            </button>
            <button
              className="btn"
              onClick={() => {
                if (pendingNav) applyNav(pendingNav)
              }}
            >
              放弃修改并切换
            </button>
            <button className="btn btn-ghost" onClick={() => setPendingNav(null)}>
              取消
            </button>
          </div>
        </Dialog>
      )}

      {deleteTask && (
        <Dialog title={`删除任务「${deleteTask.name}」`} onClose={() => setDeleteTask(null)}>
          <div className="alert alert-warn">
            任务与全部版本历史会一起删除，不可恢复。
          </div>
          <div className="modal-actions">
            <button
              className="btn"
              disabled={deleteBusy}
              onClick={() => void submitDeleteTask()}
            >
              {deleteBusy ? '删除中…' : '确认删除任务'}
            </button>
            <button className="btn btn-ghost" onClick={() => setDeleteTask(null)}>
              取消
            </button>
          </div>
        </Dialog>
      )}
    </div>
  )
}
