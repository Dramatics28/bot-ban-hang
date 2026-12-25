import html

from app.services.admin_overview import ADMIN_BADGES
from app.web.brand_icon import BRAND_ICON_URI


def icon(name: str, size: int = 20) -> str:
    paths = {
        "home": "<path d='M3 10.5 12 3l9 7.5'/><path d='M5 9.5V21h14V9.5'/><path d='M9 21v-7h6v7'/>",
        "box": "<path d='m21 8-9 5-9-5'/><path d='m3 8 9-5 9 5v10l-9 5-9-5Z'/><path d='M12 13v10'/>",
        "code": "<path d='m8 9-4 3 4 3'/><path d='m16 9 4 3-4 3'/><path d='m14 5-4 14'/>",
        "layers": "<path d='m12 2 9 5-9 5-9-5 9-5Z'/><path d='m3 12 9 5 9-5'/><path d='m3 17 9 5 9-5'/>",
        "activity": "<path d='M3 12h4l2.5-7 5 14 2.5-7h4'/>",
        "plus": "<path d='M12 5v14M5 12h14'/>",
        "arrow": "<path d='M5 12h14M14 7l5 5-5 5'/>",
        "upload": "<path d='M12 16V4M7 9l5-5 5 5'/><path d='M5 20h14'/>",
        "shield": "<path d='M12 3 20 6v6c0 5-3.5 8-8 10-4.5-2-8-5-8-10V6l8-3Z'/><path d='m9 12 2 2 4-4'/>",
        "logout": "<path d='M10 5H5v14h5'/><path d='M14 8l4 4-4 4M8 12h10'/>",
        "receipt": "<path d='M6 3h12v18l-3-2-3 2-3-2-3 2V3Z'/><path d='M9 8h6M9 12h6'/>",
        "card": "<rect x='3' y='5' width='18' height='14' rx='2'/><path d='M3 10h18M7 15h2'/>",
        "wallet": "<path d='M4 6h15a2 2 0 0 1 2 2v10H4a2 2 0 0 1-2-2V6Z'/><path d='M4 6V4h13v2'/><path d='M16 13h5'/>",
        "bell": "<path d='M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9'/><path d='M10 21h4'/>",
        "users": "<path d='M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2'/><circle cx='9' cy='7' r='4'/><path d='M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75'/>",
        "gear": "<circle cx='12' cy='12' r='3'/><path d='M19.4 15a1.7 1.7 0 0 0 .34 1.88l.06.06-2.83 2.83-.06-.06a1.7 1.7 0 0 0-1.88-.34 1.7 1.7 0 0 0-1.03 1.56V21h-4v-.08A1.7 1.7 0 0 0 9 19.37a1.7 1.7 0 0 0-1.88.34l-.06.06-2.83-2.83.06-.06A1.7 1.7 0 0 0 4.63 15 1.7 1.7 0 0 0 3.08 14H3v-4h.08A1.7 1.7 0 0 0 4.63 9a1.7 1.7 0 0 0-0.34-1.88l-.06-.06 2.83-2.83.06.06A1.7 1.7 0 0 0 9 4.63a1.7 1.7 0 0 0 1-1.55V3h4v.08A1.7 1.7 0 0 0 15 4.63a1.7 1.7 0 0 0 1.88-.34l.06-.06 2.83 2.83-.06.06A1.7 1.7 0 0 0 19.37 9c.23.6.8 1 1.55 1H21v4h-.08A1.7 1.7 0 0 0 19.4 15Z'/>",
        "send": "<path d='m22 2-7 20-4-9-9-4 20-7Z'/><path d='M22 2 11 13'/>",
        "bank": "<path d='m3 9 9-6 9 6M4 9h16M6 9v10m4-10v10m4-10v10m4-10v10M3 21h18M2 19h20'/>",
        "transfer": "<path d='M4 7h16m-5-4 5 4-5 4M20 17H4m5-4-5 4 5 4'/>",
        "bot": "<rect x='4' y='6' width='16' height='14' rx='3'/><path d='M12 2v4M9 2h6M8 12h.01M16 12h.01M9 16h6'/>",
        "trash": "<path d='M4 7h16M10 3h4M6 7l1 14h10l1-14M10 11v6m4-6v6'/>",
        "key": "<circle cx='8' cy='15' r='4'/><path d='m11 12 9-9 2 2-3 3 1 1-2 2-1-1-3 3'/>",
        "link": "<path d='M10 13a5 5 0 0 0 7 .5l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7'/>",
        "power": "<path d='M12 2v10M6 5a9 9 0 1 0 12 0'/>",
        "eye": "<path d='M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Z'/><circle cx='12' cy='12' r='3'/>",
    }
    path = paths.get(name, paths["activity"])
    return (
        f"<svg width='{size}' height='{size}' viewBox='0 0 24 24' fill='none' "
        f"stroke='currentColor' stroke-width='1.8' stroke-linecap='round' "
        f"stroke-linejoin='round' aria-hidden='true'>{path}</svg>"
    )


def catalog_emoji_field(field_id: str, value: str | None, *, category: bool = False) -> str:
    choices = (
        ("📁", "🍎", "🎮", "💎", "🧩", "🎁") if category else ("🛒", "🔑", "🎮", "💎", "✨", "🎟️")
    )
    buttons = "".join(
        f"<button class='emoji-choice' type='button' data-emoji='{html.escape(emoji, quote=True)}' "
        f"aria-label='Chọn biểu tượng {html.escape(emoji, quote=True)}' "
        f"onclick=\"document.getElementById('{field_id}').value=this.dataset.emoji\">"
        f"{html.escape(emoji)}</button>"
        for emoji in choices
    )
    return (
        "<div class='field emoji-field'><label for='" + field_id + "'>Biểu tượng trên bot</label>"
        f"<input id='{field_id}' name='icon_emoji' maxlength='16' "
        f"value='{html.escape(value or '', quote=True)}' placeholder='{choices[0]}' "
        "aria-describedby='" + field_id + "-hint'>"
        f"<div class='emoji-options'>{buttons}</div>"
        f"<span class='field-hint' id='{field_id}-hint'>Chọn hoặc dán emoji của bạn. "
        "Để trống để dùng biểu tượng mặc định.</span></div>"
    )


def custom_emoji_field(field_id: str, value: str | None) -> str:
    return (
        f"<div class='field custom-emoji-field'><label for='{field_id}'>ID emoji Premium (không bắt buộc)</label>"
        f"<input id='{field_id}' name='custom_emoji_id' maxlength='32' inputmode='numeric' "
        f"pattern='[0-9]*' value='{html.escape(value or '', quote=True)}' "
        f"placeholder='Dán ID, chỉ gồm chữ số' aria-describedby='{field_id}-hint'>"
        f"<span class='field-hint' id='{field_id}-hint'>Bot hiện emoji Premium này trước tên; "
        "nếu Telegram không hiện được thì dùng biểu tượng ở trên. Để trống nếu không dùng.</span></div>"
    )


# Favicon chung với web mới (app/web/touch_icon.py); BRAND_IMG trong trang vẫn là ảnh nhúng sẵn.
FAVICON = (
    "<link rel=\"icon\" href=\"/favicon.ico?v=3\" sizes=\"48x48\">"
    "<link rel=\"icon\" type=\"image/svg+xml\" href=\"/admin-moi/tep/favicon.svg?v=3\">"
    "<link rel=\"apple-touch-icon\" href=\"/apple-touch-icon.png?v=3\">"
)
BRAND_IMG = f"<img src=\"{BRAND_ICON_URI}\" alt=\"\" width=\"34\" height=\"34\">"

