// Length 200, source Close, offset 0. Smoothing is a second EMA of the first.
function sessionEma200(rows, seed) {
    let [value, smooth] = seed || [];
    const ema = [], smoothing = [];
    for (const row of rows) {
        const close = row[4];
        value = value === undefined ? close : value + (close-value)*2/201;
        smooth = smooth === undefined ? value : smooth + (value-smooth)*2/201;
        ema.push(value);
        smoothing.push(smooth);
    }
    return {ema, smoothing};
}

const emaLimits = {Minutes:59, Hours:24, Days:366, Weeks:52, Months:12};
function emaDefaults() {
    const settings = {line:'#f21861', smooth:'#8ca5fa', plot:true, smoothed:false, labels:true, values:true, inputs:true, precision:'', lineStyle:'solid', smoothStyle:'solid'};
    for (const [unit,max] of Object.entries(emaLimits)) settings[unit] = [true,1,max];
    return settings;
}

function emaVisible(settings, unit, period) {
    const [enabled,min,max] = settings[unit];
    return enabled && period >= min && period <= max;
}

function editEma(settings, apply) {
    const dialog = document.createElement('dialog');
    dialog.className = 'ema-dialog';
    dialog.setAttribute('aria-label','EMA settings');
    dialog.innerHTML = `<form>
        <div class="row"><strong>EMA</strong><button type="button" aria-label="Close">&times;</button></div>
        <div class="ema-tabs"><button type="button">Inputs</button><button type="button">Style</button><button type="button">Visibility</button></div>
        <section hidden>Length <b>200</b>Source <b>Close</b>Offset <b>0</b>Smoothing Line <b>EMA</b>Smoothing Length <b>200</b></section>
        <section class="ema-style">
            <h4>Output values</h4>
            <label>Precision <select name="precision"><option value="">Default</option><option>0</option><option>1</option><option>2</option><option>3</option><option>4</option></select></label>
            <label><input type="checkbox" name="labels">Labels on price scale</label>
            <label><input type="checkbox" name="values">Values in status line</label>
            <h4>Input values</h4>
            <label><input type="checkbox" name="inputs">Inputs in status line</label>
        </section>
        <section class="ema-ranges"></section>
        <div class="ema-actions"><button type="button">Defaults</button><button type="button">Cancel</button><button type="submit">Ok</button></div>
    </form>`;
    const form = dialog.firstChild, sections = form.querySelectorAll('section');
    const tabs = form.querySelectorAll('.ema-tabs button');
    tabs.forEach((tab,i)=>tab.onclick=()=>{
        tabs.forEach((b,j)=>b.setAttribute('aria-pressed',i===j));
        sections.forEach((panel,j)=>panel.hidden=i!==j);
    });
    tabs[1].click();
    const styleKeys = ['labels','values','inputs','precision'];
    for (const [key,flag,title] of [['smooth','smoothed','Smoothed MA'],['line','plot','Plot']]) {
        styleKeys.push(key,flag,key+'Style');
        const row = document.createElement('div');
        row.innerHTML = `<label><input type="checkbox" name="${flag}">${title}</label>
            <label class="ema-swatch"><input type="color" name="${key}" aria-label="${title} color"><i></i></label>
            <select name="${key}Style" aria-label="${title} line style"><option value="solid">&#8767;</option><option value="dashed">---</option><option value="dotted">...</option></select>`;
        sections[1].prepend(row);
        row.oninput = ()=>{
            const color = form.elements[key], style = form.elements[key+'Style'];
            color.disabled = style.disabled = !form.elements[flag].checked;
            color.nextSibling.style.borderTop = '1px '+style.value+' '+color.value;
        };
    }
    const [defaults,cancel] = form.querySelectorAll('.ema-actions button');
    cancel.onclick = form.querySelector('button').onclick = ()=>dialog.close();
    const fields = {};
    for (const [unit,max] of Object.entries(emaLimits)) {
        const row = document.createElement('div');
        const input = (type,side) => `<input type="${type}" min="1" max="${max}" aria-label="${unit} ${side}" required>`;
        row.innerHTML = `<label><input type="checkbox">${unit}</label>
            ${input('number','minimum')}<div class="ema-track">${input('range','minimum slider')}${input('range','maximum slider')}</div>${input('number','maximum')}`;
        sections[2].append(row);
        const [check,lo,left,right,hi] = row.querySelectorAll('input');
        function sync(source) {
            if (source===left) lo.value = Math.min(+left.value,+right.value);
            if (source===right) hi.value = Math.max(+left.value,+right.value);
            left.value = lo.value;
            right.value = hi.value;
            left.style.zIndex = +right.value===max ? 2 : 1;
            lo.setCustomValidity(+lo.value>+hi.value?'Minimum must be at most the maximum.':'');
            for (const field of [lo,left,right,hi]) field.disabled = !check.checked;
        }
        row.oninput = e=>sync(e.target);
        fields[unit] = {set(values){[check.checked,lo.value,hi.value]=values;sync()},
                        get(){return check.checked?[true,+lo.value,+hi.value]:[false,1,max]}};
    }
    function load(values) {
        for (const unit in fields) fields[unit].set(values[unit]);
        for (const name of styleKeys) {
            const el = form.elements[name];
            if (el.type==='checkbox') el.checked = values[name];
            else el.value = values[name];
        }
        for (const row of sections[1].querySelectorAll('div')) row.oninput();
    }
    defaults.onclick = ()=>load(emaDefaults());
    load(settings);
    form.onsubmit = e=>{
        e.preventDefault();
        const result = {};
        for (const name of styleKeys) {
            const el = form.elements[name];
            result[name] = el.type==='checkbox' ? el.checked : el.value;
        }
        for (const unit in fields) result[unit] = fields[unit].get();
        apply(result);
        dialog.close();
    };
    dialog.onclose = ()=>dialog.remove();
    document.body.append(dialog);
    dialog.showModal();
}

