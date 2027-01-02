window.__ModuleLoader__.load({
  id: 'dsh-muse-dispatch',
  factory(require) {
    const React = require('react')
    const h = React.createElement
    const { useState, useEffect, useSyncExternalStore } = React

    const ROW_ID = 'muse-dispatch'
    const ROUTE = '/muse-dispatch/projects'
    const EMAIL_ROUTE = '/muse-dispatch/email'
    const EMAIL_TEST_ROUTE = '/muse-dispatch/email/test'
    const PROJECT_RE = /^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$/
    const EMAIL_RE = /^[^@\s]+@[^@\s]+$/

    function isAbsolutePath(raw) {
      const value = String(raw == null ? '' : raw).trim()
      return /^[A-Za-z]:[\\/]/.test(value) || /^\\\\/.test(value) || value.startsWith('/')
    }

    function validateSessionId(raw) {
      const value = String(raw == null ? '' : raw).trim()
      if (!value) return 'Session ID 不能为空'
      if (value.length > 512) return 'Session ID 过长（最多 512 个字符）'
      if (/[\u0000-\u001f\u007f]/.test(value)) return 'Session ID 不能包含控制字符'
      return null
    }

    const styles = {
      box: { padding: '16px 0', color: 'inherit', display: 'grid', gap: '14px' },
      section: { border: '1px solid var(--dsw-alias-border, #8884)', borderRadius: '8px', padding: '12px 14px' },
      label: { display: 'block', fontSize: '12px', opacity: 0.8, marginBottom: '4px' },
      hint: { fontSize: '12px', opacity: 0.7, marginTop: '4px' },
      input: { width: '100%', boxSizing: 'border-box', padding: '6px 8px', borderRadius: '6px', border: '1px solid var(--dsw-alias-border, #888)', background: 'transparent', color: 'inherit', font: 'inherit' },
      button: { padding: '5px 10px', marginRight: '8px', borderRadius: '6px', border: '1px solid var(--dsw-alias-border, #888)', background: 'var(--dsw-alias-bg-layer-1, transparent)', color: 'inherit', cursor: 'pointer' },
      chip: { padding: '4px 9px', marginRight: '6px', marginBottom: '6px', borderRadius: '999px', border: '1px solid var(--dsw-alias-border, #888)', background: 'transparent', color: 'inherit', cursor: 'pointer', fontSize: '12px', fontFamily: 'ui-monospace, Consolas, monospace' },
      row: { display: 'flex', gap: '8px', alignItems: 'flex-end', flexWrap: 'wrap' },
      table: { width: '100%', borderCollapse: 'collapse', fontSize: '13px' },
      cell: { borderBottom: '1px solid var(--dsw-alias-border, #8884)', padding: '6px 4px', textAlign: 'left', verticalAlign: 'top', wordBreak: 'break-all' },
      error: { color: '#d9534f', fontSize: '13px' },
      ok: { color: '#3c9a5f', fontSize: '13px' },
      warn: { color: '#c98a1b', fontSize: '13px' },
      mono: { fontFamily: 'ui-monospace, Consolas, monospace', fontSize: '12px' },
      title: { margin: 0, fontSize: '16px' },
      subTitle: { fontWeight: 600, marginBottom: '8px' },
    }

    function field(label, control) {
      return h('div', { style: { marginBottom: '10px', flex: 1, minWidth: '240px' } },
        h('label', { style: styles.label }, label),
        control,
      )
    }

    function Page(props) {
      const form = props.form
      const ctx = props.clientCtx
      const service = ctx && typeof ctx.get === 'function' ? ctx.get('configForms') : null
      const live = service && typeof service.get === 'function' ? service.get(ROW_ID) : null
      const fallback = React.useMemo(() => ({
        subscribe: () => () => {},
        getSnapshot: () => (form && form.state) || null,
      }), [form])
      const store = React.useMemo(() => {
        if (live) return { subscribe: (cb) => live.subscribe(cb), getSnapshot: () => live.getSnapshot() }
        return fallback
      }, [live, fallback])
      const snap = useSyncExternalStore(store.subscribe, store.getSnapshot)

      const value = (snap && snap.value) || {}
      const rawProjects = value.projects && typeof value.projects === 'object' && !Array.isArray(value.projects) ? value.projects : {}
      const entries = Object.entries(rawProjects).map(([project, entry]) => ({
        project,
        sessionId: entry && typeof entry === 'object' && !Array.isArray(entry) ? String(entry.sessionId == null ? '' : entry.sessionId) : String(entry == null ? '' : entry),
      }))

      const ids = props.useSessions((s) => s.ids) || []
      const byId = props.useSessions((s) => s.byId) || {}
      const phase = props.useSessions((s) => s.phase)

      const [dataDirDraft, setDataDirDraft] = useState(null)
      useEffect(() => { setDataDirDraft(value.dataDir || '') }, [value.dataDir])
      const dataDir = dataDirDraft === null ? (value.dataDir || '') : dataDirDraft

      const [draft, setDraft] = useState({ project: '', sessionId: '', editing: null })
      const [message, setMessage] = useState(null)
      const [confirmDelete, setConfirmDelete] = useState(null)
      const [busy, setBusy] = useState(false)
      const [registered, setRegistered] = useState({ loading: false, ok: null, error: null, projects: [] })

      const [email, setEmail] = useState({ loading: false, ok: null, error: null, data: null })
      const [emailDraft, setEmailDraft] = useState({
        from: '', to: '', password: '', smtpHost: 'smtp.gmail.com', smtpPort: '465', smtpSecurity: 'ssl',
      })
      const [emailBusy, setEmailBusy] = useState(false)
      const [emailMessage, setEmailMessage] = useState(null)
      const [advancedOpen, setAdvancedOpen] = useState(false)
      const [pathsDraft, setPathsDraft] = useState({ coreConfigPath: '', pythonPath: '' })
      useEffect(() => {
        setPathsDraft({ coreConfigPath: value.coreConfigPath || '', pythonPath: value.pythonPath || '' })
      }, [value.coreConfigPath, value.pythonPath])

      const ready = snap && snap.status === 'ready'
      const writable = ready && snap.writable !== false
      const revision = snap && snap.revision
      const enabled = !!value.enabled
      const paused = !!value.paused

      async function mutate(ops, okText) {
        if (!form || typeof form.mutate !== 'function') {
          setMessage({ kind: 'error', text: '没有可用的表单对象' })
          return false
        }
        setBusy(true)
        try {
          const accepted = await form.mutate(ops, revision)
          if (accepted) {
            setMessage({ kind: 'ok', text: okText })
            return true
          }
          setMessage({ kind: 'error', text: '保存被拒绝（可能是版本冲突或校验失败），请重试' })
          return false
        } catch (error) {
          setMessage({ kind: 'error', text: '保存失败：' + String((error && error.message) || error) })
          return false
        } finally {
          setBusy(false)
        }
      }

      async function toggleEnabled() {
        const next = !enabled
        if (next && !isAbsolutePath(value.dataDir)) {
          setMessage({ kind: 'error', text: '启用前请先设置数据目录（绝对路径），例如 C:/Users/name/agent-notify-data' })
          return
        }
        await mutate([{ op: 'set', path: ['enabled'], value: next }], next ? '已启用会话唤醒' : '已关闭会话唤醒')
      }

      async function togglePaused() {
        const next = !paused
        await mutate([{ op: 'set', path: ['paused'], value: next }], next ? '已暂停自动唤醒' : '已恢复自动唤醒（已清除抑制、积压与预算）')
      }

      async function saveDataDir() {
        const dir = dataDir.trim()
        if (dir && !isAbsolutePath(dir)) {
          setMessage({ kind: 'error', text: '数据目录必须是绝对路径，例如 C:/Users/name/agent-notify-data' })
          return
        }
        if (enabled && !dir) {
          setMessage({ kind: 'error', text: '已启用时数据目录不能为空；如需清空请先关闭启用开关' })
          return
        }
        await mutate([{ op: 'set', path: ['dataDir'], value: dir }], dir ? `数据目录已保存：${dir}` : '数据目录已清空')
      }

      async function saveMapping() {
        const project = draft.project.trim()
        const sessionId = draft.sessionId.trim()
        if (!PROJECT_RE.test(project)) {
          setMessage({ kind: 'error', text: '项目名不合法：需为小写字母、数字、下划线或连字符，1–64 位，且首尾为字母或数字' })
          return
        }
        const sessionError = validateSessionId(sessionId)
        if (sessionError) {
          setMessage({ kind: 'error', text: sessionError })
          return
        }
        const conflict = entries.find((e) => e.project !== draft.editing && e.sessionId === sessionId)
        if (conflict) {
          setMessage({ kind: 'error', text: `冲突：会话 ${sessionId} 已映射到项目 ${conflict.project}（一个会话只能映射一个项目）` })
          return
        }
        const editing = draft.editing
        const exists = Object.prototype.hasOwnProperty.call(rawProjects, project)
        if (editing === null && exists) {
          setMessage({ kind: 'error', text: `项目 ${project} 已存在，请在下方列表点击「编辑」修改它` })
          return
        }
        const ops = []
        if (editing !== null && editing !== project) {
          if (exists) {
            setMessage({ kind: 'error', text: `项目 ${project} 已存在，请换一个名字或先删除原映射` })
            return
          }
          ops.push({ op: 'set', path: ['projects', project], value: { sessionId } })
          ops.push({ op: 'unset', path: ['projects', editing] })
        } else {
          ops.push({ op: 'set', path: ['projects', project], value: { sessionId } })
        }
        const okText = editing === null ? `已添加映射 ${project} → ${sessionId}` : `已保存映射 ${project} → ${sessionId}`
        const accepted = await mutate(ops, okText)
        if (accepted) setDraft({ project: '', sessionId: '', editing: null })
      }

      async function deleteMapping(project) {
        const accepted = await mutate([{ op: 'unset', path: ['projects', project] }], `已删除映射 ${project}`)
        if (accepted && draft.editing === project) setDraft({ project: '', sessionId: '', editing: null })
        setConfirmDelete(null)
      }

      const loadRegistered = React.useCallback(async () => {
        setRegistered((r) => ({ ...r, loading: true, error: null }))
        try {
          const res = await fetch(ROUTE, { credentials: 'include', headers: { accept: 'application/json' } })
          const text = await res.text()
          let data = null
          try { data = JSON.parse(text) } catch { data = null }
          if (!res.ok || !data) {
            setRegistered({ loading: false, ok: false, error: `HTTP ${res.status}: ${text.slice(0, 200)}`, projects: [] })
            return
          }
          setRegistered({ loading: false, ok: !!data.ok, error: data.ok ? null : (data.error || '未知错误'), projects: data.ok && Array.isArray(data.projects) ? data.projects : [] })
        } catch (error) {
          setRegistered({ loading: false, ok: false, error: String((error && error.message) || error), projects: [] })
        }
      }, [])
      useEffect(() => { loadRegistered() }, [loadRegistered, value.dataDir])

      const loadEmail = React.useCallback(async () => {
        setEmail((e) => ({ ...e, loading: true, error: null }))
        try {
          const res = await fetch(EMAIL_ROUTE, { credentials: 'include', headers: { accept: 'application/json' } })
          const text = await res.text()
          let data = null
          try { data = JSON.parse(text) } catch { data = null }
          if (!res.ok || !data || data.ok !== true) {
            setEmail({ loading: false, ok: false, error: (data && data.error) || `HTTP ${res.status}`, data: null })
            return
          }
          setEmail({ loading: false, ok: true, error: null, data })
          setEmailDraft({
            from: data.from || '',
            to: Array.isArray(data.to) ? data.to.join(', ') : '',
            password: '',
            smtpHost: data.smtpHost || 'smtp.gmail.com',
            smtpPort: String(data.smtpPort || 465),
            smtpSecurity: data.smtpSecurity || 'ssl',
          })
        } catch (error) {
          setEmail({ loading: false, ok: false, error: String((error && error.message) || error), data: null })
        }
      }, [])
      useEffect(() => { loadEmail() }, [loadEmail, value.coreConfigPath, value.pythonPath])

      async function mutatePluginFields(ops) {
        if (!form || typeof form.mutate !== 'function') return { ok: false, error: '没有可用的表单对象' }
        setEmailBusy(true)
        try {
          const accepted = await form.mutate(ops, revision)
          if (accepted) return { ok: true }
          return { ok: false, error: '保存被拒绝（可能是版本冲突或校验失败），请重试' }
        } catch (error) {
          return { ok: false, error: '保存失败：' + String((error && error.message) || error) }
        } finally {
          setEmailBusy(false)
        }
      }

      async function savePaths() {
        const coreConfigPath = (pathsDraft.coreConfigPath || '').trim()
        const pythonPath = (pathsDraft.pythonPath || '').trim()
        if (coreConfigPath && !isAbsolutePath(coreConfigPath)) {
          setEmailMessage({ kind: 'error', text: '核心配置文件路径必须是绝对路径（留空表示自动探测）' })
          return
        }
        const result = await mutatePluginFields([
          { op: 'set', path: ['coreConfigPath'], value: coreConfigPath },
          { op: 'set', path: ['pythonPath'], value: pythonPath },
        ])
        setEmailMessage(result.ok ? { kind: 'ok', text: '高级路径设置已保存' } : { kind: 'error', text: result.error })
      }

      async function saveEmail() {
        const from = emailDraft.from.trim()
        const toList = emailDraft.to.split(/[,，;\n]/).map((s) => s.trim()).filter((s) => s.length > 0)
        if (!from) { setEmailMessage({ kind: 'error', text: '请填写发信邮箱' }); return }
        if (!EMAIL_RE.test(from)) { setEmailMessage({ kind: 'error', text: '发信邮箱格式不正确' }); return }
        if (toList.length === 0) { setEmailMessage({ kind: 'error', text: '请至少填写一个收件邮箱' }); return }
        if (toList.some((a) => !EMAIL_RE.test(a))) { setEmailMessage({ kind: 'error', text: '收件邮箱格式不正确' }); return }
        const portText = String(emailDraft.smtpPort == null ? '' : emailDraft.smtpPort).trim()
        const port = Number(portText)
        if (!/^\d+$/.test(portText) || !Number.isInteger(port) || port < 1 || port > 65535) {
          setEmailMessage({ kind: 'error', text: 'SMTP 端口必须是 1–65535 的整数' })
          return
        }
        const passwordSet = !!(email.data && email.data.passwordSet)
        if (!emailDraft.password && !passwordSet) {
          setEmailMessage({ kind: 'error', text: '请填写 SMTP 授权码（应用专用密码）' })
          return
        }
        const payload = {
          from,
          to: toList,
          smtpHost: String(emailDraft.smtpHost || '').trim(),
          smtpPort: port,
          smtpSecurity: emailDraft.smtpSecurity || 'ssl',
        }
        if (emailDraft.password) payload.password = emailDraft.password
        setEmailBusy(true)
        try {
          const res = await fetch(EMAIL_ROUTE, {
            method: 'POST',
            credentials: 'include',
            headers: { 'content-type': 'application/json', accept: 'application/json' },
            body: JSON.stringify(payload),
          })
          const text = await res.text()
          let data = null
          try { data = JSON.parse(text) } catch { data = null }
          if (!res.ok || !data || data.ok !== true) {
            setEmailMessage({ kind: 'error', text: (data && data.error) || `保存失败（HTTP ${res.status}）` })
            return
          }
          setEmailDraft((d) => ({ ...d, password: '' }))
          setEmailMessage({ kind: 'ok', text: '邮件设置已保存到 config.json' })
          await loadEmail()
        } catch (error) {
          setEmailMessage({ kind: 'error', text: '保存失败：' + String((error && error.message) || error) })
        } finally {
          setEmailBusy(false)
        }
      }

      async function testEmail() {
        if (!email.data || !email.data.exists) {
          setEmailMessage({ kind: 'error', text: '尚未配置核心配置文件，请先保存邮件设置' })
          return
        }
        setEmailBusy(true)
        setEmailMessage({ kind: 'ok', text: '正在发送测试邮件…' })
        try {
          const res = await fetch(EMAIL_TEST_ROUTE, {
            method: 'POST',
            credentials: 'include',
            headers: { 'content-type': 'application/json', accept: 'application/json' },
            body: '{}',
          })
          const text = await res.text()
          let data = null
          try { data = JSON.parse(text) } catch { data = null }
          if (res.ok && data && data.ok === true) {
            setEmailMessage({ kind: 'ok', text: data.message || '测试邮件已发送。' })
          } else {
            setEmailMessage({ kind: 'error', text: (data && data.error) || `测试发信失败（HTTP ${res.status}）` })
          }
        } catch (error) {
          setEmailMessage({ kind: 'error', text: '测试发信失败：' + String((error && error.message) || error) })
        } finally {
          setEmailBusy(false)
        }
      }

      const sessionOptions = ids.map((id) => {
        const s = byId[id] || {}
        const title = s.displayTitle || s.title || s.name || '(未命名)'
        return h('option', { key: id, value: id }, `${title} — ${id}`)
      })

      const registeredNames = registered.projects.filter((p) => typeof p === 'string')
      const typedProject = draft.project.trim()
      const projectNotRegistered = registered.ok === true && registeredNames.length > 0 && typedProject !== '' && !registeredNames.includes(typedProject)

      const duplicateOf = (entry) => entries.find((other) => other.project !== entry.project && other.sessionId === entry.sessionId)

      return h('div', { style: styles.box },
        h('h3', { style: styles.title }, 'Muse Dispatch'),
        h('div', { style: styles.hint }, '配置项目与会话的对应关系。Muse Dispatch 只对已登记的 Agent Notify 项目和空闲会话生效；一个会话只能映射一个项目。'),

        !ready
          ? h('div', { style: styles.warn }, snap && snap.status === 'loading' ? '正在读取配置…' : '配置暂不可用，请稍后重试。')
          : null,
        ready && !writable
          ? h('div', { style: styles.warn }, '当前配置为只读（可能被更高优先级的配置覆盖）。')
          : null,

        h('div', { style: styles.section },
          h('div', { style: styles.subTitle }, '唤醒开关'),
          h('div', { style: styles.row },
            h('button', { type: 'button', style: styles.button, disabled: !writable || busy, onClick: toggleEnabled },
              enabled ? '已启用 — 点击关闭' : '已关闭（默认）— 点击启用'),
            h('button', { type: 'button', style: styles.button, disabled: !writable || busy, onClick: togglePaused },
              paused ? '已暂停自动唤醒 — 点击恢复' : '未暂停自动唤醒 — 点击暂停'),
          ),
          h('div', { style: styles.hint }, '关闭时插件不读取数据目录、不轮询，也不执行任何唤醒。'),
          h('div', { style: styles.hint }, '暂停时插件不轮询、不唤醒、不计次、不写状态文件；从暂停恢复时会清除控制抑制、启动积压与窗口预算（人工恢复出口）。暂停开关与启用开关互不影响。'),
          h('div', { style: { height: '10px' } }),
          field('数据目录（Agent Notify 数据目录的绝对路径）',
            h('div', { style: styles.row },
              h('input', { style: { ...styles.input, flex: 1, minWidth: '260px' }, value: dataDir, disabled: !writable || busy, placeholder: '例如 C:/Users/name/agent-notify-data', onChange: (e) => setDataDirDraft(e.target.value) }),
              h('button', { type: 'button', style: styles.button, disabled: !writable || busy, onClick: saveDataDir }, '保存数据目录'),
            )),
        ),

        h('div', { style: styles.section },
          h('div', { style: styles.subTitle }, '项目 ↔ 会话映射'),
          entries.length === 0
            ? h('div', { style: styles.hint }, '当前没有映射。')
            : h('table', { style: styles.table },
                h('thead', null, h('tr', null,
                  h('th', { style: styles.cell }, '项目'),
                  h('th', { style: styles.cell }, 'Session ID'),
                  h('th', { style: styles.cell }, '操作'))),
                h('tbody', null, entries.map((e) => {
                  const dup = duplicateOf(e)
                  return h('tr', { key: e.project },
                    h('td', { style: styles.cell }, e.project),
                    h('td', { style: { ...styles.cell, ...styles.mono } },
                      e.sessionId,
                      dup ? h('div', { style: styles.error }, `⚠ 会话与项目 ${dup.project} 重复，请修正`) : null),
                    h('td', { style: styles.cell },
                      h('div', { style: styles.row },
                        h('button', { type: 'button', style: styles.button, disabled: !writable || busy, onClick: () => { setDraft({ project: e.project, sessionId: e.sessionId, editing: e.project }); setMessage(null); setConfirmDelete(null) } }, '编辑'),
                        confirmDelete === e.project
                          ? h('button', { type: 'button', style: styles.button, disabled: !writable || busy, onClick: () => deleteMapping(e.project) }, '确认删除')
                          : h('button', { type: 'button', style: styles.button, disabled: !writable || busy, onClick: () => { setConfirmDelete(e.project); setMessage(null) } }, '删除'),
                        confirmDelete === e.project
                          ? h('button', { type: 'button', style: styles.button, onClick: () => setConfirmDelete(null) }, '取消')
                          : null,
                      )))
                }))),
          h('div', { style: { height: '12px' } }),
          h('div', { style: styles.subTitle }, draft.editing === null ? '新增映射' : `编辑映射：${draft.editing}`),
          h('div', { style: styles.row },
            field('项目名（小写字母/数字/_/-，1–64 位）',
              h('div', null,
                h('input', { style: styles.input, value: draft.project, disabled: !writable || busy, placeholder: '例如 my-project', onChange: (e) => setDraft((d) => ({ ...d, project: e.target.value })) }),
                projectNotRegistered ? h('div', { style: styles.warn }, `「${typedProject}」不在已登记项目清单中，保存后将不会触发唤醒，直到该项目在 Agent Notify 登记。`) : null,
              )),
            field(`会话（当前可用会话 ${ids.length} 个${phase ? `，状态 ${phase}` : ''}）`,
              h('select', { style: styles.input, value: '', disabled: !writable || busy, onChange: (e) => { const v = e.target.value; if (v) setDraft((d) => ({ ...d, sessionId: v })) } },
                h('option', { value: '' }, ids.length === 0 ? '— 没有可用会话，请在下方手动粘贴 —' : '— 选择会话，自动填入下方 Session ID —'),
                sessionOptions)),
            field('Session ID（可手动粘贴，选择会话后自动填入）',
              h('input', { style: { ...styles.input, ...styles.mono }, value: draft.sessionId, disabled: !writable || busy, placeholder: 'session-…', onChange: (e) => setDraft((d) => ({ ...d, sessionId: e.target.value })) })),
          ),
          h('div', { style: styles.row },
            h('button', { type: 'button', style: styles.button, disabled: !writable || busy, onClick: saveMapping }, draft.editing === null ? '添加映射' : '保存修改'),
            draft.editing !== null ? h('button', { type: 'button', style: styles.button, disabled: busy, onClick: () => { setDraft({ project: '', sessionId: '', editing: null }); setMessage(null) } }, '取消编辑') : null,
          ),
        ),

        message ? h('div', { style: message.kind === 'ok' ? styles.ok : styles.error }, message.text) : null,

        h('div', { style: styles.section },
          h('div', { style: styles.subTitle }, '已登记项目'),
          h('div', { style: { ...styles.row, marginBottom: '8px' } },
            h('button', { type: 'button', style: styles.button, disabled: registered.loading, onClick: loadRegistered }, registered.loading ? '读取中…' : '重新读取'),
          ),
          h('div', { style: styles.hint }, '读取自已保存的数据目录中的 projects.json（只读名称清单）。点击项目名可填入上方项目名输入框。'),
          registered.error ? h('div', { style: styles.error }, `读取失败：${registered.error}`) : null,
          registered.ok === true && registeredNames.length === 0 ? h('div', { style: styles.hint }, '当前没有已登记的项目。') : null,
          registeredNames.length > 0
            ? h('div', { style: { marginTop: '8px' } }, registeredNames.map((name) => h('button', { key: name, type: 'button', style: styles.chip, disabled: !writable || busy, title: '填入项目名', onClick: () => setDraft((d) => ({ ...d, project: name })) }, name)))
            : null,
        ),

        h('div', { style: styles.section },
          h('div', { style: styles.subTitle }, '邮件通知（核心 config.json）'),
          h('div', { style: styles.hint }, '配置 Agent Notify 核心的邮件通道；保存后下一次通知立即生效。SMTP 授权码只写入核心 config.json 的 password 字段，页面只显示是否已设置，永不回显。'),
          email.loading && !email.data ? h('div', { style: styles.hint }, '正在读取邮件设置…') : null,
          email.error ? h('div', { style: styles.error }, `读取失败：${email.error}`) : null,
          email.data
            ? h('div', { style: styles.hint }, `配置文件：${email.data.path}${email.data.exists ? '' : '（尚不存在，保存后创建）'}`)
            : null,
          email.data && email.data.usernameMatchesFrom === false
            ? h('div', { style: styles.warn }, '核心配置的 username 与 from 不一致；保存后会把 username 改为发信邮箱（否则无法登录 SMTP）。')
            : null,
          email.data && email.data.dataDirMatchesPlugin === false
            ? h('div', { style: styles.warn }, '提示：核心 config.json 的 data_dir 与插件的数据目录不一致；这里不会改动它。')
            : null,
          h('div', { style: styles.row },
            field('发信邮箱（同时作为 SMTP 用户名）',
              h('input', { style: styles.input, value: emailDraft.from, disabled: emailBusy, placeholder: 'you@example.com', onChange: (e) => setEmailDraft((d) => ({ ...d, from: e.target.value })) })),
            field('收件邮箱（多个用英文逗号分隔）',
              h('input', { style: styles.input, value: emailDraft.to, disabled: emailBusy, placeholder: 'a@example.com, b@example.com', onChange: (e) => setEmailDraft((d) => ({ ...d, to: e.target.value })) })),
          ),
          field(email.data && email.data.passwordSet ? 'SMTP 授权码（已设置；留空保持不变）' : 'SMTP 授权码（应用专用密码，必填）',
            h('input', { type: 'password', autoComplete: 'new-password', style: styles.input, value: emailDraft.password, disabled: emailBusy, placeholder: email.data && email.data.passwordSet ? '已设置（不回显），留空保持不变' : '请输入应用专用密码', onChange: (e) => setEmailDraft((d) => ({ ...d, password: e.target.value })) })),
          h('div', { style: styles.row },
            h('button', { type: 'button', style: styles.button, disabled: emailBusy, onClick: saveEmail }, emailBusy ? '处理中…' : '保存邮件设置'),
            h('button', { type: 'button', style: styles.button, disabled: emailBusy || !email.data || !email.data.exists, onClick: testEmail }, '发送测试邮件'),
            h('button', { type: 'button', style: styles.button, disabled: emailBusy, onClick: loadEmail }, '重新读取'),
          ),
          h('div', { style: styles.hint }, '「发送测试邮件」会真实发送一封测试邮件到上述收件人：读取已保存的 config.json，不会使用未保存的输入，也不会写入项目状态或日志。'),
          emailMessage ? h('div', { style: emailMessage.kind === 'ok' ? styles.ok : styles.error }, emailMessage.text) : null,
          h('div', { style: { height: '10px' } }),
          h('button', { type: 'button', style: styles.button, onClick: () => setAdvancedOpen((v) => !v) }, advancedOpen ? '收起高级设置' : '高级设置（SMTP 服务器/端口/加密方式、核心路径）'),
          advancedOpen ? h('div', { style: { marginTop: '10px' } },
            h('div', { style: styles.row },
              field('SMTP 服务器',
                h('input', { style: styles.input, value: emailDraft.smtpHost, disabled: emailBusy, placeholder: 'smtp.gmail.com', onChange: (e) => setEmailDraft((d) => ({ ...d, smtpHost: e.target.value })) })),
              field('端口',
                h('input', { style: styles.input, value: emailDraft.smtpPort, disabled: emailBusy, placeholder: '465', onChange: (e) => setEmailDraft((d) => ({ ...d, smtpPort: e.target.value })) })),
              field('加密方式',
                h('select', { style: styles.input, value: emailDraft.smtpSecurity, disabled: emailBusy, onChange: (e) => setEmailDraft((d) => ({ ...d, smtpSecurity: e.target.value })) },
                  h('option', { value: 'ssl' }, 'ssl（默认，465）'),
                  h('option', { value: 'starttls' }, 'starttls（587）'),
                  h('option', { value: 'none' }, 'none（不加密）'))),
            ),
            h('div', { style: styles.hint }, '默认使用 smtp.gmail.com:465（ssl）。'),
            h('div', { style: styles.row },
              field('核心配置文件路径（留空 = 插件目录上一级的 config.json）',
                h('input', { style: styles.input, value: pathsDraft.coreConfigPath, disabled: !writable || busy || emailBusy, placeholder: '留空自动探测', onChange: (e) => setPathsDraft((p) => ({ ...p, coreConfigPath: e.target.value })) })),
              field('Python 解释器（留空 = python）',
                h('input', { style: styles.input, value: pathsDraft.pythonPath, disabled: !writable || busy || emailBusy, placeholder: 'python', onChange: (e) => setPathsDraft((p) => ({ ...p, pythonPath: e.target.value })) })),
            ),
            h('button', { type: 'button', style: styles.button, disabled: !writable || busy || emailBusy, onClick: savePaths }, '保存路径设置'),
            h('div', { style: styles.hint }, '路径设置保存在本插件的配置里（属于 DSH profile 配置）。保存后会自动重新读取邮件设置。'),
          ) : null,
        ),
      )
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.slots.inject('plugins.row.config', () => ctx.slots.register({
          name: 'plugins.row.config',
          key: 'dsh-muse-dispatch#muse-dispatch',
          order: 5,
        }, (props) => h(Page, { ...props, clientCtx: ctx })))
      },
    }
  },
})
