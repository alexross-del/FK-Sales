"""
Portal page GET /website: where website (WooCommerce) sales come from.

Joins the website sales rows with WooCommerce order attribution (source,
UTM campaign, landing page, device) stored in order_attribution. Google
Analytics / Search Console figures are added here later.
"""

from __future__ import annotations

import html
from collections import defaultdict
from datetime import date, timedelta

import json

import db
import imports
import portal_ops
import salesdb

_E = html.escape
CHANNEL = "woocommerce"
NOT_LOADED = "Not loaded yet"
NO_SOURCE = "Unknown"


def _orders():
    """One dict per website order: date, net, and its attribution (if any)."""
    by_order = {}
    for r in db.fetch_sales(channel=CHANNEL):
        o = by_order.setdefault(r["order_id"], {"order_id": r["order_id"], "net": 0.0,
                                                "date": r["order_date"] or ""})
        o["net"] += float(r.get("net_amount") or 0)
        o["date"] = min(o["date"] or r["order_date"], r["order_date"] or o["date"])
    attr = {a["order_id"]: a for a in salesdb.list_attribution(CHANNEL)}
    for o in by_order.values():
        a = attr.get(o["order_id"])
        o["attr"] = a
        if a is None:
            o["group"], o["label"] = NOT_LOADED, NOT_LOADED
        else:
            o["group"], o["label"] = a["source_group"] or NO_SOURCE, a["source_label"] or NO_SOURCE
    return list(by_order.values())


def _n(k):
    return f"{k} order" + ("" if k == 1 else "s")


def _money(v):
    return f"{v:,.0f}"


def _months(n=6):
    d = date.today().replace(day=1)
    out = []
    for _ in range(n):
        out.append(d.strftime("%Y-%m"))
        d = (d - timedelta(days=1)).replace(day=1)
    return out[::-1]


