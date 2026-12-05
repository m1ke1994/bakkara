<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import LoginScreen from './LoginScreen.vue'

const api = import.meta.env.VITE_API_BASE_URL ?? (import.meta.env.PROD ? '' : 'http://127.0.0.1:8010')
const authChecked = ref(false)
const authenticated = ref(false)
const authRequired = ref(true)
const loginError = ref('')
const snapshot = ref(null)
const connectionError = ref('')
const historyError = ref('')
const history = ref([])
const total = ref(0)
const offset = ref(0)
const limit = 100
const historyLoading = ref(false)
const refreshing = ref(false)
let timer = null
let stopped = false
let stateController = null
let historyController = null
let generation = 0
let lastArchive = null
const stats = computed(() => snapshot.value?.statistics)
const monitor = computed(() => snapshot.value?.monitor)
const stateNames = {
  STARTING: 'Запуск', RUNNING: 'Сканирование', RECOVERING: 'Восстановление',
  ACCESS_REQUIRED: 'Требуется доступ', WAITING_ACCESS: 'Проверка доступа',
}
const statusText = computed(() => connectionError.value ? 'Нет связи' : stateNames[monitor.value?.status] || 'Подключение')
const online = computed(() => !connectionError.value && monitor.value?.status === 'RUNNING' && monitor.value?.observer_alive && !monitor.value?.archive_error)
const page = computed(() => Math.floor(offset.value / limit) + 1)
const pages = computed(() => Math.max(1, Math.ceil(total.value / limit)))
const statCards = computed(() => [
  ['Раздач за всё время', stats.value?.confirmed_games], ['Проверено', stats.value?.checked_count],
  ['WIN', stats.value?.wins], ['LOSE', stats.value?.losses],
  ['Текущая серия LOSE', stats.value?.current_lose_streak], ['Макс. серия LOSE', stats.value?.max_lose_streak],
])
const fmt = value => value == null ? '—' : Number(value).toLocaleString('ru-RU')
const date = value => { if (!value) return '—'; const d = new Date(value); return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString('ru-RU') }
const red = suit => ['♥', '♦'].includes(suit)
function cancelPolls() {
  generation++
  clearTimeout(timer)
  stateController?.abort()
  historyController?.abort()
  stateController = null
  historyController = null
  refreshing.value = false
  historyLoading.value = false
}
function signOutLocal() {
  cancelPolls()
  authenticated.value = false
  snapshot.value = null
  history.value = []
  total.value = 0
  offset.value = 0
  lastArchive = null
}
async function request(path, options = {}) {
  const response = await fetch(api + path, { credentials: 'same-origin', cache: 'no-store', ...options })
  if (response.status === 401) { signOutLocal(); throw new Error('Войдите в панель') }
  if (!response.ok) throw new Error(`Ошибка сервера (${response.status})`)
  return response.json()
}
async function authCheck() {
  try {
    const data = await request('/api/auth/me')
    authRequired.value = data.required
    authenticated.value = data.authenticated
    loginError.value = ''
    authChecked.value = true
    if (authenticated.value) await refresh()
  } catch (error) { loginError.value = error.message; authChecked.value = true }
}
async function loadHistory(next = offset.value) {
  if (historyLoading.value || !authenticated.value) return
  const epoch = generation
  historyLoading.value = true
  historyError.value = ''
  const controller = new AbortController()
  historyController = controller
  const timeout = setTimeout(() => controller.abort(), 15000)
  try {
    const data = await request(`/api/history?limit=${limit}&offset=${Math.max(0, next)}`, { signal: controller.signal })
    if (epoch !== generation) return
    history.value = data.items || []
    total.value = data.total || 0
    offset.value = data.offset || 0
  } catch (error) { if (epoch === generation) historyError.value = error.name === 'AbortError' ? 'История не загрузилась вовремя' : error.message }
  finally { clearTimeout(timeout); if (epoch === generation) { historyLoading.value = false; historyController = null } }
}
async function refresh() {
  if (refreshing.value || stopped || !authenticated.value) return
  clearTimeout(timer)
  const epoch = generation
  refreshing.value = true
  const controller = new AbortController()
  stateController = controller
  const timeout = setTimeout(() => controller.abort(), 12000)
  try {
    const data = await request('/api/state', { signal: controller.signal })
    if (epoch !== generation) return
    snapshot.value = data
    connectionError.value = ''
    if (data.statistics && offset.value === 0 && data.monitor?.archive_updated_at !== lastArchive && !historyLoading.value) {
      await loadHistory(0)
      if (epoch === generation && !historyError.value) lastArchive = data.monitor.archive_updated_at
    }
  } catch (error) { if (epoch === generation) connectionError.value = error.name === 'AbortError' ? 'Сервер не ответил вовремя' : error.message }
  finally {
    clearTimeout(timeout)
    if (epoch === generation) {
      refreshing.value = false
      stateController = null
      if (!stopped && authenticated.value) timer = setTimeout(refresh, 5000)
    }
  }
}
async function authorized() { authenticated.value = true; loginError.value = ''; await refresh() }
async function logout() {
  try { await request('/api/auth/logout', { method: 'POST' }); signOutLocal() }
  catch (error) { connectionError.value = error.message }
}
onMounted(authCheck)
onUnmounted(() => { stopped = true; cancelPolls() })
</script>

