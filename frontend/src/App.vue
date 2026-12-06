<script setup>
import StakePlanner from './StakePlanner.vue'
import MarkerAnalysis from './MarkerAnalysis.vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { shouldApplySnapshot } from './stateVersion.js'

const api = import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:8010'
const scanResultNames = {
  SCANNING: '\u0421\u043a\u0430\u043d\u0438\u0440\u0443\u0435\u0442\u0441\u044f',
  CARDS_CONFIRMED: '\u041a\u0430\u0440\u0442\u044b \u0441\u0447\u0438\u0442\u0430\u043d\u044b, \u0437\u0430\u0432\u0435\u0440\u0448\u0435\u043d\u0438\u0435 \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u043e',
  CARDS_FOUND: '\u041a\u0430\u0440\u0442\u044b \u0441\u0447\u0438\u0442\u0430\u043d\u044b',
  CARDS_NOT_FOUND: '\u041a\u0430\u0440\u0442\u044b \u043d\u0435 \u043e\u0431\u043d\u0430\u0440\u0443\u0436\u0435\u043d\u044b',
  PLAYER_FIELD_NOT_FOUND: '\u041f\u043e\u043b\u0435 \u0418\u0433\u0440\u043e\u043a\u0430 \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u043e',
  PLAYER_CARDS_CONTAINER_NOT_FOUND: '\u041d\u0435\u0442 \u043a\u043e\u043d\u0442\u0435\u0439\u043d\u0435\u0440\u0430 \u043a\u0430\u0440\u0442 \u0418\u0433\u0440\u043e\u043a\u0430',
  SCAN_TIMEOUT: 'Время ожидания карт истекло — сканирование продолжается',
  CARDS_UNCONFIRMED: '\u0427\u0430\u0441\u0442\u044c \u0441\u043b\u043e\u0442\u043e\u0432 \u043d\u0435 \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u0430',
  NAVIGATION_ERROR: '\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u043e\u0442\u043a\u0440\u044b\u0442\u044c \u0441\u0442\u0440\u0430\u043d\u0438\u0446\u0443',
  HISTORY_ERROR: '\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u0441\u043e\u0445\u0440\u0430\u043d\u0438\u0442\u044c \u0440\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442',
}
const scanResultName = value => scanResultNames[value] || value || '\u2014'
const state = ref({ state_epoch: '', state_version: 0, backend: 'CHECKING', browser: 'STOPPED', authorization: 'UNKNOWN', diagnostic: '', events: [], observation: { status: 'STOPPED', current: null, history: [], games: [] } })
const busy = ref(false)
const probingMarket = ref(false)
const marketProbe = ref(null)
const live = computed(() => state.value.live || { mode: 'DEMO', step: 1 })
async function changeMode(mode) {
  if (busy.value || observing.value) return
  busy.value = true
  try {
    const response = await fetch(`${api}/api/mode`, { method: 'PUT',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode }) })
    const payload = await response.json()
    if (!response.ok) throw new Error(payload.detail || 'Не удалось сменить режим')
    applySnapshot(payload)
    error.value = ''
  } catch (exception) { error.value = exception.message || 'Не удалось сменить режим' }
  finally { busy.value = false }
}
async function changeCouponTestFilter(enabled) {
  if (busy.value || observing.value) return
  busy.value = true
  try {
    const response = await fetch(`${api}/api/live/coupon-test-filter`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    })
    const next = await response.json()
    if (!response.ok) throw new Error(next.detail || 'Не удалось изменить тестовый фильтр')
    applySnapshot(next)
    error.value = ''
  } catch (exception) { error.value = exception.message || 'Не удалось изменить тестовый фильтр' }
  finally { busy.value = false }
}
async function setFirstRoundTest(enabled, suit) {
  if (busy.value || observing.value) return
  busy.value = true
  try {
    const response = await fetch(`${api}/api/live/first-round-test`, {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled, suit}),
    })
    const next = await response.json()
    if (!response.ok) throw new Error(next.detail || 'Не удалось изменить тестовый режим')
    applySnapshot(next)
    error.value = ''
  } catch (exception) { error.value = exception.message || 'Ошибка тестового режима' }
  finally { busy.value = false }
}
async function probeCanvasMarket() {
  if (busy.value || observing.value || probingMarket.value) return
  probingMarket.value = true
  marketProbe.value = null
  try {
    const response = await fetch(api + '/api/market/probe', {method:'POST'})
    const data = await response.json()
    if (!response.ok) throw new Error(data.detail || 'Проверка Canvas не удалась')
    marketProbe.value = data
    error.value = ''
  } catch (err) {
    error.value = err.message || 'Ошибка Canvas'
  } finally { probingMarket.value = false }
}
const error = ref('')
const cycle18 = computed(() => state.value.cycle18 || {})
const strategyChoice = ref('n18')
const entryLossesChoice = ref(3)
const strategyTouched = ref(false)
const strategyNotice = ref('')
const strategyInfo = computed(() => state.value.strategy || {})
const activeStrategy = computed(() => cycle18.value.session_active
  ? cycle18.value.strategy : (strategyInfo.value.selected || 'n18'))
const activeEntryThreshold = computed(() => Number(cycle18.value.session_active
  ? cycle18.value.entry_losses ?? 0 : strategyInfo.value.entry_losses ?? 0))
const strategyLabel = computed(() => activeStrategy.value === 'markers_2_3_to_3_2'
  ? 'Ставка по маркерам' : activeStrategy.value === 'vote_3_10_24_31_40_after_3_losses'
  ? 'Стратегия №8 · вход после 3 LOSE' : activeStrategy.value === 'second_player_card'
  ? 'Вторая карта · масть N−1' : activeStrategy.value === 'n18'
  ? 'Цикл N−18' : activeStrategy.value === 'facecards_53'
    ? '53%' : activeStrategy.value === 'hot_suits_8_spread_6'
    ? 'Частые масти · 8 раздач / разница ≥6' : activeStrategy.value.endsWith('_draw_diamond_12')
      ? 'Голосование + ничья ♦ / пропуск 12' : activeStrategy.value === 'vote_3_10_24_31_40_step3_reverse'
        ? 'Стратегия 5 · обратный 3-й шаг' : 'Голосование N−3/10/24/31/40')
const strategyShortLabel = computed(() => activeStrategy.value === 'markers_2_3_to_3_2' ? 'маркеры'
  : activeStrategy.value === 'vote_3_10_24_31_40_after_3_losses' ? 'стратегия 8'
  : activeStrategy.value === 'second_player_card' ? 'вторая карта'
  : activeStrategy.value === 'n18' ? 'цикл 18'
  : activeStrategy.value === 'facecards_53' ? '53%'
  : activeStrategy.value === 'hot_suits_8_spread_6' ? 'частые масти'
  : activeStrategy.value === 'vote_3_10_24_31_40_step3_reverse' ? 'стратегия 5' : '5 циклов')
const entryThresholdStrategy = computed(() => strategyChoice.value === 'second_player_card')
const entryLossesValid = computed(() =>
  !entryThresholdStrategy.value || (Number.isInteger(entryLossesChoice.value)
    && entryLossesChoice.value >= 0 && entryLossesChoice.value <= 30))
const strategyDirty = computed(() =>
  strategyChoice.value !== (strategyInfo.value.selected || 'n18')
  || (entryThresholdStrategy.value
      && entryLossesChoice.value !== Number(strategyInfo.value.entry_losses ?? 0)))
function chooseStrategy() {
  strategyTouched.value = true
  strategyNotice.value = ''
  if (entryThresholdStrategy.value) {
    entryLossesChoice.value = strategyChoice.value === strategyInfo.value.selected
      ? Number(strategyInfo.value.entry_losses ?? 3) : 3
  }
}
const strategyOptions = [
  { id: 'markers_2_3_to_3_2', label: 'Ставка по маркерам', detail: 'Только 2/3 → 3/2 в двух последовательных завершённых раздачах; масть второй карты игрока второй раздачи; проверка следующей раздачи.' },
  { id: 'n18', label: 'Цикл N−18', detail: 'Один источник · 20 подтверждённых раздач для подготовки' },
  { id: 'vote_3_10_24_31_40', label: 'Голосование N−3/10/24/31/40', detail: 'Пять голосов · 40 подтверждённых раздач для подготовки' },
  { id: 'second_player_card', label: 'Вторая карта · масть N−1', detail: 'Прогноз: масть второй карты Игрока предыдущей раздачи. Введите, сколько подряд подтверждённых виртуальных LOSE ждать до LIVE-входа. После WIN ожидание начинается заново.' },
  { id: 'vote_3_10_24_31_40_draw_diamond_12', label: 'Голосование + ничья ♦ / пропуск 12', detail: 'После подтверждённой ничьей с ♦ у Игрока не ставить в 12 следующих раздачах; новые ничьи внутри паузы не продлевают её' },
  { id: 'hot_suits_8_spread_6', label: 'Частые масти · 8 раздач / разница ≥6', detail: 'Без таблицы преобразования: 8 подряд финальных рук Игрока, сумма фактических мастей, разброс ≥6. Иначе пропуск, шаг догона сохраняется.' },
  { id: 'vote_3_10_24_31_40_step3_reverse', label: 'Стратегия 5 · обратный 3-й шаг', detail: 'После двух подтверждённых LOSE на третьем шаге: таблица[прогноз шага 3 + прогноз шага 2]. С четвёртого шага — обычное голосование N−3/10/24/31/40. Подготовка 40 рук.' },
  { id: 'vote_3_10_24_31_40_after_3_losses', label: 'Стратегия №8 · вход после 3 LOSE', detail: 'Голосование N−3/10/24/31/40. Ожидаем 3 подтверждённых виртуальных LOSE, затем максимум 9 денежных шагов. После WIN ожидание начинается снова. После 9 LOSE — остановка.' },
  { id: 'facecards_53', label: '53%', detail: 'Одна A/K/Q/J из предыдущей руки Игрока; зеркало выходной масти для средней из трёх; пропуск 4 после ничьей; прогрев 40.' },
]
const sourceDescription = forecast => (forecast?.source_round_numbers || [forecast?.source_round_number])
  .filter(Boolean).map(number => '№' + number).join(', ') || '—'
