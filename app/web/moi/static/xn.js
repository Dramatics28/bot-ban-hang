// Hộp xác nhận chung cho nút nguy hiểm (B, D). Xác nhận xong thì gửi form chứa nút (lý do → ô ly_do).
// Gắn lên nút: data-xn="Tiêu đề?" data-xn-b="hậu quả (HTML)" data-xn-ok="Tên hành động" [data-xn-ly] (lý do bắt buộc) [data-xn-go="thông báo sau khi làm"] [data-xn-chu="CHỮ cần gõ"]
(function(){
var d=null,src=null,busy=false;
function $(s,r){return (r||document).querySelector(s)}
function mk(){d=document.createElement('dialog');d.className='hp-dlg';d.id='xn-dlg';d.setAttribute('aria-labelledby','xn-h');
  d.innerHTML='<form method="dialog" class="hp-box"><div class="hp-dhd"><h2 id="xn-h"></h2><button type="button" class="hp-x" aria-label="Đóng"><svg class="ico" aria-hidden="true"><use href="#i-plus"/></svg></button></div>'+
    '<div class="hp-db"></div><div class="hp-ft"><button type="button" class="btn hp-no">Huỷ</button><button type="submit" class="btn danger hp-ok"></button></div></form>';
  document.body.appendChild(d);
  $('.hp-x',d).onclick=$('.hp-no',d).onclick=function(){d.close()};
  d.addEventListener('click',function(e){if(e.target===d)d.close()});
  d.addEventListener('input',chk);
  $('form',d).addEventListener('submit',function(e){e.preventDefault();if(busy||!chk())return;busy=true;$('.hp-ok',d).disabled=true;
    var w=$('#xn-why',d),f=src._f;d.close();
    if(f){if(w){var h=f.querySelector('input[name=ly_do]');if(!h){h=document.createElement('input');h.type='hidden';h.name='ly_do';f.appendChild(h)}h.value=w.value.trim()}
      if(src.name){var v=document.createElement('input');v.type='hidden';v.name=src.name;v.value=src.value;f.appendChild(v)}
      if(src.hasAttribute('formaction'))f.action=src.formAction;src.disabled=true;f.dataset.sent='1';window.kTai&&kTai();f.submit()}
    else if(src._go)src._go()})}
function chk(){var ok=$('.hp-ok',d),w=$('#xn-why',d),c=$('#xn-chu',d);
  var v=(!w||w.value.trim().length>2)&&(!c||c.value.trim()===src.dataset.xnChu);ok.disabled=!v||busy;return v}
// tên khách, tên hàng nằm trong câu này: chỉ giữ thẻ <b>, còn lại hiện thành chữ (không chạy HTML của người lạ)
function chu(t){return (t||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/&lt;(\/?b)>/g,'<$1>')}
window.kxn=function(b){if(!d)mk();src=b;src._f=b.form||b.closest('form');busy=false;$('#xn-h',d).textContent=b.dataset.xn;
  var h='<p class="hp-alarm">'+chu(b.dataset.xnB)+'</p>';
  if(b.hasAttribute('data-xn-ly'))h+='<div class="k-field"><label for="xn-why">Lý do <span class="hp-req">(bắt buộc)</span></label><textarea class="k-in" id="xn-why" placeholder="Ví dụ: khách báo tài khoản lỗi, đã kiểm tra"></textarea></div>';
  if(b.dataset.xnChu)h+='<div class="k-field"><label for="xn-chu">Gõ <b>'+b.dataset.xnChu+'</b> để xác nhận</label><input class="k-in" id="xn-chu" autocomplete="off"></div>';
  h+='<p class="hp-small muted">Bấm một lần là làm ngay: nút khoá lại sau khi bấm để không làm trùng.</p>';
  var chan=b.hasAttribute('data-xn-chan');if(chan)h=h.replace(/<p class="hp-small[^]*$/,'');  // chưa làm được: chỉ báo lý do
  $('.hp-db',d).innerHTML=h;$('.hp-ok',d).textContent=b.dataset.xnOk;$('.hp-ok',d).hidden=chan;$('.hp-no',d).textContent=chan?'Đã hiểu':'Huỷ';chk();d.showModal();var f=$('textarea,input',$('.hp-db',d));if(f)f.focus()};
document.addEventListener('click',function(e){var b=e.target.closest('[data-xn]');if(!b||b.disabled)return;e.preventDefault();e.stopPropagation();
  // ô bắt buộc còn trống: báo ngay ở ô đó, không mở hộp (trước đây hộp gửi form thiếu dữ liệu -> trang lỗi trên điện thoại)
  var f=b.form||b.closest('form');if(f&&!b.hasAttribute('data-xn-chan')&&!f.checkValidity()){f.reportValidity();return}
  kxn(b)},true);
})();