<template>
  <div v-if="!authChecked" class="monitor-loading">Подключение к панели…</div>
  <LoginScreen v-else-if="!authenticated" :api="api" :initial-error="loginError" @authorized="authorized" />
  <main v-else class="monitor-shell">
    <header class="monitor-header">
      <div><p class="eyebrow">BAKKARA / НАБЛЮДЕНИЕ</p><h1>Статистика раздач</h1><p class="muted">Вторая масть игрока · расчёт по подтверждённым картам</p></div>
      <div class="head-actions"><span class="connection" :class="{ online }"><i/>{{ statusText }}</span><button v-if="authRequired" @click="logout">Выйти</button></div>
    </header>
    <section class="monitor-panel status-panel">
      <div><p class="eyebrow">СОСТОЯНИЕ СКАНЕРА</p><strong>{{ monitor?.detail || 'Ожидание данных' }}</strong><p v-if="connectionError || monitor?.archive_error" class="error-text">{{ connectionError || 'Ошибка чтения архива: ' + monitor.archive_error }}. Последние данные могут быть устаревшими.</p></div>
      <div class="metadata"><span>Последняя раздача: <b>{{ date(stats?.last_at) }}</b></span><span>Начало доступной истории: <b>{{ date(stats?.first_at) }}</b></span><span>Текущая игра: <b>{{ snapshot?.current?.round_number || '—' }}</b></span><span>Восстановлений с запуска процесса: <b>{{ fmt(monitor?.restarts) }}</b></span></div>
    </section>
    <section class="stat-grid" aria-label="Накопительная статистика">
      <article v-for="(item, i) in statCards" :key="item[0]" class="monitor-panel stat" :class="{ important: i === 5 }"><span>{{ item[0] }}</span><strong>{{ fmt(item[1]) }}</strong></article>
    </section>
    <section class="monitor-panel summary">
      <div><p class="eyebrow">ИТОГ ПО ПОЛНОЙ ИСТОРИИ</p><strong class="stat-big">{{ stats?.win_rate == null ? '—' : stats.win_rate.toLocaleString('ru-RU') + '%' }}</strong><p class="muted">Доля WIN по подтверждённым парам · разрывов {{ fmt(stats?.gap_count) }}</p></div>
      <p class="muted">Первая запись и разрывы не считаются LOSE. Статистика не сбрасывается при перезапуске браузера или панели. История рассчитывается по сохранённым данным, без реальных ставок.</p>
    </section>
    <section class="monitor-panel">
      <h2>Серии поражений за всё время</h2>
      <div v-if="stats?.histogram?.length" class="table-scroll"><table><thead><tr><th>LOSE подряд</th><th>Всего серий</th><th>Завершились WIN</th><th>Прерваны пропуском</th><th>Текущая</th></tr></thead><tbody><tr v-for="row in stats.histogram" :key="row.length"><td>{{ row.length }}</td><td>{{ fmt(row.count) }}</td><td>{{ fmt(row.closed_by_win) }}</td><td>{{ fmt(row.interrupted) }}</td><td>{{ row.open ? 'Да' : '—' }}</td></tr></tbody></table></div>
      <p v-else class="muted">Подтверждённых серий пока нет.</p>
    </section>
    <section class="monitor-panel">
      <div class="history-title"><div><h2>История игр</h2><p class="muted">Показано {{ history.length }} из {{ fmt(total) }} · страница {{ page }} / {{ pages }}</p></div><div class="pager"><button :disabled="historyLoading || offset===0" @click="loadHistory(offset-limit)">Назад</button><button :disabled="historyLoading || offset+limit>=total" @click="loadHistory(offset+limit)">Далее</button><button :disabled="historyLoading" @click="loadHistory(0)">Последние</button></div></div>
      <p v-if="historyError" class="error-text">{{ historyError }}</p>
      <div class="table-scroll"><table><thead><tr><th>Время</th><th>Игра</th><th>Карты игрока</th><th>Расчётная масть</th><th>Результат</th><th>Серия LOSE</th></tr></thead><tbody><tr v-for="row in history" :key="row.game_id"><td>{{ date(row.at) }}</td><td><b>№{{ row.round_number || '—' }}</b><small>{{ row.game_id }}</small></td><td><span v-for="(card,i) in row.cards" :key="i" class="playing-card" :class="{ red:red(card.suit) }">{{ card.rank }}{{ card.suit }}</span></td><td><span class="suit" :class="{ red:red(row.predicted_suit) }">{{ row.predicted_suit || '—' }}</span><small v-if="row.source_round_number">из №{{ row.source_round_number }}</small></td><td><span :class="['result',row.result.toLowerCase()]">{{ row.result === 'GAP' ? 'Нет пары' : row.result }}</span></td><td>{{ row.lose_streak ?? '—' }}</td></tr><tr v-if="!history.length"><td colspan="6" class="muted">{{ historyLoading ? 'Загрузка…' : 'Нет записей' }}</td></tr></tbody></table></div>
    </section>
    <footer>Обновление статистики примерно каждые 20 секунд · время в часовом поясе браузера</footer>
  </main>