const votesDescription = forecast => (forecast?.votes || [])
  .map(vote => 'N−' + vote.offset + ': ' + (Array.isArray(vote.cards)
    ? vote.cards.map(s => suits[s]?.[0] || '—').join('')
    : suits[vote.suit]?.[0] || '—')).join(' · ')
const hotCountsDescription = forecast => {
  const c = forecast?.suit_counts
  if (!c) return '—'
  return ['hearts', 'diamonds', 'clubs', 'spades']
    .map(s => (suits[s]?.[0] || '—') + ' ' + (c[s] ?? 0)).join(' · ')
}
const missingSourcesDescription = forecast => (forecast?.missing_sources || [])
  .map(source => `N−${source.offset} = №${source.round_number}: ${source.reason}`)
  .join('; ') || 'Нет неподтверждённых источников'
const forecastUnavailableTitle = forecast => {
  if (activeStrategy.value === 'facecards_53' && forecast?.pause_remaining) return 'Пауза после ничьей X'
  if (activeStrategy.value === 'facecards_53' && forecast?.provisional_suit) return 'Ожидаем исходы Банкира'
  if (forecast?.entry_paused) return 'Прогноз есть · денежный вход запрещён'
  if (forecast?.filter_paused) return 'Фильтр: пропуск ставки'
  if (forecast?.missing_sources?.length) return 'Ожидаем подтверждения источника'
  if (forecast?.skip_reason) return 'Пропуск по условиям стратегии'
  return 'Прогноз пока недоступен'
}
const forecastUnavailableDescription = forecast => {
  if (forecast?.entry_paused) return forecast.reason || 'Ожидаем подтверждённые виртуальные LOSE'
  if (forecast?.filter_paused) return forecast.reason || 'Действует пауза фильтра'
  if (forecast?.missing_sources?.length) return missingSourcesDescription(forecast)
  // A fully verified 8-hand window with spread < 6 is a SKIP, not missing data.
  return forecast?.skip_reason || 'Ждём финальные карты предыдущих раздач'
}

const cycleStats = computed(() => cycle18.value.statistics || {})
const eightGate = computed(() => cycle18.value.strategy_eight || null)
const entryGate = computed(() => cycle18.value.session_active ? cycle18.value.entry_gate || null : null)
const entryGatePhase = computed(() => ({ WAITING: 'Ожидаем виртуальные LOSE', BETTING: 'LIVE-вход разрешён', EXHAUSTED: 'Ряд исчерпан: ставки остановлены', BLOCKED: 'Расхождение результатов: ставки заблокированы' }[entryGate.value?.phase] || 'Настройка ожидает запуска'))
const eightPhaseLabel = computed(() => ({ WAITING: 'Ожидаем виртуальные LOSE', BETTING: 'Вход разрешён', EXHAUSTED: 'Лимит 9 шагов исчерпан', BLOCKED: 'Несовпадение LIVE-истории: блокировка' }[eightGate.value?.phase] || 'Ожидание'))
const currentForecast = computed(() => cycle18.value.ready
  ? cycle18.value.live_preview?.find(item => item.phase === 'CURRENT') : null)
const nextForecast = computed(() => cycle18.value.ready
  ? cycle18.value.live_preview?.find(item => item.phase === 'NEXT') : null)
// Read-only outcomes: the selected strategy and the backend provide all WIN/LOSE data.
const verifiedPredictionRows = computed(() => (cycle18.value.recent || [])
  .filter(item => ['WIN', 'LOSE'].includes(item.result)))
const HISTORY_LIMIT = 100
const HISTORY_PAGE_SIZE = 100
const historyRows = ref([])
const historyLoaded = ref(false)
const historyLoading = ref(false)
const historyVisibleCount = ref(HISTORY_PAGE_SIZE)
const historySearch = ref('')
watch(historySearch, () => { historyVisibleCount.value = HISTORY_PAGE_SIZE })
const fullHistory = computed(() => historyLoaded.value
  ? historyRows.value : (state.value.observation?.history || []))
const latest53Hand = computed(() => fullHistory.value[0] || null)
const cardLine = cards => (cards || []).map(card => `${card.rank}${suits[card.suit]?.[0] || ''}`).join(' ') || 'ожидаем карты'
const markerMode = computed(() => activeStrategy.value === 'markers_2_3_to_3_2')
const showBanker = computed(() => markerMode.value || activeStrategy.value === 'facecards_53')
const bankerCount = item => item.banker_hand_final ? item.banker_cards?.length : item.banker_final_count
const handMarker = item => item.player_hand_final && item.final_snapshot_reverified
  && [2, 3].includes(item.player_cards?.length) && [2, 3].includes(bankerCount(item))
  ? `${item.player_cards.length}/${bankerCount(item)}` : null
