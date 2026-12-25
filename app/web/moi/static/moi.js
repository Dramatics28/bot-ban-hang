// Web quản trị mới: khung trang dùng chung cho B, D (lấy từ nut.js của bản mẫu, bỏ phần "Mẫu tĩnh").
// Góc phải thanh trên (bot / chuông / tài khoản), menu ⋯, hộp thoại [data-dlg], nút ↑↓ sắp xếp,
// thanh "Có thay đổi chưa lưu", thông báo nhỏ (ktoast), chép chữ [data-copy].
// ===== Chuyển động (CSS ở cuối moi.css). Máy bật "Giảm chuyển động" thì mọi thứ hiện/ẩn ngay như cũ. =====
var kGiam=matchMedia('(prefers-reduced-motion:reduce)');
// chạy hiệu ứng thoát: gắn lớp .dong, hết ms thì gọi xong(); trả về hàm kết thúc sớm
function kDong(el,ms,xong){var h,roi=false;function het(){if(roi)return;roi=true;clearTimeout(h);el.classList.remove('dong');xong()}
  if(kGiam.matches){het();return het}el.classList.add('dong');h=setTimeout(het,ms);return het}
// hộp thoại: close() trượt/mờ ra rồi mới đóng thật. Trong lúc đó d.open đã báo false và showModal() mở lại được ngay.
(function(){var D=window.HTMLDialogElement&&HTMLDialogElement.prototype;if(!D||!D.showModal)return;var mo=D.showModal,dong=D.close;
D.showModal=function(){if(this._het)this._het();return mo.call(this)};
D.close=function(v){var d=this;if(d._het)return;if(!d.open||kGiam.matches)return dong.apply(d,arguments);
  var co=arguments.length>0;Object.defineProperty(d,'open',{configurable:true,get:function(){return false}});
  d._het=kDong(d,170,function(){d._het=null;delete d.open;if(co)dong.call(d,v);else dong.call(d)})};
// phím Esc / nút lùi: đi qua close() ở trên
document.addEventListener('cancel',function(e){var d=e.target;if(d.tagName!=='DIALOG'||e.defaultPrevented||kGiam.matches)return;e.preventDefault();d.close()},true)})();
// iPhone chỉ hiện :active khi trang có nghe touchstart
document.addEventListener('touchstart',function(){},{passive:true});
(function(){
var t,menu;
function hkClose(){document.querySelectorAll('.hk-pop').forEach(function(p){if(p.hidden||p._het)return;p._het=kDong(p,170,function(){p._het=null;p.hidden=true})});document.querySelectorAll('[data-hk]').forEach(function(b){b.setAttribute('aria-expanded','false')});document.documentElement.classList.remove('hk-open')}
if(!document.querySelector('.hk-shade')&&document.querySelector('.hk')){var sh=document.createElement('div');sh.className='hk-shade';document.body.appendChild(sh)}
// điện thoại: khung thành tấm trượt ở đáy — chuyển ra <body> vì thanh trên có backdrop-filter giữ position:fixed lại
var mq=matchMedia('(max-width:860px)');function hkPlace(){document.querySelectorAll('.hk-pop').forEach(function(p){
  if(!p._home)p._home=p.parentNode;var to=mq.matches?document.body:p._home;if(p.parentNode!==to)to.appendChild(p)})}
hkPlace();mq.addEventListener('change',hkPlace);
function toast(m){if(!t){t=document.createElement('div');t.className='k-toast';t.setAttribute('role','status');document.body.appendChild(t)}
  t.textContent=m;t.classList.add('on');clearTimeout(t._h);t._h=setTimeout(function(){t.classList.remove('on')},2600)}
window.ktoast=toast;
function close(){if(menu){var m=menu;menu=null;kDong(m,110,function(){m.remove()})}}
function openMenu(b){close();var src=document.getElementById(b.dataset.menu);if(!src)return;
  menu=document.createElement('div');menu.className='k-pop';menu.setAttribute('role','menu');menu.innerHTML=src.innerHTML;
  document.body.appendChild(menu);var r=b.getBoundingClientRect(),mr=menu.getBoundingClientRect(),w=mr.width,h=mr.height,z=window.kZoom?kZoom():1;
  var x=Math.max(8,Math.min(r.right-w,innerWidth-w-8)),y=r.bottom+6;if(y+h>innerHeight-8)y=Math.max(8,r.top-h-6);
  menu.style.left=(x+scrollX)/z+'px';menu.style.top=(y+scrollY)/z+'px';b.setAttribute('aria-expanded','true');var f=menu.querySelector('a,button');if(f)f.focus();menu.classList.add('mo')}  // .mo sau khi đo xong vị trí
document.addEventListener('click',function(e){
  var hk=e.target.closest('[data-hk]');if(hk){var p=document.getElementById(hk.dataset.hk),op=p.hidden||!!p._het;hkClose();if(op){if(p._het)p._het();p.hidden=false;hk.setAttribute('aria-expanded','true');document.documentElement.classList.add('hk-open')}return}
  if(!e.target.closest('.hk-pop')||e.target.closest('.hk-shade'))hkClose();
  // nhóm danh mục ở trang Sản phẩm: bấm công tắc/Sửa không gập mở nhóm
  if(e.target.closest('summary .cat-act')&&!e.target.closest('a,button'))e.preventDefault();
  var dl=e.target.closest('[data-dlg]');if(dl){e.preventDefault();document.getElementById(dl.dataset.dlg).showModal();return}
  var dc=e.target.closest('[data-close]');if(dc){var dd=dc.closest('dialog');if(dd)dd.close();return}
  var mv=e.target.closest('.sx-mv');if(mv){var li=mv.closest('li'),to=mv.dataset.mv<0?li.previousElementSibling:li.nextElementSibling;
    if(to){kNhay([li,to],function(){if(mv.dataset.mv<0)to.before(li);else to.after(li)});mv.focus()}return}
  var b=e.target.closest('button[data-menu]');if(b){e.preventDefault();openMenu(b);return}
  if(menu&&!menu.contains(e.target))close();
  var cp=e.target.closest('[data-copy]');if(cp){var el=document.getElementById(cp.dataset.copy);
    navigator.clipboard.writeText(el?(el.value||el.textContent):cp.dataset.copy).then(function(){toast('Đã chép')});return}
  var ln=e.target.closest('.ln-tabs [data-ln]');if(ln){var f=ln.closest('.k-field');f.querySelectorAll('.ln-tabs [data-ln]').forEach(function(x){x.setAttribute('aria-selected',x===ln)});
    f.querySelectorAll('.ln-pane').forEach(function(p){p.hidden=p.dataset.ln!==ln.dataset.ln});return}
  var sw=e.target.closest('button.k-sw[role=switch]:not([type=submit])');if(sw){var on=sw.getAttribute('aria-checked')!=='true';sw.setAttribute('aria-checked',on);
    // công tắc trong form: ô ẩn ngay sau nút mang giá trị gửi đi (data-on/data-off, mặc định true/false)
    var h=sw.nextElementSibling;if(h&&h.type==='hidden'){h.value=on?(sw.dataset.on||'true'):(sw.dataset.off||'false');sw.dispatchEvent(new Event('change',{bubbles:true}))}}});
document.addEventListener('keydown',function(e){if(e.key==='Escape'){close();hkClose()}});
addEventListener('resize',close);
// dialog: bấm ra nền ngoài thì đóng
document.querySelectorAll('dialog').forEach(function(d){d.addEventListener('click',function(e){if(e.target===d)d.close()})});
// Form gửi một lần: khoá nút gửi để không bấm đúp
document.addEventListener('submit',function(e){var f=e.target;if(f.method!=='post'||e.defaultPrevented)return;
  if(f.dataset.sent){e.preventDefault();return}f.dataset.sent='1';
  setTimeout(function(){f.querySelectorAll('button[type=submit],button:not([type])').forEach(function(x){x.disabled=true})},0)});
// thanh "Có thay đổi chưa lưu": ẩn lúc mở, hiện khi đổi ô đầu tiên
(function(){var sv=document.querySelectorAll('.k-save');if(!sv.length)return;
function on(e){var x=e.target;if(!x.closest||x.closest('.k-save,dialog,.tim,.hk-pop,.cb-panel,.find-b,.k-tool'))return;sv.forEach(function(s){s.classList.add('on')})}
document.addEventListener('input',on);document.addEventListener('change',on)})();
// hàng tab cuộn ngang: tab đang chọn hiện đủ chữ
document.querySelectorAll('.k-tabs').forEach(function(x){var c=x.querySelector('[aria-current]');if(!c||x.scrollWidth<=x.clientWidth)return;var p=c.previousElementSibling;x.scrollLeft=Math.max(0,(p||c).offsetLeft-x.offsetLeft-28)});
// thông báo sau khi lưu (?ok=…) / lỗi (?loi=…)
var q=new URLSearchParams(location.search),m=q.get('ok')||q.get('loi');if(m){toast(m);q.delete('ok');q.delete('loi');history.replaceState(null,'',location.pathname+(q.toString()?'?'+q:'')+location.hash)}
if(location.hash){var dg=document.getElementById(location.hash.slice(1));if(dg&&dg.tagName==='DIALOG')dg.showModal()}
})();
// "Hiện nội dung" hàng đã giao: bấm mới hiện, bấm lần nữa thì ẩn
document.addEventListener('click',function(e){var b=e.target.closest('[data-show]');if(!b)return;var el=document.getElementById(b.dataset.show);if(!el)return;
  el.hidden=!el.hidden;el.classList.add('vua-mo');b.setAttribute('aria-expanded',!el.hidden);b.textContent=el.hidden?'Hiện nội dung':'Ẩn nội dung'});
