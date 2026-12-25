// Tìm nhanh ở thanh đầu trang (B, D). Mở: nút kính lúp, phím "/", Ctrl/⌘+K. Kết quả lấy từ máy chủ: GET <data-url>?q=…
// Tìm không phân biệt dấu; mã đơn so cả dạng bỏ gạch ("p5czw evtv9" vẫn ra DH-P5CZW-EVTV9). ?tim=… mở sẵn khung với chữ đó.
(function(){
var d=document.getElementById('tim');if(!d)return;var TIM={don:[],kh:[],sp:[],nguon:[]},URL0=d.dataset.url,BASE=d.dataset.base,seq=0,tm;
var q=document.getElementById('tim-q'),L=document.getElementById('tim-list'),KEY='tim-gan-day',act=-1,its=[];
function nz(t){return String(t||'').normalize('NFD').replace(/[̀-ͯ]/g,'').replace(/[đĐ]/g,'d').toLowerCase()}
function cp(t){return nz(t).replace(/[^a-z0-9@.]/g,'')}
function esc(t){return String(t).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function ic(n){return '<svg class="ico sm" aria-hidden="true"><use href="#i-'+n+'"/></svg>'}
// điểm khớp: 0 = trùng hẳn, 1 = bắt đầu bằng, 2 = có chứa, -1 = không khớp
function score(s,fs){var a=nz(s).trim(),c=cp(s),best=-1;
  fs.forEach(function(f){if(!f)return;var n=nz(f),k=cp(f),x=-1;
    if(k===c||n===a)x=0;else if(n.indexOf(a)===0||(c.length>1&&k.indexOf(c)===0))x=1;else if(n.indexOf(a)>=0||(c.length>1&&k.indexOf(c)>=0))x=2;
    if(x>=0&&(best<0||x<best))best=x});return best}
var G=[
 {k:'don',t:'Đơn hàng',all:'/don-hang?q=',pg:'Đơn hàng',f:function(o){return[o.id,o.ten,o.u,o.tid,o.sp]},
  row:function(o){return{h:o.h,lead:ic('order'),t:o.id,s:o.ten+' · '+o.sp+' · '+o.luc,r:'<b class="num">'+esc(o.tien)+'</b><span class="pill '+o.tone+'">'+esc(o.tt)+'</span>'}}},
 {k:'kh',t:'Khách',all:'/khach-hang?q=',pg:'Khách hàng',f:function(o){return[o.ten,o.u,o.tid]},
  row:function(o){return{h:o.h,lead:'<span class="tim-av">'+esc(o.ten.charAt(0).toUpperCase())+'</span>',t:o.ten,s:[o.u,o.tid?'ID '+o.tid:''].filter(Boolean).join(' · ')||'Chưa có username',r:'<small>'+esc(o.don)+' đơn</small>'}}},
 {k:'sp',t:'Sản phẩm',all:'/san-pham?q=',pg:'Sản phẩm',f:function(o){return[o.ten,o.dm]},
  row:function(o){return{h:o.h,lead:o.img?'<img class="wimg" src="'+esc(o.img)+'" alt="">':'<span class="wimg'+(o.em?' em':'')+'" style="--h:'+(o.ten.length*47%360)+'">'+esc(o.em||o.ten.charAt(0).toUpperCase())+'</span>',t:o.ten,s:o.dm+' · '+o.tt,r:'<b class="num">'+esc(o.gia)+'</b>'}}},
 // hàng của nguồn API: cả món chưa có trong shop; bấm mở tab Hàng của nguồn, lọc sẵn theo tên
 {k:'nguon',t:'Hàng của nguồn',n:20,f:function(o){return[o.ten,o.id]},
  row:function(o){return{h:o.h,lead:ic('plug'),t:o.ten,s:o.nguon+' · '+(o.ton>0?'còn '+o.ton:'hết hàng')+' · '+(o.lk?'đã có trong shop':'chưa có trong shop'),r:'<b class="num">'+esc(o.gia)+'</b>'}}}];
function recent(){try{return JSON.parse(localStorage.getItem(KEY))||[]}catch(e){return[]}}
function remember(x){var r=recent().filter(function(y){return y.t!==x.t});r.unshift({g:x.g,t:x.t,s:x.s,h:x.h});try{localStorage.setItem(KEY,JSON.stringify(r.slice(0,5)))}catch(e){}}
function item(x){var i=its.length;its.push(x);
  return '<a class="tim-it'+(x.all?' tim-all':'')+'" role="option" id="tim-o'+i+'" data-i="'+i+'" href="'+x.h+'">'+(x.all?'<span>'+esc(x.t)+'</span>'+ic('right'):
    '<span class="tim-lead">'+(x.lead||ic('search'))+'</span><span class="tim-tx"><b>'+esc(x.t)+'</b><small>'+esc(x.s)+'</small></span>'+(x.r?'<span class="tim-r">'+x.r+'</span>':''))+'</a>'}
function render(){var s=q.value.trim(),h='';its=[];act=-1;
  if(!s){var r=recent();
    h=r.length?'<p class="tim-g">Tìm gần đây</p>'+r.map(function(x){return item({h:x.h,t:x.t,s:x.g+' · '+x.s,lead:ic('search'),g:x.g})}).join(''):
      '<p class="tim-empty">Gõ mã đơn, @username, ID Telegram, tên khách, tên sản phẩm hoặc hàng của nguồn.</p>'}
  else{G.forEach(function(g){var m=(TIM[g.k]||[]).map(function(o){return[score(s,g.f(o)),o]}).filter(function(x){return x[0]>=0}).sort(function(a,b){return a[0]-b[0]});
      if(!m.length)return;h+='<p class="tim-g">'+g.t+' <small>'+m.length+'</small></p>';
      m.slice(0,g.n||5).forEach(function(x){var r=g.row(x[1]);r.g=g.t;h+=item(r)});
      if(g.all)h+=item({all:1,h:(g.all[0]==='@'?g.all.slice(1):BASE+g.all)+encodeURIComponent(s),t:'Xem tất cả'+(m.length>5?' '+m.length+' kết quả':'')+' ở trang '+g.pg})});
    if(!h)h='<div class="tim-none"><b>Không thấy “'+esc(s)+'”</b><p>Mã đơn có dạng <code>DH-XXXXX-XXXXX</code>. Có thể tìm theo @username, ID Telegram, tên khách hoặc tên sản phẩm.</p></div>'}
  L.innerHTML=h;if(its.length&&s)pick(0);else q.removeAttribute('aria-activedescendant')}
function pick(i){if(!its.length)return;act=(i+its.length)%its.length;
  L.querySelectorAll('.tim-it').forEach(function(a){var on=+a.dataset.i===act;a.setAttribute('aria-selected',on?'true':'false');if(on)a.scrollIntoView({block:'nearest'})});
  q.setAttribute('aria-activedescendant','tim-o'+act)}
function go(i){var x=its[i];if(!x)return;if(!x.all)remember(x);location.href=x.h}
function open(v){if(!d.open)d.showModal();q.value=v||'';TIM={don:[],kh:[],sp:[]};render();load();q.focus()}
function load(){var v=q.value.trim();clearTimeout(tm);if(!v){render();return}
  tm=setTimeout(function(){var n=++seq;fetch(URL0+'?q='+encodeURIComponent(v),{credentials:'same-origin'}).then(function(r){return r.json()})
    .then(function(j){if(n===seq&&q.value.trim()===v){TIM=j;render()}}).catch(function(){})},160)}
q.addEventListener('input',load);
q.addEventListener('keydown',function(e){
  if(e.key==='ArrowDown'){e.preventDefault();pick(act+1)}else if(e.key==='ArrowUp'){e.preventDefault();pick(act-1)}
  else if(e.key==='Enter'&&act>=0){e.preventDefault();go(act)}});
L.addEventListener('click',function(e){var a=e.target.closest('.tim-it');if(!a)return;e.preventDefault();go(+a.dataset.i)});
L.addEventListener('mousemove',function(e){var a=e.target.closest('.tim-it');if(a&&+a.dataset.i!==act)pick(+a.dataset.i)});
d.addEventListener('click',function(e){if(e.target===d)d.close()});
d.querySelector('.tim-x').addEventListener('click',function(){d.close()});
document.addEventListener('click',function(e){if(e.target.closest('.find-b')){e.preventDefault();open()}});
document.addEventListener('keydown',function(e){if(d.open)return;var t=e.target,typing=t.closest&&t.closest('input,textarea,select,[contenteditable="true"]');
  if((e.key==='k'||e.key==='K')&&(e.ctrlKey||e.metaKey)){e.preventDefault();open()}
  else if(e.key==='/'&&!typing&&!e.ctrlKey&&!e.metaKey&&!e.altKey){e.preventDefault();open()}});
var m=/[?&]tim=([^&]*)/.exec(location.search);if(m)open(decodeURIComponent(m[1].replace(/\+/g,' ')));
})();