const baccaratLabel = outcome => ({ PLAYER: 'Игрок', BANKER: 'Банкир', DRAW: 'X · ничья' }[outcome] || 'неизвестен')
const filteredHistory = computed(() => {
  const term = historySearch.value.trim().toLowerCase()
  return term ? fullHistory.value.filter(item =>
    String(item.round_number || '').includes(term)
    || String(item.game_id || '').toLowerCase().includes(term)
    || [...(item.player_cards || []), ...(item.banker_cards || [])].some(card =>
      (card.rank + (suits[card.suit]?.[0] || '')).toLowerCase().includes(term))
    || [item.forecast_suit, item.calculated_suit, item.bet_suit]
      .some(suit => suit && (suit.toLowerCase().includes(term)
        || (suits[suit]?.[0] || '').includes(term)))
  ) : fullHistory.value
})
const visibleHistory = computed(() => filteredHistory.value.slice(0, historyVisibleCount.value))
const historyOrderKey = item => String(item.observed_at || item.last_scanned_at || item.discovered_at || '')
async function refreshHistory(full = false) {
  if (historyLoading.value) return
  historyLoading.value = true
  try {
    // The initial request loads the complete archive. Regular updates read
    // only the newest 100 entries every 10 seconds.
    const isFull = full || !historyLoaded.value
    const response = await fetch(`${api}/api/history?limit=${isFull ? HISTORY_LIMIT : HISTORY_PAGE_SIZE}`)
    if (!response.ok) return
    const rows = await response.json()
    if (!Array.isArray(rows)) return
    if (isFull) {
      historyRows.value = rows
    } else {
      const merged = new Map(historyRows.value.map(item => [item.game_id, item]))
      for (const item of rows) merged.set(item.game_id, item)
      historyRows.value = [...merged.values()]
        .sort((a, b) => historyOrderKey(b).localeCompare(historyOrderKey(a))
          || String(b.discovered_at || '').localeCompare(String(a.discovered_at || '')))
        .slice(0, HISTORY_LIMIT)
    }
    historyLoaded.value = true
  } catch { /* Live state stays functional even if history API is temporarily unavailable. */ }
  finally { historyLoading.value = false }
}
function downloadHistoryCsv() {
  if (!fullHistory.value.length) return
  const columns = [
    ['Дата и время', item => item.observed_at || item.discovered_at],
    ['Номер раздачи', item => item.round_number],
    ['ID игры', item => item.game_id],
    ['Карты Игрока', item => (item.player_cards || []).map(card => card.rank + (suits[card.suit]?.[0] || '')).join(' ')],
    ['Карты Банкира', item => (item.banker_cards || []).map(card => card.rank + (suits[card.suit]?.[0] || '')).join(' ')],
    ['Игрок подтверждён', item => item.player_hand_final && item.final_snapshot_reverified ? 'Да' : 'Нет'],
    ['Банкир подтверждён', item => item.banker_hand_final ? 'Да' : 'Нет'],
    ['Количество карт Банкира', item => bankerCount(item) ?? ''],
    ['Основание количества', item => item.banker_count_evidence || ''],
    ['Маркер Игрок/Банкир', item => handMarker(item) || ''],
    ['Расчётная масть', item => suits[item.calculated_suit]?.[0] || ''],
    ['Масть прогноза', item => suits[item.forecast_suit]?.[0] || ''],
    ['Источник прогноза', item => item.forecast_source || ''],
    ['Стратегия', item => item.forecast_strategy || ''],
    ['Результат прогноза', item => item.forecast_result || ''],
    ['Масть LIVE-ставки', item => suits[item.bet_suit]?.[0] || ''],
    ['Шаг LIVE', item => item.bet_step ?? ''],
    ['Сумма LIVE', item => item.bet_amount || ''],
    ['Статус LIVE', item => item.bet_status || ''],
    ['Результат LIVE', item => item.bet_result || ''],
  ]
  const csvCell = value => {
    let text = String(value ?? '')
    if (/^[=+@\-\t\r]/.test(text)) text = "'" + text
    return '"' + text.replaceAll('"', '""') + '"'
  }
  const lines = [columns.map(([title]) => csvCell(title)).join(';'),
    ...fullHistory.value.map(item => columns.map(([, get]) => csvCell(get(item))).join(';'))]
  const blob = new Blob(['\uFEFF' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = 'bakkara-history-100.csv'
  anchor.click()
  URL.revokeObjectURL(url)
}
const outcomesById = computed(() => {
  const outcomes = new Map()
  for (const result of cycle18.value.recent || []) outcomes.set(result.target_game_id, result)
  return outcomes
})
const outcomeFor = gameId => cycle18.value.ready ? outcomesById.value.get(gameId) : null
const outcomeLabel = result => result === 'WIN' || result === 'LOSE' ? result : result === 'PENDING' ? 'Ожидаем итог' : '—'
const badge = value => String(value || 'UNKNOWN').toLowerCase().replaceAll('_', '-')
const running = computed(() => !['STOPPED', 'ERROR'].includes(state.value.browser))
const observing = computed(() => !['STOPPED', 'ERROR'].includes(state.value.observation?.status))
const canObserve = computed(() => ['AUTHORIZED', 'TEMPORARILY_UNCONFIRMED'].includes(state.value.authorization))
const names = {
  backend: { CHECKING: 'Проверяется', OK: 'Работает', OFFLINE: 'Недоступен' },
  browser: { ACCESS_DENIED: 'Доступ запрещён сайтом', STOPPED: 'Остановлен', STARTING: 'Запускается', WAITING_AUTH: 'Ожидает входа', AUTHORIZED: 'Авторизован', AUTH_TEMPORARY: 'Проверяем вход', AUTH_LOST: 'Требуется вход', AUTH_CHECK_ERROR: 'Ошибка проверки входа', ERROR: 'Ошибка' },
  authorization: { ACCESS_DENIED: 'Доступ запрещён сайтом', UNKNOWN: 'Не проверена', UNCONFIRMED: 'Ожидает подтверждения', AUTHORIZED: 'Подтверждена', TEMPORARILY_UNCONFIRMED: 'Временно не подтверждена', AUTH_LOST: 'Потеряна', CHECK_ERROR: 'Ошибка проверки', AUTH_CHECK_ERROR: 'Ошибка проверки' },
  observation: { ACCESS_DENIED: 'Доступ запрещён сайтом', STOPPED: 'Остановлено', WAITING_AUTH: 'Ожидает авторизации', AUTH_TEMPORARY: 'Временно приостановлено', AUTH_LOST: 'Требуется проверить вход', AUTH_CHECK_ERROR: 'Повторная проверка входа', WAITING_GAME: 'Поиск игры', PAGE_LOADING: 'Загрузка игры', GAME_OPENED: 'Игра открыта', WAITING_CARDS: 'Ожидание карт Игрока', TWO_CARDS_VISIBLE: 'Обнаружены две карты', THREE_CARDS_VISIBLE: 'Обнаружены три карты', ROUND_FINISHED: 'Игра завершена', RETURNING_TO_LIST: 'Возврат к списку', NAVIGATION_ERROR: 'Ошибка перехода', DOM_ERROR: 'Ошибка чтения страницы', HISTORY_ERROR: 'Ошибка сохранения истории', ERROR: 'Ошибка' },
  level: { INFO: 'Информация', WARNING: 'Предупреждение', ERROR: 'Ошибка' },
}
Object.assign(names.observation, {
  WAITING_FOR_GAME: 'Ожидание игрового поля',
  WAITING_FOR_CARDS: 'Ожидание раскрытия карт',
  PARTIAL_CARDS: 'Раскрыта часть карт',
  CARDS_DETECTED: 'Карты обнаружены',
  WAITING_FOR_FINISH: 'Ожидание завершения раздачи',
  GAME_FINISHED: 'Раздача завершена',
  SAVED: 'Результат сохранён',
  INCOMPLETE: 'Неполный результат',
  RECOVERING: 'Восстановление после ошибки',
})
names.observation.CARDS_NOT_FOUND = 'Карты не обнаружены'
const label = (group, value) => names[group]?.[value] || value || '—'
const suits = { hearts: ['♥', 'черви'], diamonds: ['♦', 'бубны'], clubs: ['♣', 'трефы'], spades: ['♠', 'пики'] }
const predictionLabels = { WIN: 'WIN', LOSE: 'LOSE', PENDING: 'Ожидаем итог', UNKNOWN: 'Нет финальных карт', SKIPPED: 'Нет результата' }
const isRedSuit = suit => ['hearts', 'diamonds'].includes(suit)
function formatObservedAt(value) {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '—'
  return new Intl.DateTimeFormat('ru-RU', {
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }).format(date)
}

async function load() {
  try {
    const response = await fetch(`${api}/api/state`)
    if (!response.ok) throw new Error()
    applySnapshot(await response.json())
    error.value = ''
  } catch {
    state.value.backend = 'OFFLINE'
    error.value = 'Сервер недоступен. Проверьте, запущен ли backend.'
  }
}
let highestStateVersion = 0
function applySnapshot(next) {
  const version = Number(next?.state_version ?? 0)
  const nextEpoch = String(next?.state_epoch || '')
  const currentEpoch = String(state.value.state_epoch || '')
  if (!shouldApplySnapshot(version, highestStateVersion, nextEpoch, currentEpoch)) return false
  if (nextEpoch && currentEpoch && nextEpoch !== currentEpoch) highestStateVersion = 0
  highestStateVersion = version
  // Browser/observer commands return a smaller snapshot than /api/state.
  // Preserve the last confirmed backend strategy across such snapshots.
  if (!next.strategy && state.value.strategy) next.strategy = state.value.strategy
  if (!next.live && state.value.live) next.live = state.value.live
  state.value = next
  if (!strategyTouched.value && next.strategy?.selected) {
    strategyChoice.value = next.strategy.selected
    entryLossesChoice.value = Number(next.strategy.entry_losses ?? 3)
  }
  return true
}
async function command(path, method = 'POST') {
  busy.value = true
  try {
    const response = await fetch(`${api}${path}`, { method })
    if (!response.ok) throw new Error()
    applySnapshot(await response.json())
    error.value = ''
  } catch {
    error.value = 'Не удалось выполнить команду. Проверьте соединение с сервером.'
  } finally {
    busy.value = false
  }
}
async function saveStrategy() {
  if (busy.value || observing.value || !entryLossesValid.value) return
  busy.value = true
  strategyNotice.value = ''
  try {
    const response = await fetch(`${api}/api/strategy`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        strategy: strategyChoice.value,
        entry_losses: entryThresholdStrategy.value ? entryLossesChoice.value
          : strategyChoice.value === 'vote_3_10_24_31_40_after_3_losses' ? 3 : 0,
      }),
    })
    const payload = await response.json()
    if (!response.ok) throw new Error(payload.detail || 'Сервер отклонил выбор фильтра')
    state.value = { ...state.value, strategy: payload }
    strategyChoice.value = payload.selected
    entryLossesChoice.value = Number(payload.entry_losses ?? 0)
    strategyTouched.value = false
    strategyNotice.value = 'Фильтр сохранён на сервере. Следующий запуск сканирования применит его.'
    error.value = ''
    await load()
  } catch (exception) {
    error.value = exception.message || 'Не удалось сохранить фильтр на сервере'
  } finally {
    busy.value = false
  }
}
async function clearHistory() {
  if (!window.confirm('Удалить ВСЁ: карты, прогнозы, историю DEMO и LIVE-ставок, включая незавершённые ACCEPTED/UNKNOWN? Сканирование остановится, шаг сбросится на 1, режим станет DEMO. Это НЕ отменяет уже принятые ставки у букмекера.')) return
  await command('/api/observations', 'DELETE')
  historyRows.value = []
  historyLoaded.value = true
  await refreshHistory(true)
}
async function clearLogs() {
  await command('/api/logs', 'DELETE')
}
let timer
let historyTimer
onMounted(() => {
  load()
  refreshHistory(true)
  timer = window.setInterval(load, 500)
  historyTimer = window.setInterval(() => refreshHistory(), 10000)
})
onBeforeUnmount(() => {
  clearInterval(timer)
  clearInterval(historyTimer)
})
</script>