// ô "Lọc danh mục" ở cột trái trang Sản phẩm
document.addEventListener('input',function(e){if(!e.target.matches('[data-rail]'))return;var v=e.target.value.trim().toLowerCase();
  e.target.closest('nav').querySelectorAll('a').forEach(function(a){a.hidden=v&&a.textContent.toLowerCase().indexOf(v)<0})});
// trang Sản phẩm: tô mục danh mục đang xem ở cột trái (B) / hàng chip (D)
(function(){var ls=document.querySelectorAll('.rail a[href^="#c-"],.dchips a[href^="#c-"]');if(!ls.length||!window.IntersectionObserver)return;
var io=new IntersectionObserver(function(es){es.forEach(function(e){if(!e.isIntersecting)return;var id='#'+e.target.id;
  ls.forEach(function(a){var on=a.getAttribute('href')===id;a.classList.toggle('on',on);if(on){a.setAttribute('aria-current','true');railShow(a)}else a.removeAttribute('aria-current')})})},{rootMargin:'-90px 0px -70% 0px'});
// cột trái cuộn riêng: mục đang xem luôn nằm trong phần nhìn thấy của cột (chỉ cuộn cột, không cuộn trang)
function railShow(a){var r=a.closest('.rail');if(!r||r.scrollHeight<=r.clientHeight+1)return;var ar=a.getBoundingClientRect(),rr=r.getBoundingClientRect();
  if(ar.top<rr.top+50)r.scrollTop-=rr.top+50-ar.top;else if(ar.bottom>rr.bottom-8)r.scrollTop+=ar.bottom-rr.bottom+8}
document.querySelectorAll('details.sect,details.dsec').forEach(function(d){io.observe(d)})})();

