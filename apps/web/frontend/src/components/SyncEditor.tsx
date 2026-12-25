import { useMemo } from 'react'
import type {
  DataWriteSettings,
  SourceOut,
  SyncColumnSpec,
  SyncConfig,
  SyncFilterOp,
  SyncFilterSpec,
} from '../types'

/**
 * 数据同步任务的配置编辑器（P1 + 二期）。
 *
 * 任务正文存 JSON：{ source_id, table, target_table?, mode, watermark?,
 * columns?, filters?, dirty_limit? }。
 * 这里只编辑配置，不执行；预演与提交在底部「同步记录」里确认。
 */
interface Props {
  value: string
  onChange: (next: string) => void
  sources: SourceOut[]
  dataWrite?: DataWriteSettings
  disabled?: boolean
}

const DEFAULT_CONFIG: SyncConfig = {
  source_id: '',
  table: '',
  target_table: '',
  mode: 'full',
  watermark: '',
  dirty_limit: 0,
}

const FILTER_OPS: { value: SyncFilterOp; label: string }[] = [
  { value: 'eq', label: '= 等于' },
  { value: 'ne', label: '≠ 不等于' },
  { value: 'gt', label: '> 大于' },
  { value: 'gte', label: '≥ 大于等于' },
  { value: 'lt', label: '< 小于' },
  { value: 'lte', label: '≤ 小于等于' },
  { value: 'in', label: 'in 在列表中' },
  { value: 'like', label: 'like 模糊匹配' },
]

/** 表单里的一行列映射：普通列（可改名）或常量列 */
interface ColumnRow {
  kind: 'column' | 'const'
  source: string
  value: string
  target: string
}

interface FilterRow {
  column: string
  op: SyncFilterOp
  value: string
}

/** 文本 → 标量：true/false → 布尔；纯数字 → 数字；其余保持字符串 */
function parseScalar(raw: string): string | number | boolean {
  const text = raw.trim()
  if (text === 'true') return true
  if (text === 'false') return false
  if (/^-?(0|[1-9]\d*)(\.\d+)?$/.test(text)) return Number(text)
  return raw
}

function normalize(raw: unknown): SyncConfig {
  if (!raw || typeof raw !== 'object') return { ...DEFAULT_CONFIG }
  const obj = raw as Record<string, unknown>
  const mode = obj.mode === 'incremental' ? 'incremental' : 'full'
  const columns = Array.isArray(obj.columns)
    ? (obj.columns as SyncColumnSpec[])
    : undefined
  const filters = Array.isArray(obj.filters)
    ? (obj.filters as SyncFilterSpec[])
    : undefined
  const dirtyRaw = obj.dirty_limit
  const dirtyLimit =
    typeof dirtyRaw === 'number' && Number.isFinite(dirtyRaw) ? dirtyRaw : 0
  return {
    source_id: typeof obj.source_id === 'string' ? obj.source_id : '',
    table: typeof obj.table === 'string' ? obj.table : '',
    target_table: typeof obj.target_table === 'string' ? obj.target_table : '',
    mode,
    watermark: typeof obj.watermark === 'string' ? obj.watermark : '',
    columns,
    filters,
    dirty_limit: dirtyLimit,
  }
}

function toColumnRows(columns: SyncColumnSpec[] | undefined): ColumnRow[] {
  return (columns ?? []).map((item) => {
    if (typeof item === 'string') {
      return { kind: 'column', source: item, value: '', target: '' }
    }
    if (item && typeof item === 'object') {
      if ('const' in item) {
        return {
          kind: 'const',
          source: '',
          value: item.const == null ? '' : String(item.const),
          target: item.target ?? '',
        }
      }
      return {
        kind: 'column',
        source: item.source ?? '',
        value: '',
        target: item.target ?? '',
      }
    }
    return { kind: 'column', source: '', value: '', target: '' }
  })
}

function fromColumnRows(rows: ColumnRow[]): SyncColumnSpec[] {
  const out: SyncColumnSpec[] = []
  for (const row of rows) {
    const target = row.target.trim()
    if (row.kind === 'const') {
      if (!target || !row.value.trim()) continue
      out.push({ const: parseScalar(row.value), target })
      continue
    }
    const source = row.source.trim()
    if (!source) continue
    if (target && target !== source) out.push({ source, target })
    else out.push(source)
  }
  return out
}

