/** 语义层编辑区块（项目详情内）。
 *
 * 定位：把「语义层」从「只能手写 YAML」变成「智能体给草稿 → 人确认」。
 *
 * 两条路：
 * 1. 还没有语义层：点「生成参考语义层」→ 后端读数据源表结构（可让模型补中文名
 *    /同义词）→ 返回草稿 → 用户改完点保存；
 * 2. 已有语义层：展示当前指标/维度，也可以「重新生成草稿」覆盖重编。
 *
 * 草稿只存在本地状态（不落盘）；点「保存」才写 `semantic/metrics.yml` 并热生效。
 */
import { useCallback, useEffect, useState } from 'react'
import { api } from '../api'
import type { SemanticDimension, SemanticMetric, SemanticModel } from '../types'

interface Props {
  projectId: string
  /** 项目是否已配置数据源（没有数据源就没法读表结构生成草稿） */
  hasSources: boolean
  onChanged?: () => void
}

const errText = (r: { error: { error: string; detail: string } }) =>
  `${r.error.error}${r.error.detail ? `：${r.error.detail}` : ''}`

const splitSynonyms = (raw: string) =>
  raw.split(/[,，]/).map((s) => s.trim()).filter(Boolean)

const joinSynonyms = (list: string[] | undefined) => (list || []).join('，')

