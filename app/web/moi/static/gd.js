// Trang Giao diện: bấm bộ màu / bo góc / cỡ chữ là xem thử cả trang; bấm Lưu mới ghi cho tài khoản (form POST).
(function(){
var root=document.documentElement,f=document.getElementById('gd-form');if(!f)return;
var bar=f.querySelector('.gd-save'),msg=document.getElementById('gd-msg'),mau=document.getElementById('gd-mau');
var saved={p:mau.value,bo:(f.querySelector('[name=bo]:checked')||{}).value||'',co:(f.querySelector('[name=co]:checked')||{}).value||''};
function set(k,v){if(v)root.dataset[k]=v;else delete root.dataset[k]}
// ô màu nhỏ của từng bộ: đọc biến thật của bộ đó trên kiểu đang dùng
document.querySelectorAll('.gd-sw').forEach(function(sw){set('palette',sw.dataset.p);var cs=getComputedStyle(root);
  var hero=root.dataset.theme==='b'?'--hero-bg':'--accent';
  ['--canvas','--surface',hero,'--accent'].forEach(function(n,i){sw.children[i].style.background=cs.getPropertyValue(n)})});
set('palette',saved.p);
function paint(){var now={p:mau.value,bo:(f.querySelector('[name=bo]:checked')||{}).value||'',co:(f.querySelector('[name=co]:checked')||{}).value||''};
  document.querySelectorAll('.gd-pal').forEach(function(b){b.setAttribute('aria-pressed',b.dataset.p===now.p)});
  var dirty=now.p!==saved.p||now.bo!==saved.bo||now.co!==saved.co;bar.classList.add('on');
  msg.innerHTML=dirty?'Đang xem thử · <b>chưa lưu</b>':'Đã lưu · áp cho mọi trang của web mới'}
document.querySelectorAll('.gd-pal').forEach(function(b){b.onclick=function(){mau.value=b.dataset.p;set('palette',b.dataset.p);paint()}});
f.querySelectorAll('[data-set]').forEach(function(r){r.onchange=function(){set(r.dataset.set,r.value);paint()}});
paint()})();
