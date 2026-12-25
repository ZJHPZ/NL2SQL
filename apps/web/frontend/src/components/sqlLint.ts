/**
 * 任务编辑器的 SQL 提醒（CodeMirror lint，两期合并）：
 *
 * 一、结构/规则提醒（不依赖表结构，始终开启）：
 *   1. 字符串 / 双引号 / 反引号 / 块注释 未闭合；
 *   2. 括号不配对（多余右括号 / 缺少右括号）；
 *   3. 多条语句（分号后还有内容）；
 *   4. 只读任务只允许 SELECT / WITH / EXPLAIN；写入任务只允许单条
 *      INSERT / UPDATE / DELETE，且 UPDATE/DELETE 必须带 WHERE；
 *   5. FROM / JOIN 后面直接跟子句关键字（如表名漏写）。
 * 二、表结构提醒（有数据源表结构时开启，宁少报不误报）：
 *   未知表、`别名.列` / `表名.列` 未知列 —— 裸列、函数、CTE、子查询一律不报。
 *
 * 数据来源与补全相同：GET /api/tables?source_id=（任务绑定的数据源），
 * 不新增接口、不调 LLM。这里是「书写时提醒」；保存仍以服务端校验为准。
 */
import { linter, type Diagnostic } from '@codemirror/lint'
import type { Extension } from '@codemirror/state'
import { syntaxTree } from '@codemirror/language'
import type { TableInfo } from '../types'

export type LintDialect = 'sqlite' | 'mysql' | 'postgres' | 'standard'
export type LintTaskKind = 'sql' | 'write' | 'pyspark'

export interface SchemaLintOptions {
  /** 任务类型：sql=只读 SQL；write=受控写；pyspark 不挂 SQL lint */
  kind?: LintTaskKind
  /** 数据源方言（影响注释/转义规则） */
  dialect?: LintDialect
}

/** FROM 表名后面这些词不是别名（如 FROM t WHERE / FROM t LEFT JOIN）。 */
const NOT_ALIAS = new Set([
  'on',
  'where',
  'group',
  'order',
  'having',
  'limit',
  'offset',
  'union',
  'except',
  'intersect',
  'join',
  'left',
  'right',
  'inner',
  'outer',
  'full',
  'cross',
  'using',
  'natural',
  'window',
  'qualify',
  'fetch',
  'returning',
  'and',
  'or',
  'set',
  'values',
  'from',
  'select',
  'as',
])

/** 出现在 FROM/JOIN 位置时说明表名漏写（已按结构错误提示，不再当未知表报）。 */
const TABLE_KEYWORDS = new Set([
  'where',
  'select',
  'from',
  'group',
  'order',
  'having',
  'limit',
  'offset',
  'on',
  'using',
  'join',
  'left',
  'right',
  'inner',
  'outer',
  'full',
  'cross',
  'natural',
  'union',
  'except',
  'intersect',
  'set',
  'values',
  'into',
  'as',
  'and',
  'or',
  'not',
  'by',
  'window',
  'qualify',
  'fetch',
  'returning',
  'with',
  'update',
  'delete',
  'insert',
])

interface ScanIssue {
  from: number
  to: number
  message: string
}

/**
 * 词法遮罩：把字符串、引号标识符、注释替换成空格（保留长度与换行），
 * 顺带报告未闭合的字符串 / 引号 / 块注释。位置相对传入文本。
 */
function scanText(
  text: string,
  dialect: LintDialect,
): { masked: string; issues: ScanIssue[] } {
  const out = text.split('')
  const issues: ScanIssue[] = []
  const len = text.length
  const blank = (from: number, to: number) => {
    for (let k = from; k < to; k += 1) {
      if (out[k] !== '\n') out[k] = ' '
    }
  }
  let i = 0
  while (i < len) {
    const ch = text[i]
    if (ch === '-' && text[i + 1] === '-') {
      const start = i
      while (i < len && text[i] !== '\n') i += 1
      blank(start, i)
      continue
    }
    if (ch === '#' && dialect === 'mysql') {
      const start = i
      while (i < len && text[i] !== '\n') i += 1
      blank(start, i)
      continue
    }
    if (ch === '/' && text[i + 1] === '*') {
      const start = i
      i += 2
      let closed = false
      while (i < len) {
        if (text[i] === '*' && text[i + 1] === '/') {
          i += 2
          closed = true
          break
        }
        i += 1
      }
      blank(start, i)
      if (!closed) {
        issues.push({
          from: start,
          to: Math.max(start + 2, i),
          message: '块注释没有闭合：缺少 */',
        })
      }
      continue
    }
    if (ch === "'" || ch === '"' || ch === '`') {
      const quote = ch
      const start = i
      i += 1
      let closed = false
      while (i < len) {
        if (
          text[i] === '\\' &&
          dialect === 'mysql' &&
          quote !== '`'
        ) {
          i += 2
          continue
        }
        if (text[i] === quote) {
          if (text[i + 1] === quote && quote !== '`') {
            i += 2
            continue
          }
          i += 1
          closed = true
          break
        }
        i += 1
      }
      blank(start, i)
      if (!closed) {
        const label =
          quote === "'"
            ? '字符串'
            : quote === '"'
              ? '双引号字符串/标识符'
              : '反引号标识符'
        issues.push({
          from: start,
          to: Math.max(start + 1, Math.min(i, start + 40)),
          message: `${label}没有闭合（缺少结尾 ${quote}）`,
        })
      }
      continue
    }
    i += 1
  }
  return { masked: out.join(''), issues }
}