STYLES = """
:root{
  --ink:#172033;--muted:#667085;--line:#e5e9f0;--surface:#ffffff;--canvas:#f4f6f9;
  --nav:#101828;--nav-soft:#1d2939;--accent:#2563eb;--accent-dark:#1d4ed8;
  --success:#067647;--success-bg:#ecfdf3;--warning:#b54708;--warning-bg:#fffaeb;
  --danger:#b42318;--danger-bg:#fef3f2;--radius:14px;
}
*{box-sizing:border-box}
html{background:var(--canvas)}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans",Arial,sans-serif;
  color:var(--ink);background:var(--canvas);font-size:15px;line-height:1.5}
a{color:inherit;text-decoration:none}
button,input,select,textarea{font:inherit}
button:disabled{opacity:.5;cursor:not-allowed;transform:none}
button,a,input,select,textarea{transition:border-color .16s ease,background-color .16s ease,
  color .16s ease,box-shadow .16s ease,transform .16s ease}
:focus-visible{outline:3px solid rgba(37,99,235,.28);outline-offset:2px}
.app-shell{min-height:100vh;display:grid;grid-template-columns:220px minmax(0,1fr)}
.sidebar{background:var(--nav);color:#d0d5dd;padding:18px 12px;display:flex;flex-direction:column;
  position:sticky;top:0;height:100vh}
.brand{display:flex;align-items:center;gap:11px;color:white;font-weight:750;font-size:17px;
  letter-spacing:-.02em;padding:0 8px 18px}
.brand-mark{width:34px;height:34px;display:grid;place-items:center;border-radius:10px;
  box-shadow:0 8px 18px rgba(37,99,235,.28)}.brand-mark img{width:100%;height:100%;display:block}
.nav-label{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;
  color:#667085;padding:0 10px;margin:14px 0 4px}.nav-label:first-child{margin-top:2px}
.nav-list{display:grid;gap:3px;overflow-y:auto;min-height:0}
.nav-link{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:9px;
  color:#98a2b3;font-size:14px;font-weight:600}
.nav-link:hover{background:var(--nav-soft);color:white}
.nav-link.active{background:#243656;color:white}
.nav-group{border-radius:10px}.nav-group>summary{list-style:none;cursor:pointer;display:flex;
  align-items:center;gap:10px;padding:8px 10px;border-radius:9px;color:#98a2b3;font-size:14px;font-weight:650}
.nav-group>summary::-webkit-details-marker{display:none}.nav-group>summary:after{content:"›";margin-left:auto;
  font-size:18px;line-height:1;transition:transform .16s ease}.nav-group[open]>summary:after{transform:rotate(90deg)}
.nav-group>summary:hover,.nav-group.active>summary{background:var(--nav-soft);color:white}
.nav-group.active>summary{color:#dbe7ff}.nav-sublist{display:grid;gap:2px;padding:3px 0 5px 30px}
.nav-sublink{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:7px 10px;border-radius:8px;color:#98a2b3;font-size:13px;font-weight:600}
.nav-sublink:hover{background:var(--nav-soft);color:white}.nav-sublink.active{background:#243656;color:white}
.sidebar-foot{margin-top:auto;border-top:1px solid #263244;padding:18px 10px 0}
.mobile-menu-toggle{display:none}
.owner{display:flex;align-items:center;gap:10px;color:white;font-weight:650}
.owner-avatar{width:34px;height:34px;border-radius:10px;background:#344054;display:grid;place-items:center;
  color:#dbe7ff;font-weight:800}
.owner small{display:block;color:#98a2b3;font-weight:500}
.main{min-width:0;padding:22px clamp(18px,3vw,36px) 42px}
.topbar{min-height:38px;display:flex;justify-content:space-between;align-items:center;margin-bottom:22px}
.topbar-note{display:flex;align-items:center;gap:9px;color:var(--muted);font-size:13px}
.breadcrumb{color:var(--muted);font-size:13px}.breadcrumb strong{color:#344054;font-weight:700}
.live-dot{width:8px;height:8px;background:#12b76a;border-radius:50%;box-shadow:0 0 0 4px #d1fadf}
.api-link{display:flex;align-items:center;gap:8px;color:#344054;font-weight:650}
.api-link:hover{color:var(--accent)}
.page-head{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;margin-bottom:20px}
.page-head h1{margin:0 0 7px;font-size:clamp(28px,3.2vw,42px);line-height:1.08;
  letter-spacing:-.035em;font-weight:780}
.page-head p{margin:0;color:var(--muted);max-width:68ch}
.period-tabs{display:inline-flex;align-items:center;padding:3px;background:#e9edf3;border-radius:10px}
.period-tabs a{padding:7px 11px;border-radius:8px;color:#475467;font-size:13px;font-weight:700}
.period-tabs a:hover{color:var(--ink)}.period-tabs a.active{background:white;color:var(--accent);
  box-shadow:0 2px 7px rgba(16,24,40,.1)}
.dashboard-scope{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:12px 16px;
  margin-bottom:18px}.dashboard-scope label{font-weight:700;font-size:13px}
.dashboard-scope select{min-height:42px;min-width:220px;border:1px solid var(--line);
  border-radius:10px;padding:8px 12px;background:white;color:var(--ink)}
.dashboard-scope span{font-size:12px;color:var(--muted)}
.actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.btn{min-height:42px;display:inline-flex;align-items:center;justify-content:center;gap:8px;
  border:1px solid var(--line);border-radius:10px;padding:9px 14px;background:white;color:#344054;
  font-weight:700;cursor:pointer}
.btn:hover{border-color:#b8c1ce;background:#f9fafb;transform:translateY(-1px)}
.btn-primary{background:var(--accent);border-color:var(--accent);color:white;
  box-shadow:0 7px 16px rgba(37,99,235,.22)}
.btn-primary:hover{background:var(--accent-dark);border-color:var(--accent-dark)}
.btn-danger{background:var(--danger);border-color:var(--danger);color:white}
.btn-danger:hover{background:#912018;border-color:#912018;color:white}
dialog.modal{width:min(560px,calc(100vw - 28px));border:0;padding:0;border-radius:16px;
  color:var(--ink);background:white;box-shadow:0 28px 80px rgba(16,24,40,.3)}
dialog.modal::backdrop{background:rgba(16,24,40,.58)}.modal-head{display:flex;align-items:flex-start;
  justify-content:space-between;gap:18px;padding:20px 22px 14px;border-bottom:1px solid var(--line)}
.modal-head h2{margin:0 0 4px;font-size:20px}.modal-head p{margin:0;color:var(--muted);font-size:13px}
.modal-close{border:0;background:#f2f4f7;width:36px;height:36px;border-radius:9px;cursor:pointer;
  color:#475467;font-size:20px}.modal-body{padding:20px 22px 22px}
.portal-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
.portal-link{min-height:138px;display:flex;flex-direction:column;justify-content:space-between;gap:20px;
  padding:18px;background:white;border:1px solid var(--line);border-radius:var(--radius)}
.portal-link:hover{border-color:#9dbaf7;box-shadow:0 10px 26px rgba(37,99,235,.1);transform:translateY(-2px)}
.portal-link svg{color:var(--accent)}.portal-link strong{display:block;font-size:17px;color:#23304a}
.portal-link span{display:block;color:var(--muted);font-size:13px;margin-top:4px}
.portal-link.portal-green svg{color:var(--success)}.portal-link.portal-amber svg{color:var(--warning)}
.bulk-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px;
  background:#eef4ff;border-bottom:1px solid #d7e4ff;flex-wrap:wrap}
.bulk-bar label{display:flex;align-items:center;gap:8px;color:#344054;font-weight:700}
.bulk-bar input,.table-check{width:18px;min-height:18px;margin:0}
.stat-band{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));margin-bottom:24px;
  background:#eff5ff;border:1px solid #d7e4ff;border-radius:var(--radius);overflow:hidden}
.stat-band>div{padding:17px 19px}.stat-band>div+div{border-left:1px solid #d7e4ff}
.stat-band strong{display:block;font-size:23px;letter-spacing:-.025em;color:#173b7a}
.stat-band span{display:block;color:#536988;font-size:12px;margin-top:4px}
.metric-strip{display:grid;grid-template-columns:repeat(4,1fr);background:var(--nav);color:white;
  border-radius:var(--radius);overflow:hidden;margin-bottom:24px;box-shadow:0 14px 34px rgba(16,24,40,.14)}
.metric{padding:18px 20px;min-height:104px;position:relative}
.metric+.metric{border-left:1px solid #344054}
.metric-icon{color:#84adff;margin-bottom:11px}.metric-value{font-size:28px;line-height:1;
  font-weight:780;letter-spacing:-.03em}.metric-label{color:#98a2b3;margin-top:9px;font-size:13px}
.revenue-metrics .metric-value{font-size:clamp(20px,2.2vw,28px);overflow-wrap:anywhere}
.metric>span,.metric>small{display:block;color:#98a2b3;font-size:13px}
.metric>strong{display:block;margin:8px 0 6px;font-size:26px;line-height:1.1;letter-spacing:-.03em;
  overflow-wrap:anywhere}.metric>small{font-size:11px}
.surface>.ops-summary{border:0;border-radius:0}
.metric-context{font-size:11px;margin-top:5px}.metric-context.positive{color:#6ce9a6}
.metric-context.negative{color:#fda29b}.metric-context.neutral{color:#98a2b3}
.ops-summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));background:white;
  border:1px solid var(--line);border-radius:var(--radius);overflow:hidden}
.ops-summary a{display:flex;align-items:baseline;gap:9px;padding:13px 16px;min-width:0}
.ops-summary a+a{border-left:1px solid var(--line)}.ops-summary a:hover{background:#f9fafb}
.ops-summary strong{font-size:18px;color:#344054}.ops-summary span{font-size:12px;color:var(--muted)}
.revenue-grid{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(300px,.65fr);gap:24px}
.bar-chart{height:230px;display:grid;grid-template-columns:repeat(7,minmax(54px,1fr));gap:10px;
  align-items:end;padding:22px 20px 16px;overflow-x:auto}
.bar-column{height:100%;min-width:54px;display:grid;grid-template-rows:26px 1fr 22px;gap:5px;
  align-items:end;text-align:center}.bar-value{font-size:10px;color:var(--muted);white-space:nowrap}
.bar-track{height:100%;display:flex;align-items:flex-end;justify-content:center}
.bar-fill{display:block;width:min(34px,70%);min-height:3px;background:var(--accent);
  border-radius:6px 6px 2px 2px}.bar-column:hover .bar-fill{background:var(--accent-dark)}
.bar-label{font-size:11px;color:#475467;font-weight:650}.ranking-list{padding:4px 18px}
.ranking-row{display:flex;align-items:center;justify-content:space-between;gap:18px;
  padding:14px 0;border-bottom:1px solid var(--line)}.ranking-row:last-child{border-bottom:0}
.ranking-row div{min-width:0}.ranking-row strong{display:block;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis}.ranking-row small{display:block;color:var(--muted);margin-top:2px}
.ranking-row>span{font-weight:750;white-space:nowrap}.ranking-empty{padding:42px 8px;color:var(--muted);
  text-align:center;font-size:13px}
.dashboard-grid{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(280px,.8fr);gap:24px;
  margin-top:24px}
.surface{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);overflow:hidden}
.surface-head{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:16px 18px;
  border-bottom:1px solid var(--line)}
.surface-head{flex-wrap:wrap}.surface-head>div:first-child{flex:1 1 220px;min-width:0}
.surface-head .btn{white-space:nowrap}
.surface-head h2{font-size:17px;margin:0;letter-spacing:-.015em}.surface-head p{margin:3px 0 0;
  color:var(--muted);font-size:13px}.surface-body{padding:18px}
.table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;min-width:680px}
th{padding:11px 16px;background:#f9fafb;color:#667085;font-size:11px;letter-spacing:.055em;
  text-transform:uppercase;text-align:left;font-weight:750;border-bottom:1px solid var(--line)}
td{padding:12px 16px;border-bottom:1px solid #edf0f4;text-align:left;vertical-align:middle}
tbody tr:last-child td{border-bottom:0}tbody tr:hover{background:#fbfcfe}td .btn{white-space:nowrap}
.product-cell{display:flex;align-items:center;gap:11px;font-weight:700;white-space:nowrap}
.product-mark{width:36px;height:36px;border-radius:10px;background:#eef4ff;color:#2858ba;
  display:grid;place-items:center;font-weight:800}.subtle{color:var(--muted);font-size:13px}
.catalog-product-name .product-mark{width:44px;height:44px;flex:none;font-size:20px}
.product-thumb{object-fit:cover;border:1px solid var(--line);background:#fff}
.badge{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:4px 9px;
  font-size:12px;font-weight:720;white-space:nowrap}
.badge:before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.badge-success{background:var(--success-bg);color:var(--success)}
.badge-warning{background:var(--warning-bg);color:var(--warning)}
.badge-danger{background:var(--danger-bg);color:var(--danger)}
.badge-neutral{background:#f2f4f7;color:#475467}.table-action{color:var(--accent);font-weight:700}
.table-action:hover{color:var(--accent-dark);text-decoration:underline}
.row-actions{display:flex;align-items:center;gap:10px;white-space:nowrap}.inline-form{display:inline;margin:0}
.catalog-groups{display:grid;gap:12px}
.catalog-group{background:#fff;border:1px solid var(--line);border-radius:var(--radius);overflow:hidden}
.catalog-group.is-open{border-color:#c6d7f4}
.catalog-group-head{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:10px}
.catalog-group-link{display:flex;align-items:center;gap:13px;min-width:0;padding:15px 18px;color:var(--ink)}
.catalog-group-link:hover{background:#f8fbff}.catalog-group-link:focus-visible,.catalog-btn:focus-visible,
.catalog-order button:focus-visible{outline:3px solid #84adff;outline-offset:2px}
.catalog-category-mark{width:42px;height:42px;border-radius:11px;background:#eef4ff;display:grid;
  place-items:center;font-size:21px;flex:none}
.catalog-category-copy{display:grid;gap:2px;min-width:0}.catalog-category-copy strong{font-size:15px;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.catalog-category-copy small{color:var(--muted);font-size:12px}
.catalog-group-link .badge{margin-left:auto}.catalog-chevron{font-size:23px;color:#667085;line-height:1}
.catalog-group-actions,.catalog-row-actions{display:flex;align-items:center;gap:7px;padding-right:16px}
.catalog-group-actions form,.catalog-row-actions form{margin:0}
.catalog-btn{display:inline-flex;align-items:center;justify-content:center;min-height:36px;padding:7px 11px;
  border:1px solid #d0d5dd;border-radius:8px;background:#fff;color:#344054;font-size:12px;
  font-weight:700;white-space:nowrap;cursor:pointer}
.catalog-btn:hover{background:#f4f7fc;border-color:#a8bfeb;color:#18499c}
.catalog-order{display:inline-flex;align-items:center;border:1px solid #d0d5dd;border-radius:8px;
  overflow:hidden;white-space:nowrap}
.catalog-order button{min-width:36px;min-height:36px;border:0;background:#fff;color:#344054;
  font-size:17px;cursor:pointer}
.catalog-order button+button{border-left:1px solid #e4e7ec}
.catalog-order button:hover:not(:disabled){background:#eef4ff;color:#18499c}
.catalog-order button:disabled{color:#b8c0cc;cursor:default}
.catalog-group-content{border-top:1px solid var(--line)}
.catalog-list-head,.catalog-product-row{display:grid;grid-template-columns:88px minmax(0,2fr)
  minmax(130px,.9fr) minmax(120px,.7fr) auto;align-items:center;gap:14px;padding:10px 18px}
.catalog-list-head{background:#f9fafb;color:#667085;font-size:10px;font-weight:750;letter-spacing:.055em}
.catalog-product-row{min-height:74px;border-top:1px solid #edf0f4}
.catalog-product-row:first-of-type{border-top:0}.catalog-product-row:hover{background:#fbfcfe}
.catalog-position{display:flex;align-items:center;gap:9px;color:#667085;font-size:12px;font-weight:750}
.catalog-product-name{display:flex;align-items:center;gap:11px;min-width:0}
.catalog-product-name strong{display:block;overflow-wrap:anywhere;line-height:1.35}
.catalog-inline-meta{display:flex;gap:9px;align-items:center;flex-wrap:wrap;margin-top:4px}
.catalog-inline-meta .table-action,.catalog-inline-meta .subtle{font-size:12px}
.catalog-product-meta{display:grid;gap:3px}.catalog-product-meta strong{white-space:nowrap}
.catalog-product-meta span{color:var(--muted);font-size:12px;line-height:1.3}
.catalog-product-row>.badge{justify-self:start}.catalog-row-actions{padding-right:0;justify-content:flex-end}
.catalog-paused{margin:0;padding:10px 18px;background:#fff8ec;color:#9a6700;font-size:13px}
.catalog-empty{padding:30px 18px;color:var(--muted);font-size:13px}
@media(max-width:1100px){.catalog-group-head{grid-template-columns:1fr}.catalog-group-actions{padding:0 18px 14px}
  .catalog-list-head{display:none}.catalog-product-row{grid-template-columns:70px minmax(0,1fr) auto;
    grid-template-areas:'order name status' 'order meta actions';gap:8px 12px}
  .catalog-position{grid-area:order}.catalog-product-name{grid-area:name}
  .catalog-product-meta{grid-area:meta}.catalog-product-row>.badge{grid-area:status}
  .catalog-row-actions{grid-area:actions}}
@media(max-width:700px){.catalog-group-link{padding:13px;gap:9px}.catalog-group-link .badge{display:none}
  .catalog-category-mark{width:36px;height:36px;font-size:18px}.catalog-group-actions{padding:0 13px 12px;flex-wrap:wrap}
  .catalog-product-row{grid-template-columns:55px minmax(0,1fr);
    grid-template-areas:'order name' 'order meta' 'order status' 'order actions';padding:13px;gap:7px 9px}
  .catalog-position{align-self:start}.catalog-position>span{display:none}.catalog-position .catalog-order{flex-direction:column}
  .catalog-order button+button{border-left:0;border-top:1px solid #e4e7ec}
  .catalog-row-actions{justify-content:flex-start}}
.text-danger{border:0;background:transparent;color:var(--danger);font-weight:700;padding:0;cursor:pointer}
.text-danger:hover{text-decoration:underline}.notice{padding:11px 14px;border-radius:10px;margin-bottom:18px;
  background:var(--success-bg);color:var(--success);font-weight:650}.notice-error{background:var(--danger-bg);color:var(--danger)}
.text-button{border:0;background:transparent;padding:0;cursor:pointer}
.system-list{display:grid;gap:0}.system-row{display:flex;justify-content:space-between;gap:12px;
  padding:15px 0;border-bottom:1px solid var(--line)}.system-row:first-child{padding-top:0}
.system-row:last-child{border-bottom:0;padding-bottom:0}.system-name{font-weight:680}.system-note{color:var(--muted);font-size:13px}
.forms-grid{display:grid;grid-template-columns:minmax(260px,.72fr) minmax(380px,1.28fr);gap:24px;
  align-items:start;margin-bottom:22px}.form-panel{background:white;border:1px solid var(--line);
  border-radius:var(--radius);padding:20px}.form-panel h2{margin:0 0 5px;font-size:18px;letter-spacing:-.02em}
.form-panel>p{margin:0 0 22px;color:var(--muted);font-size:13px}
.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.field{display:grid;gap:7px}
.field-full{grid-column:1/-1}.field label{font-size:13px;font-weight:700;color:#344054}
input,select,textarea{width:100%;border:1px solid #d0d5dd;border-radius:10px;background:white;
  color:var(--ink);padding:10px 12px;min-height:43px}
textarea{resize:vertical;min-height:100px}input:hover,select:hover,textarea:hover{border-color:#98a2b3}
input:focus,select:focus,textarea:focus{border-color:var(--accent);box-shadow:0 0 0 3px #e6efff;outline:0}
input[type=checkbox],input[type=radio]{width:18px;height:18px;min-height:0;padding:0;margin:0;flex:none;
  accent-color:var(--accent);cursor:pointer}
.settings-fields+.settings-fields{margin-top:16px}
.surface-body,.detail-list dd,.form-panel,.settings-section{overflow-wrap:anywhere}
.page-head p+.actions,.page-head p+.period-tabs{margin-top:14px}
.form-actions{display:flex;justify-content:flex-end;grid-column:1/-1;margin-top:4px}
.slug-preview{grid-column:1/-1;padding:10px 12px;border-radius:10px;background:#f2f4f7;
  color:var(--muted);font-size:13px;overflow-wrap:anywhere}.slug-preview strong{color:#344054}
.filter-head{display:block}.filters{display:grid;grid-template-columns:minmax(220px,1fr) 220px auto;
  gap:14px;align-items:end}.order-filters{grid-template-columns:minmax(180px,1fr) 180px 180px auto}
  .pagination{display:flex;justify-content:space-between;align-items:center;
  gap:16px;padding:16px 20px;border-top:1px solid var(--line);color:var(--muted);font-size:13px}
.empty-state{padding:60px 28px;text-align:center}.empty-state h2{margin:18px 0 8px;font-size:21px}
.empty-state p{margin:0 auto 20px;max-width:58ch;color:var(--muted)}.empty-icon{width:52px;height:52px;
  margin:auto;display:grid;place-items:center;border-radius:14px;background:#eef4ff;color:var(--accent)}
.detail-grid{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(280px,.85fr);gap:20px}
.detail-list{margin:0}.detail-list>div{display:flex;justify-content:space-between;gap:20px;
  padding:13px 18px;border-bottom:1px solid var(--line)}.detail-list>div:last-child{border-bottom:0}
.detail-list dt{color:var(--muted)}.detail-list dd{margin:0;font-weight:650;text-align:right}
.telegram-id{font-variant-numeric:tabular-nums;color:#344054;font-weight:700}.action-stack{display:grid;gap:16px}
.action-stack form{display:grid;grid-template-columns:1fr auto;gap:10px;align-items:end}.section-gap{margin-top:20px}
.back-link{display:inline-block;color:var(--accent);font-weight:650;font-size:13px;margin-bottom:8px}
.compact-head h1{font-size:32px}.settings-layout{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(280px,.55fr);
  gap:20px;align-items:start}.settings-form{background:white;border:1px solid var(--line);
  border-radius:var(--radius);overflow:hidden}.settings-section{padding:22px}.settings-section+.settings-section{
  border-top:1px solid var(--line)}.settings-section-head{display:flex;align-items:flex-start;
  justify-content:space-between;gap:16px;margin-bottom:18px}.settings-section-head h2{margin:0 0 4px;
  font-size:17px;letter-spacing:-.015em}.settings-section-head p{margin:0;color:var(--muted);font-size:13px}
.settings-fields{display:grid;grid-template-columns:1fr 1fr;gap:16px}.connection-state{flex:0 0 auto;
  color:#344054;background:#f2f4f7;border-radius:8px;padding:5px 9px;font-size:12px;font-weight:700}
.settings-savebar{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:16px 22px;
  border-top:1px solid var(--line);background:#f9fafb}.settings-savebar>span{display:flex;align-items:center;
  gap:8px;color:var(--muted);font-size:13px}.settings-note{padding:20px;border:1px solid var(--line);
  border-radius:var(--radius);background:white}.settings-note .empty-icon{margin:0 0 16px}
.settings-note h2{font-size:18px;margin:0 0 14px}.settings-note p{color:var(--muted);font-size:13px}
.settings-facts{margin:0 0 18px}.settings-facts>div{display:grid;gap:3px;padding:10px 0;
  border-bottom:1px solid var(--line)}.settings-facts dt{color:var(--muted);font-size:12px}
.settings-facts dd{margin:0;color:#344054;font-size:13px;font-weight:700;overflow-wrap:anywhere}
.field-hint{font-size:12px;color:var(--muted)}
.payment-summary{display:grid;gap:3px;background:#fff;border:1px solid var(--line);
  color:var(--ink);font-weight:400}.payment-summary strong{font-size:14px}
.payment-summary span{font-size:13px;color:var(--muted)}
.payment-form-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
.payment-optional summary{cursor:pointer;font-size:14px;font-weight:700;color:#344054}
.payment-optional .settings-fields{margin-top:18px}
.payment-row-actions{gap:10px;flex-wrap:wrap}
.payment-row-actions .table-action{display:inline-flex;align-items:center;gap:5px;min-height:32px}
.payment-row-actions svg{flex:none}
.payment-detail{max-width:760px}.payment-detail .settings-section>p,
.payment-delete-confirm p{color:var(--muted);line-height:1.55}
.payment-detail code,.payment-secret code{overflow-wrap:anywhere}
.payment-detail input[readonly]{background:#f9fafb;cursor:text}
.payment-reveal-form{display:flex;align-items:end;gap:10px;flex-wrap:wrap;margin-top:15px}
.payment-reveal-form label{flex-basis:100%;font-weight:650;font-size:13px}
.payment-reveal-form input{max-width:320px}.payment-secret{display:grid;gap:8px;
  margin-top:18px;padding:15px;border-radius:10px;background:#f2f4f7}
.payment-secret small{color:var(--muted)}.payment-delete-confirm{max-width:640px}
.payment-delete-confirm .row-actions{margin-top:20px}
.product-image-preview{display:block;max-width:min(100%,320px);max-height:220px;object-fit:contain;
  border-radius:10px;margin:0 0 12px;background:#f2f4f7}
.emoji-field input{max-width:180px;font-size:22px;line-height:1.2}
.custom-emoji-field{align-content:start}
.emoji-options{display:flex;flex-wrap:wrap;gap:6px}
.emoji-choice{width:38px;height:38px;display:grid;place-items:center;border:1px solid var(--line);
  border-radius:9px;background:white;font-size:20px;cursor:pointer}
.emoji-choice:hover{border-color:#9dbaf7;background:#eef4ff}
.provider-list{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-bottom:20px}
.provider-item{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:15px 16px;
  background:white;border:1px solid var(--line);border-radius:12px}.provider-item strong{display:block;margin-bottom:3px}
.provider-item small{display:block;color:var(--muted);line-height:1.4}.provider-item.active{border-color:#9dbaf7;
  box-shadow:0 8px 20px rgba(37,99,235,.09)}
.staff-card{display:grid;gap:18px}.staff-card form{display:grid;gap:10px;margin:0}
.staff-card form .btn{justify-self:start}
.staff-card form.form-grid{grid-template-columns:minmax(0,320px) auto;align-items:end}
.ip-list{display:grid;gap:10px;padding:18px}
.ip-row{display:flex;align-items:center;gap:8px 12px;flex-wrap:wrap;padding:10px 14px;
  border:1px solid var(--line);border-radius:10px;background:#f9fafb}
.ip-row>span{width:38px;color:var(--muted);font-size:12px;font-weight:700}
.ip-row strong{flex:1 1 180px;min-width:0;font-size:16px;overflow-wrap:anywhere;
  font-variant-numeric:tabular-nums}
.ip-row .btn{min-height:36px;padding:6px 12px;font-size:13px}
.ip-note{margin:0;padding:0 18px 18px;color:var(--muted);font-size:13px}
.supplier-map-list{display:grid;gap:14px;padding:16px;background:#f8fafc}
.supplier-map-card{background:#fff;border:1px solid var(--line);border-radius:12px;overflow:hidden;
  scroll-margin-top:18px}
.supplier-map-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;
  padding:17px 19px 15px}
.supplier-eyebrow{display:block;color:#667085;font-size:10px;letter-spacing:.09em;font-weight:800}
.supplier-map-head h3{margin:4px 0 2px;font-size:17px;line-height:1.3}
.supplier-map-head p{margin:0;color:var(--muted);font-size:12px;overflow-wrap:anywhere}
.supplier-map-head .badge{flex:none}
.supplier-map-stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));
  border-top:1px solid var(--line);border-bottom:1px solid var(--line);background:#fbfcfe}
.supplier-map-stats>div{display:grid;align-content:start;gap:3px;min-width:0;padding:11px 19px}
.supplier-map-stats>div+div{border-left:1px solid var(--line)}
.supplier-map-stats span{font-size:11px;color:var(--muted)}
.supplier-map-stats strong{font-size:17px;line-height:1.25;font-variant-numeric:tabular-nums}
.supplier-map-stats small{color:var(--muted);font-size:11px;line-height:1.3}
.supplier-map-actions{display:flex;align-items:flex-end;justify-content:space-between;gap:14px;
  flex-wrap:wrap;padding:15px 19px}
.supplier-map-actions form{margin:0}
.supplier-settings-form{display:flex;align-items:end;gap:14px;flex-wrap:wrap}
.supplier-markup{display:grid;gap:5px}.supplier-markup label{font-size:12px;font-weight:700}
.supplier-money-input{display:flex;align-items:center;width:148px;height:40px;border:1px solid #d0d5dd;
  border-radius:9px;overflow:hidden;background:white}
.supplier-money-input:focus-within{border-color:var(--accent);box-shadow:0 0 0 3px #dbe8ff}
.supplier-money-input input{width:100%;min-width:0;height:100%;border:0;padding:0 9px;outline:0;
  font-size:14px;font-variant-numeric:tabular-nums}
.supplier-money-input span{padding-right:9px;color:var(--muted);font-size:13px}
.supplier-option{display:inline-flex;align-items:center;gap:8px;min-height:40px;
  font-size:12px;font-weight:650;color:#344054;cursor:pointer}
.supplier-option input[type=checkbox]{appearance:auto;width:17px;height:17px;min-height:17px;
  flex:none;margin:0;accent-color:var(--accent)}
.supplier-map-actions .btn{min-height:40px;padding:8px 11px;font-size:12px;white-space:nowrap}
.period-tabs{max-width:100%;overflow-x:auto}.period-tabs a{white-space:nowrap}
.src-toolbar{display:grid;gap:10px;margin-bottom:16px}
.src-toolbar input[type=search]{width:100%;min-height:44px;padding:0 14px;border:1px solid #d0d5dd;border-radius:10px;font-size:15px}
.src-filters{display:flex;gap:8px;flex-wrap:wrap}
.chip{min-height:38px;padding:0 14px;border:1px solid #d0d5dd;border-radius:999px;background:#fff;color:#344054;
  font-weight:700;font-size:13px;cursor:pointer}
.chip.active{background:var(--accent);border-color:var(--accent);color:#fff}
.conn-fold{margin-bottom:20px}.conn-fold>summary{cursor:pointer;font-weight:800;padding:12px 14px;background:#fff;
  border:1px solid var(--line);border-radius:10px}.conn-fold[open]>summary{margin-bottom:14px}
.src-row.is-out{opacity:.5}.grp-row td{background:#f2f4f7;font-weight:800;font-size:12px;letter-spacing:.04em;
  text-transform:uppercase;color:#475467}
.btn-sm{min-height:34px;padding:5px 12px;font-size:12px}
[hidden]{display:none!important}
.supplier-map-card>summary{list-style:none;cursor:pointer}.supplier-map-card>summary::-webkit-details-marker{display:none}
.map-summary{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1.6fr) auto;align-items:center;gap:6px 14px;padding:12px 16px}
.map-name{font-size:15px;overflow-wrap:anywhere}.map-line{display:flex;gap:6px 14px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.map-sold{font-weight:800;color:var(--ink)}.map-source{margin:0;padding:0 16px 10px;color:var(--muted);font-size:12px;overflow-wrap:anywhere}
.supplier-map-card[open]>summary{border-bottom:1px solid var(--line);margin-bottom:10px}
@media(max-width:640px){
  .table-wrap tr.src-row{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;padding:10px 14px}
  .table-wrap tr.src-row td{display:block;padding:0;width:auto}
  .table-wrap tr.src-row td::before{content:none!important}
  .table-wrap tr.src-row td:first-child{flex:1 0 100%;font-size:14px;padding:0}
  .table-wrap tr.src-row td:nth-child(3)::before{content:"Tồn "!important;position:static;float:none;margin:0;width:auto;color:var(--muted);font-weight:600}
  .table-wrap tr.src-row td:nth-child(3){padding:0}
  .table-wrap tr.src-row td:nth-child(4){margin-left:auto;padding:0}
  .table-wrap tr.src-row td[data-label]{padding-left:0}
  .table-wrap tr.grp-row{padding:8px 14px}.table-wrap tr.grp-row td{padding:6px 10px!important;width:100%}}
@media(max-width:600px){.map-summary{grid-template-columns:1fr}.map-summary .badge{justify-self:start}}
@media(max-width:800px){.supplier-map-stats{grid-template-columns:repeat(2,minmax(0,1fr))}
  .supplier-map-stats>div:nth-child(3){border-left:0;border-top:1px solid var(--line)}
  .supplier-map-stats>div:nth-child(4){border-top:1px solid var(--line)}
  .supplier-map-actions,.supplier-settings-form{align-items:stretch}
  .supplier-settings-form{width:100%;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
  .supplier-markup{grid-column:1/-1}.supplier-money-input{width:100%}
  .supplier-settings-form .btn{grid-column:1/-1}}
@media(max-width:480px){.supplier-map-head{flex-wrap:wrap}.supplier-map-head .badge{margin-left:0}
  .supplier-map-list{padding:10px}.supplier-map-head,.supplier-map-actions{padding:14px}
  .supplier-map-stats>div{padding:10px 14px}.supplier-settings-form{grid-template-columns:1fr}
  .supplier-markup,.supplier-settings-form .btn{grid-column:1}.supplier-option{min-height:32px}}
[hidden]{display:none!important}.switch-row{display:flex;gap:12px;align-items:flex-start;padding:14px;border:1px solid var(--line);
  border-radius:10px}.switch-row input{width:18px;min-height:18px;margin-top:2px}.switch-row small{display:block;
  color:var(--muted);font-weight:400;margin-top:2px}
.switch-slider{position:relative;align-items:center;min-height:76px;gap:16px;cursor:pointer}
.switch-slider:hover{border-color:#b7c8e5;background:#fbfcff}
.switch-slider input[type=checkbox]{position:absolute;opacity:0;width:1px;min-height:1px;margin:0}
.switch-track{position:relative;flex:none;width:44px;height:26px;border-radius:99px;background:#cbd5e1;
  transition:background-color .18s ease}
.switch-track::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;
  border-radius:50%;background:white;box-shadow:0 1px 3px rgba(16,24,40,.2);
  transition:transform .18s ease}
.switch-slider input:checked + .switch-track{background:var(--accent)}
.switch-slider input:checked + .switch-track::after{transform:translateX(18px)}
.switch-slider input:focus-visible + .switch-track{outline:3px solid rgba(37,99,235,.32);outline-offset:3px}
.switch-slider .switch-copy{display:block;min-width:0}
.switch-slider .switch-copy strong{display:block;line-height:1.3}
.switch-slider .switch-copy small{line-height:1.4;margin-top:4px}
.empty{padding:42px 24px;text-align:center;color:var(--muted)}
.login-page{min-height:100vh;display:grid;place-items:center;padding:24px;background:#eef2f7}
.login-shell{width:min(920px,100%);display:grid;grid-template-columns:1fr 1fr;background:white;
  border-radius:18px;overflow:hidden;box-shadow:0 24px 70px rgba(16,24,40,.16)}
.login-story{background:var(--nav);color:white;padding:52px;display:flex;flex-direction:column;
  justify-content:space-between;min-height:560px}.login-story h1{font-size:38px;line-height:1.12;
  letter-spacing:-.035em;margin:22px 0 12px}.login-story p{color:#98a2b3;max-width:34ch}
.login-status{display:flex;align-items:center;gap:10px;color:#d0d5dd;font-size:13px}
.login-form{padding:52px;display:flex;flex-direction:column;justify-content:center}
.login-form h2{font-size:28px;letter-spacing:-.03em;margin:0 0 8px}.login-form>p{margin:0 0 28px;color:var(--muted)}
.login-form form{display:grid;gap:17px}.login-form .btn{width:100%;margin-top:4px}.error{padding:11px 13px;
  border-radius:10px;background:var(--danger-bg);color:var(--danger);font-size:13px;font-weight:650}
@media(max-width:1000px){.metric-strip{grid-template-columns:1fr 1fr}.metric:nth-child(3){border-left:0;
  border-top:1px solid #344054}.metric:nth-child(4){border-top:1px solid #344054}
  .dashboard-grid,.revenue-grid,.forms-grid,.detail-grid,.settings-layout{grid-template-columns:minmax(0,1fr)}
  .form-panel,.settings-note,.field{min-width:0}
  .provider-list{grid-template-columns:1fr}.ops-summary{grid-template-columns:1fr 1fr}
  .portal-grid{grid-template-columns:1fr 1fr}
  .ops-summary a:nth-child(3){border-left:0;border-top:1px solid var(--line)}
  .ops-summary a:nth-child(4){border-top:1px solid var(--line)}}
@media(max-width:760px){.app-shell{grid-template-columns:190px minmax(0,1fr)}
  .sidebar{height:100vh;position:sticky;padding:14px 10px;overflow-y:auto}.brand{padding:0 8px 16px;
  font-size:15px}.brand-mark{flex:0 0 34px}.nav-label{padding:0 9px;margin-top:12px}
  .sidebar-foot{display:none}.nav-list{display:grid;gap:4px}
  .nav-link{justify-content:flex-start;min-height:42px;padding:9px;font-size:13px;gap:9px}
  .nav-link svg{flex:0 0 auto}.nav-link span{display:block;min-width:0}.main{padding:20px 14px 38px}
  .topbar{margin-bottom:20px}.page-head{align-items:flex-start;
  flex-direction:column}.metric-strip{grid-template-columns:1fr 1fr}.metric{min-height:112px;padding:20px}
  .period-tabs{width:100%}.period-tabs a{flex:1;text-align:center}
  .form-grid{grid-template-columns:minmax(0,1fr)}.field-full{grid-column:auto}.login-shell{grid-template-columns:1fr}
  .login-story{display:none}.login-form{padding:34px 24px;min-height:520px}
  .filters,.order-filters,.settings-fields{grid-template-columns:1fr}.settings-section-head{display:grid}
  .portal-grid,.stat-band{grid-template-columns:1fr}.stat-band>div+div{border-left:0;border-top:1px solid #d7e4ff}
  .settings-savebar{align-items:stretch;flex-direction:column}.pagination{align-items:flex-start;flex-direction:column}}
@media(max-width:460px){.app-shell{grid-template-columns:154px minmax(0,1fr)}
  .sidebar{padding-inline:7px}.brand{gap:8px;padding-inline:7px;font-size:13px;line-height:1.2}
  .brand-mark{width:32px;height:32px;flex-basis:32px}.nav-label{font-size:9px;padding-inline:8px}
  .nav-link{font-size:11.5px;padding:8px;gap:8px}.nav-link svg{width:18px;height:18px}
  .ops-summary{grid-template-columns:1fr}.ops-summary a+a,
  .ops-summary a:nth-child(3),.ops-summary a:nth-child(4){border-left:0;border-top:1px solid var(--line)}
  .page-head h1{font-size:30px}.api-link span{display:none}}
@media(max-width:640px){
  .payment-form-grid{grid-template-columns:1fr}
  .table-wrap table{min-width:0!important}.table-wrap thead{display:none}
  .table-wrap tbody,.table-wrap tr{display:block}
  .table-wrap tr{position:relative;padding:13px 16px;border-bottom:1px solid #edf0f4}
  .table-wrap tbody tr:last-child{border-bottom:0}.table-wrap tbody tr:hover{background:none}
  .table-wrap td{display:block;position:relative;min-width:0;padding:4px 0;border:0;text-align:left;
    overflow-wrap:anywhere}
  .table-wrap td[data-label]{display:flow-root;padding-left:108px}
  .table-wrap td[data-label]::before{content:attr(data-label);float:left;width:98px;margin:2px 0 0 -108px;
    color:var(--muted);font-size:12px;font-weight:600;line-height:1.35}
  .table-wrap td:first-child{padding:0 0 7px;font-size:15px}.table-wrap td:first-child::before{content:none}
  .table-wrap td:first-child:has(.table-check){position:absolute;top:14px;right:16px;padding:0;min-height:0}
  .table-wrap td:first-child:has(.table-check)+td{padding:0 34px 7px 0}
  .table-wrap td:first-child:has(.table-check)+td::before{content:none}
  .table-wrap td[colspan]{padding:20px 0;text-align:center;color:var(--muted)}
  .table-wrap .product-cell,.table-wrap .row-actions{white-space:normal;flex-wrap:wrap}
  .topbar-note{display:none}.action-stack form,.staff-card form.form-grid{grid-template-columns:minmax(0,1fr)}
  .metric{min-height:0;padding:15px 16px}.metric-icon{margin-bottom:8px}
  .metric-strip .metric-value,.revenue-metrics .metric-value,.metric>strong{font-size:21px}
  .metric-label{font-size:12px;margin-top:6px}.stat-band>div{padding:13px 16px}
  .stat-band strong{font-size:20px}
  .app-shell{display:block}.sidebar{position:static;height:auto;display:grid;
    grid-template-columns:minmax(0,1fr) auto;gap:0 10px;padding:11px 12px}
  .brand{padding:0 3px;font-size:15px}.brand-mark{width:32px;height:32px;flex-basis:32px}
  .mobile-menu-toggle{display:inline-flex;align-items:center;gap:7px;min-height:40px;
    padding:7px 11px;border:1px solid #344054;border-radius:9px;background:#1d2939;
    color:#fff;font-size:13px;font-weight:700;cursor:pointer}
  .mobile-menu-toggle:hover{background:#344054}.mobile-menu-toggle svg{width:17px;height:17px}
  .nav-list{display:none;grid-column:1/-1;grid-template-columns:1fr 1fr;
    gap:6px;overflow:visible;padding:12px 0 0}
  .sidebar.menu-open .nav-list{display:grid}
  .sidebar.menu-open .sidebar-foot{display:block;grid-column:1/-1;margin-top:12px;padding:12px 4px 4px}
  .nav-link{min-height:40px;padding:8px 10px;font-size:12px;white-space:nowrap}
  .nav-group>summary{min-height:40px;padding:8px 10px;font-size:12px}.nav-sublist{padding-left:12px}
  .nav-sublink{font-size:12px}.nav-list>.nav-link:first-child{grid-column:1/-1}
  .nav-link svg{width:17px;height:17px}.main{padding:17px 14px 34px}.topbar{margin-bottom:18px}
  .topbar-note{font-size:11px}.breadcrumb{font-size:12px}.page-head h1{font-size:30px}
  .portal-link{min-height:118px}.bulk-bar{align-items:stretch}.bulk-bar .actions{width:100%}
  .bulk-bar .btn{flex:1}.sidebar-foot{display:none}
}
.nav-group>summary>span{flex:1;min-width:0}
.nav-badge{flex:none;min-width:20px;height:20px;padding:0 6px;border-radius:999px;background:#f04438;
  color:#fff;font-size:11px;font-weight:800;font-style:normal;line-height:20px;text-align:center}
.mobile-menu-toggle .nav-badge{margin-left:2px}
.quick-grid{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);gap:24px;margin-bottom:18px;
  align-items:start}
.quick-tiles{display:grid;grid-template-columns:1fr 1fr;border-bottom:1px solid var(--line)}
.quick-tiles a{display:flex;align-items:baseline;gap:10px;padding:14px 18px;min-width:0}
.quick-tiles a+a{border-left:1px solid var(--line)}.quick-tiles a:hover{background:#f9fafb}
.quick-tiles strong{font-size:28px;line-height:1;letter-spacing:-.03em;color:#344054}
.quick-tiles .hot strong{color:var(--danger)}.quick-tiles span{font-size:13px;color:var(--muted)}
.quick-list{padding:2px 18px}.quick-item{display:flex;align-items:center;justify-content:space-between;
  gap:12px;padding:11px 0;border-bottom:1px solid var(--line)}.quick-item:last-child{border-bottom:0}
.quick-item>div{min-width:0}.quick-item strong{display:block;overflow-wrap:anywhere;line-height:1.35}
.quick-item small{color:var(--muted);font-size:12px}
.quick-empty{padding:26px 18px;color:var(--muted);text-align:center;font-size:13px}
.quick-foot{display:flex;flex-wrap:wrap;gap:6px 18px;padding:12px 18px;border-top:1px solid var(--line)}
.balance-row{align-items:center}.balance-row.is-off{opacity:.6}
.balance-side{display:grid;justify-items:end;gap:5px;flex:none;text-align:right}
.balance-amount{font-size:17px;line-height:1.1;font-weight:760;letter-spacing:-.02em;white-space:nowrap}
.balance-amount.is-low{color:var(--danger)}.balance-amount.is-muted{color:var(--muted)}
.info-cell{max-width:280px;overflow-wrap:anywhere}
@media(max-width:1000px){.quick-grid{grid-template-columns:minmax(0,1fr)}}
@media(max-width:480px){.quick-tiles a{padding:12px 14px;flex-direction:column;gap:5px}
  .quick-tiles strong{font-size:24px}.quick-list,.quick-foot{padding-inline:14px}}
@media(min-width:641px){.payment-form-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.field{min-width:0}.cb{position:relative;min-width:0}.cb-btn{width:100%;display:flex;align-items:center;justify-content:space-between;gap:10px;text-align:left;
  border:1px solid #d0d5dd;border-radius:10px;background:white;color:var(--ink);padding:10px 12px;min-height:43px;
  font:inherit;cursor:pointer}.cb-btn:hover{border-color:#98a2b3}
.cb-btn:focus,.cb.open .cb-btn{border-color:var(--accent);box-shadow:0 0 0 3px #e6efff;outline:0}
.cb-btn span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.cb-btn svg{flex:none;width:16px;height:16px;color:var(--muted)}
.cb-panel{position:absolute;z-index:30;left:0;right:0;top:calc(100% + 6px);background:white;border:1px solid var(--line);
  border-radius:12px;box-shadow:0 12px 32px rgba(16,24,40,.16);padding:8px}.cb-panel[hidden]{display:none}
.cb-list{max-height:320px;overflow-y:auto;margin-top:8px;display:grid;gap:2px;overscroll-behavior:contain}
.cb-opt{padding:9px 10px;border-radius:8px;cursor:pointer;font-size:14px;line-height:1.35;overflow-wrap:anywhere}
.cb-opt.hl{background:#eff4ff}.cb-opt.sel{color:var(--accent-dark);font-weight:700}
.cb-native{position:absolute;opacity:0;pointer-events:none;width:1px;height:1px}.cb-btn:disabled{opacity:.55;cursor:not-allowed}
.cb.up .cb-panel{top:auto;bottom:calc(100% + 6px)}.cb-panel:focus{outline:0}.cb-panel input[hidden]{display:none}
.cb-empty{padding:14px 10px;color:var(--muted);font-size:13px;text-align:center}
select[size]{padding:6px;border-radius:12px;background:#fcfcfd}
select[size] optgroup{font-size:12px;font-weight:700;color:var(--muted);letter-spacing:.02em;padding:10px 8px 4px;font-style:normal}
select[size] option{padding:9px 12px;margin:1px 0;border-radius:8px;font-size:14px;color:var(--ink);font-weight:400}
select[size] option:hover{background:#f2f4f7}
select[size] option:checked{background:#dbe7ff linear-gradient(0deg,#dbe7ff,#dbe7ff);color:var(--accent-dark);font-weight:700}
#relink-dialog{overflow:visible}.relink-preview{display:grid;gap:8px;margin:14px 0;padding:12px 14px;border:1px solid var(--line);
  border-radius:12px;background:#f9fafb;font-size:13px}.relink-preview[hidden]{display:none}
.relink-preview div{display:grid;gap:2px}.relink-preview span{color:var(--muted);font-size:12px}.relink-preview b{overflow-wrap:anywhere}
.relink-warn{margin:0;padding:8px 10px;border-radius:8px;background:var(--danger-bg);color:var(--danger);font-weight:700}.relink-warn[hidden]{display:none}
.page-head>div{min-width:0;max-width:100%}
#quick-dialog{overflow:hidden}.qk-form{display:flex;flex-direction:column;max-height:calc(100dvh - 32px)}
.qk-body{overflow-y:auto;overscroll-behavior:contain;display:grid;gap:14px}.qk-body .form-grid{gap:14px}
#quick-dialog .cb-list{max-height:220px}
.qk-chips{display:flex;gap:6px;flex-wrap:wrap}.qk-chips button{border:1px solid var(--line);background:#f2f4f7;border-radius:999px;
  padding:3px 10px;font-size:12px;font-weight:700;color:#475467;cursor:pointer}.qk-chips button:hover{background:#e6efff;color:var(--accent-dark)}
.qk-price{display:flex;align-items:center;justify-content:center;gap:12px;flex-wrap:wrap;padding:12px;border-radius:12px;
  background:#eff4ff;color:#344054;font-size:13px}.qk-price b{display:block;font-size:17px;color:var(--ink)}
.qk-price span:last-child b{color:var(--accent-dark)}.qk-arrow{color:var(--muted);font-size:18px}
.qk-more{border:1px solid var(--line);border-radius:12px;padding:0 14px}.qk-more>summary{cursor:pointer;padding:12px 0;font-weight:700;font-size:13px;color:#344054}
.qk-more>summary em{font-weight:400;color:var(--muted);font-style:normal}.qk-more[open]{padding-bottom:14px;display:grid;gap:12px}
.qk-options{display:grid;gap:8px;font-size:13px}.qk-options label{display:flex;gap:8px;align-items:center;cursor:pointer}
.qk-foot{display:flex;justify-content:flex-end;gap:10px;padding:14px 22px;border-top:1px solid var(--line);background:white}
.qk-chips{align-items:center}.qk-chips>span{font-size:12px;color:var(--muted)}
"""