<template>
  <main>
    <header class="dashboard-header">
      <div><p class="eyebrow">BAKKARA / LIVE ANALYTICS</p><h1>Панель наблюдения <span class="header-spark">✦</span></h1><p>Карты Игрока, прогнозы выбранной стратегии и история раздач.</p></div>
      <nav class="quick-nav" aria-label="Разделы панели"><a href="#calculator">Калькулятор</a>
        <a href="#observation">Наблюдение</a>
        <a href="#forecasts">Прогнозы</a>
        <a href="#history">История</a>
        <a href="#marker-analysis">Маркеры</a>
        <a href="#events">События</a>
      </nav>
    </header>
    <section class="events" aria-label="Текущий режим работы">
      <div class="section-title"><h2>Режим: {{ live.mode }}</h2><span class="standalone-label">{{ live.mode === "DEMO" ? "Без денежных отправок" : "Реальный купон букмекера" }}</span></div>
      <p class="diagnostic">{{ live.mode === "DEMO" ? "Виртуальные прогнозы и расчёты без реальных ставок." : "LIVE может отправлять настоящие ставки. При неизвестном принятии ставки повторная отправка заблокирована." }}</p>
    </section>
    <section class="cards">
      <article><span>Сервер</span><strong :class="badge(state.backend)">{{ label('backend', state.backend) }}</strong></article>
      <article><span>Браузер</span><strong :class="badge(state.browser)">{{ label('browser', state.browser) }}</strong></article>
      <article><span>Авторизация</span><strong :class="badge(state.authorization)">{{ label('authorization', state.authorization) }}</strong></article>
    </section>
    <MarkerAnalysis :api="api" />
    <section class="events strategy-panel" aria-label="Выбор фильтра прогнозирования">
      <div class="section-title"><div><p class="eyebrow">СТРАТЕГИЯ / ФИЛЬТР</p><h2>Выберите алгоритм прогнозирования</h2></div><span class="standalone-label">На сервере: {{ strategyOptions.find(item => item.id === strategyInfo.selected)?.label || '—' }}</span></div>
      <div class="strategy-options" role="radiogroup" aria-label="Фильтр прогноза">
        <label v-for="option in strategyOptions" :key="option.id" class="strategy-option" :class="{ 'strategy-option-selected': strategyChoice === option.id }">
          <input v-model="strategyChoice" type="radio" name="forecast-strategy" :value="option.id" :disabled="busy || observing" @change="chooseStrategy" />
          <span><strong>{{ option.label }}</strong><small>{{ option.detail }}</small></span>
        </label>
      </div>
      <div v-if="entryThresholdStrategy" class="entry-gate-setting">
        <label for="strategy-entry-losses"><strong>LIVE-вход после подряд проигранных прогнозов</strong></label>
        <div class="entry-gate-setting-row">
          <input id="strategy-entry-losses" v-model.number="entryLossesChoice" type="number"
            inputmode="numeric" min="0" max="30" step="1" :disabled="busy || observing"
            @input="strategyTouched = true; strategyNotice = ''" />
          <span class="diagnostic">0 — вход без ожидания виртуальных LOSE; 1–30 — ждать указанное количество подряд подтверждённых виртуальных LOSE.</span>
        </div>
        <p v-if="!entryLossesValid" class="error">Введите целое число от 0 до 30.</p>
        <p class="diagnostic">Поражение считается только по прогнозу «Вторая карта · масть N−1» и подтверждённым картам Игрока, а не по любому исходу из истории. После принятого и подтверждённого LIVE WIN — повторное ожидание. Сохраните число и запустите сканирование.</p>
      </div>
      <div class="controls strategy-save-controls">
        <button :disabled="busy || observing || !strategyDirty || !entryLossesValid" @click="saveStrategy">Сохранить стратегию</button>
        <span class="diagnostic">{{ observing ? 'Сканирование активно: для смены фильтра сначала остановите его.' : (strategyDirty ? 'Выбор или порог изменён — нажмите «Сохранить стратегию».' : 'Настройка хранится в базе данных бэкенда.') }}</span>
      </div>
      <p v-if="strategyNotice" class="strategy-notice">{{ strategyNotice }}</p>
      <div v-if="activeStrategy === 'markers_2_3_to_3_2'" class="diagnostic" data-testid="marker-virtual-test">
        <p><strong>Однократная виртуальная проверка: 10 ₽, коэффициент 1,90.</strong> Отправка купонов не выполняется.</p>
        <p v-if="live.mode !== 'DEMO'">Для виртуальной проверки необходим режим DEMO. Реальная отправка для маркеров заблокирована.</p>
        <template v-else>
          <p v-if="!cycle18.marker_demo || cycle18.marker_demo.result === 'WAITING'">Поиск подтверждённой пары 2/3 → 3/2. Неподходящие игры пропускаются; лимита ожидания сигнала нет.</p>
          <p v-else>Раздачи {{ cycle18.marker_demo.source_round_numbers?.join(' → ') }} · цель №{{ cycle18.marker_demo.round_number }} · масть {{ suits[cycle18.marker_demo.suit]?.[0] || '—' }} · <strong>{{ cycle18.marker_demo.result }}</strong><span v-if="cycle18.marker_demo.net != null"> · виртуальный итог {{ cycle18.marker_demo.net }} ₽. Тест завершён, повторов в этой сессии нет.</span></p>
        </template>
      </div>
      <div v-if="activeStrategy === 'vote_3_10_24_31_40_after_3_losses'" class="diagnostic" data-testid="strategy-eight-status">
        <p><strong>Стратегия №8:</strong> {{ eightPhaseLabel }} · виртуальных LOSE: {{ eightGate?.virtual_losses ?? 0 }}/{{ eightGate?.required_losses ?? strategyInfo.entry_losses ?? 3 }} · следующий денежный шаг: {{ eightGate?.step ?? 1 }}/9.</p>
        <p>Режим {{ live.mode }} · учтённых денежных шагов: {{ eightGate?.wagers ?? 0 }} · WIN {{ eightGate?.wins ?? 0 }} · LOSE {{ eightGate?.losses ?? 0 }}. В DEMO шаги моделируются; в LIVE учитываются только принятые и подтверждённые ставки.</p>
        <p>Перед LIVE сохраните в калькуляторе ровно 9 сумм. После девятого LOSE новые ставки блокируются до ручной проверки.</p>
        <p v-if="live.mode === 'DEMO' && eightGate?.demo_plan_ready">ДЕМО, пересчёт по текущему сохранённому ряду: <strong>{{ eightGate.demo_profit }} ₽</strong>.</p>
        <p v-else-if="live.mode === 'DEMO'">ДЕМО-прибыль появится после сохранения в калькуляторе ровно 9 ставок.</p>
        <details v-if="eightGate?.recent_wagers?.length">
          <summary>Шаги стратегии №8 (последние {{ eightGate.recent_wagers.length }})</summary>
          <table class="history-table"><thead><tr><th>Раздача</th><th>Прогноз масти</th><th>Шаг</th><th>Сумма</th><th>Результат</th><th>Итог</th></tr></thead>
          <tbody><tr v-for="bet in eightGate.recent_wagers" :key="bet.game_id">
            <td>№{{ bet.round_number }}</td><td :class="isRedSuit(bet.predicted_suit) ? 'red-suit' : 'black-suit'">{{ suits[bet.predicted_suit]?.[0] || '—' }}</td><td>{{ bet.step }}/9</td><td>{{ bet.amount ? bet.amount + ' ₽' : '—' }}</td>
            <td :class="bet.result === 'WIN' ? 'win-text' : 'lose-text'">{{ bet.result }}</td>
            <td>{{ bet.delta ? bet.delta + ' ₽' : '—' }}</td>
          </tr></tbody></table>
        </details>
      </div>
      <div v-if="activeStrategy === 'second_player_card'" class="diagnostic" data-testid="second-card-entry-gate">
        <p><strong>Вторая карта · масть N−1:</strong> {{ entryGatePhase }} · порог {{ activeEntryThreshold }} LOSE · набрано {{ entryGate?.virtual_losses ?? 0 }}/{{ entryGate?.required_losses ?? activeEntryThreshold }} · следующий денежный шаг {{ entryGate?.step ?? 1 }}/{{ entryGate?.max_steps ?? '—' }}.</p>
        <p>При пороге 0 первый шаг доступен сразу после подтверждённого прогноза N−1; иначе — в следующей раздаче после достижения порога. При принятом LOSE — следующий шаг из сохранённого калькулятора; при подтверждённом WIN — сброс на ожидание. Неподтверждённые исходы не засчитываются, пропуск раздачи прерывает непрерывную серию ожидания. После исчерпания ряда ставки останавливаются.</p>
        <p v-if="activeEntryThreshold === 0">Порог 0: ожидание виртуальных LOSE отключено. Проверки прогноза и состояния ранее принятой ставки сохраняются.</p>
        <p>Историческая точность не гарантирует прибыль. Сначала проверьте логику в DEMO.</p>
      </div>
      <p v-if="activeStrategy === 'facecards_53'" class="diagnostic">53% — экспериментальная стратегия. При неизвестном итоге Банкира масть показывается только предварительно; сигнал и ставка ждут подтверждения четырёх исходов. Пропуски не считаются LOSE и не обнуляют шаг. Название не гарантирует точность.</p>
      <p v-if="activeStrategy === 'vote_3_10_24_31_40_step3_reverse'" class="diagnostic">Стратегия 5: после двух подтверждённых LOSE на 3-м шаге один раз преобразуем масти (текущий базовый прогноз + предыдущий базовый прогноз). Без подтверждений замена запрещена.</p>
      <p class="diagnostic">После сохранения запустите браузер и нажмите «Начать сканирование». Во время сканирования фильтр фиксирован. Виртуальное голосование продолжает работать в паузе. В LIVE пропуск блокирует ставки по стратегии. Тест с первой раздачи не является прогнозом стратегии.</p>
    </section>
    <section class="controls"><button :disabled="busy || running" @click="command('/api/browser/start')">Запустить браузер</button><button class="secondary" :disabled="busy || !running" @click="command('/api/browser/stop')">Остановить браузер</button></section>
    <p class="diagnostic">{{ state.diagnostic }}</p><p v-if="error" class="error">{{ error }}</p>
    <StakePlanner />
    <section class="events" id="live-mode-notice" aria-label="Режим работы">
      <div class="section-title"><h2>Режим работы</h2><span class="standalone-label">{{ live.mode }}</span></div>
      <div class="controls"><button type="button" :class="live.mode === 'DEMO' ? 'active-mode' : 'secondary'" :disabled="busy || observing || live.mode === 'DEMO'" @click="changeMode('DEMO')">ДЕМО</button><button type="button" :class="live.mode === 'LIVE' ? 'active-mode' : 'secondary'" :disabled="busy || observing || live.mode === 'LIVE'" @click="changeMode('LIVE')">LIVE</button></div>
      <div class="controls">
        <label class="diagnostic">
          <input type="checkbox" :checked="Boolean(live.coupon_test_filter)"
            :disabled="busy || observing" @change="changeCouponTestFilter($event.target.checked)" />
          Тест LIVE-купона: сначала коэффициент масти, затем сумма и «Сделать ставку»
        </label>
      </div>
      <div class="controls">
        <label class="diagnostic">
          <input type="checkbox" :checked="Boolean(live.warmup_test)"
            :disabled="busy || observing"
            @change="setFirstRoundTest($event.target.checked, live.test_suit || 'hearts')" />
          Тест с первой раздачи — без прогрева стратегий
        </label>
        <label class="diagnostic">Тестовая масть:
          <select :value="live.test_suit || 'hearts'" :disabled="busy || observing"
            @change="setFirstRoundTest(Boolean(live.warmup_test), $event.target.value)">
            <option value="hearts">♥ Черви</option>
            <option value="diamonds">♦ Бубны</option>
            <option value="clubs">♣ Трефы</option>
            <option value="spades">♠ Пики</option>
          </select>
        </label>
      </div>
      <p v-if="live.warmup_test" class="diagnostic">ТЕСТ: ближайшая предстоящая раздача; масть выбрана вручную, а не рассчитана стратегией. В LIVE бот использует обычный купон: коэффициент → сумма шага → «Сделать ставку». Прогнозы N−18 и N−3/10/24/31/40 продолжат подготовку отдельно.</p>
      <p v-if="live.coupon_test_filter" class="diagnostic">Тестовый фильтр включён. Для отправки используется текущий виртуальный RUB-режим БК. Если включена ставка в 1 клик, бот сначала отключает её, затем открывает обычный купон и проверяет введённую сумму.</p>
      <p v-if="live.mode === 'LIVE'" class="diagnostic">Раздача №{{ live.attempt?.round_number || '—' }} · {{ live.attempt?.signal_source === 'MANUAL_TEST' ? 'ТЕСТ (масть вручную)' : strategyLabel }} · Масть: {{ suits[live.attempt?.suit]?.[1] || '—' }} · Шаг: {{ live.step }} · Сумма: {{ live.attempt?.amount || '—' }} RUB · Купон: {{ live.attempt?.status || 'ожидание' }} · Принятие: {{ live.attempt?.status || '—' }} · Итог: {{ live.attempt?.result || '—' }}</p>
      <div class="controls">
        <button class="secondary" :disabled="busy || !running || observing || probingMarket" @click="probeCanvasMarket">
          {{ probingMarket ? 'Проверяем Canvas…' : 'Проверить рынок «Игрок получит карту»' }}
        </button>
        <span class="diagnostic">Для проверки вручную откройте ближайшую раздачу баккары и остановите наблюдение.</span>
      </div>
      <div v-if="marketProbe" class="diagnostic">
        <p>Результат: {{ marketProbe.status }} · Текстовых записей: {{ marketProbe.captureCount ?? 0 }} · Найдено мастей: {{ marketProbe.labels?.length ?? 0 }}</p>
        <p v-for="(entry,index) in marketProbe.labels || []" :key="index">{{ entry.text }}: x={{ Math.round(entry.x) }}, y={{ Math.round(entry.y) }} (Canvas-пиксели; пока не подтверждённая область клика)</p>
        <p v-if="!marketProbe.labels?.length">Текст мог быть нарисован изображением или до установки обработчика. Координаты автоматически не угадываются.</p>
      </div>
      <p class="diagnostic">LIVE использует RUB текущей сессии. При неизвестном статусе отправки повторная ставка блокируется.</p>
    </section>
    <section class="events observation" id="observation">
      <div class="section-title"><h2>Текущее наблюдение</h2><strong :class="badge(state.observation?.status)">{{ label('observation', state.observation?.status) }}</strong></div>
      <div class="controls"><button :disabled="busy || !canObserve || observing" @click="command('/api/observation/start')">Начать сканирование</button><button class="secondary" :disabled="busy || !observing" @click="command('/api/observation/stop')">Остановить сканирование</button></div>
      <p class="diagnostic">{{ state.observation?.diagnostic }}</p>
      <template v-if="state.observation?.current">
        <p>Позиция в списке: {{ state.observation.current.position }} · Время: {{ state.observation.current.time || '—' }} · Статус на сайте: {{ state.observation.current.site_status || 'Не удалось определить' }}</p>
         <p v-if="activeStrategy === 'facecards_53'">Счёт Игрок : Банкир — {{ state.observation.current.banker_hand_final ? `${state.observation.current.player_score} : ${state.observation.current.banker_score}` : 'ожидаем финальные карты' }} · Исход: {{ baccaratLabel(state.observation.current.baccarat_outcome) }}</p>
         <p v-else>Счёт Игрок : Банкир — {{ state.observation.current.player_score || '—' }} : {{ state.observation.current.banker_score || '—' }} · Результат: {{ scanResultName(state.observation.current.scan_result) }}</p>
        <p v-if="state.observation.current.round_timer_text !== undefined">
          Таймер раздачи: <strong>{{ state.observation.current.round_timer_text || 'не определён' }}</strong>
          · Отслеживаем завершение и возможную третью карту Игрока.
        </p>
        <details><summary>Адрес страницы игры</summary><p>{{ state.observation.current.url }}</p></details>
        <p>Игра: {{ state.observation.current.game_id }} · Раздача: {{ state.observation.current.round_number || '—' }}</p>
        <p v-if="cycle18.ready && outcomeFor(state.observation.current.game_id)">{{ strategyLabel }}: {{ suits[outcomeFor(state.observation.current.game_id).predicted_suit]?.[0] || '—' }} · {{ outcomeLabel(outcomeFor(state.observation.current.game_id).result) }}</p>
        <details v-if="state.observation.current.round_number_diagnostic"><summary>Проверка номера раздачи</summary><p>{{ state.observation.current.round_number_diagnostic }}</p></details>
        <ol><li v-for="(card, index) in state.observation.current.cards" :key="card.position || index">{{ card.position || index + 1 }}. {{ card.rank }} {{ suits[card.suit]?.[0] }} — {{ suits[card.suit]?.[1] }}</li></ol>
        <p>Раскрытых карт: {{ state.observation.current.cards_count }} · Нераскрытых позиций: {{ state.observation.current.pending_card_slots }}</p>
        <p v-if="state.observation.current.final_snapshot_reverified !== null && state.observation.current.final_snapshot_reverified !== undefined">Финальный набор карт перепроверен: {{ state.observation.current.final_snapshot_reverified ? 'да' : 'нет; сохранён предыдущий подтверждённый снимок' }}</p>
        <details v-if="state.observation.current.diagnostics"><summary>Диагностика DOM: {{ state.observation.current.diagnostics.cause }}</summary>
          <p>URL: {{ state.observation.current.diagnostics.url }} · документов/frame: {{ state.observation.current.diagnostics.frame_count }}</p>
          <pre>{{ JSON.stringify(state.observation.current.diagnostics.counts, null, 2) }}</pre>
          <div v-for="(frame, index) in state.observation.current.diagnostics.frames" :key="index"><p>Frame {{ index + 1 }}: {{ frame.url }}<span v-if="frame.error"> · ошибка: {{ frame.error }}</span></p><pre>{{ JSON.stringify(frame.counts || {}, null, 2) }}</pre><pre v-if="frame.fragment">{{ frame.fragment }}</pre></div>
        </details>
      </template>
      <p v-else>Текущая игра пока не выбрана.</p>
      <details v-if="state.observation?.games?.length"><summary>Проверенные игры: {{ state.observation.games.length }}</summary><ol><li v-for="game in state.observation.games" :key="game.game_id">№ {{ game.game_id }} · {{ game.time }} · {{ game.reason }}</li></ol></details>
      <section class="cycle18-panel" aria-label="Прогноз масти Игрока по выбранной стратегии">
        <div class="section-title">
          <h3>{{ strategyLabel }} · прогноз масти Игрока</h3>
          <strong>{{ cycle18.ready ? 'Готов к прогнозированию' : 'Сбор истории' }}</strong>
        </div>
        <p v-if="activeStrategy === 'second_player_card'" class="diagnostic">Вторая карта N−1: сразу после первой подтверждённой руки берём масть второй карты Игрока предыдущей завершённой раздачи и прогнозируем её на следующую. Для 2 карт это последняя, для 3 — средняя; не используем таблицу мастей или карты Банкира. Прогноз каждый матч, WIN/LOSE — только по окончательно проверенным картам. LIVE использует сохранённый ряд ставок и не отправляет повторно неподтверждённую ставку.</p>
        <p v-else-if="activeStrategy === 'hot_suits_8_spread_6'" class="diagnostic">Алгоритм без преобразования мастей: перед раздачей N берём только 8 последних подряд завершённых раздач (N−1…N−8, временные разрывы не более 185 с). Считаем фактические ♥ ♦ ♣ ♠ во всех картах Игрока. Сигнал — самая частая масть, только при разнице MAX−MIN ≥ 6; равенства разрешаем в порядке ♥ → ♦ → ♣ → ♠. Иначе ПРОПУСК: шаг догона не меняется. Для 9 шагов укажи в калькуляторе соответствующий ряд ставок; выбор стратегии его автоматически не меняет. Это экспериментальное правило, не гарантия выигрыша.</p>
         <p v-else-if="activeStrategy === 'facecards_53'" class="diagnostic">53%: 40 подтверждённых раздач, одна карта A/K/Q/J в прошлой руке Игрока, зеркало назначенной масти (если вторая из трёх), пропуск 4 после известной ничьей X. Для сигнала нужны четыре подтверждённых исхода; неизвестный итог блокирует сигнал. Шаг и суммы прежние.</p>
         <div v-if="activeStrategy === 'facecards_53'" class="diagnostic" data-testid="strategy-53-diagnostics">
           <p>Последняя завершённая раздача: №{{ latest53Hand?.round_number || '—' }} · ID {{ latest53Hand?.game_id || '—' }}. Следующая: №{{ nextForecast?.target_round_number || '—' }}.</p>
           <p>Игрок: {{ cardLine(latest53Hand?.player_cards) }} · Банкир: {{ latest53Hand?.banker_hand_final ? cardLine(latest53Hand?.banker_cards) : 'ожидаем подтверждения' }} · Исход: {{ baccaratLabel(latest53Hand?.baccarat_outcome) }}.</p>
           <p>Карта-источник: {{ currentForecast?.trigger_card || '—' }} · Зеркало: {{ currentForecast?.mirrored ? 'да' : 'нет' }} · Масть: {{ suits[currentForecast?.predicted_suit || currentForecast?.provisional_suit]?.[0] || '—' }} · Осталось пропустить: {{ currentForecast?.pause_remaining || 0 }}.</p>
           <p>Статус сигнала: {{ currentForecast?.available ? 'СИГНАЛ' : currentForecast?.pause_remaining ? 'ПАУЗА' : currentForecast?.provisional_suit ? 'ОЖИДАНИЕ' : 'ПРОПУСК' }} · {{ currentForecast?.skip_reason || (currentForecast?.available ? 'Фильтр ничьих подтверждён' : 'Ожидаем условия стратегии') }}</p>
         </div>
        <p v-else-if="markerMode" class="diagnostic">Маркеры Игрок/Банкир: 2/3 → 3/2. Карты Игрока и количество карт Банкира должны быть подтверждены. После этой пары прогноз строится на следующую раздачу по второй карте Игрока.</p>
        <p v-else-if="activeStrategy === 'second_player_card'" class="diagnostic">Прогрев не требуется: первая подтверждённая рука Игрока N сразу даёт прогноз на N+1. Пока результат N не подтверждён, прогноз и LIVE-ставка отсутствуют.</p>
        <p v-else class="diagnostic">Подготовка: {{ cycle18.warmup_required ?? 20 }} уникальных подтверждённых рук. {{ activeStrategy === 'n18' ? 'Для игры N используем масть N−18.' : 'Для игры N голосуют масти N−3, N−10, N−24, N−31 и N−40 по исходной таблице. При равенстве: ♥ → ♦ → ♣ → ♠.' }} Пропущенный источник не заменяем соседним. Для голосования достаточно 3–4 проверенных источников только при строгом большинстве; при 5/5 действует прежнее правило равенства. Неполное голосование помечается отдельно. LIVE-ставка возможна только по подтверждённому прогнозу и открытому рынку.</p>
        <p v-if="currentForecast?.strategy_five_applied" class="diagnostic">Стратегия 5 · шаг 3: {{ suits[currentForecast.base_predicted_suit]?.[0] || '—' }} + {{ suits[currentForecast.strategy_five_previous_suit]?.[0] || '—' }} → {{ suits[currentForecast.predicted_suit]?.[0] || '—' }} · обратная таблица</p>
        <p v-if="activeStrategy === 'hot_suits_8_spread_6' && currentForecast" class="diagnostic">Текущая игра: {{ hotCountsDescription(currentForecast) }} · разброс {{ currentForecast.count_spread ?? '—' }} / 6. {{ currentForecast.available ? 'Сигнал: ' + (suits[currentForecast.predicted_suit]?.[1] || '—') : currentForecast.skip_reason || 'Ожидание полного окна' }}</p>
        <p v-if="activeStrategy === 'hot_suits_8_spread_6' && nextForecast" class="diagnostic">Следующая игра: {{ hotCountsDescription(nextForecast) }} · разброс {{ nextForecast.count_spread ?? '—' }} / 6. {{ nextForecast.available ? 'Сигнал: ' + (suits[nextForecast.predicted_suit]?.[1] || '—') : nextForecast.skip_reason || 'Ожидание полного окна' }}</p>
        <div v-if="cycle18.pause_enabled" class="diagnostic">Фильтр «ничья + ♦»: {{ cycle18.filter_skipped_count ?? 0 }} виртуальных прогнозов пропущено · WIN: {{ cycle18.filter_skipped_wins ?? 0 }} · LOSE: {{ cycle18.filter_skipped_losses ?? 0 }}. Пропуски не изменяют шаг виртуального догона.</div>
       <div class="warmup">
          <div class="section-title"><strong>Подтверждено в сохранённой сессии: {{ cycle18.warmup_count ?? 0 }} / {{ cycle18.warmup_required ?? 20 }}</strong><span>{{ cycle18.ready ? strategyLabel + ' активен' : 'Только сбор карт' }}</span></div>
          <progress :value="cycle18.warmup_count ?? 0" :max="cycle18.warmup_required ?? 20"></progress>
          <p v-if="!cycle18.ready" class="diagnostic">Подготовка: первые {{ cycle18.warmup_required ?? 20 }} финально подтверждённых раздач. До её завершения WIN/LOSE не рассчитываем. {{ activeStrategy === 'facecards_53' ? 'Для сигнала нужны 40 подтверждённых подряд раздач.' : activeStrategy === 'hot_suits_8_spread_6' ? 'Для первого сигнала нужны 8 последовательных раздач без пробелов.' : 'Если источник отсутствует, сигнал пропускается.' }}</p>
          <p v-else class="diagnostic">Подготовка завершена. Прогнозы строятся только по реальным номерам завершённых источников: {{ strategyLabel }}. {{ activeStrategy === 'facecards_53' ? 'После пробела требуется снова собрать 40 последовательных раздач.' : activeStrategy === 'hot_suits_8_spread_6' ? 'После пробела в истории снова необходимо собрать 8 последовательных раздач.' : '' }}</p>
        </div>
        <p class="diagnostic">
          Всего обнаружено игр: <strong>{{ cycle18.discovered_count ?? 0 }}</strong>.
          Игр с прочитанными картами: <strong>{{ cycle18.captured_count ?? 0 }}</strong>.
          Финальные руки: <strong>{{ cycle18.verified_count ?? 0 }}</strong>.
          Ожидают подтверждения карт или начала: <strong>{{ cycle18.missing_count ?? 0 }}</strong>.
          Раздачи без подтверждения остаются в истории и не сдвигают цикл. Карты соседних игр не подменяют отсутствующие.
        </p>
        <details v-if="cycle18.unconfirmed_forecasts?.length">
          <summary>Прогнозы без подтверждённого результата ({{ cycle18.unconfirmed_forecasts.length }})</summary>
          <p v-for="forecast in cycle18.unconfirmed_forecasts" :key="forecast.source_game_id">
            №{{ forecast.target_round_number }} · {{ predictionLabels[forecast.result] || forecast.result }} · {{ forecast.reason || 'Нет финально подтверждённой карты или целевая игра ещё не найдена' }}
          </p>
        </details>
        <details v-if="cycle18.missing_hands?.length">
          <summary>Раздачи, ожидающие карт или повторной проверки ({{ cycle18.missing_count }})</summary>
          <p v-for="item in cycle18.missing_hands" :key="item.game_id">
            Раздача №{{ item.round_number || 'номер ещё не получен' }} ·
            ID {{ item.game_id }} · {{ scanResultName(item.scan_result) }}
            · карт: {{ item.cards_count ?? 0 }}
            <span v-if="item.reason"> · {{ item.reason }}</span>
          </p>
        </details>
        <div v-if="cycle18.ready" class="prediction-stats">
          <article><span>Проверено ({{ strategyShortLabel }})</span><strong>{{ cycleStats.checked_count ?? 0 }}</strong></article>
          <article><span>WIN</span><strong class="win-text">{{ cycleStats.wins ?? 0 }}</strong></article>
          <article><span>LOSE</span><strong class="lose-text">{{ cycleStats.losses ?? 0 }}</strong></article>
          <article><span>Точность</span><strong>{{ cycleStats.win_rate == null ? '—' : cycleStats.win_rate + '%' }}</strong></article>
          <article><span>Онлайн-проверки</span><strong>{{ cycleStats.live_checked ?? 0 }}</strong></article>
          <article><span>Постфактум</span><strong>{{ cycleStats.backfill_checked ?? 0 }}</strong></article>
          <article><span>Максимум LOSE подряд</span><strong>{{ cycleStats.max_lose_streak ?? 0 }}</strong></article>
          <article><span>Виртуальный следующий шаг</span><strong>{{ cycleStats.next_step ?? 1 }}</strong></article>
        </div>
        <details v-if="cycle18.ready && Object.keys(cycleStats.wins_by_step || {}).length"><summary>Победы по шагам (виртуально)</summary><p v-for="(count, step) in cycleStats.wins_by_step" :key="step">Шаг {{ step }}: {{ count }} WIN</p></details>
        <details v-if="cycle18.historical_audit?.length">
          <summary>Пересчёт по исправленной истории</summary>
          <p class="diagnostic">Расчёт по текущим подтверждённым картам. Исходные прогнозы и исполненные ставки сохраняются. Пересчёт не означает, что сигнал был известен до начала игры.</p>
          <div class="history-table-scroll">
            <table class="history-table" aria-label="Исторический пересчёт">
              <thead><tr><th>Раздача</th><th>{{ activeStrategy === 'hot_suits_8_spread_6' ? '8 исходных рук' : 'Голоса' }}</th><th>Пересчёт</th><th>Исходный прогноз</th><th>Причина</th></tr></thead>
              <tbody><tr v-for="audit in cycle18.historical_audit" :key="audit.target_game_id">
                <td>№{{ audit.target_round_number }}</td>
                <td>{{ votesDescription(audit) || '—' }}</td>
                <td>{{ suits[audit.predicted_suit]?.[0] || '—' }} · {{ predictionLabels[audit.result] || audit.result }}</td>
                <td>{{ suits[audit.original_suit]?.[0] || '—' }} · {{ predictionLabels[audit.original_result] || audit.original_result || 'Не записан' }}</td>
                <td>{{ audit.reason }}{{ audit.changed ? ' · Есть расхождение' : '' }}</td>
              </tr></tbody>
            </table>
          </div>
        </details>
        <details v-if="cycle18.ready && cycle18.recent?.length">
          <summary>История прогнозов — {{ strategyLabel }} ({{ cycle18.recent.length }})</summary>
          <div class="history-table-scroll">
            <table class="history-table" aria-label="Прогнозы выбранной стратегии">
              <thead><tr><th>Источник</th><th>Целевая игра</th><th>Прогноз</th><th>Результат</th><th>Шаг</th><th>Проверка</th></tr></thead>
              <tbody><tr v-for="forecast in cycle18.recent" :key="forecast.source_game_id">
                <td>{{ sourceDescription(forecast) }}</td><td>№{{ forecast.target_round_number }}</td>
                <td :class="isRedSuit(forecast.predicted_suit) ? 'red-suit' : 'black-suit'">{{ suits[forecast.predicted_suit]?.[0] || '—' }}</td>
                <td><strong :class="forecast.result === 'WIN' ? 'win-text' : forecast.result === 'LOSE' ? 'lose-text' : ''">{{ forecast.mode === 'FILTER' ? 'Пропуск · ' : '' }}{{ predictionLabels[forecast.result] || forecast.result }}</strong></td>
                <td>{{ forecast.step ?? '—' }}</td>
                <td>{{ forecast.mode === 'FILTER' ? 'По фильтру · без ставки' : forecast.mode === 'BACKFILL' ? 'По истории' : 'Наблюдение' }}</td>
              </tr></tbody>
            </table>
          </div>
        </details>
      </section>
    </section>

    <section class="events forecast-strip" id="forecasts" aria-label="Прогнозы следующих раздач">
      <div class="section-title"><div><p class="eyebrow">LIVE / ПРОГНОЗЫ</p><h2>Текущая и следующая раздачи</h2></div><span class="standalone-label">{{ cycle18.ready ? strategyLabel + ' активен' : 'Подготовка прогноза' }}</span></div>
        <div v-if="cycle18.ready" class="forecast-pair" aria-label="Текущая и следующая раздачи">
          <article class="forecast-tile" data-testid="forecast-current">
            <div class="forecast-tile-head"><span>Текущая раздача</span><span class="forecast-round">№{{ currentForecast?.target_round_number || state.observation?.current?.round_number || '—' }}</span></div>
            <div v-if="currentForecast?.available" class="forecast-suit" :class="isRedSuit(currentForecast.predicted_suit) ? 'red-suit' : 'black-suit'">
              {{ suits[currentForecast.predicted_suit]?.[0] }} <small>{{ suits[currentForecast.predicted_suit]?.[1] }}</small>
            </div>
            <div v-else class="forecast-unavailable">{{ forecastUnavailableTitle(currentForecast) }}</div>
             <p v-if="currentForecast?.entry_paused && currentForecast?.predicted_suit" class="diagnostic">Виртуальный прогноз (без ставки): {{ suits[currentForecast.predicted_suit]?.[0] }} · {{ suits[currentForecast.predicted_suit]?.[1] }}</p>
            <p v-if="currentForecast && !currentForecast.available" class="diagnostic">{{ forecastUnavailableDescription(currentForecast) }}</p>
            <p v-if="activeStrategy === 'hot_suits_8_spread_6' && currentForecast?.suit_counts" class="diagnostic">
              Частоты мастей: {{ hotCountsDescription(currentForecast) }} · разброс {{ currentForecast.count_spread }} (нужно ≥6).
            </p>
            <p v-if="currentForecast?.available && currentForecast.partial_vote" class="diagnostic">Частичное голосование: {{ currentForecast.vote_count }}/5 подтверждённых источников. {{ missingSourcesDescription(currentForecast) }}</p>
            <p v-if="activeStrategy === 'n18'">Масть из раздачи №{{ currentForecast?.source_round_number || '—' }} (N−18)</p>
             <p v-else-if="activeStrategy === 'facecards_53'">Карта: {{ currentForecast?.trigger_card || currentForecast?.votes?.[0]?.card || '—' }} · {{ currentForecast?.mirrored || currentForecast?.votes?.[0]?.mirrored ? 'зеркало' : 'без зеркала' }}</p>
             <p v-if="activeStrategy === 'facecards_53' && currentForecast?.provisional_suit" class="diagnostic">Предварительная масть: {{ suits[currentForecast.provisional_suit]?.[0] || '—' }}. Исходы №{{ currentForecast.unverified_outcome_round_numbers.join(', №') }} неизвестны; сигнал заблокирован.</p>
             <p v-if="activeStrategy === 'facecards_53' && currentForecast?.pause_remaining" class="diagnostic">Осталось пропустить {{ currentForecast.pause_remaining }} раздач.</p>
             <p>Источники: {{ sourceDescription(currentForecast) }}</p>
            <p v-if="currentForecast?.votes?.length > 1" class="diagnostic">{{ votesDescription(currentForecast) }}</p>
          </article>
          <article class="forecast-tile" data-testid="forecast-next">
            <div class="forecast-tile-head"><span>Следующая раздача</span><span class="forecast-round">№{{ nextForecast?.target_round_number || '—' }}</span></div>
            <div v-if="nextForecast?.available" class="forecast-suit" :class="isRedSuit(nextForecast.predicted_suit) ? 'red-suit' : 'black-suit'">
              {{ suits[nextForecast.predicted_suit]?.[0] }} <small>{{ suits[nextForecast.predicted_suit]?.[1] }}</small>
            </div>
            <div v-else class="forecast-unavailable">{{ forecastUnavailableTitle(nextForecast) }}</div>
            <p v-if="nextForecast && !nextForecast.available" class="diagnostic">{{ forecastUnavailableDescription(nextForecast) }}</p>
            <p v-if="activeStrategy === 'hot_suits_8_spread_6' && nextForecast?.suit_counts" class="diagnostic">
              Частоты мастей: {{ hotCountsDescription(nextForecast) }} · разброс {{ nextForecast.count_spread }} (нужно ≥6).
            </p>
            <p v-if="nextForecast?.available && nextForecast.partial_vote" class="diagnostic">Частичное голосование: {{ nextForecast.vote_count }}/5 подтверждённых источников. {{ missingSourcesDescription(nextForecast) }}</p>
            <p v-if="activeStrategy === 'n18'">Масть из раздачи №{{ nextForecast?.source_round_number || '—' }} (N−18)</p>
             <p v-else-if="activeStrategy === 'facecards_53'">Карта: {{ nextForecast?.trigger_card || nextForecast?.votes?.[0]?.card || '—' }} · {{ nextForecast?.mirrored || nextForecast?.votes?.[0]?.mirrored ? 'зеркало' : 'без зеркала' }}</p>
             <p v-if="activeStrategy === 'facecards_53' && nextForecast?.provisional_suit" class="diagnostic">Предварительная масть: {{ suits[nextForecast.provisional_suit]?.[0] || '—' }}. Исходы №{{ nextForecast.unverified_outcome_round_numbers.join(', №') }} неизвестны; сигнал заблокирован.</p>
             <p v-if="activeStrategy === 'facecards_53' && nextForecast?.pause_remaining" class="diagnostic">Осталось пропустить {{ nextForecast.pause_remaining }} раздач.</p>
             <p>Источники: {{ sourceDescription(nextForecast) }}</p>
            <p v-if="nextForecast?.votes?.length > 1" class="diagnostic">{{ votesDescription(nextForecast) }}</p>
          </article>
        </div>
        <p v-if="cycle18.ready && !currentForecast" class="diagnostic">Ожидаем выбора текущей игры с действительным номером; прогнозы нельзя определить без N.</p>
        <p v-if="!cycle18.ready" class="diagnostic">Прогнозы появятся после {{ cycle18.warmup_required ?? 20 }} подтверждённых игр в сохранённой сессии.</p>
    </section>
    <section class="events history-panel" id="history">
      <div class="section-title history-heading"><div><h2>История раздач</h2><p class="diagnostic">Загружено {{ fullHistory.length }} раздач (лимит 100) · отображается {{ visibleHistory.length }} из {{ filteredHistory.length }}. {{ historyLoading ? 'Обновление…' : '' }}</p></div><div class="history-actions"><button class="secondary" :disabled="historyLoading" @click="refreshHistory(true)">Обновить всю историю</button><button class="secondary" :disabled="!fullHistory.length" @click="downloadHistoryCsv">Скачать CSV (с прогнозом)</button><button class="secondary" :disabled="busy" @click="clearHistory">Очистить всю историю и ставки</button></div></div>
      <label class="field history-search">Поиск по номеру, ID, картам и мастям
        <input v-model="historySearch" type="search" placeholder="Например: 600 или A♥" />
      </label>
      <p v-if="!fullHistory.length">Сохранённых наблюдений пока нет.</p>
      <p v-else-if="!filteredHistory.length" class="diagnostic">По указанному запросу раздач не найдено.</p>
      <div v-else class="history-table-scroll history-full-scroll">
        <table class="history-table" aria-label="История наблюдений">
           <thead><tr><th scope="col">Время</th><th scope="col">№ раздачи</th><th scope="col">Карты Игрока</th><th v-if="showBanker" scope="col">Карты Банкира</th><th v-if="markerMode" scope="col">Маркер И/Б</th><th v-if="activeStrategy === 'facecards_53'" scope="col">Исход баккары</th><th scope="col">Расчётная масть</th><th scope="col">Масть прогноза</th><th scope="col">LIVE-ставка</th><th v-if="cycle18.ready" scope="col">WIN / LOSE ({{ strategyShortLabel }})</th></tr></thead>
          <tbody>
            <tr v-for="item in visibleHistory" :key="item.game_id">
              <td class="history-time">{{ formatObservedAt(item.observed_at || item.last_scanned_at || item.discovered_at) }}</td>
              <td class="history-round"><strong><a v-if="item.game_url || item.url" :href="item.game_url || item.url" target="_blank" rel="noopener noreferrer" :title="`Открыть игру ${item.game_id}`">{{ item.round_number || '—' }}</a><span v-else>{{ item.round_number || '—' }}</span></strong></td>
              <td><div v-if="item.player_cards?.length" class="history-card-line"><span v-for="(card, index) in item.player_cards" :key="card.position || index" class="history-card" :class="isRedSuit(card.suit) ? 'red-suit' : 'black-suit'">{{ card.rank }}{{ suits[card.suit]?.[0] || '' }}</span></div><span v-else class="prediction-none">—</span></td>
               <td v-if="showBanker">
                 <div v-if="item.banker_cards?.length" class="history-card-line">
                   <span v-for="(card, index) in item.banker_cards" :key="card.position || index" class="history-card" :class="isRedSuit(card.suit) ? 'red-suit' : 'black-suit'">{{ card.rank }}{{ suits[card.suit]?.[0] || '' }}</span>
                 </div><span v-else class="prediction-none">—</span>
                 <small :class="item.banker_hand_final || (markerMode && bankerCount(item)) ? 'win-text' : 'history-forecast-note'">{{ item.banker_hand_final ? 'Подтверждён' : markerMode && bankerCount(item) ? 'Количество: ' + bankerCount(item) + ' (по правилу добора)' : 'Не подтверждён' }}</small>
                 <small v-if="markerMode && bankerCount(item) === 3 && (item.banker_cards?.length || 0) < 3" class="history-forecast-note">Третья карта: ранг и масть не считаны</small>
               </td>
               <td v-if="markerMode"><strong v-if="handMarker(item)" :class="['2/3', '3/2'].includes(handMarker(item)) ? 'win-text' : ''">{{ handMarker(item) }}</strong><small v-else class="history-forecast-note">{{ !item.player_hand_final || !item.final_snapshot_reverified ? 'Не подтверждён Игрок' : 'Не подтверждено количество Банкира' }}</small></td>
               <td v-if="activeStrategy === 'facecards_53'">{{ baccaratLabel(item.baccarat_outcome) }}</td>
              <td><span v-if="item.calculated_suit" class="calculated-suit" :class="isRedSuit(item.calculated_suit) ? 'red-suit' : 'black-suit'" title="Масть, рассчитанная из карт этой раздачи">{{ suits[item.calculated_suit]?.[0] || '—' }}</span><span v-else class="prediction-none">—</span></td>
              <td class="history-forecast-cell">
                <span v-if="item.forecast_suit" class="forecast-history-suit" :class="isRedSuit(item.forecast_suit) ? 'red-suit' : 'black-suit'" :title="`Прогноз, записанный до этой раздачи · ${item.forecast_strategy || (item.forecast_source === 'LEGACY' ? 'старый алгоритм' : 'стратегия неизвестна')}`">{{ suits[item.forecast_suit]?.[0] || '—' }}</span>
                <span v-else class="prediction-none" title="Прогноз до этой раздачи не сохранён">—</span>
                <small v-if="item.forecast_source === 'LEGACY'" class="history-forecast-note">старый прогноз</small>
                <small v-else-if="item.forecast_source === 'STRATEGY'" class="history-forecast-note" :title="item.forecast_strategy || ''">{{ item.forecast_mode === 'FILTER' ? 'виртуально' : 'стратегия' }} · {{ item.forecast_result || '—' }}</small>
              </td>
              <td class="history-forecast-cell">
                <span v-if="item.bet_suit" :class="isRedSuit(item.bet_suit) ? 'red-suit' : 'black-suit'" :title="`Статус ${item.bet_status || '—'}; шаг ${item.bet_step || '—'}`">{{ suits[item.bet_suit]?.[0] || '—' }}</span><span v-else class="prediction-none">—</span>
                <small v-if="item.bet_suit" class="history-forecast-note">{{ item.bet_step ? 'шаг ' + item.bet_step + ' · ' : '' }}{{ item.bet_status || '—' }}</small>
              </td>
              <td v-if="cycle18.ready"><span v-if="outcomeFor(item.game_id) && ['WIN', 'LOSE'].includes(outcomeFor(item.game_id).result)" class="prediction-result" :class="`prediction-${outcomeFor(item.game_id).result.toLowerCase()}`" :title="`${strategyLabel}: прогноз ${suits[outcomeFor(item.game_id).predicted_suit]?.[1] || '—'}`">{{ outcomeFor(item.game_id).result }}</span><span v-else-if="outcomeFor(item.game_id)?.result === 'PENDING'" class="prediction-pending">Ожидаем карт</span></td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="visibleHistory.length < filteredHistory.length" class="history-actions">
        <button class="secondary" @click="historyVisibleCount = Math.min(filteredHistory.length, historyVisibleCount + HISTORY_PAGE_SIZE)">Показать ещё {{ Math.min(HISTORY_PAGE_SIZE, filteredHistory.length - visibleHistory.length) }}</button>
        <span class="diagnostic">Поиск выполняется по всем загруженным раздачам.</span>
      </div>
    </section>
    <section class="events" id="events"><div class="section-title"><h2>События</h2><button class="secondary" :disabled="busy" @click="clearLogs">Очистить логи</button></div><p v-if="!state.events.length">Событий пока нет.</p><ol v-else><li v-for="event in state.events" :key="event.at"><time>{{ new Date(event.at).toLocaleTimeString('ru-RU') }}</time><b>{{ label('level', event.level) }}</b> {{ event.message }}</li></ol></section>
  </main>