// ảnh đại diện: cắt vuông giữa ảnh, thu về 256px rồi mới gửi (server không có thư viện xử lý ảnh).
// File sai loại/quá 2 MB/không đọc được thì gửi nguyên file để server báo lỗi.
document.addEventListener('change',function(e){var inp=e.target;if(!inp.matches||!inp.matches('[data-anh]')||!inp.files[0])return;
var f=inp.files[0],form=inp.form;
function send(blob){var fd=new FormData(form);if(blob)fd.set('anh',blob,'anh.jpg');
fetch(form.action,{method:'POST',body:fd,credentials:'same-origin'}).then(function(r){location.href=r.url},function(){form.submit()})}
if(f.size>2097152||!/^image\/(jpeg|png|webp)$/.test(f.type))return send(null);
var img=new Image(),u=URL.createObjectURL(f);
img.onload=function(){var w=img.naturalWidth,h=img.naturalHeight,s=Math.min(w,h),c=document.createElement('canvas');c.width=c.height=256;
var x=c.getContext('2d');x.fillStyle='#fff';x.fillRect(0,0,256,256);x.drawImage(img,(w-s)/2,(h-s)/2,s,s,0,0,256,256);URL.revokeObjectURL(u);
c.toBlob(function(b){send(b)},'image/jpeg',.88)};
img.onerror=function(){URL.revokeObjectURL(u);send(null)};img.src=u});
// Khung sắp xếp (.sx-list): giữ nút ⋮⋮ rồi kéo để đổi chỗ — chuột lẫn cảm ứng (pointer events);
// trên nút ⋮⋮ có thể dùng phím ↑ ↓. Thứ tự gửi đi là thứ tự các ô ẩn thu_tu trong danh sách.
(function(){var drag=null;
// danh sách sản phẩm [data-sort]: thả xong là tự lưu (không cần bấm Lưu)
function ids(box){return [].map.call(box.querySelectorAll(':scope>[data-id]'),function(x){return x.dataset.id})}
function save(box,before){var now=ids(box);if(now.join()===before.join())return;var f=new URLSearchParams();
  f.append('csrf',(document.querySelector('#bt [name=csrf]')||{}).value||'');now.forEach(function(x){f.append('thu_tu',x)});box.classList.add('sx-busy');
  fetch(box.dataset.sort,{method:'POST',body:f,headers:{'X-Sap-Xep':'1'},credentials:'same-origin'}).then(function(r){return r.json().catch(function(){return {ok:false,message:'Không lưu được, hãy tải lại trang'}})})
  .then(function(d){box.classList.remove('sx-busy');window.ktoast&&ktoast(d.message);if(!d.ok)location.reload()})
  .catch(function(){box.classList.remove('sx-busy');window.ktoast&&ktoast('Mất kết nối, chưa lưu được thứ tự');setTimeout(function(){location.reload()},1500)})}
// ô vừa bị đẩy (_bay) đang trượt: bỏ qua tới khi đứng yên, nếu không toạ độ giữa chừng làm hai dòng giành chỗ nhau
function over(li,y){var s=li.previousElementSibling;if(s&&!s._bay){var r=s.getBoundingClientRect();if(y<r.top+r.height/2){kNhay([s],function(){s.before(li)});return true}}
  s=li.nextElementSibling;if(s&&!s._bay){r=s.getBoundingClientRect();if(y>r.top+r.height/2){kNhay([s],function(){s.after(li)});return true}}return false}
document.addEventListener('pointerdown',function(e){var g=e.target.closest('.sx-gr,[data-sort] .row-gr');if(!g||e.button>0)return;e.preventDefault();
  try{g.setPointerCapture(e.pointerId)}catch(_){}var li=g.closest('li,[data-id]'),box=li.parentNode;li.classList.add('sx-drag');
  drag={li:li,ol:box,id:e.pointerId,y:e.clientY,sort:box.dataset.sort?ids(box):null}});
document.addEventListener('pointermove',function(e){if(!drag||e.pointerId!==drag.id)return;e.preventDefault();drag.y=e.clientY;
  while(over(drag.li,drag.y)){}});
// giữ ở mép trên/dưới danh sách thì tự cuộn
setInterval(function(){if(!drag)return;var d;
  if(drag.sort){d=drag.y<60?-10:drag.y>innerHeight-90?10:0;if(d){scrollBy(0,d);over(drag.li,drag.y)}return}  // trên trang: cuộn cả trang
  var r=drag.ol.getBoundingClientRect();d=drag.y<r.top+44?-8:drag.y>r.bottom-44?8:0;
  if(d){drag.ol.scrollTop+=d;over(drag.li,drag.y)}},16);
function end(e){if(!drag||e.pointerId!==drag.id)return;var x=drag;drag=null;x.li.classList.remove('sx-drag');
  var g=x.li.querySelector('.sx-gr,.row-gr');if(g)g.focus({preventScroll:true});if(x.sort)save(x.ol,x.sort)}
document.addEventListener('pointerup',end);document.addEventListener('pointercancel',end);
document.addEventListener('keydown',function(e){var g=e.target.closest&&e.target.closest('.sx-gr,[data-sort] .row-gr');if(!g||(e.key!=='ArrowUp'&&e.key!=='ArrowDown'))return;
  e.preventDefault();var li=g.closest('li,[data-id]'),box=li.parentNode,before=box.dataset.sort?ids(box):null,
  to=e.key==='ArrowUp'?li.previousElementSibling:li.nextElementSibling;
  if(to&&to.matches('li,[data-id]')){kNhay([li,to],function(){if(e.key==='ArrowUp')to.before(li);else to.after(li)});g.focus();if(before)save(box,before)}});
})();
// --vh: chiều cao màn hình tính theo px CSS của trang. html{zoom} (cỡ chữ) làm 100vh/100dvh lệch nên hộp thoại
// dài (Sắp xếp danh mục) và cột danh mục bên trái tràn khỏi màn; CSS dùng var(--vh) thay cho 100dvh.
(function(){function vh(){var z=window.kZoom?kZoom():1;document.documentElement.style.setProperty('--vh',(innerHeight/z)+'px')}
vh();addEventListener('resize',vh)})();
// Đổi chỗ trong danh sách: dòng bị đẩy trượt từ chỗ cũ sang chỗ mới (dời thật trước, rồi chạy lùi bằng transform)
function kNhay(ds,doi){var y=ds.map(function(x){return x.offsetTop});doi();if(kGiam.matches)return;
  ds.forEach(function(x,i){var d=y[i]-x.offsetTop;if(!d||!x.animate)return;x._bay=true;setTimeout(function(){x._bay=false},170);
    x.animate([{transform:'translateY('+d+'px)'},{transform:'none'}],{duration:170,easing:'cubic-bezier(.16,1,.3,1)'})})}