def _table(head, rows, empty="No data yet."):
    th = "".join(f"<th{' class=r' if i else ''}>{h}</th>" for i, h in enumerate(head))
    if not rows:
        return f"<p class='hint'>{empty}</p>"
    body = "".join("<tr>" + "".join(f"<td{' class=r' if i else ''}>{c}</td>"
                                    for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<div class='scroll'><table><tr>{th}</tr>{body}</table></div>"


SITE = "https://forestkindbody.com"
SOURCES = [("instagram", "Instagram"), ("facebook", "Facebook"), ("whatsapp", "WhatsApp"),
           ("tiktok", "TikTok"), ("email", "Email / newsletter"), ("google", "Google")]
MEDIUMS = [("social", "Post, story or bio (unpaid)"), ("paid_social", "Boosted post or ad"),
           ("email", "Email"), ("referral", "Another website or partner")]


_HELP = """<style>
.qbtn{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;
  margin-left:8px;border-radius:50%;border:1px solid var(--line);background:var(--surface-2);
  color:var(--ink);font:700 13px "DM Sans",system-ui,sans-serif;cursor:pointer;
  vertical-align:middle;padding:0}
.qbtn:hover,.qbtn:focus-visible{border-color:var(--accent);color:var(--accent)}
dialog.help{max-width:560px;width:calc(100% - 32px);border:1px solid var(--line);
  border-radius:16px;padding:22px 24px;background:var(--surface);color:var(--ink);
  box-shadow:var(--shadow)}
dialog.help::backdrop{background:rgba(20,14,28,.45)}
dialog.help h3{margin:0 0 8px;font-size:19px}
dialog.help p,dialog.help li{font-size:14px;line-height:1.5}
dialog.help ol{padding-left:20px;margin:8px 0}
dialog.help code{background:var(--surface-2);padding:1px 5px;border-radius:5px;
  white-space:nowrap}
dialog.help .x{float:right;margin:-6px -8px 0 0}
</style>
<dialog class='help' id='lbhelp' aria-labelledby='lbhelpt'>
  <button class='btn x' type='button' id='lbhelpx' aria-label='Close'>&times;</button>
  <h3 id='lbhelpt'>What is a tagged link?</h3>
  <p>A tagged link is a normal website link with a few labels added to the end. When
  someone taps it and then orders, the website saves the labels with the order, so this
  page can show which post, story or boost the sale came from.</p>
  <p>Without a tag, a tap from the Instagram app usually arrives with no source and is
  counted as <b>Direct</b>.</p>
  <ol>
    <li><b>Where it's posted</b> (utm_source): Instagram, Facebook and so on.</li>
    <li><b>Type</b> (utm_medium): unpaid post, story or bio; or a boosted post or ad.</li>
    <li><b>Campaign name</b> (utm_campaign): one name per push, for example
      <code>curl-club-dec</code>. Reuse the same name for every link in that push.</li>
    <li><b>Variant</b> (utm_content, optional): to tell two links in the same push apart,
      for example <code>story-1</code> and <code>story-2</code>.</li>
  </ol>
  <p><b>Where to put the link:</b> the Instagram bio, story link stickers, the website
  button on a boost, WhatsApp messages and emails. Plain post captions cannot hold a
  clickable link.</p>
  <p><b>For a boost</b> in Meta Ads Manager, paste only the part after the <code>?</code>
  into the "URL parameters" box.</p>
  <p class='hint'>A customer who taps on their phone but orders later on a laptop, or who
  blocks tracking, will not be credited. Treat the numbers as a minimum.</p>
</dialog>
"""


def _link_builder(campaigns, pages=None) -> str:
    src = "".join(f"<option value='{v}'>{l}</option>" for v, l in SOURCES)
    src += "<option value='_other'>Other…</option>"
    med = "".join(f"<option value='{v}'>{l}</option>" for v, l in MEDIUMS)
    dl = "".join(f"<option value='{_E(c)}'>" for c in campaigns)
    return f"""
{_HELP}<div class='card'><h2>Link builder<button class='qbtn' type='button' id='lbhelpbtn'
  aria-label='How tagged links work' title='How tagged links work'>?</button></h2>
  <p class='hint'>Make a tagged link for a post, story, bio or boost, so orders from it are
  credited in the tables below. Lower case and hyphens only; spaces are converted.</p>
  <div class='row'>
    <label style='flex:1 1 300px'>Pick a page or section
      <select id='lbpick' style='width:100%'><option value=''>Loading the shop's pages…</option>
      </select></label>
    <label style='flex:2 1 340px'>Page address (or type your own)
      <input id='lbpage' value='{SITE}/shop/' style='width:100%'></label>
  </div>
  <div class='hint' id='lbpickmsg' style='margin-top:6px'></div>
  <script type='application/json' id='lbpages'>{json.dumps(pages or None).replace("</", "<\\/")}</script>
  <div class='row'>
    <label>Where it's posted<select id='lbsrc'>{src}</select></label>
    <label id='lbotherw' style='display:none'>Other source<input id='lbother' placeholder='e.g. partner-blog'></label>
    <label>Type<select id='lbmed'>{med}</select></label>
    <label style='flex:1 1 220px'>Campaign name
      <input id='lbcamp' list='lbcamps' placeholder='e.g. curl-club-dec' style='width:100%'></label>
    <label>Variant (optional)<input id='lbcontent' placeholder='e.g. story-2'></label>
  </div>
  <datalist id='lbcamps'>{dl}</datalist>
  <div class='row'><input id='lbout' readonly style='flex:1 1 420px;width:100%'>
    <button class='btn primary' id='lbcopy' type='button'>Copy link</button></div>
  <div id='lbmsg' class='msg'></div>
  <p class='hint' style='margin-top:10px'>For a boost in Meta Ads Manager, paste only the part
  after the ? into the "URL parameters" box. Previously used campaign names are suggested
  as you type.</p>
</div>"""


_LB_JS = r"""
(function(){
 const $=id=>document.getElementById(id);
 const slug=v=>String(v||'').toLowerCase().trim().replace(/[^a-z0-9]+/g,'-').replace(/^-+|-+$/g,'').slice(0,60);
 let touched=false;
 function build(){
  const m=$('lbmsg'); m.textContent=''; m.className='msg';
  const warn=(el,t,c)=>touched?say(el,t,c):null;
  $('lbotherw').style.display=$('lbsrc').value==='_other'?'':'none';
  let url;
  try{ let raw=$('lbpage').value.trim(); if(!/^https?:\/\//i.test(raw)) raw='https://'+raw;
       url=new URL(raw);}catch(e){ $('lbout').value=''; return warn(m,'Enter a page address.','bad'); }
  const host=url.hostname.replace(/^www\./,'');
  if(host!=='forestkindbody.com'){ $('lbout').value=''; return warn(m,'Use a forestkindbody.com page.','bad'); }
  url.protocol='https:';
  [...url.searchParams.keys()].filter(k=>k.startsWith('utm_')).forEach(k=>url.searchParams.delete(k));
  const src=$('lbsrc').value==='_other'?slug($('lbother').value):$('lbsrc').value;
  const camp=slug($('lbcamp').value), content=slug($('lbcontent').value);
  if(!src){ $('lbout').value=''; return warn(m,'Enter the other source.','bad'); }
  if(!camp){ $('lbout').value=''; return warn(m,'Enter a campaign name.','bad'); }
  url.searchParams.set('utm_source',src);
  url.searchParams.set('utm_medium',$('lbmed').value);
  url.searchParams.set('utm_campaign',camp);
  if(content) url.searchParams.set('utm_content',content);
  $('lbout').value=url.toString();
 }
 ['lbpage','lbsrc','lbother','lbmed','lbcamp','lbcontent'].forEach(id=>{
  const go=()=>{touched=true;build();};
  $(id).addEventListener('input',go); $(id).addEventListener('change',go);});
 $('lbcopy').addEventListener('click',async()=>{
  touched=true; build(); const v=$('lbout').value; if(!v) return;
  try{ await navigator.clipboard.writeText(v); say($('lbmsg'),'Copied.','good'); }
  catch(e){ $('lbout').select(); say($('lbmsg'),'Press Ctrl+C to copy the selected link.'); }
 });
 build();
 // page picker: shop, categories, then products grouped by top-level category
 const pick=$('lbpick');
 function opt(v,t){const o=document.createElement('option');o.value=v;o.textContent=t;return o;}
 const DEFAULT_SECTIONS=['Hair_Care','Body_Care','Skin_Care','Gift_Cards'].map(k=>
   ({link:'https://forestkindbody.com/shop/#Shop_'+k,name:k.replace('_',' ')}));
 function fill(p){
  pick.innerHTML='';
  if(!p||!p.categories) p={shop:'https://forestkindbody.com/shop/',categories:[],products:[],sections:DEFAULT_SECTIONS};
  pick.appendChild(opt('','Choose a page…'));
  pick.appendChild(opt(p.shop,'Shop (all products)'));
  const secs=(p.sections&&p.sections.length)?p.sections:DEFAULT_SECTIONS;
  const sg=document.createElement('optgroup'); sg.label='Shop page sections';
  secs.forEach(x=>sg.appendChild(opt(x.link,'Shop: '+x.name))); pick.appendChild(sg);
  const cats=p.categories, byId={}; cats.forEach(c=>byId[c.id]=c);
  const top=c=>{let x=c,g=0;while(x&&x.parent&&byId[x.parent]&&g<10){x=byId[x.parent];g++;}return x;};
  const tops=cats.filter(c=>!c.parent||!byId[c.parent]).sort((a,b)=>a.name.localeCompare(b.name));
  const cg=document.createElement('optgroup'); cg.label='Categories';
  const addCat=(c,depth)=>{cg.appendChild(opt(c.link,'\u00a0\u00a0'.repeat(depth)+c.name+' ('+c.count+')'));
    cats.filter(k=>k.parent===c.id).sort((a,b)=>a.name.localeCompare(b.name)).forEach(k=>addCat(k,depth+1));};
  tops.forEach(c=>addCat(c,0)); pick.appendChild(cg);
  const groups={};
  (p.products||[]).forEach(pr=>{
    const t=(pr.cats||[]).map(id=>byId[id]).filter(Boolean).map(top)[0];
    const k=t?t.name:'Other'; (groups[k]=groups[k]||[]).push(pr);});
  Object.keys(groups).sort((a,b)=>a==='Other'?1:b==='Other'?-1:a.localeCompare(b)).forEach(k=>{
    const g=document.createElement('optgroup'); g.label=k+' products';
    groups[k].sort((a,b)=>a.name.localeCompare(b.name)).forEach(pr=>g.appendChild(opt(pr.link,pr.name)));
    pick.appendChild(g);});
  $('lbpickmsg').innerHTML='Pages from the website as of '+esc((p.fetched_at||'').slice(0,10))+
    '. <a href="#" id="lbrefresh">Refresh list</a>';
  $('lbrefresh').addEventListener('click',e=>{e.preventDefault();refresh();});
 }
 async function refresh(){
  $('lbpickmsg').textContent='Reading the shop\u2019s categories and products…';
  try{const d=await api('/portal/api/woo/pages/refresh',{json:{}}); fill(d);}
  catch(e){ if(!cached) fill(null);
    $('lbpickmsg').textContent='Could not read the shop\u2019s categories and products ('+e.message+
      '). The shop sections are still listed, or type an address.'; }
 }
 pick.addEventListener('change',()=>{ if(pick.value){ $('lbpage').value=pick.value; touched=true; build(); }});
 let cached=null; try{cached=JSON.parse($('lbpages').textContent);}catch(e){}
 const stale=!cached||!cached.fetched_at||(Date.now()-Date.parse(cached.fetched_at))>7*864e5;
 if(cached) fill(cached);
 if(stale) refresh();
 const dlg=$('lbhelp');
 $('lbhelpbtn').addEventListener('click',()=>{ if(dlg.showModal) dlg.showModal(); else dlg.setAttribute('open',''); });
 $('lbhelpx').addEventListener('click',()=>dlg.close());
 dlg.addEventListener('click',e=>{ if(e.target===dlg) dlg.close(); });
})();
"""


def website_page() -> str:
    orders = _orders()
    today = date.today()
    since90 = (today - timedelta(days=90)).isoformat()
    recent = [o for o in orders if o["date"] >= since90]
    known = [o for o in recent if o["group"] not in (NOT_LOADED, NO_SOURCE)]
    loaded = sum(1 for o in orders if o["attr"] is not None)

    # 1) source group by month (net LKR, order count)
    months = _months(6)
    grid = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    for o in orders:
        m = o["date"][:7]
        if m in months:
            grid[o["group"]][m][0] += o["net"]
            grid[o["group"]][m][1] += 1
    groups = sorted(grid, key=lambda g: -sum(v[0] for v in grid[g].values()))
    month_rows = []
    for g in groups:
        cells = [f"{_money(grid[g][m][0])}<br><span class='hint'>{_n(grid[g][m][1])}</span>"
                 if grid[g][m][1] else "-" for m in months]
        tot = sum(grid[g][m][0] for m in months)
        n = sum(grid[g][m][1] for m in months)
        month_rows.append([f"<b>{_E(g)}</b>"] + cells +
                          [f"<b>{_money(tot)}</b><br><span class='hint'>{_n(n)}</span>"])
    totals = [sum(grid[g][m][0] for g in grid) for m in months]
    if groups:
        month_rows.append(["<b>All website</b>"] + [f"<b>{_money(t)}</b>" for t in totals] +
                          [f"<b>{_money(sum(totals))}</b>"])

    # 2) detail, last 90 days
    det = defaultdict(lambda: [0, 0.0])
    for o in recent:
        det[o["label"]][0] += 1
        det[o["label"]][1] += o["net"]
    tot90 = sum(v[1] for v in det.values()) or 1
    det_rows = [[_E(k), v[0], _money(v[1]), f"{100 * v[1] / tot90:.0f}%"]
                for k, v in sorted(det.items(), key=lambda kv: -kv[1][1])]

    # 3) campaigns (UTM), all time
    camp = defaultdict(lambda: {"n": 0, "net": 0.0, "first": "9999", "last": "", "src": set()})
    for o in orders:
        a = o["attr"]
        if a and a.get("utm_campaign"):
            c = camp[a["utm_campaign"]]
            c["n"] += 1
            c["net"] += o["net"]
            c["first"] = min(c["first"], o["date"])
            c["last"] = max(c["last"], o["date"])
            c["src"].add(a.get("utm_source") or "-")
    camp_rows = [[_E(k), _E(", ".join(sorted(v["src"]))), v["n"], _money(v["net"]),
                  f"{_E(v['first'])} to {_E(v['last'])}"]
                 for k, v in sorted(camp.items(), key=lambda kv: -kv[1]["net"])[:20]]

    # 4) landing pages and devices, last 90 days
    land = defaultdict(lambda: [0, 0.0])
    dev = defaultdict(lambda: [0, 0.0])
    for o in recent:
        a = o["attr"]
        if not a or a.get("source_type") in ("", "none"):
            continue
        land[a.get("landing_path") or "-"][0] += 1
        land[a.get("landing_path") or "-"][1] += o["net"]
        dev[(a.get("device_type") or "unknown").capitalize()][0] += 1
        dev[(a.get("device_type") or "unknown").capitalize()][1] += o["net"]
    land_rows = [[_E(k), v[0], _money(v[1])]
                 for k, v in sorted(land.items(), key=lambda kv: -kv[1][0])[:12]]
    dev_rows = [[_E(k), v[0], _money(v[1])] for k, v in sorted(dev.items(), key=lambda kv: -kv[1][0])]

    top = max(((g, sum(o["net"] for o in known if o["group"] == g))
               for g in {o["group"] for o in known}), key=lambda x: x[1], default=("-", 0))
    stats = (f"<div class='stat'><b>{len(recent)}</b><span>orders, last 90 days</span></div>"
             f"<div class='stat'><b>{_money(sum(o['net'] for o in recent))}</b>"
             f"<span>net LKR, last 90 days</span></div>"
             f"<div class='stat'><b>{(100 * len(known) / len(recent)) if recent else 0:.0f}%</b>"
             f"<span>of those with a known source</span></div>"
             f"<div class='stat'><b>{_E(top[0])}</b><span>top source (90 days)</span></div>")

    body = f"""
<h1>Website</h1>
<p class='lead'>Where website orders come from, using WooCommerce's order attribution. Net
sales in LKR as charged (VAT included), after payment fees. Google Analytics figures will be added here.</p>
<div id='flash'></div>
<div class='card'>{stats}
  <p class='hint'>Sources are recorded automatically for every new order. {loaded} of
  {len(orders)} website orders have their source loaded. Orders placed before attribution
  was switched on in WooCommerce show as Unknown.</p>
  <div class='row'><button class='btn' id='backfill'>Load sources for all past orders</button></div>
  <div id='bfmsg' class='msg'></div>
</div>
{_link_builder(sorted(camp), imports.site_pages())}
<div class='card'><h2>Sales by source, by month</h2>
  <p class='hint'>Net LKR and order count. "Direct" includes app links with no tag, such as
  Instagram bio links without UTM parameters.</p>
  {_table(["Source"] + months + ["6 months"], month_rows)}
</div>
<div class='grid2'>
<div class='card'><h2>Sources in detail (last 90 days)</h2>
  {_table(["Source", "Orders", "Net LKR", "Share"], det_rows)}</div>
<div class='card'><h2>Campaigns (UTM tags, all time)</h2>
  <p class='hint'>Links tagged with utm_campaign, for example an Instagram story link.</p>
  {_table(["Campaign", "utm_source", "Orders", "Net LKR", "Dates"], camp_rows,
          "No tagged orders yet. Add utm_source, utm_medium and utm_campaign to links you post.")}
</div>
</div>
<div class='grid2'>
<div class='card'><h2>Landing pages (last 90 days)</h2>
  <p class='hint'>The first page of the visit that ended in an order.</p>
  {_table(["Page", "Orders", "Net LKR"], land_rows)}</div>
<div class='card'><h2>Devices (last 90 days)</h2>
  {_table(["Device", "Orders", "Net LKR"], dev_rows)}</div>
</div>"""
    script = _LB_JS + """
const bf=document.getElementById('backfill');
bf.addEventListener('click',async()=>{
 const m=document.getElementById('bfmsg'),t=bf.textContent; bf.disabled=true;bf.textContent='Loading…';
 say(m,'Reading every past order from the website; this can take a minute or two.');
 try{const d=await api('/portal/api/woo/attribution-backfill',{json:{}});
  flash('Read '+d.orders+' past orders; '+d.with_source+' have a recorded source'+
   (d.first_with_source?(' (from '+esc(d.first_with_source)+')'):'')+'. ('+d.seconds+' s)');
  location.reload();}
 catch(e){say(m,esc(e.message),'bad');bf.disabled=false;bf.textContent=t;}});
"""
    return portal_ops._page("Website", "/website", "Website sales", body, script)