MOBILE_MENU_BUTTON = (
    "<button class='mobile-menu-toggle' type='button' aria-controls='site-nav' "
    "aria-expanded='false' onclick=\"const sidebar=this.closest('.sidebar');"
    "const open=sidebar.classList.toggle('menu-open');"
    "this.setAttribute('aria-expanded',String(open));"
    "this.querySelector('span').textContent=open?'Đóng':'Menu'\">"
    f"{icon('layers', 17)}<span>Menu</span></button>"
)


# Copies each column header into its cells so phone CSS can show tables as labelled cards.
TABLE_LABELS_SCRIPT = (
    "<script>document.querySelectorAll('.table-wrap table').forEach(function(t){"
    "var h=[].map.call(t.querySelectorAll('thead th'),function(c){return c.textContent.trim()});"
    "t.querySelectorAll('tbody tr').forEach(function(r){var i=0;[].forEach.call(r.cells,function(c){"
    "if(c.colSpan===1&&h[i])c.setAttribute('data-label',h[i]);i+=c.colSpan})})})</script>"
)

# Every <select> becomes a searchable dropdown (opt out: data-native; multiple/size lists stay native). The real select stays
# in the DOM, so forms, onchange and programmatic .value/.disabled/option changes keep working. Search box hides for <=6 options.
SEARCHABLE_SELECT_SCRIPT = """<script>(function(){
var fold=function(t){return String(t).normalize('NFD').replace(/[\\u0300-\\u036f]/g,'').replace(/đ/g,'d').replace(/Đ/g,'D').replace(/\\s+/g,'').toLowerCase()};
document.querySelectorAll('select:not([multiple]):not([size]):not([data-native])').forEach(function(sel){
var cb=document.createElement('div');cb.className='cb';
var btn=document.createElement('button');btn.type='button';btn.className='cb-btn';
btn.setAttribute('aria-haspopup','listbox');btn.setAttribute('aria-expanded','false');
var lab=document.createElement('span');btn.appendChild(lab);
btn.insertAdjacentHTML('beforeend',"<svg viewBox='0 0 20 20' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M5 8l5 5 5-5'/></svg>");
var panel=document.createElement('div');panel.className='cb-panel';panel.hidden=true;
panel.tabIndex=-1;var q=document.createElement('input');q.type='search';q.placeholder='Tìm kiếm...';q.autocomplete='off';q.setAttribute('aria-label','Tìm kiếm');q.setAttribute('form','cb-none');
var list=document.createElement('div');list.className='cb-list';list.setAttribute('role','listbox');
panel.appendChild(q);panel.appendChild(list);cb.appendChild(btn);cb.appendChild(panel);
sel.classList.add('cb-native');sel.tabIndex=-1;sel.parentNode.insertBefore(cb,sel.nextSibling);
var lbl=sel.id&&document.querySelector("label[for='"+sel.id+"']");if(lbl)lbl.addEventListener('click',function(e){e.preventDefault();btn.focus()});
var rows=[],hl=0;
function text(){var o=sel.options[sel.selectedIndex];return o?o.text:''}
function sync(){lab.textContent=text()||'Chọn...';btn.disabled=sel.disabled;if(sel.disabled)close()}
function render(){var k=fold(q.value.trim());list.innerHTML='';rows=[];
[].forEach.call(sel.options,function(o,i){if(o.disabled||o.hidden||(k&&fold(o.text).indexOf(k)<0))return;
var d=document.createElement('div');d.className='cb-opt'+(i===sel.selectedIndex?' sel':'');d.setAttribute('role','option');
d.textContent=o.text;d.addEventListener('mousedown',function(e){e.preventDefault();pick(i)});rows.push({el:d,i:i});list.appendChild(d)});
if(!rows.length){list.innerHTML="<div class='cb-empty'>Không tìm thấy</div>"}
hl=Math.max(0,rows.findIndex(function(r){return r.i===sel.selectedIndex}));mark(true)}
function mark(c){rows.forEach(function(r,n){r.el.classList.toggle('hl',n===hl)});
if(rows[hl]&&c){list.scrollTop=Math.max(0,rows[hl].el.offsetTop-list.offsetTop-list.clientHeight/2)}
else if(rows[hl]){var e=rows[hl].el;if(e.offsetTop-list.offsetTop<list.scrollTop)list.scrollTop=e.offsetTop-list.offsetTop;
else if(e.offsetTop-list.offsetTop+e.offsetHeight>list.scrollTop+list.clientHeight)list.scrollTop=e.offsetTop-list.offsetTop+e.offsetHeight-list.clientHeight}}
function open(){if(sel.disabled)return;q.value='';render();q.hidden=sel.options.length<=6;
var r=cb.getBoundingClientRect();cb.classList.toggle('up',innerHeight-r.bottom<300&&r.top>innerHeight-r.bottom);
panel.hidden=false;cb.classList.add('open');btn.setAttribute('aria-expanded','true');(q.hidden?panel:q).focus();mark(true)}
function close(f){panel.hidden=true;cb.classList.remove('open');btn.setAttribute('aria-expanded','false');if(f)btn.focus()}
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
document.addEventListener('mousedown',function(e){if(!cb.contains(e.target))close()});
sel.addEventListener('change',sync);
['value','selectedIndex'].forEach(function(p){var d=Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,p);
Object.defineProperty(sel,p,{configurable:true,get:function(){return d.get.call(sel)},set:function(v){d.set.call(sel,v);sync()}})});
new MutationObserver(sync).observe(sel,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:['disabled','selected']});
sync()})})()</script>"""


