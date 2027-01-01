// Trang hàng của một API: chọn nhiều món, hộp "Đưa lên bán" và "Gắn vào sản phẩm có sẵn"
(function(){
var $=function(i){return document.getElementById(i)},dlg=$('ban-dlg');if(!dlg)return;
var o=[].slice.call(document.querySelectorAll('[data-chon]')),gia=null;
function chon(){return o.filter(function(x){return x.checked})}
function tien(n){return String(n).replace(/\B(?=(\d{3})+$)/g,'.')+'đ'}
function thanh(){var n=chon().length;$('so-chon').textContent=n;$('thanh').classList.toggle('co',n>0)}
function viet(){var l=+$('ban-lai').value;$('ban-gia').textContent=gia!==null&&$('ban-lai').value!==''?'Giá bán: '+tien(gia+l)+'. Giá lấy hàng đổi thì giá bán tự đổi theo.':'Giá bán = giá của bạn + tiền lãi, tự đổi khi giá lấy hàng đổi.'}
function mo(ds){var h=$('ban-ids');h.textContent='';ds.forEach(function(x){var i=document.createElement('input');i.type='hidden';i.name='ids';i.value=x.value;h.appendChild(i)});
  gia=ds.length===1?+ds[0].dataset.gia:null;$('ban-ten').textContent=ds.length===1?ds[0].dataset.ten+', giá của bạn '+tien(gia):ds.length+' món đã chọn';viet();dlg.showModal()}
document.addEventListener('change',function(e){if(e.target.matches('[data-chon]'))thanh()});
$('ban-lai').addEventListener('input',viet);
$('ban-chon').addEventListener('click',function(){mo(chon())});
document.addEventListener('click',function(e){
  var b=e.target.closest('[data-ban]');if(b){mo(o.filter(function(x){return x.value===b.dataset.ban}));return}
  var g=e.target.closest('[data-gan]');if(g){$('gan-id').value=g.dataset.gan;$('gan-ten').textContent=g.dataset.ten;$('gan-dlg').showModal()}});
thanh();
})();