</template>

<style scoped>
.monitor-shell{max-width:1280px;margin:auto;padding:28px 20px 40px;color:#e5e7eb;display:grid;gap:16px;box-sizing:border-box;font-family:system-ui,sans-serif}.monitor-header{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap}.monitor-shell h1{font-size:clamp(26px,4vw,36px);line-height:1.15;margin:6px 0}.monitor-shell h2{font-size:19px;margin:0 0 12px;color:#f8fafc}.monitor-shell p{margin:5px 0;line-height:1.5}.eyebrow{font-size:11px;letter-spacing:.12em;font-weight:700;color:#94a3b8}.muted{color:#a1a1aa;font-size:13px}.monitor-panel{border:1px solid #29313e;background:#151b25;border-radius:12px;padding:18px;min-width:0}.head-actions,.pager{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.connection{display:inline-flex;align-items:center;gap:8px;border:1px solid #654e31;color:#fbbf24;padding:8px 12px;border-radius:8px;font-size:13px}.connection i{display:inline-block;width:8px;height:8px;border-radius:50%;background:currentColor}.connection.online{color:#86efac;border-color:#24533b}.monitor-shell button{border:1px solid #3c4656;background:#202936;color:#e5e7eb;padding:8px 12px;border-radius:8px;cursor:pointer;font:inherit;font-size:13px}.monitor-shell button:disabled{opacity:.42;cursor:default}.monitor-shell button:focus-visible{outline:2px solid #93c5fd;outline-offset:3px}.status-panel,.summary{display:grid;grid-template-columns:1.2fr 1fr;gap:20px;align-items:center}.metadata{display:grid;gap:7px;color:#a1a1aa;font-size:13px}.metadata b{color:#e5e7eb;font-weight:600}.stat-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}.stat{display:grid;gap:8px}.stat span{font-size:13px;color:#a1a1aa}.stat strong,.stat-big{font-size:clamp(25px,4vw,36px);font-weight:650;font-variant-numeric:tabular-nums;line-height:1.2}.stat.important{border-color:#9f5959}.stat.important strong{color:#fca5a5}.table-scroll{overflow:auto;max-height:620px}.monitor-shell table{width:100%;border-collapse:collapse;font-size:13px;color:#e5e7eb;white-space:nowrap;table-layout:auto}.monitor-shell th,.monitor-shell td{padding:10px 12px;text-align:left;border-bottom:1px solid #29313e}.monitor-shell th{font-weight:600;color:#a1a1aa;background:#151b25;position:sticky;top:0;z-index:1}.monitor-shell tbody tr:last-child td{border-bottom:0}.monitor-shell small{display:block;color:#a1a1aa;font-size:11px}.playing-card{display:inline-block;color:#111827;background:#f8fafc;border:1px solid #cbd5e1;border-radius:5px;min-width:28px;text-align:center;padding:5px 4px;margin-right:4px;font-weight:700}.playing-card.red{color:#b91c1c}.suit{font-size:19px}.suit.red{color:#fca5a5}.result{font-weight:650}.result.win{color:#86efac}.result.lose,.error-text{color:#fca5a5}.result.gap{color:#a1a1aa}.history-title{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px}.history-title h2{margin-bottom:4px}.monitor-shell footer,.monitor-loading{color:#a1a1aa;text-align:center;font-size:12px;padding:12px}.monitor-loading{padding:48px}@media(max-width:700px){.monitor-shell{padding:16px 10px 28px}.stat-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.status-panel,.summary{grid-template-columns:1fr;gap:12px}.monitor-panel{padding:14px}.monitor-header{gap:10px}}
</style>