</template>

<style scoped>
.cycle18-panel {
  margin: 22px 0 0;
  padding: 22px 0 0;
  border-top: 1px solid #263753;
}
.cycle18-panel h3 { margin: 0; }
.warmup { display: grid; gap: 10px; margin: 16px 0; }
.warmup progress { display: block; width: 100%; height: 9px; accent-color: #73e2a2; }
.warmup .section-title { margin: 0; }
.history-table-scroll {
  width: 100%;
  max-height: min(56vh, 620px);
  overflow: auto;
  border-top: 1px solid #263753;
  border-bottom: 1px solid #263753;
}
.history-table { width: 100%; min-width: 750px; border-collapse: collapse; text-align: left; }
.history-table th, .history-table td {
  padding: 11px 13px;
  border-bottom: 1px solid #263753;
  vertical-align: middle;
}
.history-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  color: #aebed4;
  background: #101b2d;
  font-size: .81rem;
  font-weight: 650;
}
.history-table tbody tr:last-child td { border-bottom: 0; }
.history-table tbody tr:hover { background: #142338; }
.history-heading { margin-top: 0; }
.history-heading h3 { margin: 0; }
.history-time, .history-round, .calculated-suit, .prediction-result { white-space: nowrap; }
.history-round a { color: #64d7ff; text-decoration: none; }
.history-round a:hover { text-decoration: underline; }
.history-card-line { display: flex; flex-wrap: nowrap; gap: 9px; white-space: nowrap; }
.history-card { font-weight: 700; }
.red-suit { color: #ff687d; }
.black-suit { color: #edf4ff; }
.calculated-suit { display: inline-block; font-size: 1.35rem; font-weight: 800; }
.history-table small { display: inline-block; max-width: 300px; }
.prediction-stats {
  display: flex;
  flex-wrap: wrap;
  gap: 0;
  margin: 18px 0 24px;
  border-top: 1px solid #263753;
  border-bottom: 1px solid #263753;
}
.prediction-stats article {
  display: grid;
  gap: 6px;
  min-width: 132px;
  flex: 1 1 132px;
  padding: 12px 18px;
  border-right: 1px solid #263753;
}
.prediction-stats article:first-child { padding-left: 0; }
.prediction-stats article:last-child { border-right: 0; }
.prediction-stats span { color: #aebed4; font-size: .78rem; }
.prediction-stats strong { font-size: 1.12rem; }
.prediction-result {
  display: inline-flex;
  min-width: 78px;
  justify-content: center;
  padding: 5px 9px;
  border-radius: 999px;
  font-size: .82rem;
  font-weight: 800;
}
.prediction-win, .win-text { color: #73e2a2; }
.prediction-lose, .lose-text { color: #ff687d; }
.prediction-win { background: #123728; }
.prediction-lose { background: #421d2a; }
.prediction-pending { color: #d8e1ee; background: #29364b; }
.prediction-unknown, .prediction-skipped { color: #aeb8c8; background: #303846; }
.prediction-none { color: #8795a9; }
.forecast-strip { padding-top: 22px; }
.forecast-strip .section-title .eyebrow { margin: 0 0 8px; }
.forecast-pair {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0;
  margin: 18px 0 0;
  border-top: 1px solid #263753;
}
.forecast-tile {
  min-width: 0;
  padding: 20px 24px 6px 0;
  border-right: 1px solid #263753;
}
.forecast-tile + .forecast-tile { padding-left: 26px; border-right: 0; }
.forecast-tile-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
  color: #aebed4;
  font-size: .88rem;
}
.forecast-round { font-weight: 800; font-size: 1.3rem; color: #e8f2ff; }
.forecast-suit {
  display: flex;
  align-items: center;
  gap: 14px;
  font-size: clamp(2.7rem, 4.5vw, 4.5rem);
  font-weight: 800;
  margin: 8px 0 4px;
}
.forecast-suit small { font-size: 1.02rem; font-weight: 600; color: #cad9ee; }
.forecast-unavailable { margin: 20px 0 10px; color: #ffd08d; font-weight: 650; }
.forecast-tile p { font-size: .85rem; color: #94a9c4; margin: 5px 0 0; }
.field { display: grid; gap: 8px; font-size: .84rem; color: #aebed4; font-weight: 600; }
.field input, .field select {
  color: #edf4ff;
  min-width: 0;
  width: 100%;
  border: 1px solid #365171;
  border-radius: 7px;
  padding: 12px;
  background: #101b2c;
  font: inherit;
  font-size: .98rem;
  outline-offset: 3px;
}
.field input:focus, .field select:focus { border-color: #64d7ff; outline: 2px solid #335776; }
.virtual-history-scroll { max-height: 56vh; }
.virtual-history th, .virtual-history td { white-space: nowrap; }
.history-panel { min-width: 0; }
.history-full-scroll { max-height: 78vh; min-height: 340px; }
.history-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.history-search { max-width: 450px; margin: 14px 0; }
.history-forecast-cell { white-space: nowrap; }
.forecast-history-suit { font-weight: 750; font-size: 1.13rem; }
.history-forecast-note { display: block; opacity: .8; font-size: .73rem; }
.standalone-label {
  font-size: .76rem;
  font-weight: 700;
  color: #86d7f2;
  padding: 4px 0;
}
@media (max-width: 760px) {
  .forecast-pair { grid-template-columns: 1fr; }
  .forecast-tile { padding-right: 0; border-right: 0; border-bottom: 1px solid #263753; }
  .forecast-tile + .forecast-tile { padding-left: 0; border-bottom: 0; }
}
</style>