const candleIntervals = [
    ...[1,2,3,5,10,15,30].map(n=>[n+'m','Minutes',n,n]),
    ['1h','Hours',1,60], ['4h','Hours',4,240],
    ['1D','Days',1,0], ['1W','Weeks',1,0], ['1M','Months',1,0]
];

function candleGroup(date, time, interval) {
    const [code,,,minutes] = interval;
    if (minutes) {
        const [h,m] = time.split(':').map(Number);
        const minute = h*60+m, open = minute<555 ? 540 : 555;
        const start = open + Math.floor((minute-open)/minutes)*minutes;
        return date+' '+String(Math.floor(start/60)).padStart(2,'0')+':'+String(start%60).padStart(2,'0');
    }
    if (code==='1M') return date.slice(0,7);
    if (code==='1W') {
        const d = new Date(date+'T00:00:00Z');
        d.setUTCDate(d.getUTCDate()-(d.getUTCDay()+6)%7);
        return d.toISOString().slice(0,10);
    }
    return date;
}

function groupCandles(history, current, date, interval) {
    const result = [];
    function add(day,time,bar) {
        const label = candleGroup(day,time,interval);
        const last = result.at(-1);
        if (!last || last[0]!==label) {
            result.push([label,...bar.slice(1)]);
            return;
        }
        last[2] = Math.max(last[2],bar[2]);
        last[3] = Math.min(last[3],bar[3]);
        last[4] = bar[4];
        if (bar[5]!=null) last[5] = (last[5] || 0)+bar[5];
    }
    for (const bar of history) add(bar[0].slice(0,10),bar[0].slice(11),bar);
    for (const bar of current) add(date,bar[0],bar);
    return result;
}

