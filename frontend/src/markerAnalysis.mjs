// Retrospective only: never generates an executable wager or a live signal.
export const LADDER = Object.freeze([60, 126, 266, 562, 1187, 2506, 5293])
export const BANK = 10000
const DAY = 86400000
const suits = { hearts: '♥', diamonds: '♦', clubs: '♣', spades: '♠' }
function suit(value) {
  const s = String(value ?? '').replace(/[\uFE0E\uFE0F]/g, '').trim().toLowerCase()
  return /^[♥♦♣♠]$/.test(s) ? s : Object.hasOwn(suits, s) ? suits[s] : null
}
function cards(raw) {
  if (!Array.isArray(raw) || ![2, 3].includes(raw.length) || raw.some(c => !c || typeof c !== 'object')) return null
  const sorted = [...raw].sort((a, b) => a.position - b.position)
  const result = sorted.map((c, i) => {
    const rank = String(c.rank ?? '').toUpperCase(), s = suit(c.suit)
    return Number(c.position) === i + 1 && /^(A|[2-9]|10|J|Q|K)$/.test(rank) && s ? rank + s : null
  })
  return result.every(Boolean) ? result : null
}
function parseCards(raw) {
  const clean = raw.replace(/[\uFE0E\uFE0F\s]/g, '')
  const result = clean.match(/(?:10|[2-9AJQK])[♥♦♣♠]/g) || []
  return [2, 3].includes(result.length) && result.join('') === clean ? result : null
}
function roundKey(time, round) {
  // Source archives have a daily 1..1440 cycle, approximately 03:00 in
  // their recorded time zone. Infer the cycle from its nominal start,
  // including the 1440 -> 1 transition and minor publication delays.
  return Math.round((time - (round - 1) * 60000) / DAY) * 1440 + round
}
function marker(player, banker) { return player && banker ? `${player.length}/${banker.length}` : null }
export function parseArchives(files) {
  const rows = new Map(), conflicts = new Set()
  let invalid = 0, duplicates = 0
  for (const file of files) for (const [index, line] of file.text.split(/\r?\n/).entries()) {
    if (!line.trim()) continue
    const m = line.match(/\[(\d{2})\.(\d{2})\.(\d{4})\s+(\d{1,2}):(\d{2})\].*?#n(\d+)\./)
    const tag = line.match(/#C([23])_([23])\b/)
    const hands = [...line.matchAll(/\(([^()]*)\)/g)]
    if (!m || !tag || hands.length !== 2) { invalid++; continue }
    const [, d, mon, y, h, min, n] = m.map(Number)
    const round = n, time = Date.UTC(y, mon - 1, d, h, min)
    const player = parseCards(hands[0][1]), banker = parseCards(hands[1][1])
    const date = new Date(time)
    if (date.getUTCDate() !== d || date.getUTCMonth() !== mon - 1 || h > 23 || min > 59) { invalid++; continue }
    if (round < 1 || round > 1440 || !Number.isFinite(time) || marker(player, banker) !== `${tag[1]}/${tag[2]}`) { invalid++; continue }
    const key = roundKey(time, round)
    const row = { key, round, time, label: m[0].split(']')[0] + ']', source: file.name, line: index + 1, player, banker }
    if (rows.has(key)) {
      const old = rows.get(key)
      if (JSON.stringify([old.player, old.banker]) !== JSON.stringify([player, banker])) conflicts.add(key)
      else duplicates++
    } else rows.set(key, row)
  }
  for (const k of conflicts) rows.delete(k)
  return { rows: [...rows.values()].sort((a, b) => a.key - b.key), invalid, duplicates, conflicts: conflicts.size }
}
export function fromHistory(history) {
  const rows = new Map(), conflicts = new Set()
  let invalid = 0, duplicates = 0
  for (const r of history) {
    const round = Number(r.round_number), time = Date.parse(r.discovered_at || r.observed_at || r.finished_at)
    const player = r.player_hand_final && r.final_snapshot_reverified && r.completeness === 'CONFIRMED' ? cards(r.player_cards || r.cards) : null
    const banker = r.banker_hand_final ? cards(r.banker_cards) : null
    if (!player || !Number.isInteger(round) || round < 1 || round > 1440 || !Number.isFinite(time)) { invalid++; continue }
    const key = roundKey(time, round)
    if (rows.has(key)) { if (rows.get(key).source !== String(r.game_id)) conflicts.add(key); else duplicates++; continue }
    rows.set(key, { key, round, time, label: new Date(time).toISOString(), source: String(r.game_id), player, banker })
  }
  for (const k of conflicts) rows.delete(k)
  return { rows: [...rows.values()].sort((a, b) => a.key - b.key), invalid, duplicates, conflicts: conflicts.size }
}
export function analyze(input) {
  const { rows, invalid = 0, duplicates = 0, conflicts = 0 } = input
  let wins = 0, losses = 0, streak = 0, maximum = 0, missing = 0, unknownMarker = 0
  let step = 0, balance = BANK * 100, turnover = 0, fullLosses = 0, stopped = false, maxStep = 0
  const signals = [], histogram = {}, steps = LADDER.map(amount => ({ amount, wins: 0, losses: 0 }))
  for (let i = 0; i < rows.length; i++) {
    const c = rows[i], b = rows[i-1], a = rows[i-2]
    if (!c.banker) unknownMarker++
    if (b) missing += Math.max(0, c.key - b.key - 1)
    if (!a || a.key + 1 !== b.key || b.key + 1 !== c.key || marker(a.player, a.banker) !== '2/3' || marker(b.player, b.banker) !== '3/2') continue
    const predicted = b.player[1].slice(-1), win = c.player.some(x => x.endsWith(predicted))
    if (win) { wins++; if (streak) histogram[streak] = (histogram[streak] || 0) + 1; streak = 0 }
    else { losses++; streak++; maximum = Math.max(maximum, streak) }
    const row = { source: c.source, line: c.line, round: c.round, at: c.label, markerRounds: [a.round, b.round], predicted, player: c.player, result: win ? 'WIN' : 'LOSE', streak, step: null, net: null, balance: null }
    if (!stopped) {
      const amount = LADDER[step] * 100
      if (balance < amount) stopped = true
      else {
        maxStep = Math.max(maxStep, step + 1)
        turnover += amount
        const net = win ? amount * 9 / 10 : -amount
        balance += net
        row.step = step + 1; row.net = net / 100; row.balance = balance / 100
        steps[step][win ? 'wins' : 'losses']++
        if (win) step = 0
        else if (++step === LADDER.length) { fullLosses++; stopped = true }
      }
    }
    signals.push(row)
  }
  if (streak) histogram[streak] = (histogram[streak] || 0) + 1
  return { rows: rows.length, invalid, duplicates, conflicts, missing, unknownMarker, wins, losses, maximum, streak, histogram, steps, maxStep, fullLosses, stopped, turnover: turnover / 100, balance: balance / 100, net: (balance - BANK * 100) / 100, signals }
}
