// Ô tiền [data-tien]: gõ 50000 hiện 50.000. Ô gốc (id, name) thành ô ẩn và luôn giữ số trơn "50000" để gửi đi;
// ô nhìn thấy là bản sao không có name. JS không chạy thì ô gốc vẫn là ô số như cũ.
// Script khác cứ đọc/ghi .value, .readOnly và nghe 'input' trên ô gốc như thường.
(function(){
var MAX=12;
function group(s){return s.replace(/\B(?=(\d{3})+$)/g,'.')}
function fmt(s){return s[0]==='-'?'-'+group(s.slice(1)):group(s)}
// chữ đang hiện -> số trơn: "" nếu chưa có chữ số nào, bỏ số 0 thừa ở đầu
function plain(s){var d=s.replace(/\D/g,'').replace(/^0+(?=\d)/,'');return d&&s[0]==='-'&&d!=='0'?'-'+d:d}
// chữ dán vào: 50.000 · 50,000 · 50 000đ · 50000,00 -> "50000"; không chắc là số nào (1,5 · 50k) -> null
function pasted(s){s=s.replace(/[\s\u00a0\u202f]+/g,' ').replace(/[\u2212\u2013]/g,'-').trim().replace(/ ?(vnđ|vnd|đồng|đ|₫)$/i,'').replace(/^\+ ?/,'').replace(/^- /,'-');
  var m=/^(-?)(\d{1,3}(?:([., ])\d{3})(?:\3\d{3})*|\d+)(?:[.,]0{1,2})?$/.exec(s);return m?m[1]+m[2].replace(/\D/g,''):null}
function setup(o){
  if(o._tien||!/^(-?\d+)?$/.test(o.value))return;o._tien=1;
  var min=o.min===''||o.min==null?0:+o.min,max=o.max?+o.max:null,step=+o.step||1,neg=min<0,v=o.cloneNode(false),last;
  ['name','min','max','step','maxlength','value','data-tien'].forEach(function(a){v.removeAttribute(a)});
  v.type='text';v.inputMode='numeric';v.autocomplete='off';v.id=o.id+'-hien';
  v.placeholder=v.placeholder.replace(/\d{4,}/g,group);
  document.querySelectorAll('label[for="'+o.id+'"]').forEach(function(l){l.htmlFor=v.id});
  o.type='hidden';o.before(v);
  function check(){var r=plain(v.value),n=+r,m='';
    if(r===''){if(v.value)m='Nhập số tiền'}
    else if(n<min)m='Số tiền thấp nhất là '+fmt(String(min))+'đ';
    else if(max!==null&&n>max)m='Số tiền cao nhất là '+fmt(String(max))+'đ';
    else if(n%step)m='Số tiền phải tròn '+fmt(String(step))+'đ';
    v.setCustomValidity(m)}
  function show(){v.value=last=fmt(o.value);check()}
  function push(){check();var r=plain(v.value);if(o.value!==r){o.value=r;o.dispatchEvent(new Event('input',{bubbles:true}))}}
  // s: chữ mới, right: số chữ số nằm bên phải con trỏ (giữ nguyên khi dấu chấm thêm/bớt)
  function put(s,right,typed){var d=s.replace(/\D/g,'');if(typed)d=d.replace(/^0+(?=\d)/,'');
    if(d.length>MAX)return false;
    var t=(neg&&/^\D*-/.test(s)?'-':'')+group(d),i=t.length;
    while(right>0&&i>0)if(/\d/.test(t[--i]))right--;
    if(t[i-1]==='.')i--;  // con trỏ đứng sát chữ số vừa gõ, không đứng sau dấu chấm
    v.value=last=t;if(document.activeElement===v)v.setSelectionRange(i,i);push();return true}
  function digits(s){return s.replace(/\D/g,'').length}
  function paste(e,x){e.preventDefault();var p=pasted(x),l=v.value.slice(0,v.selectionStart),r=v.value.slice(v.selectionEnd);
    if(p===null||p[0]==='-'&&(!neg||digits(l)||/-/.test(r))||!put(l+p+r,digits(r),true))window.ktoast&&ktoast('Không đọc được số tiền vừa dán')}
  v.addEventListener('paste',function(e){if(!v.readOnly&&e.clipboardData)paste(e,e.clipboardData.getData('text/plain'))});
  // chèn cả cụm không qua lệnh Dán (gợi ý trên bàn phím iPhone, kéo thả)
  v.addEventListener('beforeinput',function(e){var x=e.data;if(x==null&&e.dataTransfer)x=e.dataTransfer.getData('text/plain');
    if(!e.isComposing&&/^insert/.test(e.inputType)&&x&&x.length>1)paste(e,x)});
  function edit(e){if(e.isComposing)return;var s=v.value,p=v.selectionStart,r=digits(s.slice(p)),t=e.inputType||'';
    // xoá trúng dấu chấm: xoá luôn chữ số kế bên, nếu không dấu chấm sẽ hiện lại mãi
    if(s.length===last.length-1&&s.replace(/\D/g,'')===last.replace(/\D/g,'')&&/-/.test(s)===/-/.test(last)){
      if(t==='deleteContentBackward')s=s.slice(0,p-1)+s.slice(p);
      else if(t==='deleteContentForward'){s=s.slice(0,p)+s.slice(p+1);r--}}
    if(!put(s,r,!/^delete/.test(t))){v.value=last;v.setSelectionRange(p-1,p-1)}}
  v.addEventListener('input',edit);v.addEventListener('compositionend',function(){edit({inputType:'insertText'})});
  v.addEventListener('blur',function(){var t=fmt(plain(v.value));if(t!==v.value){v.value=last=t;check()}});
  // script khác đổi ô gốc (Tự tính giá bán…): ô nhìn thấy đổi theo
  new MutationObserver(function(){v.readOnly=o.readOnly;v.disabled=o.disabled;if(o.value!==plain(v.value))show()})
    .observe(o,{attributes:true,attributeFilter:['value','readonly','disabled']});
  show()}
document.querySelectorAll('input[data-tien]').forEach(setup);
})();
