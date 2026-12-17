"""
Portal pages for running the business, behind the same login as the dashboard:

    GET  /imports     upload exports (preview, then confirm), API syncs,
                      last import per channel, payment fees, unmapped products
    GET  /invoices    build, preview and issue ODEL tax invoices; ledger + PDFs
    GET  /invoices/pdf?fkb=FKB00006   re-render an issued invoice as PDF

JSON actions live under /portal/api/ (see api()). Each needs the session
cookie and, for POSTs, the header X-FK-Portal: 1, which a cross-site form
cannot send, so another website cannot trigger them.
"""

from __future__ import annotations

import html
import json
import os
import sys
import tempfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "adapters"))
import imports  # noqa: E402
import invoicing  # noqa: E402
import pos  # noqa: E402
import portal  # noqa: E402
import salesdb  # noqa: E402

ORDER = ["odel", "ubereats", "daraz", "woocommerce", "retail"]
_E = html.escape


def _colombo(ts: str | None) -> str:
    t = pos._parse_utc(ts)
    if not t:
        return "never"
    return t.astimezone(pos._tz(pos.DEFAULT_TZ)).strftime("%Y-%m-%d %H:%M")


_CSS = """
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media(max-width:860px){.grid2{grid-template-columns:1fr}}
.drop{border:2px dashed var(--line);border-radius:14px;padding:26px 16px;text-align:center;
  cursor:pointer;color:var(--muted);background:var(--bg)}
.drop.hot{border-color:var(--accent);color:var(--ink)}
.msg{margin-top:12px;font-size:14px}
.msg.bad{color:#b3261e}
.msg.good{color:var(--accent-2)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}
.row label{margin:0;font-weight:600;font-size:13px;display:flex;flex-direction:column;gap:4px}
.row input,.row select,td input{width:auto;padding:7px 9px;font:inherit;font-size:14px;
  border:1px solid var(--line);border-radius:9px;background:var(--bg);color:var(--ink)}
td input{width:90px}
.stat{display:inline-block;margin:0 18px 8px 0}
.stat b{display:block;font-family:"Bricolage Grotesque",system-ui,sans-serif;font-size:22px}
.stat span{font-size:12px;color:var(--muted)}
.btn:disabled{opacity:.55;cursor:default}
.tot{max-width:380px;margin-left:auto;margin-top:12px}
.tot div{display:flex;justify-content:space-between;padding:4px 0;font-variant-numeric:tabular-nums}
.tot .big{font-weight:700;font-size:17px;border-top:1px solid var(--line);padding-top:8px}
.note{background:var(--surface-2);border-radius:12px;padding:12px 14px;font-size:13.5px;
  color:var(--muted);margin-top:18px}
code{font-size:12.5px}
"""

_JS_COMMON = r"""
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const LKR=n=>(Math.round(((+n||0)+Number.EPSILON)*100)/100).toLocaleString('en-GB',{minimumFractionDigits:2,maximumFractionDigits:2});
async function api(path,opts){
 opts=opts||{}; opts.headers=Object.assign({'X-FK-Portal':'1'},opts.headers||{});
 if(opts.json!==undefined){opts.method=opts.method||'POST';opts.body=JSON.stringify(opts.json);
   opts.headers['Content-Type']='application/json';delete opts.json;}
 const r=await fetch(path,opts); let d={};
 try{d=await r.json();}catch(e){d={ok:false,error:'Unexpected response ('+r.status+')'};}
 if(r.status===401){location.href='/login?next='+encodeURIComponent(location.pathname);}
 if(!r.ok||d.ok===false) throw new Error(d.error||('HTTP '+r.status));
 return d;
}
function say(el,text,cls){el.className='msg '+(cls||'');el.innerHTML=text;}
function flash(t){try{sessionStorage.setItem('fk-flash',t);}catch(e){}}
(function(){try{const t=sessionStorage.getItem('fk-flash');if(t){sessionStorage.removeItem('fk-flash');
 const el=document.getElementById('flash');if(el){el.innerHTML=t;el.className='msg good';}}}catch(e){}})();
"""


def _page(title, active, eyebrow, body, script):
    return portal._page(title, f"<div class='wrap'>{portal.topnav(active, eyebrow)}"
                        f"<style>{_CSS}</style>{body}</div>"
                        f"<script>{_JS_COMMON}{script}</script>")