function toFilterRows(filters: SyncFilterSpec[] | undefined): FilterRow[] {
  return (filters ?? []).map((item) => {
    const op: SyncFilterOp =
      item && FILTER_OPS.some((o) => o.value === item.op)
        ? item.op
        : 'eq'
    let value = ''
    if (item && item.value !== undefined && item.value !== null) {
      value = Array.isArray(item.value)
        ? item.value.map((v) => String(v)).join(', ')
        : String(item.value)
    }
    return { column: item?.column ?? '', op, value }
  })
}

function fromFilterRows(rows: FilterRow[]): SyncFilterSpec[] {
  const out: SyncFilterSpec[] = []
  for (const row of rows) {
    const column = row.column.trim()
    const raw = row.value.trim()
    if (!column || !raw) continue
    if (row.op === 'in') {
      const values = raw
        .split(',')
        .map((s) => s.trim())
        .filter((s) => s !== '')
        .map(parseScalar)
      if (values.length === 0) continue
      out.push({ column, op: 'in', value: values })
    } else {
      out.push({ column, op: row.op, value: parseScalar(row.value) })
    }
  }
  return out
}

export function parseSyncValue(raw: string): {
  config: SyncConfig
  error: string | null
} {
  const text = raw.trim()
  if (!text) return { config: { ...DEFAULT_CONFIG }, error: null }
  try {
    const parsed = JSON.parse(text) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { config: { ...DEFAULT_CONFIG }, error: '同步配置必须是一个 JSON 对象。' }
    }
    const config = normalize(parsed)
    if (config.mode === 'incremental' && !config.watermark) {
      return {
        config,
        error: '增量模式需要填写水位列（每次只搬 watermark 大于上次水位的行）。',
      }
    }
    const dirty = config.dirty_limit ?? 0
    if (!Number.isInteger(dirty) || dirty < 0 || dirty > 1000) {
      return {
        config,
        error: '脏数据上限需是 0~1000 的整数（0 表示严格失败回滚）。',
      }
    }
    return { config, error: null }
  } catch (err) {
    return {
      config: { ...DEFAULT_CONFIG },
      error: `同步配置不是合法 JSON：${err instanceof Error ? err.message : String(err)}`,
    }
  }
}

function serialize(config: SyncConfig): string {
  const next: SyncConfig = {
    source_id: config.source_id,
    table: config.table,
    mode: config.mode,
  }
  const target = (config.target_table ?? '').trim()
  if (target && target !== config.table) next.target_table = target
  if (config.mode === 'incremental' && config.watermark) {
    next.watermark = config.watermark
  }
  const columns = fromColumnRows(toColumnRows(config.columns))
  if (columns.length > 0) next.columns = columns
  const filters = fromFilterRows(toFilterRows(config.filters))
  if (filters.length > 0) next.filters = filters
  const dirty = config.dirty_limit ?? 0
  if (dirty > 0) next.dirty_limit = dirty
  return JSON.stringify(next, null, 2)
}

