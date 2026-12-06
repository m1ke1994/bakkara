import { strict as assert } from 'node:assert'
import { parseArchives, fromHistory, analyze, LADDER } from './markerAnalysis.mjs'
import fs from 'node:fs'
assert.equal(LADDER.reduce((a,b)=>a+b),10000)
assert.deepEqual(LADDER, [60,126,266,562,1187,2506,5293])
const line = (n, p, b, hour='03', minute='00') => `[01.12.2026 ${hour}:${minute}] #n${n}. 1(${p}) - 2(${b}) #C${(p.match(/[♥♦♣♠]/g)||[]).length}_${(b.match(/[♥♦♣♠]/g)||[]).length}`
const a = line(1,'A♥2♣','3♦4♣5♥'), b = line(2,'A♠2♦3♣','4♥5♣'), c = line(3,'A♦2♣','3♥4♣')
const first = parseArchives([{name:'1',text:a+'\n'+b},{name:'2',text:c+'\n'+c}])
assert.equal(first.duplicates,1)
assert.equal(analyze(first).wins,1)
assert.equal(analyze(first).net,54)
assert.equal(analyze(parseArchives([{name:'gap',text:a+'\n'+b+'\n'+line(4,'A♦2♣','3♥4♣')}])).signals.length,0)
assert.equal(analyze(parseArchives([{name:'conflict',text:a+'\n'+b+'\n'+c+'\n'+line(3,'A♥2♣','3♥4♣')}])).signals.length,0)
assert.equal(analyze(parseArchives([{name:'invalid',text:a+'\n'+b.replace('#C3_2','#C2_2')+'\n'+c}])).signals.length,0)
const mk = (r,p,b) => ({key:r,round:r,player:p,banker:b,source:'test'})
const lossRows=[]
for(let i=0;i<8;i++){let k=i*3+1;lossRows.push(mk(k,['A♥','2♣'],['3♦','4♣','5♥']),mk(k+1,['A♠','2♦','3♣'],['4♥','5♣']),mk(k+2,['A♥','2♣'],['3♥','4♣']))}
const loss=analyze({rows:lossRows});assert.equal(loss.maximum,8);assert.equal(loss.fullLosses,1);assert.equal(loss.balance,0);assert.equal(loss.signals.at(-1).step,null)
const db = [a,b,c].map((s,i)=>({round_number:i+1,game_id:String(i+1),discovered_at:`2026-12-01T03:0${i}:00Z`,player_hand_final:true,final_snapshot_reverified:true,completeness:'CONFIRMED',banker_hand_final:false,player_cards:[{position:1,rank:'A',suit:'hearts'},{position:2,rank:'2',suit:'clubs'}]}))
assert.equal(analyze(fromHistory(db)).unknownMarker,3)
assert.equal(analyze(fromHistory(db)).signals.length,0)
const files=process.argv.slice(2).map(name=>({name,text:fs.readFileSync(name,'utf8')}))
if (files.length) {
const result=analyze(parseArchives(files));assert.equal(result.signals.length,148);assert.equal(result.wins,86);assert.equal(result.losses,62);assert.equal(result.maximum,4);assert.equal(result.net,4436.5)
console.log('PASS: 2 real archives', JSON.stringify({rows:result.rows,signals:result.signals.length,wins:result.wins,losses:result.losses,maximum:result.maximum,net:result.net,turnover:result.turnover,invalid:result.invalid,duplicates:result.duplicates,missing:result.missing}))
}
console.log('PASS: unit checks')