# ---------------------------------------------------------------------------
# /imports
# ---------------------------------------------------------------------------
def imports_page() -> str:
    cov = salesdb.channel_coverage()
    last = salesdb.last_imports()
    seeded = salesdb.is_seeded()
    rows = []
    for ch in ORDER + sorted(set(cov) - set(ORDER)):
        c, li = cov.get(ch), last.get(ch)
        if ch == "retail":
            when = "live from the tills"
        elif li:
            res = (f"{li['added']} added, {li['replaced']} replaced, {li['skipped']} already there"
                   if li["rows_in"] else "nothing imported")
            when = (f"{_colombo(li['at'])}<br><span class='hint'>{_E(li['source'] or '')}"
                    f" ({res})</span>")
        else:
            when = "never"
        rows.append(
            f"<tr><td><b>{_E(imports.CHANNEL_LABELS.get(ch, ch))}</b></td>"
            f"<td class='r'>{c['rows'] if c else 0:,}</td>"
            f"<td class='r'>{(c['net'] if c else 0):,.2f}</td>"
            f"<td>{(c['first'] + ' to ' + c['last']) if c else '-'}</td><td>{when}</td></tr>")

    fees = salesdb.get_payment_fees()
    gross = _woo_gross_by_method()
    import woocommerce
    buckets = list(woocommerce.PAYMENT_BUCKETS) + (["Other"] if gross.get("Other") else [])
    fee_rows = "".join(
        f"<tr><td>{_E(b)}</td><td class='r'>{gross.get(b, 0):,.2f}</td>"
        f"<td class='r'><input type='number' min='0' max='100' step='0.01' data-m='{_E(b)}' "
        f"value='{float(fees.get(b, 0) or 0):g}'> %</td></tr>" for b in buckets)

    unm = salesdb.list_unmapped()
    unm_rows = "".join(
        f"<tr><td>{_E(imports.CHANNEL_LABELS.get(u['channel'], u['channel']))}</td>"
        f"<td>{_E(u['channel_key'])}</td><td><input placeholder='FK-...' "
        f"data-ch='{_E(u['channel'])}' data-key='{_E(u['channel_key'])}' style='width:170px'>"
        f"</td><td><button class='btn mapbtn'>Map</button></td></tr>" for u in unm)

    woo_ok = bool(woocommerce.env_config())
    dz = imports.daraz_status()
    if not dz["configured"]:
        dz_html = ("<p class='hint'>Not configured. Add <code>DARAZ_APP_KEY</code> and "
                   "<code>DARAZ_APP_SECRET</code> in Vercel, then redeploy.</p>")
    elif not dz["authorised"]:
        dz_html = (f"<p class='hint'>Configured but not authorised. <a href='{_E(dz['auth_url'])}'>"
                   f"Open the Daraz authorisation page</a> and approve with the seller login; "
                   f"Daraz then sends you back here automatically. The app's callback URL "
                   f"must be <code>{_E(dz['redirect_uri'])}</code>. If it lands somewhere "
                   f"else, paste the code (or the whole address) below.</p>"
                   f"<div class='row'><input id='dzcode' placeholder='code' style='width:260px'>"
                   f"<button class='btn' id='dzsave'>Save code</button></div>")
    else:
        dz_html = ("<p class='hint'>Authorised. The button pulls the last 30 days; this also "
                   "runs automatically every day at 06:00 (Colombo), which keeps the Daraz "
                   "authorisation from expiring.</p>")

    seed_note = "" if seeded else (
        "<div class='note' style='color:#b3261e'>The database has not been seeded with the "
        "sales history, so imports are disabled. On the laptop run "
        "<code>py pipeline/migrate_to_db.py</code> once.</div>")

    body = f"""
<h1>Imports</h1>
<p class='lead'>Add sales from channel exports and APIs. Files are read in memory and never stored.</p>
<div id='flash'></div>{seed_note}
<div class='card'>
  <h2>Upload an export</h2>
  <p class='hint'>Odel sell-through (.xlsx), Uber Eats order report (.csv), Daraz order items
  (.xlsx or .csv) or a WooCommerce orders file (.json). Up to 4 MB. The channel is detected
  from the columns. You will see what changes before anything is saved.</p>
  <div class='drop' id='drop'>Drop a file here, or click to choose<input type='file' id='file'
   accept='.xlsx,.xlsm,.csv,.json' hidden></div>
  <div id='upmsg' class='msg'></div><div id='preview'></div>
</div>
<div class='card'>
  <h2>Channels</h2>
  <p class='hint'>What the database holds, and the last import or sync for each channel.</p>
  <div class='scroll'><table><tr><th>Channel</th><th class='r'>Rows</th><th class='r'>Net (LKR)</th>
  <th>Sales dates</th><th>Last import (Colombo)</th></tr>{''.join(rows)}</table></div>
</div>
<div class='grid2'>
<div class='card'>
  <h2>Website (WooCommerce)</h2>
  <p class='hint'><b>Live orders:</b> {'the website sends each order here automatically '
   '(webhook). Every placed order counts (processing, on hold or completed); cancelled, '
   'refunded, failed or pending-payment orders are left out or removed.' if os.environ.get('WOO_WEBHOOK_SECRET')
   else 'webhook not set up yet (WOO_WEBHOOK_SECRET).'}</p>
  <p class='hint'><b>Sync button:</b> {'pulls orders from the last 60 days.' if woo_ok else
   'not configured (WOO_BASE_URL, WOO_CONSUMER_KEY, WOO_CONSUMER_SECRET).'}
   {'It connects to the website&#39;s server directly, so Cloudflare does not block it, '
    'and also runs automatically every day at 06:00 (Colombo) for the last 14 days.'
    if os.environ.get('WOO_ORIGIN_IP') else
    'It is blocked while the website&#39;s Cloudflare challenge is on; the webhook is not.'}</p>
  <button class='btn primary' id='syncwoo' {'disabled' if not woo_ok else ''}>Sync website orders</button>
  <div id='woomsg' class='msg'></div>
</div>
<div class='card'>
  <h2>Daraz API</h2>{dz_html}
  <button class='btn primary' id='syncdz' {'disabled' if not dz['authorised'] else ''}>Sync Daraz orders</button>
  <div id='dzmsg' class='msg'></div>
</div>
</div>
<div class='grid2'>
<div class='card'>
  <h2>Website payment fees</h2>
  <p class='hint'>Gross website sales by payment method and the % each provider keeps.
  Saving recalculates net for every website order.</p>
  <div class='scroll'><table id='fees'><tr><th>Method</th><th class='r'>Gross (LKR)</th>
  <th class='r'>Fee</th></tr>{fee_rows}</table></div>
  <div class='row'><button class='btn primary' id='savefees'>Save fees</button></div>
  <div id='feemsg' class='msg'></div>
</div>
<div class='card'>
  <h2>Products without a master SKU</h2>
  <p class='hint'>Channel product names or codes that did not match a ForestKind SKU. Mapping
  one also relabels the rows already imported.</p>
  <div class='scroll'><table><tr><th>Channel</th><th>Product</th><th>Master SKU</th><th></th></tr>
  {unm_rows or "<tr><td colspan='4'>None.</td></tr>"}</table></div>
  <div id='mapmsg' class='msg'></div>
</div>
</div>"""

    script = r"""
const drop=document.getElementById('drop'),fileIn=document.getElementById('file'),
 upmsg=document.getElementById('upmsg'),prev=document.getElementById('preview');
const MAX=4*1024*1024; let current=null;
drop.addEventListener('click',()=>fileIn.click());
['dragover','dragenter'].forEach(e=>drop.addEventListener(e,ev=>{ev.preventDefault();drop.classList.add('hot');}));
['dragleave','drop'].forEach(e=>drop.addEventListener(e,ev=>{ev.preventDefault();drop.classList.remove('hot');}));
drop.addEventListener('drop',ev=>{if(ev.dataTransfer.files[0])pick(ev.dataTransfer.files[0]);});
fileIn.addEventListener('change',()=>{if(fileIn.files[0])pick(fileIn.files[0]);});
async function send(kind,f){
 return api('/portal/api/imports/'+kind+'?name='+encodeURIComponent(f.name),
  {method:'POST',body:await f.arrayBuffer(),headers:{'Content-Type':'application/octet-stream'}});
}
async function pick(f){
 current=null; prev.innerHTML='';
 if(f.size>MAX){say(upmsg,esc(f.name)+' is '+(f.size/1048576).toFixed(1)+' MB; the limit is 4 MB. Export a shorter date range.','bad');return;}
 say(upmsg,'Reading '+esc(f.name)+'…');
 try{const d=await send('preview',f); current=f; showPreview(d);}
 catch(e){say(upmsg,esc(e.message),'bad');}
 fileIn.value='';
}
function showPreview(d){
 const add=d.added, rep=d.replaced;
 say(upmsg,'<b>'+esc(d.file)+'</b>: '+esc(d.channel_label)+' export, '+d.parsed+' sales line(s)'+
  (d.date_from?' from '+esc(d.date_from)+' to '+esc(d.date_to):'')+'.');
 let h='<div style="margin-top:10px">'+
  '<span class="stat"><b>'+add+'</b><span>new rows</span></span>'+
  '<span class="stat"><b>'+rep+'</b><span>rows replacing '+d.removed+' (richer version)</span></span>'+
  '<span class="stat"><b>'+d.skipped+'</b><span>already in the database</span></span>'+
  '<span class="stat"><b>'+LKR(d.net_delta)+'</b><span>change in net (LKR)</span></span></div>';
 if(d.excluded) h+='<p class="hint">'+d.excluded+' cancelled, refunded or pending-payment line(s) were left out.</p>';
 if(d.unmapped&&d.unmapped.length) h+='<p class="hint">No master SKU yet for: '+d.unmapped.map(esc).join(', ')+'</p>';
 if(d.changes&&d.changes.length){
  h+='<div class="scroll" style="max-height:380px;overflow-y:auto"><table><tr><th>Change</th><th>Date</th>'+
   '<th>Order</th><th>Product</th><th class="r">Qty</th><th class="r">Net (LKR)</th></tr>'+
   d.changes.map(c=>'<tr><td>'+(c.action==='replace'?'Replace ('+c.old_rows+' row'+(c.old_rows>1?'s':'')+')':'Add')+
    (c.rows>1?' '+c.rows+' rows':'')+'</td><td>'+esc(c.date)+'</td><td>'+esc(c.order_id||'-')+'</td><td>'+
    esc(c.product||c.sku)+(c.location?'<br><span class="hint">'+esc(c.location)+'</span>':'')+
    '</td><td class="r">'+(+c.qty)+'</td><td class="r">'+LKR(c.net)+'</td></tr>').join('')+'</table></div>';
  if(d.changes_total>d.changes.length) h+='<p class="hint">Showing '+d.changes.length+' of '+d.changes_total+' changes.</p>';
 }
 if(add+rep>0){
  h+='<div class="row"><button class="btn primary" id="commit">Import '+(add+rep)+' row'+((add+rep)>1?'s':'')+
   '</button><button class="btn" id="cancel">Cancel</button></div>';
 } else h+='<p class="msg good">Nothing new in this file: every line is already in the database.</p>';
 prev.innerHTML=h;
 const c=document.getElementById('commit');
 if(c){c.addEventListener('click',async()=>{
   c.disabled=true;c.textContent='Importing…';
   try{const r=await send('commit',current);
    flash('Imported '+esc(r.file)+': '+r.added+' new row(s), '+r.replaced+' replaced, net change LKR '+LKR(r.net_delta)+'.');
    location.reload();}
   catch(e){say(upmsg,esc(e.message),'bad');c.disabled=false;c.textContent='Import';}});
  document.getElementById('cancel').addEventListener('click',()=>{prev.innerHTML='';upmsg.innerHTML='';current=null;});}
}
function syncBtn(id,path,msgId){
 const b=document.getElementById(id); if(!b) return;
 b.addEventListener('click',async()=>{
  const m=document.getElementById(msgId),t=b.textContent; b.disabled=true;b.textContent='Syncing…';
  say(m,'Contacting the API; this can take up to a minute.');
  try{const d=await api(path,{json:{}});
   let t=esc(d.channel_label)+' sync: '+d.orders+' order(s) fetched, '+d.added+' new row(s), '+d.replaced+' replaced ('+d.seconds+' s).';
   if(d.not_paid&&d.not_paid.length) t+=' Not counted as sales: '+d.not_paid.map(o=>'#'+esc(o.id)+' ('+esc(o.status)+')').join(', ')+'.';
   flash(t);
   location.reload();}
  catch(e){say(m,esc(e.message),'bad');b.disabled=false;b.textContent=t;}});
}
syncBtn('syncwoo','/portal/api/sync/woocommerce','woomsg');
syncBtn('syncdz','/portal/api/sync/daraz','dzmsg');
const dzs=document.getElementById('dzsave');
if(dzs) dzs.addEventListener('click',async()=>{
 const m=document.getElementById('dzmsg');
 try{await api('/portal/api/daraz/code',{json:{code:document.getElementById('dzcode').value}});
  flash('Daraz authorised.');location.reload();}catch(e){say(m,esc(e.message),'bad');}});
document.getElementById('savefees').addEventListener('click',async()=>{
 const fees={},m=document.getElementById('feemsg');
 document.querySelectorAll('#fees input').forEach(i=>fees[i.dataset.m]=parseFloat(i.value||'0')||0);
 try{const d=await api('/portal/api/fees',{json:{fees}});
  say(m,'Saved. '+d.updated+' website row(s) recalculated.','good');}catch(e){say(m,esc(e.message),'bad');}});
document.querySelectorAll('.mapbtn').forEach(b=>b.addEventListener('click',async()=>{
 const i=b.closest('tr').querySelector('input'),m=document.getElementById('mapmsg');
 try{const d=await api('/portal/api/map',{json:{channel:i.dataset.ch,channel_key:i.dataset.key,master_sku:i.value}});
  flash('Mapped '+esc(i.dataset.key)+' to '+esc(d.master_sku)+'; '+d.relabelled+' stored row(s) relabelled.');location.reload();}
 catch(e){say(m,esc(e.message),'bad');}}));
"""
    return _page("Imports", "/imports", "Imports and syncs", body, script)