function createStrikePlot(host, title, entry, sample, context={}) {
    const {name, session, option, historical, replay} = context;
    const intervalKey = 'chart-interval:'+name+(option?':options':':index');
    let interval = candleIntervals[0];
    try { interval = candleIntervals.find(x=>x[0]===localStorage.getItem(intervalKey)) || interval; } catch {}
    if (replay) interval = candleIntervals[0];
    let source, disposed = false;
    const history = new Map(), requests = new AbortController();
    const visible = ()=>emaVisible(settings,interval[1],interval[2]);
    const settingsKey = 'ema-visibility-v1:'+title;
    let settings = emaDefaults();
    try {
        const saved = JSON.parse(localStorage.getItem(settingsKey));
        if (saved && saved.plot===undefined) {
            delete saved.line;
            delete saved.smooth;
        }
        Object.assign(settings,saved);
    } catch {}
    let emaColor = settings.line, smoothColor = settings.smooth;
    let enabled = true, showEma = enabled && visible();
    let markers = {};
    let ema = [], smoothing = [], priorCount = 0;
    host.innerHTML = '<div class="readout"></div><canvas></canvas><div class="chart-tools"></div>';
    const canvas = host.querySelector('canvas'), ctx = canvas.getContext('2d');
    const info = host.firstChild, tools = host.lastChild;
    const header = document.createElement('div'), picker = document.createElement('select');
    header.className = 'chart-head';
    picker.className = 'interval';
    picker.setAttribute('aria-label','Candle timeframe');
    for (const [code,unit,n] of candleIntervals) {
        const category = unit==='Weeks' || unit==='Months' ? 'Days' : unit;
        if (picker.lastChild?.label!==category) {
            const group = document.createElement('optgroup');
            group.label = category;
            picker.append(group);
        }
        const label = unit.toLowerCase();
        picker.lastChild.append(new Option(n+' '+(n===1?label.slice(0,-1):label),code));
    }
    picker.value = interval[0];
    host.prepend(header);
    const historyNote = document.createElement('span');
    historyNote.setAttribute('role','status');
    header.append(picker,info,historyNote);
    const levels = [];
    if (replay) {
        const legend = document.createElement('div');
        legend.className = 'replay-levels';
        legend.textContent = 'Replay | '+replay.setup;
        for (const [label,field,color] of [['Buy','entry','#2255ad'],['SL','stop','#bc2941'],
            ['Trailing SL','active_stop','#ad5700'],['TR','target','#08724d'],['Sell '+replay.sold,'exit','#633cac']]) {
            if (replay[field]==null) continue;
            if (field==='active_stop' && replay.stop===replay.active_stop) continue;
            const item = document.createElement('span');
            item.style.color=color;
            item.textContent=label+' '+replay[field].toFixed(2);
            legend.append(item);
            if (field!=='exit' && field!=='active_stop') levels.push([replay[field],color]);
        }
        legend.append('Exit: '+replay.reason);
        header.after(legend);
    }
    const heading = host.parentElement.querySelector('.strike-title strong');
    canvas.setAttribute('aria-label',title);
    const up = '#00ad83', down = '#f45b43', ink = '#46526a';
    const clamp = (x,a,b) => Math.min(b,Math.max(a,x));
    const volume = new Intl.NumberFormat('en-IN').format;
    let rows = [], start = 0, count = 0, width, cursor, showVolume = true, average = false;
    const pointers = new Map();
    const windowSize = () => Math.max(30,Math.floor((host.clientWidth || 760)/12));
    let following = true, fullSession = false, preferredCount = windowSize();
    const price = new Intl.NumberFormat('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2}).format;
    const rawEntry = entry.slice(0,2)+':'+entry.slice(2);
    let entryTime = rawEntry, frame = 0, lastReadout;
    function scheduleDraw() {
        if (!frame) frame = requestAnimationFrame(draw);
    }
    function draw() {
        cancelAnimationFrame(frame);
        frame = 0;
        if (!rows.length || !canvas.clientWidth) return;
        const ratio = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
        width = Math.max(1,w-74);
        const pixels = Math.round(w*ratio), lines = Math.round(h*ratio);
        if (canvas.width !== pixels) canvas.width = pixels;
        if (canvas.height !== lines) canvas.height = lines;
        ctx.setTransform(ratio,0,0,ratio,0,0);
        ctx.clearRect(0,0,w,h);
        ctx.font = '11px system-ui';
        ctx.textBaseline = 'middle';
        const bottom = h-26, step = width/(count+1);
        const first = Math.floor(start), end = Math.min(rows.length,Math.ceil(start+count));
        const bars = rows.slice(first,end);
        const maxVol = Math.max(0,...bars.map(b=>b[5] || 0));
        const volHeight = showVolume && maxVol ? bottom*.22 : 0;
        const plots = [];
        if (showEma && settings.plot) plots.push([ema,emaColor,settings.lineStyle,'EMA']);
        if (showEma && settings.smoothed) plots.push([smoothing,smoothColor,settings.smoothStyle,'Smoothed MA']);
        const formatEma = value=>settings.precision==='' ? price(value) : value.toFixed(+settings.precision);
        // Fit visible wicks. Distant EMA and trade levels must not flatten premiums.
        const low = Math.min(...bars.map(b=>b[3]));
        const high = Math.max(...bars.map(b=>b[2]));
        const wick = clamp(step/14,1/ratio,2);
        const body = Math.max(1/ratio,step*.74);
        const span = Math.max(.1,high-low), top = (high+low+span)/2;
        const scale = Math.max(1,bottom-volHeight-35)/span;
        const x = i => (i-start+.5)*step, y = p => 16+(top-p)*scale;
        function line(x1,y1,x2,y2,color) {
            ctx.strokeStyle = color;
            ctx.beginPath(); ctx.moveTo(x1,y1); ctx.lineTo(x2,y2); ctx.stroke();
        }
        function text(value,a,b,color=ink) {
            ctx.fillStyle = color; ctx.fillText(value,a,b);
        }
        function tag(value,a,b,size,color) {
            ctx.fillStyle = color; ctx.fillRect(a,b-10,size,20);
            text(value,a+4,b,'white');
        }
        const unit = 10**Math.floor(Math.log10(36/scale));
        const priceStep = [1,2,2.5,5,10].find(n=>n*unit>=36/scale)*unit;
        for (let p=Math.ceil((top-(bottom-25)/scale)/priceStep)*priceStep;y(p)>=8;p+=priceStep) {
            line(0,y(p),width,y(p),'#eef1f5');
            text(price(p),width+6,y(p));
        }
        const spacing = [1,2,5,10,15,30,60,120,240].find(n=>n*step>=58) || 375;
        ctx.save();
        ctx.beginPath(); ctx.rect(0,0,width,h); ctx.clip();
        for (let i=first;i<end;i++) {
            const [time,o,hi,lo,c,v] = rows[i], px = x(i), size = body;
            const axis = time.includes(' ') ? time.slice(-5) : time.length===10 ? time.slice(5) : time;
            if (i%spacing===0 && px>16 && px<width-16) {
                line(px,0,px,bottom,'#f2f4f7');
                text(axis,px-15,bottom+13);
            }
            const color = c>=o ? up : down;
            ctx.lineWidth = Math.min(wick,body);
            line(px,y(hi),px,y(lo),color);
            ctx.lineWidth = 1;
            ctx.fillStyle = color;
            ctx.fillRect(px-size/2,y(Math.max(o,c)),size,Math.max(1,Math.abs(y(o)-y(c))));
            if (volHeight && v) {
                ctx.fillStyle = c>=o ? '#89daca' : '#ffa4ac';
                ctx.fillRect(px-size/2,bottom,size,-v/maxVol*volHeight);
            }
            for (const [action,side] of markers[time] || []) {
                const buy = action==='Buy', py = buy ? y(lo)+10 : y(hi)-10;
                ctx.save();
                ctx.textAlign='center';
                ctx.font='bold 10px system-ui';
                text((buy?'B ':'S ')+side,px,clamp(py,8,bottom-8),buy?'#006653':'#b31c44');
                ctx.restore();
            }
            if (time===entryTime && !markers[time]?.length) {
                ctx.fillStyle = '#345eda';
                ctx.beginPath(); ctx.moveTo(px,y(lo)+3); ctx.lineTo(px-5,y(lo)+11); ctx.lineTo(px+5,y(lo)+11); ctx.fill();
            }
        }
        ctx.beginPath();
        ctx.rect(0,0,width,bottom-volHeight);
        ctx.clip();
        if (replay) {
            ctx.save();
            ctx.setLineDash([5,4]);
            for (const [value,color] of levels) line(0,y(value),width,y(value),color);
            if (interval[0]==='1m') {
                const exitIndex = rows.findIndex(row=>row[0]===replay.sold);
                const changes = replay.changes;
                changes.forEach(([stamp,v],j)=>{
                    const a = rows.findIndex(row=>row[0]===stamp);
                    const b = changes[j+1] ? rows.findIndex(row=>row[0]===changes[j+1][0]) : exitIndex;
                    if (a>=0 && b>a) line(x(a)+step/2,y(v),x(b)+step/2,y(v),'#ad5700');
                });
                ctx.setLineDash([]);
                for (const [stamp,value,color] of [[entryTime,replay.entry,'#2255ad'],[replay.sold,replay.exit,'#633cac']]) {
                    const i = rows.findIndex(row=>row[0]===stamp);
                    if (i<0) continue;
                    ctx.fillStyle = color;
                    ctx.beginPath(); ctx.arc(x(i),y(value),4,0,2*Math.PI); ctx.fill();
                }
            }
            ctx.restore();
        }
        for (const [series,stroke,style] of plots) {
            ctx.beginPath();
            ctx.setLineDash(style==='solid'?[]:style==='dotted'?[1,3]:[5,3]);
            for (let i=first;i<end;i++) ctx.lineTo(x(i),y(series[i]));
            ctx.strokeStyle=stroke; ctx.lineWidth=1; ctx.stroke();
            ctx.setLineDash([]);
        }
        if (average) {
            ctx.beginPath();
            for (let i=Math.max(8,first);i<end;i++) {
                const mean = rows.slice(i-8,i+1).reduce((total,b)=>total+b[4],0)/9;
                ctx.lineTo(x(i),y(mean));
            }
            ctx.strokeStyle='#7351d4'; ctx.lineWidth=1.5; ctx.stroke();
        }
        ctx.restore();
        line(width,0,width,bottom,'#e7ebef');
        line(0,bottom,width,bottom,'#e7ebef');
        const last = rows.at(-1), color = last[4]>=last[1] ? up : down;
        if (y(last[4])>=10 && y(last[4])<=bottom-volHeight-10) {
            ctx.setLineDash([2,2]);
            line(0,y(last[4]),width,y(last[4]),color);
            ctx.setLineDash([]);
            tag(price(last[4]),width,y(last[4]),74,color);
        }
        if (settings.labels && plots.length) {
            const used = [y(last[4])];
            for (const [series,stroke] of plots) {
                const value = series[end-1], base = y(value);
                if (base<0 || base>bottom-volHeight) continue;
                const pos = [0,-20,20,-40,40].map(d=>base+d).find(p=>
                    p>=10 && p<=bottom-volHeight-10 && used.every(other=>Math.abs(other-p)>=20));
                if (pos!==undefined) {
                    tag(formatEma(value),width,pos,74,stroke);
                    used.push(pos);
                }
            }
        }
        const i = cursor ? clamp(Math.floor(start+cursor.x/step),first,end-1) : end-1;
        const [time,o,hi,lo,c,v] = rows[i];
        if (cursor) {
            const py = clamp(cursor.y,10,bottom-10);
            ctx.setLineDash([4,4]);
            line(x(i),0,x(i),bottom,ink); line(0,py,width,py,ink);
            ctx.setLineDash([]);
            const labelWidth = time.length*7+10;
            tag(time,clamp(x(i)-labelWidth/2,0,width-labelWidth),bottom+12,labelWidth,ink);
            tag(price(top-(py-16)/scale),width,py,74,ink);
        }
        if (lastReadout === rows[i]) return;
        lastReadout = rows[i];
        const delta = c-(rows[i-1]?.[4] ?? o);
        info.textContent = time+(interval[3]?' IST   ':'   ');
        const values = document.createElement('span');
        values.style.color = delta>=0 ? '#008467' : '#d8412c';
        values.textContent = 'O '+price(o)+'  H '+price(hi)+'  L '+price(lo)+'  C '+price(c)+'  '+(delta>=0?'+':'')+delta.toFixed(2);
        info.append(values);
        if (settings.inputs || settings.values) {
            for (const [series,stroke,,name] of plots) {
                const label = document.createElement('span');
                label.style.color = stroke;
                label.textContent = '  '+name+(settings.inputs?' 200 Close 0':'')+
                    (settings.values?' '+formatEma(series[i]):'')+
                    (priorCount+i<199?' (warming up)':'');
                info.append(label);
            }
        }
        if (v!=null) info.append('  ·  '+(sample?'Demo volume ':'Volume ')+volume(v));
    }
    function range(n,offset,refresh=false) {
        count = clamp(n,Math.min(6,rows.length),rows.length);
        start = clamp(offset,0,rows.length-count);
        if (!refresh) {
            fullSession = false;
            preferredCount = count;
            following = start+count>=rows.length-.01;
        }
        const label = (following ? 'Following ' : 'Latest ')+rows.at(-1)[0];
        if (latest.textContent !== label) {
            latest.setAttribute('aria-pressed',String(following));
            latest.textContent = label;
        }
        if (pointers.size) scheduleDraw();
        else draw();
    }
    function zoom(factor,focus) {
        const n = clamp(count*factor,Math.min(6,rows.length),rows.length);
        // Toolbar follows the latest bar. Wheel and pinch keep the focused bar in place.
        range(n,following && focus===undefined ? rows.length-n : start+(count-n)*(focus ?? .5));
    }
    function control(label,description,action) {
        const button = document.createElement('button');
        button.type='button'; button.title=description; button.textContent=label;
        button.setAttribute('aria-label',description);
        button.onclick=()=>action(button);
        tools.append(button);
        return button;
    }
    const volumeButton = control('Vol','Toggle volume',b=>{showVolume=!showVolume;b.setAttribute('aria-pressed',showVolume);draw()});
    volumeButton.setAttribute('aria-pressed','true');
    const toggle = control('EMA 200','EMA 200, Close, Offset 0, Smoothing EMA 200',()=>{
        enabled = !enabled;
        refreshEma();
    });
    toggle.setAttribute('aria-pressed',enabled);
    function refreshEma() {
        showEma = enabled && visible();
        toggle.setAttribute('aria-pressed',enabled);
        lastReadout = null;
        draw();
    }
    control('\u2699 EMA','EMA settings',()=>editEma(settings,next=>{
        settings = next;
        emaColor = settings.line;
        smoothColor = settings.smooth;
        try { localStorage.setItem(settingsKey,JSON.stringify(settings)); } catch {}
        refreshEma();
    }));
    control('SMA 9','Nine-candle moving average',b=>{average=!average;b.setAttribute('aria-pressed',average);draw()});
    control('‹','Earlier candles',()=>range(count,start-count/3));
    control('−','Zoom out',()=>zoom(1.3));
    control('+','Zoom in',()=>zoom(1/1.3));
    control('›','Later candles',()=>range(count,start+count/3));
    const latest = control('Latest','Follow latest candle',()=>{
        cursor=null;
        if (fullSession) preferredCount=windowSize();
        fullSession=false;
        following=true;
        range(preferredCount,rows.length-preferredCount,true);
    });
    const reset = ()=>{
        following=fullSession=true;
        range(rows.length,0,true);
    };
    control('Reset','Show all loaded candles',reset);
    if (document.fullscreenEnabled) control('⛶','Toggle full screen',()=>document.fullscreenElement ? document.exitFullscreen() : host.parentElement.requestFullscreen());
    canvas.ondblclick=reset;
    canvas.onwheel=e=>{
        e.preventDefault();
        if (e.shiftKey || Math.abs(e.deltaX)>Math.abs(e.deltaY)) range(count,start+(count+1)*(e.deltaX || e.deltaY)/width);
        else zoom(Math.exp(clamp(e.deltaY*(e.deltaMode?16:1),-200,200)/450),clamp(e.offsetX/width,0,1));
    };
    canvas.onpointerdown=e=>{
        if (e.button || pointers.size>=2) return;
        canvas.setPointerCapture(e.pointerId);
        pointers.set(e.pointerId,e.offsetX);
        cursor={x:e.offsetX,y:e.offsetY}; draw();
    };
    canvas.onpointermove=e=>{
        cursor={x:e.offsetX,y:e.offsetY};
        if (!pointers.has(e.pointerId)) return scheduleDraw();
        const old=pointers.get(e.pointerId);
        pointers.set(e.pointerId,e.offsetX);
        if (pointers.size===1) range(count,start+(old-e.offsetX)*(count+1)/width);
        else {
            const other=pointers.get([...pointers.keys()].find(id=>id!==e.pointerId));
            zoom(Math.abs(old-other)/Math.max(1,Math.abs(e.offsetX-other)),other/width);
        }
    };
    canvas.onpointerleave=()=>{cursor=null;scheduleDraw()};
    canvas.onpointerup=canvas.onpointercancel=canvas.onlostpointercapture=e=>pointers.delete(e.pointerId);
    const observer = new ResizeObserver(draw);
    observer.observe(canvas);
    function renderInterval() {
        if (!source || disposed) return;
        const {next,seed,events} = source;
        const [code,,,minutes] = interval;
        const anchor = rows[Math.floor(start)]?.[0];
        const key = minutes ? 'minutes' : 'days';
        const prior = history.get(key);
        const live = document.body.hasAttribute('data-live') && !historical && !sample && session;
        let initial = seed;
        markers = events;
        rows = next;
        entryTime = rawEntry;
        if (code!=='1m') {
            if (live && !history.has(key)) {
                history.set(key,null);
                const path = [key,session,name,...(option || [])].map(encodeURIComponent).join('/');
                fetch('/api/chart-history/'+path,{signal:requests.signal})
                    .then(r=>r.ok ? r.json() : [])
                    .catch(()=>[])
                    .then(data=>{
                        history.set(key,data);
                        if (interval[0]!=='1m' && (interval[3]?'minutes':'days')===key) renderInterval();
                    });
            }
            rows = groupCandles(prior || [],next,session,interval);
            initial = null;
            const compact = minutes && minutes<60;
            const bucket = time=>{
                const label = candleGroup(session,time,interval);
                return compact ? label.slice(-5) : label;
            };
            if (compact) {
                const split = rows.findIndex(bar=>bar[0].startsWith(session+' '));
                if (split>0) {
                    const prefix = sessionEma200(rows.slice(0,split));
                    initial = [prefix.ema.at(-1),prefix.smoothing.at(-1),split];
                    rows = rows.slice(split);
                }
                for (const bar of rows) bar[0] = bar[0].slice(-5);
            }
            markers = {};
            for (const [time,marks] of Object.entries(events)) {
                (markers[bucket(time)] ||= []).push(...marks);
            }
            entryTime = entry ? bucket(rawEntry) : '';
        }
        const loading = code!=='1m' && live && history.get(key)===null;
        historyNote.textContent = loading ? 'Loading history...' :
            code!=='1m' && !prior?.length ? 'Session only' : '';
        picker.title = loading ? 'Loading earlier candles' : 'Candle timeframe';
        if (heading) heading.textContent = heading.textContent.replace(/\b\d+[mhDWM]\b/,code);
        canvas.setAttribute('aria-label',title.replace(/\b1m\b/,code));
        showEma = enabled && visible();
        ({ema,smoothing} = sessionEma200(rows,initial));
        priorCount = initial?.[2] || 0;
        lastReadout = null;
        if (!count && replay && code==='1m') {
            const index = rows.findIndex(row=>row[0]===entryTime);
            if (index>=0) {
                following = false;
                preferredCount = Math.max(Math.min(36,windowSize()), rows.findIndex(row=>row[0]===replay.sold)-index+18);
                start = Math.max(0,index-12);
            }
        } else if (!count && entry) {
            const entryIndex = rows.findIndex(row=>row[0]===entryTime);
            if (entryIndex>=0) preferredCount = Math.max(preferredCount,rows.length-entryIndex+4);
        }
        volumeButton.hidden = !rows.some(bar=>bar[5]>0);
        if (fullSession) reset();
        else if (following) range(preferredCount,rows.length-preferredCount,true);
        else {
            const index = !count && replay ? start : rows.findIndex(bar=>bar[0]>=anchor);
            range(preferredCount,index<0 ? start : index+start%1,true);
        }
    }
    picker.onchange = ()=>{
        interval = candleIntervals.find(x=>x[0]===picker.value);
        try { localStorage.setItem(intervalKey,interval[0]); } catch {}
        if (history.get(interval[3]?'minutes':'days')?.length===0) history.delete(interval[3]?'minutes':'days');
        cursor = null;
        following = true;
        fullSession = false;
        count = 0;
        preferredCount = windowSize();
        renderInterval();
    };
    return {
        destroy(){
            disposed = true;
            requests.abort();
            observer.disconnect();
            cancelAnimationFrame(frame);
        },
        update(next,seed=null,events={}){
            source = {next,seed,events};
            renderInterval();
        }
    };
}
