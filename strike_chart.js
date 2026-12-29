// Input rows contain one trading session, ordered by exchange time.
function candleBucket(time, minutes, open) {
    const [h,m] = time.split(':').map(Number);
    const start = open + Math.floor((h*60+m-open)/minutes)*minutes;
    return String(Math.floor(start/60)).padStart(2,'0')+':'+String(start%60).padStart(2,'0');
}

function groupCandles(source, minutes, open) {
    if (minutes===1) return source;
    const result = [];
    for (const [time,o,h,l,c,v] of source) {
        const bucket = candleBucket(time,minutes,open);
        const last = result.at(-1);
        if (!last || last[0]!==bucket) {
            result.push([bucket,o,h,l,c,v]);
        } else {
            last[2] = Math.max(last[2],h);
            last[3] = Math.min(last[3],l);
            last[4] = c;
            if (v!=null) last[5] = (last[5] ?? 0)+v;
        }
    }
    return result;
}

function createStrikePlot(host, title, entry, sample) {
    host.innerHTML = '<div class="readout"></div><canvas></canvas><div class="chart-tools"></div>';
    const canvas = host.querySelector('canvas'), ctx = canvas.getContext('2d');
    const info = host.firstChild, tools = host.lastChild;
    const sessionOpen = title.startsWith('CRUDEOILM') ? 540 : 555;
    const toolbar = document.createElement('div');
    toolbar.className = 'interval-bar';
    const selector = document.createElement('select');
    selector.setAttribute('aria-label',title+' candle interval');
    for (const [label,unit,values] of [['Minutes','minute',[1,2,3,5,10,15,30]],['Hours','hour',[1,4]],['Days','day',[1]]]) {
        const group = document.createElement('optgroup');
        group.label = label;
        for (const n of values) {
            group.append(new Option(n+' '+unit+(n>1?'s':''),n*({minute:1,hour:60,day:1440}[unit])));
        }
        selector.append(group);
    }
    for (const unit of ['week','month']) {
        const option = new Option('1 '+unit+' - needs history',unit);
        option.disabled = true;
        selector.lastChild.append(option);
    }
    toolbar.append(selector,info);
    const note = document.createElement('div');
    note.className = 'pattern-note';
    canvas.before(toolbar,note);
    const indexChart = title==='NIFTY 50' || title==='SENSEX';
    let study = {}, showPatterns = true, lastClosed = -1;
    function describe(time) {
        note.hidden = !showPatterns;
        if (!showPatterns) return;
        const labels = study.labels?.[minutes];
        if (!labels) {
            note.textContent = 'Pattern labels available on 1m, 5m and 15m charts';
            return;
        }
        const end = time.split(':').map(Number);
        const last = end[0]*60+end[1]+minutes-1;
        const stamp = String(Math.floor(last/60)).padStart(2,'0')+':'+String(last%60).padStart(2,'0');
        const state = study.states?.[stamp];
        const names = (labels[time] || []).map(([name])=>name).join(' / ');
        const summary = time+'  '+(names || (state ? 'No '+minutes+'m pattern' : 'Awaiting closed candles'));
        if (!state) {
            note.textContent = summary;
            return;
        }
        const frames = [1,5,15].map((m,i)=>m+'m '+(state[i]>0?'up':state[i]<0?'down':'flat / unavailable'));
        const vote = state[4];
        const side = vote>0 ? 'CE' : vote<0 ? 'PE' : '';
        const bias = side ? side+' support +'+Math.abs(vote) : 'No net pattern support';
        note.textContent = summary+' | '+frames.join(' / ')+(indexChart ? ' | '+bias : '');
        note.title = 'One vote per closed timeframe. A Doji needs a range break. Support alone does not trigger an entry.';
    }
    let source = [], minutes = 1;
    function setIntervalLabel() {
        canvas.setAttribute('aria-label',title+' · '+selector.selectedOptions[0].text);
    }
    setIntervalLabel();
    const up = '#00b386', down = '#ff5630', ink = '#535b72';
    const clamp = (x,a,b) => Math.min(b,Math.max(a,x));
    const volume = new Intl.NumberFormat('en-IN').format;
    let rows = [], start = 0, count = 0, width, cursor, showVolume = true, average = false;
    const pointers = new Map();
    const windowSize = () => Math.max(30,Math.floor((host.clientWidth || 760)/7.5));
    let following = true, fullSession = false, preferredCount = windowSize();
    const price = new Intl.NumberFormat('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2}).format;
    const entryMinute = entry.slice(0,2)+':'+entry.slice(2);
    let entryTime = entryMinute;
    let frame = 0, lastReadout;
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
        ctx.font = '11px Arial, sans-serif';
        ctx.textBaseline = 'middle';
        const bottom = h-26, step = width/(count+1);
        const first = Math.floor(start), end = Math.min(rows.length,Math.ceil(start+count));
        const bars = rows.slice(first,end);
        const maxVol = Math.max(0,...bars.map(b=>b[5] || 0));
        const volHeight = showVolume && maxVol ? bottom*.22 : 0;
        const low = Math.min(...bars.map(b=>b[3])), high = Math.max(...bars.map(b=>b[2]));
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
            ctx.fillStyle = color; ctx.fillRect(a,b-8,size,16);
            text(value,a+4,b,'white');
        }
        const unit = 10**Math.floor(Math.log10(44/scale));
        const interval = [1,2,2.5,5,10].find(n=>n*unit>=44/scale)*unit;
        for (let p=Math.ceil((top-(bottom-25)/scale)/interval)*interval;y(p)>=8;p+=interval) {
            line(0,y(p),width,y(p),'#f1f2f4');
            text(price(p),width+6,y(p));
        }
        const spacing = [1,2,5,10,15,30,60,120,240].find(n=>n*step>=76) || 375;
        ctx.save();
        ctx.beginPath(); ctx.rect(0,0,width,h); ctx.clip();
        for (let i=first;i<end;i++) {
            const [time,o,hi,lo,c,v] = rows[i], px = x(i), size = Math.max(1,Math.min(24,step*.64));
            const [hour,minute] = time.split(':').map(Number);
            if ((minutes===1 ? (hour*60+minute)%spacing===0 : i%Math.max(1,Math.ceil(70/step))===0) && px>16 && px<width-16) {
                line(px,0,px,bottom,'#f1f2f4');
                text(minutes===1440?'1D':time,px-15,bottom+13);
            }
            const color = c>=o ? up : down;
            const wick = (Math.floor(px*ratio)+.5)/ratio;
            line(wick,y(hi),wick,y(lo),color);
            ctx.fillStyle = color;
            ctx.fillRect(px-size/2,y(Math.max(o,c)),size,Math.max(1,Math.abs(y(o)-y(c))));
            if (volHeight && v) {
                ctx.fillStyle = c>=o ? '#89daca' : '#ffa4ac';
                ctx.fillRect(px-size/2,bottom,size,-v/maxVol*volHeight);
            }
            if (time===entryTime) {
                ctx.fillStyle = '#345eda';
                ctx.beginPath(); ctx.moveTo(px,y(lo)+3); ctx.lineTo(px-5,y(lo)+11); ctx.lineTo(px+5,y(lo)+11); ctx.fill();
            }
        }
        if (average) {
            ctx.beginPath();
            for (let i=Math.max(8,first);i<end;i++) {
                const mean = rows.slice(i-8,i+1).reduce((total,b)=>total+b[4],0)/9;
                ctx.lineTo(x(i),y(mean));
            }
            ctx.strokeStyle='#7351d4'; ctx.lineWidth=1.5; ctx.stroke();
        }
        if (showPatterns && study.labels?.[minutes]) {
            const occupied = [Infinity,Infinity];
            for (let j=end-1;j>=first;j--) {
                const [stamp,,high,low] = rows[j];
                const marks = study.labels[minutes][stamp];
                if (!marks?.length) continue;
                const [name,sign] = marks.at(-1);
                const color = sign>0?'#00785c':sign<0?'#c73b24':ink;
                const lane = sign>0 ? 1 : 0;
                const px = x(j), py = clamp(sign>0?y(low)+6:y(high)-6,5,bottom-5);
                ctx.fillStyle=color;
                ctx.beginPath();ctx.arc(px,py,2.3,0,Math.PI*2);ctx.fill();
                const vote = indexChart && minutes===1 && study.states[stamp]?.[4];
                const side = vote>0 && sign>0 ? 'CE' : vote<0 && sign<0 ? 'PE' : '';
                const label = side ? name+' / '+side : name;
                const size = ctx.measureText(label).width+8;
                const left = clamp(px-size/2,1,width-size-1);
                if (left+size+5>occupied[lane] || size>width) continue;
                const ty = clamp(py+(lane?13:-13),9,bottom-9);
                ctx.fillStyle='rgba(255,255,255,.94)';
                ctx.fillRect(left,ty-8,size,16);
                text(label,left+4,ty,color);
                occupied[lane]=left;
            }
        }
        ctx.restore();
        line(width,0,width,bottom,'#e7ebef');
        line(0,bottom,width,bottom,'#e7ebef');
        const last = rows.at(-1), color = last[4]>=last[1] ? up : down;
        if (y(last[4])>=10 && y(last[4])<=bottom-10) {
            ctx.setLineDash([1,2]);
            line(0,y(last[4]),width,y(last[4]),color);
            ctx.setLineDash([]);
            tag(price(last[4]),width,y(last[4]),74,color);
        }
        const i = cursor ? clamp(Math.floor(start+cursor.x/step),first,end-1) : end-1;
        const [time,o,hi,lo,c,v] = rows[i];
        if (cursor) {
            const py = clamp(cursor.y,10,bottom-10);
            ctx.setLineDash([4,4]);
            line(x(i),0,x(i),bottom,ink); line(0,py,width,py,ink);
            ctx.setLineDash([]);
            tag(time,clamp(x(i)-21,0,width-45),bottom+12,45,"#2962ff");
            tag(price(top-(py-16)/scale),width,py,74,"#2962ff");
        }
        if (lastReadout === rows[i]) return;
        lastReadout = rows[i];
        // The live last candle is still forming. Keep the last closed study visible.
        const [hh,mm] = time.split(':').map(Number);
        const active = !cursor && i>0 && lastClosed>=0 &&
            hh*60+mm+minutes-1 > lastClosed;
        describe(active ? rows[i-1][0] : time);
        const delta = c-(rows[i-1]?.[4] ?? o);
        info.textContent = time+' IST  ·  ';
        const values = document.createElement('span');
        values.style.color = delta>=0 ? '#008467' : '#d8412c';
        values.textContent = 'O '+price(o)+'  H '+price(hi)+'  L '+price(lo)+'  C '+price(c)+'  '+(delta>=0?'+':'')+delta.toFixed(2);
        const previous = rows[i-1]?.[4] ?? o;
        if (previous) values.textContent += ' ('+(delta>=0?'+':'')+(100*delta/previous).toFixed(2)+'%)';
        info.append(values);
        if (showVolume && v!=null) info.append('  ·  '+(sample?'Demo volume ':'Volume ')+volume(v));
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
    function zoom(factor,focus=.5) {
        const n = clamp(count*factor,Math.min(6,rows.length),rows.length);
        range(n,following ? rows.length-n : start+(count-n)*focus);
    }
    function control(label,description,action) {
        const button = document.createElement('button');
        button.type='button'; button.title=description; button.textContent=label;
        button.setAttribute('aria-label',description);
        button.onclick=()=>action(button);
        tools.append(button);
        return button;
    }
    const patternButton = control('Patterns','Show closed-candle patterns and timeframe confirmation',b=>{
        showPatterns=!showPatterns;
        b.setAttribute('aria-pressed',showPatterns);
        lastReadout=null;
        draw();
    });
    patternButton.setAttribute('aria-pressed','true');
    const volumeButton = control('Volume','Toggle volume',b=>{showVolume=!showVolume;lastReadout=null;b.setAttribute('aria-pressed',showVolume);draw()});
    volumeButton.setAttribute('aria-pressed','true');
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
    control('Fit','Show full session',reset);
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
    selector.onchange = () => {
        minutes = Number(selector.value);
        entryTime = entry ? candleBucket(entryMinute,minutes,sessionOpen) : '';
        setIntervalLabel();
        cursor = lastReadout = null;
        count = start = 0;
        preferredCount = windowSize();
        following = true;
        fullSession = false;
        update(source);
    };
    function update(next,patterns=study){
        study=patterns || {};
        const latestTime = Object.keys(study.states || {}).at(-1);
        lastClosed = latestTime ? Number(latestTime.slice(0,2))*60+Number(latestTime.slice(3)) : -1;
        lastReadout=null;
        const anchor = rows[Math.floor(start)]?.[0];
        source=next;
        rows=groupCandles(source,minutes,sessionOpen);
        if (!count && entry) {
            const entryIndex = rows.findIndex(row=>row[0]===entryTime);
            if (entryIndex>=0) preferredCount = Math.max(preferredCount,rows.length-entryIndex+4);
        }
        volumeButton.hidden = !rows.some(bar=>bar[5]>0);
        if (fullSession) reset();
        else if (following) range(preferredCount,rows.length-preferredCount,true);
        else {
            const index = rows.findIndex(bar=>bar[0]>=anchor);
            range(preferredCount,index<0 ? start : index+start%1,true);
        }
    }
    return {update, destroy(){observer.disconnect();cancelAnimationFrame(frame)}};
}