# Opt-in: <input data-money> shows 1.000.000 while typing; the dots are stripped again when the form submits.
MONEY_INPUT_SCRIPT = """<script>(function(){
document.querySelectorAll('input[data-money]').forEach(function(i){
var f=function(){var d=i.value.replace(/\\D/g,'');i.value=d?Number(d).toLocaleString('vi-VN'):''};
i.addEventListener('input',f);f();
if(i.form)i.form.addEventListener('submit',function(){i.value=i.value.replace(/\\D/g,'')})})})()</script>"""


ORDER_BADGE_TONES = {
    "PAID": "success",
    "FULFILLED": "success",
    "PENDING_PAYMENT": "warning",
    "PAID_OUT_OF_STOCK": "warning",
}


def order_badge(status: str, label: str) -> str:
    tone = ORDER_BADGE_TONES.get(str(status), "neutral")
    return f"<span class='badge badge-{tone}'>{html.escape(label)}</span>"


def nav_badge(count: int) -> str:
    if count <= 0:
        return ""
    return f"<b class='nav-badge' aria-label='{count} mục cần xem'>{count if count < 100 else '99+'}</b>"


def render_admin_page(title: str, body: str, active: str) -> str:
    nav_groups = [
        (
            "Bán hàng",
            "receipt",
            [
                ("orders", "/admin/orders", "Đơn hàng"),
                ("manual-orders", "/admin/manual-orders", "Đơn giao tay"),
                ("warranty", "/admin/warranty", "Đổi trả & bảo hành"),
                ("customers", "/admin/customers", "Khách Telegram"),
                ("partners", "/admin/partners", "Đối tác / CTV"),
            ],
        ),
        (
            "Hàng hóa",
            "box",
            [
                ("products", "/admin/products", "Sản phẩm"),
                ("catalog", "/admin/catalog", "Danh mục"),
                ("inventory", "/admin/inventory", "Kho hàng"),
                ("inventory-items", "/admin/inventory/items", "Dữ liệu kho"),
                ("inventory-sold", "/admin/inventory/sold", "Tài khoản đã bán"),
                ("suppliers", "/admin/suppliers", "Nguồn hàng API"),
            ],
        ),
        (
            "Thông báo",
            "bell",
            [
                ("customer-notifications", "/admin/customer-notifications", "Gửi tới khách"),
                ("notifications", "/admin/notifications", "Thông báo nội bộ"),
                ("notification-settings", "/admin/settings/notifications", "Cài đặt thông báo"),
            ],
        ),
        (
            "Tài chính",
            "wallet",
            [
                ("transactions", "/admin/transactions", "Giao dịch"),
                ("ledger", "/admin/wallet-ledger", "Biến động số dư"),
                ("payments", "/admin/settings/payments", "Cấu hình thanh toán"),
            ],
        ),
        (
            "Quản trị",
            "gear",
            [
                ("bots", "/admin/bots", "Bot của tôi"),
                ("staff", "/admin/staff", "Nhân viên"),
                ("maintenance", "/admin/maintenance", "Dọn dữ liệu"),
                ("api", "/docs", "Tài liệu API"),
            ],
        ),
    ]
    active_aliases = {
        "sales": "orders",
        "notification-center": "notifications",
        "finance": "transactions",
        "system": "maintenance",
    }
    effective_active = active_aliases.get(active, active)
    badges = ADMIN_BADGES.get()  # None when counting failed: pages just show no badge
    counts = (
        {"manual-orders": badges.manual_orders, "notifications": badges.notifications}
        if badges
        else {}
    )
    nav = f"<a class='nav-link{' active' if active == 'dashboard' else ''}' href='/admin-cu'>"
    nav += f"{icon('home')}<span>Tổng quan</span></a>"
    for label, icon_name, items in nav_groups:
        group_active = any(key == effective_active for key, _href, _item_label in items)
        sublinks = "".join(
            f"<a class='nav-sublink{' active' if key == effective_active else ''}' href='{href}'>"
            f"<span>{html.escape(item_label)}</span>{nav_badge(counts.get(key, 0))}</a>"
            for key, href, item_label in items
        )
        group_count = sum(counts.get(key, 0) for key, _href, _item_label in items)
        nav += (
            f"<details class='nav-group{' active' if group_active else ''}' {'open' if group_active else ''}>"
            f"<summary>{icon(icon_name)}<span>{html.escape(label)}</span>{nav_badge(group_count)}</summary>"
            f"<div class='nav-sublist'>{sublinks}</div></details>"
        )
    menu_button = MOBILE_MENU_BUTTON.replace("</button>", f"{nav_badge(sum(counts.values()))}</button>")
    return f"""<!doctype html><html lang="vi"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{html.escape(title)} · Telegram Store</title><style>{STYLES}</style>{FAVICON}</head>
    <body><div class="app-shell"><aside class="sidebar">
      <a class="brand" href="/admin-cu"><span class="brand-mark">{BRAND_IMG}</span>
        <span>Telegram Store</span></a>
      {menu_button}<nav class="nav-list" id="site-nav">{nav}</nav>
      <div class="sidebar-foot"><div class="owner"><span class="owner-avatar">O</span>
        <span>Chủ cửa hàng<small>Toàn quyền quản trị</small></span></div>
        <form method="post" action="/admin/logout" style="margin-top:14px">
          <button class="table-action text-button" type="submit">Đăng xuất</button>
        </form></div>
    </aside><main class="main"><header class="topbar">
      <div class="breadcrumb">Quản trị / <strong>{html.escape(title)}</strong></div>
      <div class="topbar-note"><span class="live-dot"></span>Trang quản trị đang mở</div>
    </header>{body}</main></div>{TABLE_LABELS_SCRIPT}{SEARCHABLE_SELECT_SCRIPT}{MONEY_INPUT_SCRIPT}</body></html>"""