def _woo_gross_by_method() -> dict:
    import db
    import woocommerce
    con = db.connect()
    try:
        cur = con.cursor()
        cur.execute(f"SELECT payment_method, gross_amount FROM {db.T('sales_lines')} "
                    f"WHERE channel = {db.PH}", ["woocommerce"])
        out = {}
        for pm, g in cur.fetchall():
            b = woocommerce.normalize_payment(pm or "")
            out[b] = round(out.get(b, 0) + float(g or 0), 2)
        return out
    finally:
        con.close()


# ---------------------------------------------------------------------------
# /invoices
# ---------------------------------------------------------------------------
def _pdf_link(r: dict) -> str:
    if not r.get("has_payload"):
        return "-"
    return f"<a href='/invoices/pdf?fkb={_E(r['fkb'])}'>PDF</a>"


def invoices_page() -> str:
    cfg = invoicing.load_config()
    lo, hi = invoicing.odel_date_range()
    try:
        nums = invoicing.peek_numbers()
        counter_err = ""
    except invoicing.CounterMissing as e:
        nums, counter_err = None, str(e)
    outlets = invoicing.list_outlets()
    ledger = invoicing.ledger_rows()
    led_rows = "".join(
        f"<tr><td><b>{_E(r['fkb'])}</b><br><span class='hint'>{_E(r['isi'])}</span></td>"
        f"<td>{_E(r.get('tax_invoice_number') or '')}</td><td>{_E(r.get('invoice_date') or '')}</td>"
        f"<td>{_E((r.get('period_from') or '')[:7])}</td><td>{_E(r.get('outlet') or 'All')}</td>"
        f"<td class='r'>{float(r.get('total') or 0):,.2f}</td>"
        f"<td>{_pdf_link(r)}</td></tr>" for r in ledger)
    meta = {"outlets": outlets, "date_from": lo, "date_to": hi,
            "vat_rate": cfg["vat_rate"], "numbers": nums}
    if counter_err:
        top = f"<div class='note' style='color:#b3261e'>{_E(counter_err)}</div>"
    else:
        top = (f"<p class='lead'>Next invoice <b>{nums['fkb']} / {nums['isi']}</b>. "
               f"Numbers are taken from the shared database, so the laptop console and this page "
               f"can never issue the same number (once the console is on the database).</p>")
    body = f"""
<h1>Invoices</h1>{top}<div id='flash'></div>
<div class='card'>
  <h2>New ODEL tax invoice</h2>
  <p class='hint'>Quantities come from the Odel sell-through for the month; unit prices from the
  price list. Adjust quantities or add a discount before issuing.</p>
  <div class='row'>
    <label>Month<select id='mo'></select></label><label>Year<select id='yr'></select></label>
    <label>Outlet<select id='outlet'><option value=''>All outlets</option>
      {''.join(f"<option>{_E(o)}</option>" for o in outlets)}</select></label>
    <button class='btn primary' id='pv' {'disabled' if counter_err else ''}>Preview</button>
  </div>
  <div id='invmsg' class='msg'></div><div id='inv'></div>
</div>
<div class='card'>
  <h2>Issued invoices</h2>
  <div class='scroll'><table><tr><th>Number</th><th>Tax invoice no.</th><th>Date</th><th>Month</th>
  <th>Outlet</th><th class='r'>Total (LKR)</th><th></th></tr>
  {led_rows or "<tr><td colspan='7'>None yet.</td></tr>"}</table></div>
  <p class='hint'>A PDF link appears for invoices whose full details are stored in the database.</p>
</div>
<div class='card'>
  <h2>Next numbers</h2>
  <p class='hint'>Only change these to skip numbers. A number that has already been issued is refused.</p>
  <div class='row'><label>Next FKB<input type='number' id='cf' min='1' step='1' style='width:110px'
   value='{nums['fkb_n'] if nums else ''}'></label><label>Next ISI<input type='number' id='ci'
   min='1' step='1' style='width:110px' value='{nums['isi_n'] if nums else ''}'></label>
   <button class='btn' id='setn' {'disabled' if counter_err else ''}>Set numbers</button></div>
  <div id='nmsg' class='msg'></div>
</div>
"""
    script = "const META=" + json.dumps(meta).replace("</", "<\\/") + ";" + r"""
const MONTHS=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const mo=document.getElementById('mo'),yr=document.getElementById('yr');
mo.innerHTML=MONTHS.map((m,i)=>'<option value="'+String(i+1).padStart(2,'0')+'">'+m+'</option>').join('');
const yMax=+((META.date_to||'').slice(0,4)||new Date().getFullYear()),yMin=+((META.date_from||'').slice(0,4)||yMax);
let ys='';for(let y=yMax;y>=yMin;y--)ys+='<option>'+y+'</option>';yr.innerHTML=ys;
if(META.date_to){mo.value=META.date_to.slice(5,7);yr.value=META.date_to.slice(0,4);}
const ym=()=>yr.value+'-'+mo.value;
let lines=[],inv=null;
document.getElementById('pv').addEventListener('click',async()=>{
 const m=document.getElementById('invmsg');say(m,'Loading…');
 try{inv=await api('/portal/api/invoices/preview?month='+ym()+'&outlet='+encodeURIComponent(document.getElementById('outlet').value));
  lines=inv.lines.map(l=>Object.assign({},l));
  if(!lines.length){say(m,'No Odel sales in '+MONTHS[+mo.value-1]+' '+yr.value+'.');document.getElementById('inv').innerHTML='';return;}
  m.innerHTML='';render();}
 catch(e){say(m,esc(e.message),'bad');}
});
function render(){
 const today=new Date().toISOString().slice(0,10), label=MONTHS[+mo.value-1]+' '+yr.value;
 const unpriced=lines.filter(l=>!l.priced).length;
 document.getElementById('inv').innerHTML=
  (unpriced?'<p class="msg bad">'+unpriced+' line(s) are not in the price list; their unit price is estimated from the sell-through. Check before issuing.</p>':'')+
  '<div class="scroll"><table id="lt"><tr><th>Description</th><th class="r">Qty</th><th class="r">Unit price</th><th class="r">Total</th></tr>'+
  lines.map((l,i)=>'<tr><td>'+esc(l.description||l.sku)+'</td><td class="r"><input type="number" min="0" step="1" value="'+l.qty+'" data-i="'+i+'"></td>'+
   '<td class="r">'+LKR(l.unit_price)+'</td><td class="r lt">'+LKR(l.qty*l.unit_price)+'</td></tr>').join('')+'</table></div>'+
  '<div class="row"><label>Invoice date<input type="date" id="idate" value="'+today+'"></label>'+
  '<label>Delivery / supply<input id="deliv" value="'+label+'" style="width:150px"></label>'+
  '<label>Discount (LKR)<input type="number" id="disc" min="0" step="0.01" value="0" style="width:120px"></label></div>'+
  '<div class="tot" id="tot"></div>'+
  '<div class="row"><button class="btn primary" id="issue">Issue '+esc(META.numbers.fkb)+' / '+esc(META.numbers.isi)+'</button></div><div id="imsg" class="msg"></div>';
 document.querySelectorAll('#lt input').forEach(inp=>inp.addEventListener('input',()=>{
  const l=lines[inp.dataset.i]; l.qty=parseFloat(inp.value||'0')||0;
  inp.closest('tr').querySelector('.lt').textContent=LKR(l.qty*l.unit_price); totals();}));
 document.getElementById('disc').addEventListener('input',totals);
 document.getElementById('issue').addEventListener('click',issue);
 totals();
}
function totals(){
 const r2=x=>Math.round((x+Number.EPSILON)*100)/100;
 const sub=r2(lines.reduce((s,l)=>s+(l.qty>0?r2(l.qty*l.unit_price):0),0));
 const disc=r2(parseFloat(document.getElementById('disc').value||'0')||0);
 const less=r2(sub-disc),vat=r2(less*META.vat_rate),tot=r2(less+vat);
 document.getElementById('tot').innerHTML='<div><span>Subtotal</span><span>'+LKR(sub)+'</span></div>'+
  '<div><span>Discount</span><span>'+LKR(disc)+'</span></div><div><span>Subtotal less discount</span><span>'+LKR(less)+'</span></div>'+
  '<div><span>VAT '+Math.round(META.vat_rate*100)+'%</span><span>'+LKR(vat)+'</span></div>'+
  '<div class="big"><span>Total (LKR)</span><span>'+LKR(tot)+'</span></div>';
}
async function issue(){
 const b=document.getElementById('issue'),m=document.getElementById('imsg');
 const payload={month:ym(),outlet:document.getElementById('outlet').value,
  invoice_date:document.getElementById('idate').value,delivery_date:document.getElementById('deliv').value,
  discount:parseFloat(document.getElementById('disc').value||'0')||0,lines:lines.filter(l=>l.qty>0)};
 if(!payload.lines.length){say(m,'Nothing to invoice: all quantities are 0.','bad');return;}
 if(!confirm('Issue invoice '+META.numbers.fkb+' / '+META.numbers.isi+'? The numbers are used permanently.'))return;
 b.disabled=true;b.textContent='Issuing…';
 try{const d=await api('/portal/api/invoices/issue',{json:payload});
  const a=document.createElement('a');a.href=d.pdf_url;a.download=d.fkb+'_'+d.isi+'.pdf';document.body.appendChild(a);a.click();a.remove();
  flash('Issued '+esc(d.fkb)+' / '+esc(d.isi)+' ('+esc(d.tax_invoice_number)+'), total LKR '+LKR(d.total)+'. The PDF has downloaded.');
  setTimeout(()=>location.reload(),1200);}
 catch(e){say(m,esc(e.message),'bad');b.disabled=false;b.textContent='Issue';}
}
const sn=document.getElementById('setn');
if(sn) sn.addEventListener('click',async()=>{
 const m=document.getElementById('nmsg');
 try{const d=await api('/portal/api/invoices/counter',{json:{fkb_next:document.getElementById('cf').value,isi_next:document.getElementById('ci').value}});
  flash('Next numbers set to '+esc(d.numbers.fkb)+' / '+esc(d.numbers.isi)+'.');location.reload();}
 catch(e){say(m,esc(e.message),'bad');}});
"""
    return _page("Invoices", "/invoices", "ODEL invoicing", body, script)