// Mở nhóm (details): nội dung hiện dần. Gắn lớp lúc bấm để các nhóm mở sẵn không chạy khi vào trang.
document.addEventListener('click',function(e){var s=e.target.closest('summary');if(!s||e.defaultPrevented)return;var d=s.parentNode;if(d.open)return;
  d.classList.add('vua-mo');setTimeout(function(){d.classList.remove('vua-mo')},400)});
// Bấm chuyển trang / gửi form: báo ngay (vạch chạy trên đỉnh, mục dưới đáy sáng lên), không đợi máy chủ trả lời.
(function(){var bar,cu,h;
function xoa(){clearTimeout(h);if(bar){bar.remove();bar=null}if(cu){cu.moi.removeAttribute('aria-current');if(cu.cu)cu.cu.setAttribute('aria-current','page');cu=null}
  document.querySelectorAll('.dang-gui').forEach(function(b){b.classList.remove('dang-gui')})}
function tai(){if(bar)return;bar=document.createElement('div');bar.className='k-tai';bar.setAttribute('aria-hidden','true');document.body.appendChild(bar);h=setTimeout(xoa,15000)}
window.kTai=tai;
addEventListener('click',function(e){if(e.defaultPrevented||e.button||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;var a=e.target.closest&&e.target.closest('a[href]');
  if(!a||a.target||a.hasAttribute('download')||a.origin!==location.origin||/\.csv$/.test(a.pathname))return;
  if(a.hash&&a.pathname===location.pathname&&a.search===location.search)return;
  tai();if(!cu&&a.parentNode.classList.contains('tabbar')&&!a.hasAttribute('aria-current')){var c=a.parentNode.querySelector('[aria-current]');if(c)c.removeAttribute('aria-current');
    a.setAttribute('aria-current','page');a.classList.add('vua-bam');cu={cu:c,moi:a}}});
addEventListener('submit',function(e){var f=e.target;if(e.defaultPrevented||f.target||f.getAttribute('method')==='dialog')return;tai();
  var b=e.submitter;if(b&&b.classList.contains('btn'))b.classList.add('dang-gui')});
addEventListener('pageshow',function(e){if(e.persisted)xoa()})})();
// hiệu ứng vào trang chỉ chạy một lần (lớp .vao do icons.js gắn): gỡ ra để nội dung vẽ lại sau đó không chạy lại
setTimeout(function(){document.documentElement.classList.remove('vao')},900);
