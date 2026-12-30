const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const {groupCandles, candleIntervals} = vm.runInNewContext(
    fs.readFileSync(__dirname+'/strike_chart.js','utf8')+'\n;({groupCandles,candleIntervals})');
const day = '2026-12-30';
const minutes = Array.from({length:375}, (_,i)=>{
    const clock = new Date((555+i)*60000).toISOString().slice(11,16);
    return [clock,i+10,i+14,i+9,i+11,100];
});
const group = (code,source=minutes,prior=[]) =>
    JSON.parse(JSON.stringify(groupCandles(prior,source,day,candleIntervals.find(x=>x[0]===code))));
for (const [code,,,n] of candleIntervals) {
    const rows = group(code);
    assert.equal(rows.length,n ? Math.ceil(375/n) : 1);
    assert.equal(rows.reduce((sum,r)=>sum+r[5],0),37500);
    assert.equal(rows.at(-1)[4],385);
}
assert.deepEqual(group('2m').at(-1),[day+' 15:29',384,388,383,385,100]);
assert.deepEqual(group('3m')[0],[day+' 09:15',10,16,9,13,300]);
assert.equal(group('4h')[1][0],day+' 13:15');
assert.equal(group('2m',[minutes[0],minutes[2]]).length,2);
const prior = [['2026-12-25 00:00',7,8,5,6,null],['2026-12-28 00:00',6,10,4,9,10]];
assert.deepEqual(group('1W',minutes,prior).at(-1),['2026-12-28',6,388,4,385,37510]);
assert.deepEqual(group('1M',minutes,prior),[['2026-12',7,388,4,385,37510]]);
assert.deepEqual(group('1h',[['09:16',2,4,1,3,null]])[0],[day+' 09:15',2,4,1,3,null]);
console.log('Passed all 12 intervals, OHLCV, session anchoring and calendar boundaries.');