def invoice_pdf(fkb: str) -> bytes | None:
    """Re-render an issued invoice from its stored JSON."""
    inv = invoicing.ledger_payload(fkb)
    if not inv:
        return None
    import invoice_pdf as ip
    fd, path = tempfile.mkstemp(suffix=".pdf", prefix="fk_inv_")
    os.close(fd)
    try:
        ip.render_pdf(inv, path)
        with open(path, "rb") as fh:
            return fh.read()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# JSON actions
# ---------------------------------------------------------------------------
def _issue(b: dict) -> dict:
    month = (b.get("month") or "").strip()
    if len(month) != 7:
        raise imports.ImportError_("Pick a month.")
    frm, to = invoicing.month_bounds(month)
    when = None
    if (b.get("invoice_date") or "").strip():
        try:
            when = datetime.strptime(b["invoice_date"].strip(), "%Y-%m-%d")
        except ValueError:
            raise imports.ImportError_("Invoice date must be YYYY-MM-DD.")
    inv = invoicing.build_from_lines(b.get("lines") or [], frm, to, b.get("outlet") or None,
                                     discount=b.get("discount", 0),
                                     delivery_date=b.get("delivery_date", ""), invoice_date=when)
    if not inv["lines"]:
        raise imports.ImportError_("No line items to invoice.")
    issued = invoicing.issue_invoice(inv)
    n = issued["numbers"]
    return {"ok": True, "fkb": n["fkb"], "isi": n["isi"],
            "tax_invoice_number": n["tax_invoice_number"], "total": issued["total"],
            "pdf_url": f"/invoices/pdf?fkb={n['fkb']}"}


