// Trang chủ chung (Bot của tôi): bố cục nút danh mục, màu, thứ tự, nút hệ thống, In đậm.
// Lưu: gom cả trang thành JSON vào ô cfg; máy chủ kiểm lại từng ô (app/services/bot_home.py clean_home).
(function(){
var F=document.getElementById('tc-form');if(!F)return;
var $=function(s,r){return (r||document).querySelector(s)},$$=function(s,r){return [].slice.call((r||document).querySelectorAll(s))};
// bố cục: "2,3" = hàng 1 có 2 nút, từ hàng 2 trở đi 3 nút (số cuối lặp lại), tối đa 6 kiểu hàng
var lay=$('#tc-lay'),rows=(lay.dataset.layout||'2,3').split(',').map(Number);
function drawLay(){lay.innerHTML=rows.map(function(n,i){var last=i===rows.length-1,lb='Hàng '+(i+1)+(last&&i>0?' trở đi':last?' (mọi hàng)':'');
  return '<li class="tc-row"><span class="tc-rl">'+lb+'</span><span class="nb-seg" role="group" aria-label="Số nút '+lb+'">'+[1,2,3,4].map(function(k){return '<button type="button" data-row="'+i+'" data-n="'+k+'" aria-pressed="'+(k===n)+'">'+k+'</button>'}).join('')+'</span>'+(rows.length>1?'<button type="button" class="btn" data-delrow="'+i+'">Xoá hàng</button>':'')+'</li>'}).join('');
  $('#tc-str').textContent=rows.map(function(n,i){return (i===rows.length-1&&i>0?'từ hàng '+(i+1)+' trở đi: ':'Hàng '+(i+1)+': ')+n+' nút'}).join(' · ');
  $('#tc-addrow').disabled=rows.length>=6}
drawLay();
lay.addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;
  if(b.dataset.delrow!=null)rows.splice(+b.dataset.delrow,1);else rows[+b.dataset.row]=+b.dataset.n;drawLay()});
$('#tc-addrow').addEventListener('click',function(){if(rows.length<6){rows.push(rows[rows.length-1]);drawLay()}});
// màu: mỗi hàng một lựa chọn
var DEF={cat_ok:'primary',cat_out:'none',cat_paused:'none',prod_ok:'success',prod_out:'danger',sys:'none'};
function pick(k,v){$$('[data-ck="'+k+'"]').forEach(function(b){b.setAttribute('aria-checked',b.dataset.cv===v)})}
$('#tc-colors').addEventListener('click',function(e){var b=e.target.closest('[data-ck]');if(b)pick(b.dataset.ck,b.dataset.cv)});
$('#tc-defcolor').addEventListener('click',function(){Object.keys(DEF).forEach(function(k){pick(k,DEF[k])})});
// ↑ ↓ trong Thứ tự và Nút hệ thống
function marks(ol){var it=$$(':scope>li',ol);it.forEach(function(li,i){$('[data-mv="-1"]',li).disabled=i===0;$('[data-mv="1"]',li).disabled=i===it.length-1})}
$$('#tc-order,#tc-btns').forEach(function(ol){marks(ol);ol.addEventListener('click',function(e){var b=e.target.closest('[data-mv]');if(!b)return;var li=b.closest('li');
  if(b.dataset.mv==='-1'&&li.previousElementSibling)ol.insertBefore(li,li.previousElementSibling);else if(b.dataset.mv==='1'&&li.nextElementSibling)ol.insertBefore(li.nextElementSibling,li);
  marks(ol);(b.disabled?$('[data-mv]:not(:disabled)',li):b).focus()})});
// nhóm nút chọn một (số nút mỗi hàng, Nạp tiền ở đâu)
$$('.nb-cols,.nb-nap').forEach(function(g){g.addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;$$('button',g).forEach(function(x){x.setAttribute('aria-pressed',x===b)})})});
// In đậm trong ô tin chào đang soạn
var last=null;$$('.pe-ta',F).forEach(function(d){d.addEventListener('focus',function(){last=d})});
var bold=$('[data-w="b"]');bold.addEventListener('mousedown',function(e){e.preventDefault()});
bold.addEventListener('click',function(){if(!last)return;last.focus();document.execCommand('bold');last.dispatchEvent(new Event('input',{bubbles:true}))});
function on(el){return !!el&&(el.getAttribute('aria-checked')==='true'||el.getAttribute('aria-pressed')==='true')}
F.addEventListener('submit',function(e){var sup=$('#tc-sup');if(sup&&!sup.checkValidity()){e.preventDefault();sup.reportValidity();return}
  var colors={};$$('[data-ck][aria-checked="true"]').forEach(function(b){colors[b.dataset.ck]=b.dataset.cv});
  var cols=$('.nb-cols [aria-pressed="true"]');
  $('#tc-cfg').value=JSON.stringify({welcome_vi:$('#tc-vi').value,welcome_en:$('#tc-en').value,layout:rows.join(','),colors:colors,
    order:$$('#tc-order>li').map(function(li){return li.dataset.part}),refresh:on($('#tc-refresh')),cols:cols?+cols.dataset.c:2,
    buttons:$$('#tc-btns>li').map(function(li){return {id:li.dataset.id,on:on($('.k-sw,[data-nap="1"]',li))}}),
    support:sup?sup.value.trim():''})});
})();
