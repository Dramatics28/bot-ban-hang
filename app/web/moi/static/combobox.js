/* kZoom: hệ số phóng thật của trang (html{zoom}); style.left/top cần chia cho số này */
window.kZoom=function(){var d=document.createElement('i');d.style.cssText='position:fixed;left:0;top:0;width:100px;height:0;visibility:hidden';document.body.appendChild(d);var z=d.getBoundingClientRect().width/100;d.remove();return z||1};
// Chép nguyên SEARCHABLE_SELECT_SCRIPT trong admin_ui.py: biến mọi <select> thành ô sổ xuống có tìm kiếm.
// Ô tìm trong khung sổ xuống gắn form='cb-none' (không có form nào tên đó): nếu không, nó làm form lọc có 2+ ô chữ nên Enter ở ô tìm chính không gửi.
// Điện thoại (≤600px), ô có tìm kiếm: mở thành tấm phủ kín phần màn hình còn trống (dialog.cb-dlg), ô tìm ở trên, danh sách
// cuộn bên dưới. Khung nổi position:fixed bị iPhone đặt lệch khi bàn phím bật nên danh sách bị che và không lướt được.
(function(){
var hep=matchMedia('(max-width:600px)'),dong0=window.HTMLDialogElement&&HTMLDialogElement.prototype.close,VV=window.visualViewport;
var fold=function(t){return String(t).normalize('NFD').replace(/[\u0300-\u036f]/g,'').replace(/đ/g,'d').replace(/Đ/g,'D').replace(/\s+/g,'').toLowerCase()};
function mk(sel){if(sel.dataset.cb)return;sel.dataset.cb='1';
var cb=document.createElement('div');cb.className='cb';
var btn=document.createElement('button');btn.type='button';btn.className='cb-btn';
btn.setAttribute('aria-haspopup','listbox');btn.setAttribute('aria-expanded','false');
var lab=document.createElement('span');btn.appendChild(lab);
btn.insertAdjacentHTML('beforeend',"<svg viewBox='0 0 20 20' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M5 8l5 5 5-5'/></svg>");
var panel=document.createElement('div');panel.className='cb-panel';panel.hidden=true;
panel.tabIndex=-1;var q=document.createElement('input');q.type='search';q.placeholder='Tìm kiếm...';q.autocomplete='off';q.setAttribute('aria-label','Tìm kiếm');q.setAttribute('form','cb-none');
var list=document.createElement('div');list.className='cb-list';list.setAttribute('role','listbox');
var dlg=null,x=document.createElement('button');x.type='button';x.className='cb-x';x.textContent='Đóng';x.addEventListener('click',function(){close(true)});
panel.appendChild(q);panel.appendChild(x);panel.appendChild(list);cb.appendChild(btn);cb.appendChild(panel);
sel.classList.add('cb-native');sel.tabIndex=-1;sel.parentNode.insertBefore(cb,sel.nextSibling);
var lbl=sel.id&&document.querySelector("label[for='"+sel.id+"']");if(lbl)lbl.addEventListener('click',function(e){e.preventDefault();btn.focus()});
var rows=[],hl=0;
function text(){var o=sel.options[sel.selectedIndex];return o?o.text:''}
function face(el,o){el.textContent=o.text;if(o.dataset.img){var im=document.createElement('img');im.className='cb-img';im.alt='';im.src=o.dataset.img;el.prepend(im)}}  // data-img: logo danh mục/sản phẩm
function sync(){var o=sel.options[sel.selectedIndex];if(o&&o.text)face(lab,o);else lab.textContent='Chọn...';btn.disabled=sel.disabled;if(sel.disabled)close()}
function render(){var ks=q.value.trim().split(/\s+/).map(fold).filter(Boolean),k=ks.length;list.innerHTML='';rows=[];
var grp=null;[].forEach.call(sel.options,function(o,i){var gl=o.parentNode.tagName==='OPTGROUP'?o.parentNode.label:'';if(o.disabled||o.hidden||(k&&ks.some(function(w){return fold(o.text+' '+gl).indexOf(w)<0})))return;
if(gl&&gl!==grp){var h=document.createElement('div');h.className='cb-grp';h.setAttribute('role','presentation');h.textContent=gl;list.appendChild(h)}grp=gl;
var d=document.createElement('div');d.className='cb-opt'+(i===sel.selectedIndex?' sel':'');d.setAttribute('role','option');
face(d,o);d.addEventListener('mousedown',function(e){e.preventDefault();if(!dlg)pick(i)});d.addEventListener('click',function(){if(dlg)pick(i)});rows.push({el:d,i:i});list.appendChild(d)});
if(!rows.length){list.innerHTML="<div class='cb-empty'>Không tìm thấy</div>"}
hl=Math.max(0,rows.findIndex(function(r){return r.i===sel.selectedIndex}));mark(true)}
function mark(c){rows.forEach(function(r,n){r.el.classList.toggle('hl',n===hl)});
if(rows[hl]&&c){list.scrollTop=Math.max(0,rows[hl].el.offsetTop-list.offsetTop-list.clientHeight/2)}
else if(rows[hl]){var e=rows[hl].el;if(e.offsetTop-list.offsetTop<list.scrollTop)list.scrollTop=e.offsetTop-list.offsetTop;
else if(e.offsetTop-list.offsetTop+e.offsetHeight>list.scrollTop+list.clientHeight)list.scrollTop=e.offsetTop-list.offsetTop+e.offsetHeight-list.clientHeight}}
function open(){if(sel.disabled)return;q.value='';render();q.hidden=sel.options.length<=6&&!sel.hasAttribute('data-search');  // data-search: luôn có ô tìm
if(!q.hidden&&hep.matches&&dong0)tam();
else (cb.closest('dialog[open]')||document.body).appendChild(panel);  // nổi trên mọi khung: không bị thẻ/bảng/hộp thoại cắt
panel.hidden=false;place();cb.classList.add('open');btn.setAttribute('aria-expanded','true');(q.hidden?panel:q).focus();mark(true)}
// tấm phủ: luôn khít phần nhìn thấy (trừ bàn phím)
function khit(){if(!dlg)return;var z=window.kZoom?kZoom():1;dlg.style.top=(VV?VV.offsetTop:0)/z+'px';dlg.style.height=(VV?VV.height:innerHeight)/z+'px'}
function tam(){dlg=document.createElement('dialog');dlg.className='cb-dlg';dlg.setAttribute('aria-label',sel.getAttribute('aria-label')||'Chọn');
panel.removeAttribute('style');list.removeAttribute('style');dlg.appendChild(panel);document.body.appendChild(dlg);
dlg.addEventListener('close',function(){if(dlg===this)close(true)});  // phím lùi / Esc
panel.hidden=false;dlg.showModal();khit();if(VV){VV.addEventListener('resize',khit);VV.addEventListener('scroll',khit)}}
function place(){if(dlg){khit();return}if(panel.hidden)return;var r=cb.getBoundingClientRect(),W=innerWidth,H=innerHeight,g=6,m=8,
z=window.kZoom?kZoom():1,px=function(v){return v/z+'px'},  // trang phóng (cỡ chữ, màn lớn): toạ độ đo được chia lại cho zoom
below=H-r.bottom-g-m,above=r.top-g-m,up=below<260&&above>below,av=Math.max(120,up?above:below);
panel.style.minWidth=px(r.width);panel.style.maxWidth=px(Math.min(Math.max(320,r.width),W-2*m));
list.style.maxHeight=px(Math.min(300,av-(q.hidden?16:60)));
var w=panel.getBoundingClientRect().width;panel.style.left=px(Math.max(m,Math.min(r.left,W-w-m)));
if(up){panel.style.top='';panel.style.bottom=px(H-r.top+g)}else{panel.style.bottom='';panel.style.top=px(r.bottom+g)}
cb.classList.toggle('up',up)}
addEventListener('resize',place);addEventListener('scroll',function(e){if(!panel.hidden&&!panel.contains(e.target))place()},true);
function close(f){var d=dlg;dlg=null;panel.hidden=true;if(d){if(VV){VV.removeEventListener('resize',khit);VV.removeEventListener('scroll',khit)}}
if(panel.parentNode!==cb)cb.appendChild(panel);if(d){if(d.hasAttribute('open'))dong0.call(d);d.remove()}cb.classList.remove('open');btn.setAttribute('aria-expanded','false');if(f)btn.focus()}
function pick(i){sel.selectedIndex=i;sel.dispatchEvent(new Event('change',{bubbles:true}));sync();close(true)}
btn.addEventListener('click',function(){panel.hidden?open():close()});
btn.addEventListener('keydown',function(e){if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();open()}});
q.addEventListener('input',render);
panel.addEventListener('keydown',function(e){
if(e.key==='ArrowDown'){e.preventDefault();hl=Math.min(rows.length-1,hl+1);mark()}
else if(e.key==='ArrowUp'){e.preventDefault();hl=Math.max(0,hl-1);mark()}
else if(e.key==='Enter'){e.preventDefault();if(rows[hl])pick(rows[hl].i)}
else if(e.key==='Escape'){e.preventDefault();close(true)}
else if(e.key==='Tab'){close()}});
document.addEventListener('mousedown',function(e){if(!cb.contains(e.target)&&!panel.contains(e.target))close()});
sel.addEventListener('change',sync);
['value','selectedIndex'].forEach(function(p){var d=Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,p);
Object.defineProperty(sel,p,{configurable:true,get:function(){return d.get.call(sel)},set:function(v){d.set.call(sel,v);sync()}})});
new MutationObserver(sync).observe(sel,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:['disabled','selected']});
sync()}
// ô tạo sau khi tải trang (vd. khối Nút trên bot): gọi cbInit(vùng chứa)
window.cbInit=function(r){(r||document).querySelectorAll('select:not([multiple]):not([size]):not([data-native])').forEach(mk)};cbInit()})()