def render_partner_page(
    title: str,
    body: str,
    active: str,
    partner_name: str,
) -> str:
    items = [
        ("dashboard", "/partner", "home", "Tổng quan"),
        ("bots", "/partner/bots", "layers", "Bot của tôi"),
        ("catalog", "/partner/catalog", "box", "Sản phẩm"),
        ("inventory", "/partner/inventory", "layers", "Kho hàng"),
        ("orders", "/partner/orders", "receipt", "Đơn hàng"),
        ("customers", "/partner/customers", "users", "Khách hàng"),
        ("account", "/partner/account", "gear", "Tài khoản"),
    ]
    nav = "".join(
        f"<a class='nav-link{' active' if key == active else ''}' href='{href}' "
        f"title='{label}' aria-label='{label}'>{icon(icon_name)}<span>{label}</span></a>"
        for key, href, icon_name, label in items
    )
    return f"""<!doctype html><html lang="vi"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{html.escape(title)} · Cổng CTV</title><style>{STYLES}</style>{FAVICON}</head>
    <body><div class="app-shell"><aside class="sidebar">
      <a class="brand" href="/partner"><span class="brand-mark">{BRAND_IMG}</span>
        <span>Cổng cộng tác viên</span></a>{MOBILE_MENU_BUTTON}
      <nav class="nav-list" id="site-nav">{nav}</nav>
      <div class="sidebar-foot"><div class="owner"><span class="owner-avatar">C</span>
        <span>{html.escape(partner_name)}<small>Dữ liệu riêng của CTV</small></span></div>
        <form method="post" action="/admin/logout" style="margin-top:14px">
        <button class="table-action text-button" type="submit">Đăng xuất</button></form></div>
    </aside><main class="main"><header class="topbar">
      <div class="breadcrumb">Cộng tác viên / <strong>{html.escape(title)}</strong></div>
      <div class="topbar-note"><span class="live-dot"></span>Tài khoản đang hoạt động</div>
    </header>{body}</main></div>{TABLE_LABELS_SCRIPT}{SEARCHABLE_SELECT_SCRIPT}{MONEY_INPUT_SCRIPT}</body></html>"""