export function SemanticEditor({ projectId, hasSources, onChanged }: Props) {
  const [current, setCurrent] = useState<SemanticModel | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [msg, setMsg] = useState<string | null>(null)
  const [draft, setDraft] = useState<SemanticModel | null>(null)
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const [useLlm, setUseLlm] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    const r = await api.getSemantic(projectId)
    setLoading(false)
    if (!r.ok) {
      setError(errText(r))
      return
    }
    setError(null)
    setCurrent(r.data)
  }, [projectId])

  useEffect(() => {
    setDraft(null)
    setMsg(null)
    setError(null)
    void load()
  }, [load])

  const generate = async () => {
    setBusy(true)
    setError(null)
    setMsg(null)
    const r = await api.draftSemantic(projectId, {
      use_llm: useLlm,
      with_samples: true,
    })
    setBusy(false)
    if (!r.ok) {
      setError(errText(r))
      return
    }
    setDraft({
      ...r.data,
      metrics: r.data.metrics.map((m) => ({ ...m })),
      dimensions: r.data.dimensions.map((d) => ({ ...d })),
    })
    setMsg(
      r.data.used_llm
        ? '草稿已生成（模型补了中文名 / 同义词），请确认后保存'
        : '草稿已生成（规则骨架，未调用模型），请确认后保存',
    )
  }

  const patchMetric = (idx: number, patch: Partial<SemanticMetric>) =>
    setDraft((d) =>
      d ? { ...d, metrics: d.metrics.map((m, i) => (i === idx ? { ...m, ...patch } : m)) } : d,
    )
  const patchDim = (idx: number, patch: Partial<SemanticDimension>) =>
    setDraft((d) =>
      d
        ? { ...d, dimensions: d.dimensions.map((x, i) => (i === idx ? { ...x, ...patch } : x)) }
        : d,
    )

  const addMetric = () =>
    setDraft((d) =>
      d
        ? {
            ...d,
            metrics: [
              ...d.metrics,
              {
                name: '',
                label: '',
                description: '',
                expr: '',
                synonyms: [],
                decimals: null,
                ratio: false,
                window: false,
              },
            ],
          }
        : d,
    )

  const addDim = () =>
    setDraft((d) =>
      d
        ? {
            ...d,
            dimensions: [
              ...d.dimensions,
              { name: '', expr: '', description: '', synonyms: [], grain: null, table: null },
            ],
          }
        : d,
    )

  const save = async () => {
    if (!draft) return
    setSaving(true)
    setError(null)
    setMsg(null)
    const payload: SemanticModel = {
      ...draft,
      exists: true,
      metrics: draft.metrics.filter((m) => m.name.trim() && m.expr.trim()),
      dimensions: draft.dimensions.filter((d) => d.name.trim()),
    }
    const r = await api.saveSemantic(projectId, payload)
    setSaving(false)
    if (!r.ok) {
      setError(errText(r))
      return
    }
    setMsg(
      `语义层已保存并生效：${r.data.metrics} 个指标 / ${r.data.dimensions} 个维度` +
        (r.data.engine_ready ? '' : '（引擎重建失败，请查看下方警告）'),
    )
    setDraft(null)
    await load()
    onChanged?.()
  }

  const exists = Boolean(current?.exists)
  const modeLabel = current?.semantic_mode || 'none'

  return (
    <div className="section-box">
      <div className="section-title">
        语义层
        <span className="meta">指标 · 维度 · 口径</span>
        <span className="spacer" />
        {exists ? (
          <span className="badge badge-ok">
            {current?.metrics.length ?? 0} 指标 · {current?.dimensions.length ?? 0} 维度
          </span>
        ) : (
          <span className="badge">未配置</span>
        )}
      </div>

      <div className="sem-toolbar">
        <label className="sem-llm-toggle" title="让模型补中文名 / 同义词 / 更贴切的指标">
          <input
            type="checkbox"
            checked={useLlm}
            onChange={(e) => setUseLlm(e.target.checked)}
            disabled={!hasSources || busy}
          />
          使用模型增强
        </label>
        <span className="spacer" />
        <button
          className="btn btn-primary btn-tiny"
          disabled={!hasSources || busy || saving}
          onClick={() => void generate()}
          title={hasSources ? '读取数据源表结构生成参考语义层' : '请先添加数据源'}
        >
          {busy ? '生成中…' : exists ? '重新生成草稿' : '生成参考语义层'}
        </button>
      </div>

      {!hasSources && (
        <div className="empty-block">
          <div className="empty-title">先添加数据源，再生成语义层</div>
          <div className="empty-hint">
            语义层是从真实表结构推出来的：在下方「数据源」里配好连接后，
            再回来点「生成参考语义层」，智能体会读表结构给出草稿，你确认后保存即可。
          </div>
        </div>
      )}

      {error && <div className="alert alert-bad">{error}</div>}
      {msg && <div className="alert alert-info">{msg}</div>}
      {draft?.warnings && draft.warnings.length > 0 && (
        <div className="alert alert-info">
          {draft.warnings.map((w, i) => (
            <div key={i}>{w}</div>
          ))}
        </div>
      )}

      {/* ---------------------------------------------------------- 草稿编辑 */}
      {draft && (
        <div className="sem-editor">
          <div className="field-grid">
            <label className="field">
              <span>事实表（base_table）</span>
              <input
                className="mono"
                value={draft.base_table}
                onChange={(e) => setDraft({ ...draft, base_table: e.target.value })}
              />
            </label>
            <div className="field-static">
              <span>数据源 / 版本</span>
              <b className="mono">
                {draft.source_id || '（默认）'} · {draft.version}
              </b>
            </div>
          </div>

          <div className="sem-subhead">
            指标 <span className="meta">{draft.metrics.length}</span>
            <span className="spacer" />
            <button className="btn btn-ghost btn-tiny" onClick={addMetric}>
              ＋ 添加指标
            </button>
          </div>
          <div className="sem-table">
            <div className="sem-row sem-row-head">
              <span>名称</span>
              <span>聚合表达式</span>
              <span>中文名</span>
              <span>同义词（逗号分隔）</span>
              <span />
            </div>
            {draft.metrics.map((m, i) => (
              <div className="sem-row" key={i}>
                <input
                  className="mono"
                  value={m.name}
                  placeholder="如 total_amount"
                  onChange={(e) => patchMetric(i, { name: e.target.value })}
                />
                <input
                  className="mono"
                  value={m.expr}
                  placeholder="如 SUM(amount)"
                  onChange={(e) => patchMetric(i, { expr: e.target.value })}
                />
                <input
                  value={m.label}
                  placeholder="中文名"
                  onChange={(e) => patchMetric(i, { label: e.target.value })}
                />
                <input
                  value={joinSynonyms(m.synonyms)}
                  placeholder="如 销售额，成交额"
                  onChange={(e) => patchMetric(i, { synonyms: splitSynonyms(e.target.value) })}
                />
                <button
                  className="btn btn-ghost btn-tiny sem-del"
                  title="删除该指标"
                  onClick={() =>
                    setDraft({ ...draft, metrics: draft.metrics.filter((_, j) => j !== i) })
                  }
                >
                  ✕
                </button>
              </div>
            ))}
            {draft.metrics.length === 0 && (
              <div className="meta">还没有指标：至少加一个聚合指标才能问答。</div>
            )}
          </div>

          <div className="sem-subhead">
            维度 <span className="meta">{draft.dimensions.length}</span>
            <span className="spacer" />
            <button className="btn btn-ghost btn-tiny" onClick={addDim}>
              ＋ 添加维度
            </button>
          </div>
          <div className="sem-table">
            <div className="sem-row sem-row-head">
              <span>名称</span>
              <span>列 / 表达式</span>
              <span>说明</span>
              <span>同义词（逗号分隔）</span>
              <span />
            </div>
            {draft.dimensions.map((d, i) => (
              <div className="sem-row" key={i}>
                <input
                  className="mono"
                  value={d.name}
                  placeholder="如 order_date"
                  onChange={(e) => patchDim(i, { name: e.target.value })}
                />
                <input
                  className="mono"
                  value={d.expr}
                  placeholder="如 order_date"
                  onChange={(e) => patchDim(i, { expr: e.target.value })}
                />
                <input
                  value={d.description}
                  placeholder="说明"
                  onChange={(e) => patchDim(i, { description: e.target.value })}
                />
                <input
                  value={joinSynonyms(d.synonyms)}
                  placeholder="如 日期，下单时间"
                  onChange={(e) => patchDim(i, { synonyms: splitSynonyms(e.target.value) })}
                />
                <button
                  className="btn btn-ghost btn-tiny sem-del"
                  title="删除该维度"
                  onClick={() =>
                    setDraft({ ...draft, dimensions: draft.dimensions.filter((_, j) => j !== i) })
                  }
                >
                  ✕
                </button>
              </div>
            ))}
          </div>

          <div className="form-actions">
            <button
              className="btn btn-primary btn-tiny"
              disabled={saving || busy}
              onClick={() => void save()}
            >
              {saving ? '保存中…' : '保存语义层'}
            </button>
            <button
              className="btn btn-ghost btn-tiny"
              disabled={saving}
              onClick={() => {
                setDraft(null)
                setMsg(null)
                setError(null)
              }}
            >
              放弃草稿
            </button>
            <span className="meta">保存后写入 semantic/metrics.yml 并立即热生效</span>
          </div>
        </div>
      )}

      {/* ---------------------------------------------------------- 当前语义层 */}
      {!draft && loading && <div className="meta">加载中…</div>}

      {!draft && !loading && exists && current && (
        <div className="sem-current">
          <div className="sem-meta-line">
            <span className="chip">
              模式 <b className="mono">{modeLabel}</b>
            </span>
            <span className="chip">
              事实表 <b className="mono">{current.base_table || '—'}</b>
            </span>
            {current.metrics_path && (
              <span className="chip mono" title={current.metrics_path}>
                {current.metrics_path}
              </span>
            )}
          </div>
          <div className="sem-lists">
            <div>
              <div className="sem-subhead">
                指标 <span className="meta">{current.metrics.length}</span>
              </div>
              <div className="sem-names">
                {current.metrics.slice(0, 40).map((m) => (
                  <span className="sem-name" key={m.name} title={m.expr}>
                    {m.label || m.name}
                    <em className="mono">{m.name}</em>
                  </span>
                ))}
              </div>
            </div>
            <div>
              <div className="sem-subhead">
                维度 <span className="meta">{current.dimensions.length}</span>
              </div>
              <div className="sem-names">
                {current.dimensions.slice(0, 40).map((d) => (
                  <span className="sem-name" key={d.name} title={d.expr}>
                    {d.name}
                  </span>
                ))}
              </div>
            </div>
          </div>
        </div>
      )}

      {!draft && !loading && !exists && hasSources && (
        <div className="empty-block">
          <div className="empty-title">还没有配置语义层</div>
          <div className="empty-hint">
            点上方「生成参考语义层」：智能体会先读当前数据源的表结构，
            给出候选指标 / 维度 / 事实表，你确认或修改后保存即可生效。
            没有语义层时问答会退化为「直接写 SQL」——能查，但口径不受约束、结果不可复现。
          </div>
        </div>
      )}
    </div>
  )
}