type SchemaEntry = { table: TableInfo; columns: Set<string> }

function buildSchemaIndex(tables: TableInfo[]): Map<string, SchemaEntry> {
  const index = new Map<string, SchemaEntry>()
  for (const table of tables) {
    index.set(table.name.toLowerCase(), {
      table,
      columns: new Set(table.columns.map((column) => column.name.toLowerCase())),
    })
  }
  return index
}

const TABLE_REF =
  /\b(from|join)\s+((?:[A-Za-z_][\w$]*\.)?[A-Za-z_][\w$]*)(?:\s+(?:as\s+)?([A-Za-z_][\w$]*))?/gi
const QUALIFIED_COLUMN = /\b([A-Za-z_][\w$]*)\s*\.\s*([A-Za-z_][\w$]*)/g
/** WITH 定义的 CTE 名字：当成「已知表但列未知」，既不报表也不报列。 */
const CTE_DEF = /(?:^|\bwith\b|,)\s*([A-Za-z_][\w$]*)\s*(?:\([^)]*\))?\s+as\s*\(/gi

/** 结构 / 任务规则检查（不含表结构）：在 masked 文本上执行。 */
function lintStructure(
  masked: string,
  offset: number,
  kind: LintTaskKind,
  diagnostics: Diagnostic[],
): void {
  if (kind === 'pyspark') return

  // 1) 括号配对
  const open: number[] = []
  for (let i = 0; i < masked.length; i += 1) {
    const ch = masked[i]
    if (ch === '(') open.push(i)
    else if (ch === ')') {
      if (open.length === 0) {
        diagnostics.push({
          from: offset + i,
          to: offset + i + 1,
          severity: 'error',
          message: '多余的右括号「)」',
        })
      } else {
        open.pop()
      }
    }
  }
  for (const pos of open) {
    diagnostics.push({
      from: offset + pos,
      to: offset + pos + 1,
      severity: 'error',
      message: '括号没有闭合：缺少「)」',
    })
  }

  // 2) 多语句（忽略末尾可选分号）
  for (let i = 0; i < masked.length; i += 1) {
    if (masked[i] === ';' && masked.slice(i + 1).trim().length > 0) {
      diagnostics.push({
        from: offset + i,
        to: offset + i + 1,
        severity: 'error',
        message: '只允许一条 SQL：分号后还有语句内容',
      })
      break
    }
  }

  // 3) 首个关键字：只读 / 写入任务各自只允许的语句类型
  const lead = masked.search(/\S/)
  if (lead >= 0 && masked[lead] !== '(') {
    const match = masked.slice(lead).match(/^([A-Za-z_][A-Za-z0-9_]*)/)
    if (match) {
      const word = match[1].toLowerCase()
      const span = {
        from: offset + lead,
        to: offset + lead + match[1].length,
      }
      if (kind === 'sql' && !['select', 'with', 'explain'].includes(word)) {
        diagnostics.push({
          ...span,
          severity: 'error',
          message: `只读任务只允许 SELECT / WITH / EXPLAIN 查询（检测到「${match[1]}」）`,
        })
      } else if (kind === 'write') {
        if (!['insert', 'update', 'delete'].includes(word)) {
          diagnostics.push({
            ...span,
            severity: 'error',
            message: `写入任务只允许单条 INSERT / UPDATE / DELETE（检测到「${match[1]}」）`,
          })
        } else if (
          (word === 'update' || word === 'delete') &&
          !/\bwhere\b/i.test(masked)
        ) {
          diagnostics.push({
            ...span,
            severity: 'error',
            message: 'UPDATE / DELETE 必须带 WHERE 条件（保存会被拒绝）',
          })
        }
      }
    }
  }

  // 4) FROM / JOIN 后面直接跟子句关键字 → 表名漏写
  const missingTable =
    /\b(from|join)\s+(where|select|group|order|having|limit|offset|on|using|join|from|union|set|values)\b/gi
  let hit: RegExpExecArray | null
  while ((hit = missingTable.exec(masked)) !== null) {
    const start = hit.index + hit[0].toLowerCase().indexOf(hit[2].toLowerCase())
    diagnostics.push({
      from: offset + start,
      to: offset + start + hit[2].length,
      severity: 'error',
      message: `${hit[1].toUpperCase()} 后面缺少表名（遇到关键字「${hit[2]}」）`,
    })
  }
}

function lintSchemaStatement(
  masked: string,
  offset: number,
  index: Map<string, SchemaEntry>,
  diagnostics: Diagnostic[],
): void {
  /** 别名 → 表名小写；null 表示 CTE 等「列不可知」的来源。 */
  const aliases = new Map<string, string | null>()
  const cteNames = new Set<string>()
  CTE_DEF.lastIndex = 0
  for (let match = CTE_DEF.exec(masked); match; match = CTE_DEF.exec(masked)) {
    cteNames.add(match[1].toLowerCase())
  }

  TABLE_REF.lastIndex = 0
  for (let match = TABLE_REF.exec(masked); match; match = TABLE_REF.exec(masked)) {
    const reference = match[2]
    const dotted = reference.lastIndexOf('.')
    const tableName = dotted >= 0 ? reference.slice(dotted + 1) : reference
    const tableKey = tableName.toLowerCase()
    if (TABLE_KEYWORDS.has(tableKey)) continue // 已由结构检查报「缺表名」
    const tableOffset =
      offset + match.index + match[0].toLowerCase().lastIndexOf(tableKey)
    const entry = index.get(tableKey)
    if (!entry) {
      if (cteNames.has(tableKey)) {
        aliases.set(tableKey, null)
        const cteAlias = match[3]
        if (cteAlias && !NOT_ALIAS.has(cteAlias.toLowerCase())) {
          aliases.set(cteAlias.toLowerCase(), null)
        }
        continue
      }
      diagnostics.push({
        from: tableOffset,
        to: tableOffset + tableName.length,
        severity: 'warning',
        message: `未知表「${tableName}」：当前数据源里没有这张表`,
      })
      continue
    }
    aliases.set(tableKey, tableKey)
    const alias = match[3]
    if (alias && !NOT_ALIAS.has(alias.toLowerCase())) {
      aliases.set(alias.toLowerCase(), tableKey)
    }
  }

  QUALIFIED_COLUMN.lastIndex = 0
  for (
    let match = QUALIFIED_COLUMN.exec(masked);
    match;
    match = QUALIFIED_COLUMN.exec(masked)
  ) {
    const qualifier = match[1].toLowerCase()
    if (!aliases.has(qualifier) && !index.has(qualifier)) continue
    const tableKey = aliases.get(qualifier) ?? qualifier
    if (!tableKey) continue // CTE
    const entry = index.get(tableKey)
    if (!entry) continue
    const column = match[2]
    if (entry.columns.has(column.toLowerCase())) continue
    diagnostics.push({
      from: offset + match.index,
      to: offset + match.index + match[0].length,
      severity: 'warning',
      message: `未知列「${match[1]}.${column}」：${entry.table.name} 没有这一列`,
    })
  }
}

/** 基于数据源表结构 + 任务规则的 lint 扩展；pyspark 返回空扩展。 */
export function schemaLinter(
  tables: TableInfo[],
  options: SchemaLintOptions = {},
): Extension {
  const kind = options.kind ?? 'sql'
  if (kind === 'pyspark') return []
  const dialect = options.dialect ?? 'sqlite'
  const index = buildSchemaIndex(tables)
  return linter(
    (view) => {
      const diagnostics: Diagnostic[] = []
      const docText = view.state.doc.toString()
      const scan = scanText(docText, dialect)
      for (const issue of scan.issues) {
        diagnostics.push({ ...issue, severity: 'error' })
      }
      lintStructure(scan.masked, 0, kind, diagnostics)

      if (tables.length) {
        const root = syntaxTree(view.state).topNode
        for (let node = root.firstChild; node; node = node.nextSibling) {
          if (node.name !== 'Statement') continue
          const raw = docText.slice(node.from, node.to)
          const statement = scanText(raw, dialect)
          lintSchemaStatement(statement.masked, node.from, index, diagnostics)
          if (diagnostics.length >= 30) break
        }
      }
      return diagnostics
    },
    { delay: 450 },
  )
}