def render_staff_page(title: str, body: str, username: str, active: str = "orders") -> str:
    nav = (
        f"<a class='nav-link{' active' if active == 'orders' else ''}' href='/staff'>"
        f"{icon('receipt')}<span>Đơn hàng</span></a>"
        f"<a class='nav-link{' active' if active == 'warranty' else ''}' href='/staff/warranty'>"
        f"{icon('layers')}<span>Bảo hành</span></a>"
        f"<a class='nav-link{' active' if active == 'sold' else ''}' href='/staff/sold'>"
        f"{icon('box')}<span>Tài khoản đã bán</span></a>"
        f"<a class='nav-link{' active' if active == 'account' else ''}' href='/staff/account'>"
        f"{icon('gear')}<span>Tài khoản</span></a>"
    )
    return f"""<!doctype html><html lang="vi"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{html.escape(title)} · Nhân viên</title><style>{STYLES}</style>{FAVICON}</head>
    <body><div class="app-shell"><aside class="sidebar">
      <a class="brand" href="/staff"><span class="brand-mark">{BRAND_IMG}</span>
        <span>Khu nhân viên</span></a>{MOBILE_MENU_BUTTON}
      <nav class="nav-list" id="site-nav">{nav}</nav>
      <div class="sidebar-foot"><div class="owner"><span class="owner-avatar">N</span>
        <span>{html.escape(username)}<small>Chỉ đơn được giao</small></span></div>
        <form method="post" action="/admin/logout" style="margin-top:14px">
        <button class="table-action text-button" type="submit">Đăng xuất</button></form></div>
    </aside><main class="main"><header class="topbar">
      <div class="breadcrumb">Nhân viên / <strong>{html.escape(title)}</strong></div>
      <div class="topbar-note"><span class="live-dot"></span>Phiên làm việc</div>
    </header>{body}</main></div>{TABLE_LABELS_SCRIPT}{SEARCHABLE_SELECT_SCRIPT}{MONEY_INPUT_SCRIPT}</body></html>"""