export default function SyncEditor({
  value,
  onChange,
  sources,
  dataWrite,
  disabled,
}: Props) {
  const { config, error } = useMemo(() => parseSyncValue(value), [value])
  const target = sources.find((s) => s.source_id === dataWrite?.source_id)
  const source = sources.find((s) => s.source_id === config.source_id)
  const columnRows = useMemo(() => toColumnRows(config.columns), [config.columns])
  const filterRows = useMemo(() => toFilterRows(config.filters), [config.filters])
  const update = (patch: Partial<SyncConfig>) =>
    onChange(serialize({ ...config, ...patch }))

  const patchColumn = (index: number, patch: Partial<ColumnRow>) => {
    const next = columnRows.map((row, i) =>
      i === index ? { ...row, ...patch } : row,
    )
    update({ columns: fromColumnRows(next) })
  }
  const removeColumn = (index: number) =>
    update({
      columns: fromColumnRows(columnRows.filter((_, i) => i !== index)),
    })
  const addColumn = () =>
    update({
      columns: fromColumnRows([
        ...columnRows,
        { kind: 'column', source: '', value: '', target: '' },
      ]),
    })

  const patchFilter = (index: number, patch: Partial<FilterRow>) => {
    const next = filterRows.map((row, i) =>
      i === index ? { ...row, ...patch } : row,
    )
    update({ filters: fromFilterRows(next) })
  }
  const removeFilter = (index: number) =>
    update({
      filters: fromFilterRows(filterRows.filter((_, i) => i !== index)),
    })
  const addFilter = () =>
    update({
      filters: fromFilterRows([
        ...filterRows,
        { column: '', op: 'eq', value: '' },
      ]),
    })

  return (
    <div className="sync-editor">
      <div className="meta sync-hint">
        同步任务 = 读源库一张表 → 写到项目写目标（SQLite 测试库或 MySQL 实验库）。
        全量会先清空目标表再全搬，
        增量按水位列只搬新行；可选配置字段映射、行过滤与脏数据容错。
        保存后点「预演同步」看行数与样本，确认后提交。
      </div>
      {error && <div className="alert alert-bad sync-error">{error}</div>}
      <div className="sync-grid">
        <label className="field">
          <span>源数据源</span>
          <select
            value={config.source_id}
            disabled={disabled}
            onChange={(e) => update({ source_id: e.target.value })}
          >
            <option value="">选择源数据源</option>
            {sources.map((s) => (
              <option key={s.source_id} value={s.source_id}>
                {s.label || s.source_id} · {s.adapter}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          <span>源表</span>
          <input
            className="mono"
            value={config.table}
            placeholder="例如 probe_item"
            disabled={disabled}
            onChange={(e) => update({ table: e.target.value.trim() })}
          />
        </label>
        <label className="field">
          <span>目标表（写到项目写目标库）</span>
          <input
            className="mono"
            value={config.target_table ?? ''}
            placeholder="默认与源表同名"
            disabled={disabled}
            onChange={(e) => update({ target_table: e.target.value.trim() })}
          />
        </label>
        <label className="field">
          <span>同步模式</span>
          <select
            value={config.mode}
            disabled={disabled}
            onChange={(e) =>
              update({ mode: e.target.value as SyncConfig['mode'] })
            }
          >
            <option value="full">全量（清空目标表后全搬）</option>
            <option value="incremental">增量（按水位列只搬新行）</option>
          </select>
        </label>
        {config.mode === 'incremental' && (
          <label className="field">
            <span>水位列</span>
            <input
              className="mono"
              value={config.watermark ?? ''}
              placeholder="例如 id 或 updated_at"
              disabled={disabled}
              onChange={(e) => update({ watermark: e.target.value.trim() })}
            />
          </label>
        )}
        <label className="field">
          <span>脏数据上限（0 = 严格失败回滚）</span>
          <input
            className="mono"
            type="number"
            min={0}
            max={1000}
            value={config.dirty_limit ?? 0}
            disabled={disabled}
            onChange={(e) => {
              const n = Number(e.target.value)
              update({
                dirty_limit:
                  Number.isFinite(n) && n >= 0 ? Math.min(1000, Math.trunc(n)) : 0,
              })
            }}
          />
        </label>
      </div>

      <section className="sync-section">
        <div className="sync-section-head">
          <b>字段映射（可选）</b>
          <span className="meta">
            不填 = 源表全部列原样搬；填了只搬列出的列，可重命名或追加常量列
          </span>
          <span className="spacer" />
          <button
            type="button"
            className="btn btn-ghost btn-tiny"
            disabled={disabled || columnRows.length >= 100}
            onClick={addColumn}
          >
            添加列
          </button>
        </div>
        {columnRows.length === 0 ? (
          <p className="meta sync-empty">未配置字段映射：按源表全部列同步。</p>
        ) : (
          <div className="sync-rows">
            {columnRows.map((row, index) => (
              <div className="sync-row" key={index}>
                <select
                  value={row.kind}
                  disabled={disabled}
                  aria-label={`第 ${index + 1} 列类型`}
                  onChange={(e) =>
                    patchColumn(index, {
                      kind: e.target.value as ColumnRow['kind'],
                    })
                  }
                >
                  <option value="column">源列</option>
                  <option value="const">常量列</option>
                </select>
                {row.kind === 'const' ? (
                  <input
                    className="mono"
                    value={row.value}
                    placeholder="常量值（如 shop 或 ${bizdate}）"
                    disabled={disabled}
                    onChange={(e) =>
                      patchColumn(index, { value: e.target.value })
                    }
                  />
                ) : (
                  <input
                    className="mono"
                    value={row.source}
                    placeholder="源列名（如 order_id）"
                    disabled={disabled}
                    onChange={(e) =>
                      patchColumn(index, { source: e.target.value })
                    }
                  />
                )}
                <input
                  className="mono"
                  value={row.target}
                  placeholder="目标列（默认同名）"
                  disabled={disabled}
                  onChange={(e) =>
                    patchColumn(index, { target: e.target.value })
                  }
                />
                <button
                  type="button"
                  className="btn btn-ghost btn-tiny"
                  disabled={disabled}
                  onClick={() => removeColumn(index)}
                >
                  删除
                </button>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="sync-section">
        <div className="sync-section-head">
          <b>行过滤（可选）</b>
          <span className="meta">
            多个条件之间是 AND；值里可用 {'${bizdate}'} 等参数，in 用逗号分隔
          </span>
          <span className="spacer" />
          <button
            type="button"
            className="btn btn-ghost btn-tiny"
            disabled={disabled || filterRows.length >= 20}
            onClick={addFilter}
          >
            添加条件
          </button>
        </div>
        {filterRows.length === 0 ? (
          <p className="meta sync-empty">未配置行过滤：同步源表全部行。</p>
        ) : (
          <div className="sync-rows">
            {filterRows.map((row, index) => (
              <div className="sync-row" key={index}>
                <input
                  className="mono"
                  value={row.column}
                  placeholder="列名（如 status）"
                  disabled={disabled}
                  onChange={(e) =>
                    patchFilter(index, { column: e.target.value })
                  }
                />
                <select
                  value={row.op}
                  disabled={disabled}
                  aria-label={`第 ${index + 1} 个过滤操作符`}
                  onChange={(e) =>
                    patchFilter(index, { op: e.target.value as SyncFilterOp })
                  }
                >
                  {FILTER_OPS.map((op) => (
                    <option key={op.value} value={op.value}>
                      {op.label}
                    </option>
                  ))}
                </select>
                <input
                  className="mono"
                  value={row.value}
                  placeholder={
                    row.op === 'in'
                      ? '值1, 值2, 值3'
                      : '比较值（如 已支付 或 ${bizdate}）'
                  }
                  disabled={disabled}
                  onChange={(e) =>
                    patchFilter(index, { value: e.target.value })
                  }
                />
                <button
                  type="button"
                  className="btn btn-ghost btn-tiny"
                  disabled={disabled}
                  onClick={() => removeFilter(index)}
                >
                  删除
                </button>
              </div>
            ))}
          </div>
        )}
      </section>

      {!dataWrite?.enabled && (
        <div className="alert alert-warn sync-warn">
          项目还没有开启受控写：同步提交会被拒绝。请先在项目详情的「受控写」里开启，
          并把写目标绑定到本项目的一个 SQLite 测试库或 MySQL 实验库。
        </div>
      )}
      {dataWrite?.enabled && (
        <p className="meta sync-target">
          写目标：{target ? `${target.label || target.source_id}（${target.adapter}）` : dataWrite.source_id}
          {' · '}单次上限 {dataWrite.max_affected || 100} 行 · 只允许写绑定库，问答链路永远只读
        </p>
      )}
      {source && source.adapter !== 'sqlite' && (
        <p className="meta sync-target">
          源是 {source.adapter}：读取走只读适配器，写入只用项目绑定的写目标
          （SQLite 测试库或 MySQL 实验库）。
        </p>
      )}

      <details className="sync-json">
        <summary className="mono">查看配置 JSON</summary>
        <pre className="mono">{serialize(config)}</pre>
      </details>
    </div>
  )
}
