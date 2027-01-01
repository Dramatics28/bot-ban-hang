// Ô soạn chữ có emoji — chuyển từ bản mẫu mockup-2026-12-05/pe-ed.js, thêm định dạng 'txt'.
// Emoji nào cũng bấm được để gán ID emoji Premium (có nút Gỡ). Có ID: chấm tím nhỏ; chưa có: emoji thường.
// Khung đứt chỉ cho ô chèn bằng nút "Chèn emoji Premium" mà chưa điền ID (class need).
// Xuất: 'tg'  → HTML Telegram: <tg-emoji emoji-id="…">⚡</tg-emoji>, emoji thường làm dự phòng; <b>
//       'spam'→ kiểu đăng nhóm: [⚡](emoji/<id>), **đậm**
//       'plain'→ chữ thường (để đếm ký tự)
//       'txt' → chữ thường như admin gõ, chỉ emoji Premium ghi bằng <tg-emoji> (server tự thoát chữ khi gửi)
(function(){
var RE=/(?:\p{Regional_Indicator}{2}|\p{Extended_Pictographic})(?:️|⃣|[\u{1F3FB}-\u{1F3FF}]|‍\p{Extended_Pictographic}️?)*/gu;
function esc(t){return String(t==null?'':t).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function okId(id){return /^\d{5,25}$/.test(id||'')}
function hue(id){var h=0;String(id).split('').forEach(function(c){h=(h*31+c.charCodeAt(0))%360});return h}
function span(fb,id,need){return '<span class="pe-e'+(okId(id)?' has':need?' need':'')+'" contenteditable="false" data-fb="'+esc(fb)+'" data-id="'+(okId(id)?id:'')+'"'+
  ' title="'+(okId(id)?'Emoji Premium · ID '+id+' · bấm để sửa':need?'Emoji Premium chưa có ID · bấm để điền':'Bấm để gán ID emoji Premium')+'">'+esc(fb)+'</span>'}
// chữ nguồn → HTML trong ô soạn
function load(t,fmt){t=t||'';var h;
  if(fmt==='txt')h=esc(t.replace(/<tg-emoji emoji-id="(\d+)">([\s\S]*?)<\/tg-emoji>/g,function(_,id,fb){return '\u0001'+encodeURIComponent(fb)+'\u0002'+id+'\u0003'}));
  else if(fmt==='tg')h=t.replace(/<tg-emoji emoji-id="([^"]*)">([\s\S]*?)<\/tg-emoji>/g,function(_,id,fb){return '\u0001'+encodeURIComponent(fb)+'\u0002'+id+'\u0003'});
  else if(fmt==='spam')h=esc(t).replace(/\[([^\]]*)\]\(emoji\/(\d+)\)/g,function(_,fb,id){return '\u0001'+encodeURIComponent(fb)+'\u0002'+id+'\u0003'}).replace(/\*\*(.+?)\*\*/g,'<b>$1</b>');
  else h=esc(t);
  // emoji thường còn lại → span bấm được (không đụng thẻ HTML)
  h=h.split(/(<[^>]*>|\u0001[^\u0003]*\u0003)/).map(function(p){return p.charAt(0)==='<'||p.charAt(0)==='\u0001'?p:p.replace(RE,function(e){return span(e,'')})}).join('');
  return h.replace(/\u0001([^\u0002]*)\u0002([^\u0003]*)\u0003/g,function(_,fb,id){return span(decodeURIComponent(fb),id,!okId(id))}).replace(/\n/g,'<br>')}
function ser(n,fmt){var o='';[].forEach.call(n.childNodes,function(c){
  if(c.nodeType===3){var v=c.nodeValue.replace(/ /g,' ');o+=fmt==='tg'?esc(v).replace(/&quot;/g,'"'):v}
  else if(c.nodeType!==1)return;
  else if(c.classList.contains('pe-e')){var id=c.dataset.id,fb=c.dataset.fb;
    o+=okId(id)?(fmt==='tg'||fmt==='txt'?'<tg-emoji emoji-id="'+id+'">'+esc(fb)+'</tg-emoji>':fmt==='spam'?'['+fb+'](emoji/'+id+')':fb):fb}
  else if(c.tagName==='BR')o+='\n';
  else if(c.tagName==='B'||c.tagName==='STRONG'){var i=ser(c,fmt);if(i)o+=fmt==='tg'?'<b>'+i+'</b>':fmt==='spam'?'**'+i+'**':i}
  else if(c.tagName==='DIV'||c.tagName==='P'){if(o&&o.slice(-1)!=='\n')o+='\n';o+=ser(c,fmt)}
  else o+=ser(c,fmt)});return o}
// bọc emoji mới gõ/dán thành span, giữ con trỏ
function wrap(el){var s=getSelection(),an=s.rangeCount?s.anchorNode:null,ao=s.rangeCount?s.anchorOffset:0,caret=null,
  w=document.createTreeWalker(el,NodeFilter.SHOW_TEXT,{acceptNode:function(t){return t.parentNode.closest('.pe-e')?2:1}}),list=[];
  while(w.nextNode())list.push(w.currentNode);
  list.forEach(function(t){var v=t.nodeValue,m,last=0,frag=document.createDocumentFragment(),hit=false;RE.lastIndex=0;
    while((m=RE.exec(v))){hit=true;var before=document.createTextNode(v.slice(last,m.index));frag.appendChild(before);
      if(t===an&&ao>=last&&ao<=m.index)caret=[before,ao-last];
      var tmp=document.createElement('span');tmp.innerHTML=span(m[0],'');var sp=tmp.firstChild;frag.appendChild(sp);
      if(t===an&&ao>m.index&&ao<=m.index+m[0].length)caret=['after',sp];last=m.index+m[0].length}
    if(!hit)return;var rest=document.createTextNode(v.slice(last));frag.appendChild(rest);if(t===an&&ao>=last&&!caret)caret=[rest,ao-last];
    t.parentNode.replaceChild(frag,t)});
  if(caret){var r=document.createRange();if(caret[0]==='after'){r.setStartAfter(caret[1])}else r.setStart(caret[0],caret[1]);r.collapse(true);s.removeAllRanges();s.addRange(r)}}
function count(el){var a=el.querySelectorAll('.pe-e');return{total:a.length,has:el.querySelectorAll('.pe-e.has').length,need:el.querySelectorAll('.pe-e.need').length}}
// ---- ô nhỏ gán ID (một cái dùng chung) ----
var pop=document.createElement('div');pop.className='pe-pop';pop.hidden=true;pop.setAttribute('role','dialog');pop.setAttribute('aria-label','Gán ID emoji Premium');
pop.innerHTML='<p class="pe-pop-h"><span class="pe-pop-e"></span> ID emoji Premium</p><input class="k-in num" inputmode="numeric" autocomplete="off" placeholder="Dán ID, chỉ gồm số" aria-label="ID emoji Premium">'+
  '<small class="pe-pop-s"></small><div class="pe-pop-a"><button type="button" class="btn" data-p="rm">Gỡ</button><button type="button" class="btn" data-p="skip">Bỏ qua</button><button type="button" class="btn" data-p="x">Đóng</button><button type="button" class="btn primary" data-p="ok">Lưu</button></div>';
document.body.appendChild(pop);
var cur=null,curEl=null,seq=false,IN=pop.querySelector('input');
function place(sp){var r=sp.getBoundingClientRect(),z=window.kZoom?kZoom():1,w=Math.min(300,innerWidth-16);pop.style.width=w/z+'px';
  pop.style.left=Math.max(8,Math.min(r.left-20,innerWidth-w-8))/z+'px';var t=r.bottom+8,h=pop.getBoundingClientRect().height||170;pop.style.top=(t+h>innerHeight-8&&r.top-h-8>8?r.top-h-8:t)/z+'px'}
addEventListener('scroll',function(){if(cur&&!pop.hidden)place(cur)},true);addEventListener('resize',function(){if(cur&&!pop.hidden)place(cur)});
function open(sp,el,inSeq){cur=sp;curEl=el;seq=!!inSeq;var host=el.closest('dialog[open]')||document.body;if(pop.parentNode!==host)host.appendChild(pop);pop.hidden=false;
  pop.querySelector('.pe-pop-e').textContent=sp.dataset.fb;IN.value=sp.dataset.id;
  pop.querySelector('.pe-pop-s').textContent='Khách không có Premium thấy '+sp.dataset.fb+' thường.';
  if(seq){var c=count(el);pop.querySelector('.pe-pop-s').textContent='Khách không có Premium thấy '+sp.dataset.fb+' thường. Đã gán '+c.has+'/'+c.total+'.'}
  pop.querySelector('[data-p=rm]').hidden=!sp.dataset.id&&!sp.classList.contains('need');pop.querySelector('[data-p=skip]').hidden=!seq;
  pop.querySelector('[data-p=ok]').textContent=seq?'Lưu, sang emoji sau':'Lưu';
  el.querySelectorAll('.pe-e.cur').forEach(function(x){x.classList.remove('cur')});sp.classList.add('cur');place(sp);IN.focus()}
function close(){if(cur)cur.classList.remove('cur');pop.hidden=true;cur=null;seq=false}
function set(sp,id){var tmp=document.createElement('span');tmp.innerHTML=span(sp.dataset.fb,id,false);var n=tmp.firstChild;sp.replaceWith(n);return n}
function next(el,after){var a=[].slice.call(el.querySelectorAll('.pe-e:not(.has)')),i=after?a.indexOf(after):-1;return a[i+1]||null}
function changed(el){el.dispatchEvent(new Event('input',{bubbles:true}))}
pop.addEventListener('click',function(e){var b=e.target.closest('[data-p]');if(!b||!cur)return;var p=b.dataset.p,el=curEl,sp=cur;
  if(p==='x'){close();return}
  if(p==='rm'){set(sp,'');close();changed(el);return}
  if(p==='ok'){var id=IN.value.replace(/\s/g,'');if(!okId(id)){if(window.ktoast)ktoast('ID emoji Premium chỉ gồm số');IN.focus();return}
    var n=set(sp,id);changed(el);if(seq){var nx=next(el,null);if(nx){open(nx,el,true);return}if(window.ktoast)ktoast('Đã gán hết emoji')}close();return}
  if(p==='skip'){var s2=next(el,sp);if(s2){sp.classList.remove('cur');open(s2,el,true)}else close()}});
IN.addEventListener('keydown',function(e){if(e.key==='Enter'){e.preventDefault();pop.querySelector('[data-p=ok]').click()}else if(e.key==='Escape')close()});
document.addEventListener('mousedown',function(e){if(!pop.hidden&&!pop.contains(e.target)&&!e.target.closest('.pe-e'))close()});
// ---- gắn vào một ô ----
function mount(el,o){o=o||{};if(el.peMounted)return el;el.peMounted=1;var fmt=o.fmt||'tg';
  el.setAttribute('contenteditable','true');el.classList.add('pe-ed');
  var bar=document.createElement('div');bar.className='pe-bar';bar.innerHTML='<span class="pe-cnt"></span><button type="button" class="btn sm" data-pe="seq">Gán lần lượt</button>';
  el.insertAdjacentElement('afterend',bar);
  function upd(){var c=count(el);bar.querySelector('.pe-cnt').innerHTML=c.total?'Đã gán Premium <b>'+c.has+'/'+c.total+'</b> emoji · bấm vào emoji để gán ID':'Chưa có emoji. Emoji gõ vào đây bấm được để gán ID Premium.';
    bar.querySelector('[data-pe=seq]').hidden=!c.total||c.has===c.total}
  bar.querySelector('[data-pe=seq]').addEventListener('click',function(){var s=next(el,null);if(s){s.scrollIntoView({block:'nearest'});open(s,el,true)}});
  el.addEventListener('input',function(){wrap(el);upd()});
  el.addEventListener('click',function(e){var sp=e.target.closest('.pe-e');if(sp)open(sp,el,false)});
  el.addEventListener('paste',function(e){e.preventDefault();document.execCommand('insertText',false,(e.clipboardData||window.clipboardData).getData('text'))});
  el.peSet=function(t,f){el.innerHTML=load(t,f||fmt);upd()};
  el.peGet=function(f){return ser(el,f||fmt).replace(/\n+$/,'')};
  el.peCount=function(){return count(el)};
  el.peInsert=function(fb,id,range){var tmp=document.createElement('span');tmp.innerHTML=span(fb,id,!okId(id));var n=tmp.firstChild;
    if(range&&el.contains(range.startContainer)){range.deleteContents();range.insertNode(n);range.setStartAfter(n)}else el.appendChild(n);upd();changed(el);return n};
  el.peUpd=upd;
  // đọc .value như ô gõ cũ: trả về chữ theo định dạng của ô (tb-gui.js dùng)
  Object.defineProperty(el,'value',{configurable:true,get:function(){return el.peGet(o.valueFmt||fmt)},set:function(v){el.peSet(v)}});
  if(o.text!=null)el.peSet(o.text);else upd();
  return el}
// biến <textarea> thành ô soạn (giữ id, nhãn, chữ sẵn có)
function fromTextarea(ta,o){var d=document.createElement('div');d.id=ta.id;d.className='k-in pe-ta';d.setAttribute('role','textbox');d.setAttribute('aria-multiline','true');
  var lb=ta.id&&document.querySelector('label[for="'+ta.id+'"]');if(lb){lb.id=lb.id||ta.id+'-l';d.setAttribute('aria-labelledby',lb.id);lb.addEventListener('click',function(){d.focus()})}
  if(ta.placeholder)d.dataset.ph=ta.placeholder;ta.replaceWith(d);o=o||{};if(o.text==null)o.text=ta.value;return mount(d,o)}
// HTML Telegram → xem trước: emoji có ID hiện ô ảnh Premium (như ảnh danh mục)
function prevHtml(t){return t.replace(/<tg-emoji emoji-id="([^"]*)">([\s\S]*?)<\/tg-emoji>/g,function(_,id,fb){return '<span class="wimg sm tg-pe" style="--h:'+hue(id)+'" title="Emoji Premium · ID '+esc(id)+'" aria-hidden="true">'+fb+'</span>'}).replace(/\n/g,'<br>')}
window.PEED={prevHtml:prevHtml,mount:mount,fromTextarea:fromTextarea,load:load,ser:ser,okId:okId,hue:hue,esc:esc};
// web thật: <textarea data-pe> giữ nguyên để gửi form, ô soạn hiện thay và chép chữ về textarea
document.querySelectorAll('textarea[data-pe]').forEach(function(ta){var d=document.createElement('div');d.className='k-in pe-ta';d.setAttribute('role','textbox');d.setAttribute('aria-multiline','true');
  var lb=ta.id&&document.querySelector('label[for="'+ta.id+'"]');if(lb){lb.id=lb.id||ta.id+'-l';d.setAttribute('aria-labelledby',lb.id);lb.addEventListener('click',function(){d.focus()})}
  var f=ta.dataset.pe==='tg'?'tg':'txt';  // tg = HTML Telegram (In đậm + emoji Premium), txt = chữ thường
  if(ta.placeholder)d.dataset.ph=ta.placeholder;ta.hidden=true;ta.insertAdjacentElement('afterend',d);mount(d,{fmt:f,text:ta.value});
  d.addEventListener('input',function(){ta.value=d.peGet(f)})});
// tự kiểm
(function(){var d=document.createElement('div');d.innerHTML=load('⚡ a <b>b</b> <tg-emoji emoji-id="5368324170671202286">🛒</tg-emoji>','tg');
  console.assert(d.querySelectorAll('.pe-e').length===2&&d.querySelectorAll('.pe-e.has').length===1,'pe-ed load');
  console.assert(ser(d,'tg')==='⚡ a <b>b</b> <tg-emoji emoji-id="5368324170671202286">🛒</tg-emoji>','pe-ed tg '+ser(d,'tg'));
  console.assert(ser(d,'spam')==='⚡ a **b** [🛒](emoji/5368324170671202286)','pe-ed spam');
  d.innerHTML=load('a < b & <tg-emoji emoji-id="123456">⚡</tg-emoji> 🔥','txt');console.assert(ser(d,'txt')==='a < b & <tg-emoji emoji-id="123456">⚡</tg-emoji> 🔥','pe-ed txt '+ser(d,'txt'));
  d.innerHTML=load('[✨](emoji/123456) **x** 🔥','spam');console.assert(ser(d,'spam')==='[✨](emoji/123456) **x** 🔥','pe-ed spam2 '+ser(d,'spam'))})();
})();
