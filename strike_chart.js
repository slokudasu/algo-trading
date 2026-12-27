function createStrikePlot(host, title, entry, sample) {
    host.innerHTML = '<div class="readout"></div><canvas></canvas><div class="chart-tools"></div>';
    const canvas = host.querySelector('canvas'), ctx = canvas.getContext('2d');
    const info = host.firstChild, tools = host.lastChild;
    canvas.setAttribute('aria-label',title);
    const up = '#00ad83', down = '#f45b43', ink = '#46526a';
    const clamp = (x,a,b) => Math.min(b,Math.max(a,x));
    const volume = new Intl.NumberFormat('en-IN').format;
    let rows = [], start = 0, count = 0, width, cursor, showVolume = true, average = false;
    const pointers = new Map();
    const windowSize = () => Math.max(30,Math.floor((host.clientWidth || 760)/12));
    let following = true, fullSession = false, preferredCount = windowSize();
    const price = new Intl.NumberFormat('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2}).format;
    const entryTime = entry.slice(0,2)+':'+entry.slice(2);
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
        ctx.font = '11px system-ui';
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
            ctx.fillStyle = color; ctx.fillRect(a,b-10,size,20);
            text(value,a+4,b,'white');
        }
        const unit = 10**Math.floor(Math.log10(36/scale));
        const interval = [1,2,2.5,5,10].find(n=>n*unit>=36/scale)*unit;
        for (let p=Math.ceil((top-(bottom-25)/scale)/interval)*interval;y(p)>=8;p+=interval) {
            line(0,y(p),width,y(p),'#eef1f5');
            text(price(p),width+6,y(p));
        }
        const spacing = [1,2,5,10,15,30,60,120,240].find(n=>n*step>=58) || 375;
        ctx.save();
        ctx.beginPath(); ctx.rect(0,0,width,h); ctx.clip();
        for (let i=first;i<end;i++) {
            const [time,o,hi,lo,c,v] = rows[i], px = x(i), size = Math.max(1,step*.74);
            const [hour,minute] = time.split(':').map(Number);
            if ((hour*60+minute)%spacing===0 && px>16 && px<width-16) {
                line(px,0,px,bottom,'#f2f4f7');
                text(time,px-15,bottom+13);
            }
            const color = c>=o ? up : down;
            line(px,y(hi),px,y(lo),color);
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
        ctx.restore();
        line(width,0,width,bottom,'#e7ebef');
        line(0,bottom,width,bottom,'#e7ebef');
        const last = rows.at(-1), color = last[4]>=last[1] ? up : down;
        if (y(last[4])>=10 && y(last[4])<=bottom-10) {
            ctx.setLineDash([2,2]);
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
            tag(time,clamp(x(i)-21,0,width-45),bottom+12,45,ink);
            tag(price(top-(py-16)/scale),width,py,74,ink);
        }
        if (lastReadout === rows[i]) return;
        lastReadout = rows[i];
        const delta = c-(rows[i-1]?.[4] ?? o);
        info.textContent = time+' IST   ';
        const values = document.createElement('span');
        values.style.color = delta>=0 ? '#008467' : '#d8412c';
        values.textContent = 'O '+price(o)+'  H '+price(hi)+'  L '+price(lo)+'  C '+price(c)+'  '+(delta>=0?'+':'')+delta.toFixed(2);
        info.append(values);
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
    const volumeButton = control('Vol','Toggle volume',b=>{showVolume=!showVolume;b.setAttribute('aria-pressed',showVolume);draw()});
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
    control('Reset','Show full session',reset);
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
    return {
        destroy(){observer.disconnect();cancelAnimationFrame(frame)},
        update(next){
            const anchor = rows[Math.floor(start)]?.[0];
            rows=next;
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
    };
}