def render_login_page(error: bool) -> str:
    error_html = (
        "<div class='error'>Sai tài khoản hoặc mật khẩu. Vui lòng kiểm tra và thử lại.</div>"
        if error
        else ""
    )
    return f"""<!doctype html><html lang="vi"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Đăng nhập · Telegram Store</title><style>{STYLES}</style>{FAVICON}</head><body>
    <main class="login-page"><section class="login-shell">
      <div class="login-story"><div><span class="brand-mark">{BRAND_IMG}</span>
        <h1>Điều hành cửa hàng trong một màn hình.</h1>
        <p>Quản lý sản phẩm, tồn kho và đơn Telegram với dữ liệu được bảo vệ.</p></div>
        <div class="login-status"><span class="live-dot"></span>Quản trị cửa hàng Telegram</div>
      </div><div class="login-form"><h2>Chào mừng trở lại</h2>
        <p>Đăng nhập để tiếp tục quản trị cửa hàng.</p>{error_html}
        <form method="post" action="/admin/login">
          <div class="field"><label for="username">Tài khoản</label>
            <input id="username" name="username" autocomplete="username" required></div>
          <div class="field"><label for="password">Mật khẩu</label>
            <input id="password" type="password" name="password" autocomplete="current-password" required></div>
          <button class="btn btn-primary" type="submit">Đăng nhập {icon("arrow", 18)}</button>
        </form></div></section></main></body></html>"""
