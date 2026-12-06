<script setup>
import { ref, computed } from 'vue'
import { analyze, parseArchives, fromHistory, BANK, LADDER } from './markerAnalysis.mjs'

const props = defineProps({ api: { type: String, required: true } })
const result = ref(null)
const busy = ref(false)
const error = ref('')
const source = ref('')
const page = ref(0)
const pageSize = 100
const rows = computed(() => result.value?.signals.slice(page.value * pageSize, (page.value + 1) * pageSize) || [])
const pages = computed(() => Math.max(1, Math.ceil((result.value?.signals.length || 0) / pageSize)))
const money = v => v == null ? '—' : Number(v).toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' ₽'
function show(data, name) {
  result.value = analyze(data)
  page.value = 0
  source.value = name
}
async function loadFiles(event) {
  if (busy.value) return
  const files = [...event.target.files]
  event.target.value = ''
  if (!files.length) return
  error.value = ''
  busy.value = true
  try {
    if (files.reduce((sum, f) => sum + f.size, 0) > 25 * 1024 * 1024) throw new Error('Общий размер файлов превышает 25 МБ.')
    const data = await Promise.all(files.map(async f => ({ name: f.name, text: await f.text() })))
    show(parseArchives(data), files.length + ' TXT')
  } catch (e) { error.value = e.message || 'Ошибка чтения архивов.' }
  finally { busy.value = false }
}
async function loadHistory() {
  if (busy.value) return
  error.value = ''
  busy.value = true
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 15000)
  try {
    const response = await fetch(props.api + '/api/history?limit=100', { signal: controller.signal, cache: 'no-store' })
    if (!response.ok) throw new Error('HTTP ' + response.status)
    const data = await response.json()
    if (!Array.isArray(data)) throw new Error('Неожиданный формат истории')
    show(fromHistory(data), 'Сохранённая история (до 100 игр)')
  } catch (e) { error.value = e.message || 'История недоступна.' }
  finally { clearTimeout(timer); busy.value = false }
}
</script>

<template>
  <section id="marker-analysis" class="marker-panel">
    <header>
      <p class="marker-kicker">АРХИВНАЯ СИМУЛЯЦИЯ</p>
      <h2>Ставка по маркерам</h2>
      <p>2/3 → 3/2 · вторая масть игрока · проверка следующей раздачи</p>
    </header>
    <p>Только завершённые раздачи. Виртуальная лесенка: {{ LADDER.join(' / ') }} ₽. Банк {{ money(BANK) }}, коэффициент 1,90. После полного проигрыша или нехватки банка финансовый расчёт прекращается, статистика результатов продолжается.</p>
    <div class="marker-actions">
      <label>TXT-архивы <input type="file" accept=".txt,text/plain" multiple :disabled="busy" @change="loadFiles"></label>
      <button type="button" :disabled="busy" @click="loadHistory">Проверить сохранённую историю</button>
    </div>
    <p>TXT читаются локально в браузере. Нет отправки ставок или изменений базы данных. Пропущенные раздачи не моделируются; серии относятся только к известным сигналам.</p>
    <p v-if="busy">Обработка…</p>
    <p v-if="error" role="alert" class="marker-loss">{{ error }}</p>
    <template v-if="result">
      <p><strong>{{ source }}</strong> · {{ result.rows }} раздач · пропущено в хронологии {{ result.missing }} · некорректных {{ result.invalid }} · дублей {{ result.duplicates }} · конфликтов {{ result.conflicts }} · без подтверждённых карт банкира {{ result.unknownMarker }}</p>
      <div class="marker-metrics">
        <div><small>Проверено</small><strong>{{ result.signals.length }}</strong></div>
        <div><small>WIN / LOSE</small><strong>{{ result.wins }} / {{ result.losses }}</strong></div>
        <div><small>Макс. / текущая серия</small><strong>{{ result.maximum }} / {{ result.streak }}</strong></div>
        <div><small>Виртуальный итог</small><strong :class="result.net < 0 ? 'marker-loss' : 'marker-win'">{{ money(result.net) }}</strong></div>
        <div><small>Баланс</small><strong>{{ money(result.balance) }}</strong></div>
        <div><small>Макс. шаг / полные потери</small><strong>{{ result.maxStep }} / {{ result.fullLosses }}</strong></div>
      </div>
      <p v-if="result.stopped" class="marker-loss">Финансовая симуляция остановлена. Последующие строки отражают только исходы раздач.</p>
      <p>Исторические результаты не подтверждают будущую доходность.</p>
      <details>
        <summary>Статистика по шагам и сериям</summary>
        <p>Серии LOSE: <span v-for="(count, length) in result.histogram" :key="length">{{ length }} × {{ count }}; </span></p>
        <div class="marker-scroll"><table><thead><tr><th>Шаг</th><th>Вирт. сумма</th><th>WIN</th><th>LOSE</th></tr></thead><tbody>
          <tr v-for="(s,i) in result.steps" :key="i"><td>{{ i+1 }}</td><td>{{ money(s.amount) }}</td><td>{{ s.wins }}</td><td>{{ s.losses }}</td></tr>
        </tbody></table></div>
      </details>
      <div class="marker-actions">
        <button type="button" :disabled="page === 0" @click="page--">Назад</button>
        <span>{{ page+1 }} / {{ pages }}</span>
        <button type="button" :disabled="page+1 >= pages" @click="page++">Далее</button>
      </div>
      <div class="marker-scroll"><table><thead><tr><th>Источник</th><th>Дата</th><th>№</th><th>Два маркера</th><th>Масть</th><th>Карты</th><th>Исход</th><th>Серия</th><th>Шаг</th><th>Итог</th><th>Баланс</th></tr></thead>
        <tbody><tr v-for="(s,i) in rows" :key="i"><td>{{ s.source }}{{ s.line ? ':'+s.line : '' }}</td><td>{{ s.at }}</td><td>{{ s.round }}</td><td>{{ s.markerRounds.join(' → ') }}</td><td>{{ s.predicted }}</td><td>{{ s.player.join(' ') }}</td><td :class="s.result === 'WIN' ? 'marker-win' : 'marker-loss'">{{ s.result }}</td><td>{{ s.streak }}</td><td>{{ s.step ?? '—' }}</td><td>{{ money(s.net) }}</td><td>{{ money(s.balance) }}</td></tr></tbody>
      </table></div>
      <p v-if="!rows.length">Подтверждённых комбинаций не найдено.</p>
    </template>
  </section>
</template>

<style scoped>
.marker-panel{padding:1.25rem;border:1px solid #334155;border-radius:12px;min-width:0;margin:1rem 0}
.marker-kicker{font-size:.75rem;letter-spacing:.13em;color:#94a3b8}
.marker-panel h2{margin:.25rem 0}
.marker-panel p{line-height:1.5}
.marker-actions{display:flex;flex-wrap:wrap;gap:.75rem;align-items:center;margin:.9rem 0}
.marker-actions input{max-width:100%}
.marker-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:.75rem}
.marker-metrics div{padding:1rem;border:1px solid #475569;border-radius:8px;display:grid;gap:.4rem}
.marker-metrics strong{font-size:1.25rem}
.marker-scroll{overflow:auto;max-width:100%}
.marker-scroll table{border-collapse:collapse;min-width:100%;font-size:.85rem}
.marker-scroll th,.marker-scroll td{padding:.6rem;text-align:left;border-bottom:1px solid #475569;white-space:nowrap}
.marker-win{color:#4ade80}.marker-loss{color:#f87171}
</style>