def api(method: str, path: str, query: dict, body_json, raw: bytes | None) -> dict:
    """Dispatch a /portal/api/ call. Raises imports.ImportError_ for user errors."""
    if method == "POST" and path == "/portal/api/imports/preview":
        return imports.preview_upload(query.get("name", ""), raw or b"")
    if method == "POST" and path == "/portal/api/imports/commit":
        return imports.commit_upload(query.get("name", ""), raw or b"")
    if method == "POST" and path == "/portal/api/sync/woocommerce":
        return imports.sync_woocommerce()
    if method == "POST" and path == "/portal/api/pos/purge":
        return pos_cleanup((body_json or {}))
    if method == "POST" and path == "/portal/api/woo/pages/refresh":
        return imports.refresh_site_pages()
    if method == "POST" and path == "/portal/api/woo/attribution-backfill":
        return imports.backfill_woo_attribution()
    if method == "POST" and path == "/portal/api/sync/daraz":
        return imports.sync_daraz()
    if method == "POST" and path == "/portal/api/daraz/code":
        return imports.daraz_exchange_code((body_json or {}).get("code", ""))
    if method == "POST" and path == "/portal/api/fees":
        fees = {}
        for k, v in ((body_json or {}).get("fees") or {}).items():
            try:
                f = float(v or 0)
            except (TypeError, ValueError):
                raise imports.ImportError_(f"Fee for {k} is not a number.")
            if not 0 <= f <= 100:
                raise imports.ImportError_(f"Fee for {k} must be between 0 and 100 %.")
            fees[str(k)[:40]] = f
        return {"ok": True, "updated": salesdb.apply_payment_fees(fees)}
    if method == "POST" and path == "/portal/api/map":
        b = body_json or {}
        sku = (b.get("master_sku") or "").strip().upper()
        if not sku:
            raise imports.ImportError_("Enter the master SKU first.")
        n = salesdb.map_product(b.get("channel", ""), b.get("channel_key", ""), sku)
        return {"ok": True, "master_sku": sku, "relabelled": n}
    if method == "GET" and path == "/portal/api/invoices/preview":
        month = query.get("month", "")
        if len(month) != 7:
            raise imports.ImportError_("Pick a month.")
        frm, to = invoicing.month_bounds(month)
        return {"ok": True, **invoicing.build_invoice(frm, to, query.get("outlet") or None)}
    if method == "POST" and path == "/portal/api/invoices/issue":
        return _issue(body_json or {})
    if method == "POST" and path == "/portal/api/invoices/counter":
        b = body_json or {}
        try:
            return {"ok": True, "numbers": invoicing.set_next_numbers(b.get("fkb_next"),
                                                                      b.get("isi_next"))}
        except ValueError as e:
            raise imports.ImportError_(str(e))
    raise LookupError(path)


# ---------------------------------------------------------------------------
# Till test-data clean-up (GET /tills/cleanup, POST /portal/api/pos/purge)
# ---------------------------------------------------------------------------
def _tills():
    return [(t["store_id"], t["terminal_id"]) for t in pos.terminal_status()]


def pos_cleanup(body: dict) -> dict:
    """Preview (confirm=false) or delete (confirm=true) one till's records before a day."""
    import re
    import pos_purge
    store = str(body.get("store") or "").strip()
    term = str(body.get("terminal") or "").strip()
    if (store, term) not in _tills():
        raise imports.ImportError_("Unknown till.")
    before, below = None, None
    if str(body.get("mode") or "date") == "invoice":
        try:
            below = int(str(body.get("below") or "").strip())
        except ValueError:
            raise imports.ImportError_("Enter the first real invoice number.") from None
        if below < 1:
            raise imports.ImportError_("Enter the first real invoice number.")
    else:
        before = str(body.get("before") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", before):
            raise imports.ImportError_("Choose a date.")
        if before > pos_purge.colombo_today():
            raise imports.ImportError_("The date cannot be later than today (Colombo).")
    if body.get("confirm") is True:
        r = pos_purge.purge(store, term, before, below)
        return {"ok": True, "deleted": r}
    p = pos_purge.plan(store, term, before, below)
    import portal
    sales = [{"business_date": x["business_date"], "status": x["status"],
              "total": float(x["total"] or 0), **portal.invoice_ref(x["sale_id"], x["status"])}
             for x in p["sales"][:300]]
    return {"ok": True, "count": len(p["sales"]), "lines": p["lines"], "net": p["net"],
            "health": p["health"], "sales": sales, "kept": p["kept"],
            "skipped": p["skipped_non_numeric"][:20]}


def cleanup_page() -> str:
    import pos_purge
    today = pos_purge.colombo_today()
    opts = "".join(f"<option value='{_E(s)}|{_E(t)}'>{_E(s)} / {_E(t)}</option>"
                   for s, t in _tills())
    body = f"""
<p class='lead'><a href='/tills'>&larr; Back to Tills</a></p>
<h1>Remove till test data</h1>
<p class='lead'>Deletes one till's test sales, returns and voids, plus its heartbeats from
that time, and removes them from the sales figures. Choose the first <b>real</b> invoice number
(everything numbered below it goes, including its voids and returns) or a date. Other tills,
the till's key and every other channel are kept. This cannot be undone.</p>
<div id='flash'></div>
<div class='card'>
  <div class='row'>
    <label>Till<select id='till'>{opts or "<option value=''>No tills registered</option>"}</select></label>
    <label>Delete by<select id='mode'><option value='invoice'>Invoice number</option>
      <option value='date'>Date</option></select></label>
    <label id='beloww'>First real invoice (kept)<input type='number' id='below' min='1' step='1'
      placeholder='e.g. 44' style='width:130px'></label>
    <label id='beforew' style='display:none'>Delete everything before<input type='date' id='before'
      value='{today}' max='{today}'></label>
    <button class='btn' id='pv' type='button'>Preview</button>
  </div>
  <div id='msg' class='msg'></div>
  <div id='res'></div>
</div>"""
    script = r"""
const $=id=>document.getElementById(id);
function args(){const [store,terminal]=($('till').value||'|').split('|');
 return {store,terminal,mode:$('mode').value,below:$('below').value,before:$('before').value};}
function what(a){return a.mode==='invoice'?('invoices below '+a.below):('records before '+a.before);}
$('mode').addEventListener('change',()=>{const inv=$('mode').value==='invoice';
 $('beloww').style.display=inv?'':'none';$('beforew').style.display=inv?'none':'';$('res').innerHTML='';say($('msg'),'');});
$('pv').addEventListener('click',async()=>{
 const a=args(); $('res').innerHTML=''; say($('msg'),'Checking…');
 try{const d=await api('/portal/api/pos/purge',{json:a});
  if(!d.count&&!d.lines&&!d.health){say($('msg'),'Nothing to delete for '+esc(a.store)+' / '+esc(a.terminal)+' ('+esc(what(a))+').','good');return;}
  say($('msg'),'');
  let h='<div class="stat"><b>'+d.count+'</b><span>till records</span></div>'+
   '<div class="stat"><b>'+d.lines+'</b><span>rows in the sales figures</span></div>'+
   '<div class="stat"><b>'+LKR(d.net)+'</b><span>net LKR removed</span></div>'+
   '<div class="stat"><b>'+d.health+'</b><span>heartbeats</span></div>'+
   '<div class="stat"><b>'+d.kept+'</b><span>till records kept</span></div>';
  if(d.skipped&&d.skipped.length) h+='<p class="hint">Kept because they are not numbered: '+d.skipped.map(esc).join(', ')+'</p>';
  if(d.sales.length){h+='<div class="scroll" style="margin-top:8px"><table><tr><th>Business date</th><th>Invoice ID</th>'+
   '<th>Original invoice</th><th>Status</th><th class="r">Total (LKR)</th></tr>'+
   d.sales.map(s=>'<tr><td>'+esc(s.business_date)+'</td><td><b>'+esc(s.invoice_id)+'</b>'+(s.kind?' <span class="hint">'+esc(s.kind)+'</span>':'')+
    '</td><td>'+esc(s.original||'-')+'</td><td>'+esc(s.status)+'</td><td class="r">'+LKR(s.total)+'</td></tr>').join('')+'</table></div>';
   if(d.count>d.sales.length) h+='<p class="hint">Showing the first '+d.sales.length+' of '+d.count+'.</p>';}
  h+='<div class="row" style="margin-top:14px"><button class="btn" id="del" type="button" style="background:#9C2B1F;border-color:#9C2B1F;color:#fff">Delete these</button></div>';
  $('res').innerHTML=h;
  $('del').addEventListener('click',async()=>{
   if(!confirm('Permanently delete '+d.count+' till records, '+d.lines+' sales rows and '+d.health+' heartbeats for '+a.store+' / '+a.terminal+' ('+what(a)+')?')) return;
   $('del').disabled=true; say($('msg'),'Deleting…');
   try{const r=await api('/portal/api/pos/purge',{json:Object.assign({confirm:true},a)});
    $('res').innerHTML=''; say($('msg'),'Deleted '+r.deleted.sales+' till records, '+r.deleted.lines+' sales rows and '+r.deleted.health+' heartbeats.','good');}
   catch(e){say($('msg'),esc(e.message),'bad');$('del').disabled=false;}});
 }catch(e){say($('msg'),esc(e.message),'bad');}});
"""
    return _page("Remove till test data", "/tills", "Till status", body, script)
