# -*- coding: utf-8 -*-
INDEX_HTML = r"""<!doctype html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FitWx MCP</title>
<meta name="robots" content="noindex,nofollow">
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2330;--mut:#667085;--line:#e3e7ee;--acc:#2563eb;--accfg:#fff;--ok:#16794a;--err:#b42318;--code:#f0f2f6}
@media (prefers-color-scheme:dark){:root{--bg:#0f141b;--card:#171e28;--fg:#e8ecf3;--mut:#9aa6b8;--line:#2a3442;--acc:#4f8cff;--accfg:#0b1220;--ok:#4ade80;--err:#f87171;--code:#202a37}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,Segoe UI,Roboto,sans-serif}
header{display:flex;gap:12px;align-items:center;justify-content:space-between;padding:14px 22px;border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:5}
h1{font-size:18px;margin:0}h2{font-size:15px;margin:0 0 10px}main{max-width:1180px;margin:0 auto;padding:18px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}.grow{flex:1}
button,select,input{font:inherit;color:inherit}
button{background:var(--acc);color:var(--accfg);border:0;border-radius:8px;padding:9px 16px;cursor:pointer;font-weight:600}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--line)}button.sm{padding:4px 10px;font-weight:500}
button:disabled{opacity:.5;cursor:wait}
input,select{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
.scroll{overflow:auto;max-height:420px}.mut{color:var(--mut)}.ok{color:var(--ok)}.err{color:var(--err)}.empty{color:#b7791f}
code,pre{background:var(--code);border-radius:6px;font:12.5px/1.45 ui-monospace,Consolas,monospace}code{padding:2px 6px;word-break:break-all}
pre{padding:10px;overflow:auto;max-height:300px;margin:8px 0 0;white-space:pre-wrap}
.drop{border:2px dashed var(--line);border-radius:10px;padding:18px;text-align:center;color:var(--mut)}.drop.on{border-color:var(--acc);color:var(--fg)}
.btns{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px}@media(max-width:800px){.btns{grid-template-columns:1fr 1fr}}
.chip{font-size:12px;padding:2px 8px;border:1px solid var(--line);border-radius:999px;color:var(--mut)}
.warn{background:rgba(250,170,0,.12);border:1px solid rgba(250,170,0,.4);padding:8px 10px;border-radius:8px;font-size:13px}
.hide{display:none!important}.stack{display:grid;gap:16px}
</style></head><body>
<header><h1>FitWx MCP <span class="chip" id="ver"></span></h1><div class="row"><span class="chip" id="backend"></span><button class="sec sm hide" id="logout">Esci</button></div></header>
<main>
<section class="card" id="login"><h2>Accesso</h2>
<p class="mut">Inserisci il token impostato come <code>MCP_TOKEN</code> nel progetto Vercel. Resta solo in questa scheda del browser.</p>
<div class="row"><input type="password" id="tok" placeholder="MCP_TOKEN" class="grow" autocomplete="current-password"><button id="go">Entra</button></div><div id="lerr" class="err"></div></section>

<div id="app" class="hide stack">
<section class="card"><h2>Connettore MCP (per Claude)</h2>
<p class="mut" style="margin-top:0">URL da incollare in <b>Claude → Impostazioni → Connettori → Aggiungi connettore personalizzato</b>. Contiene il segreto: trattalo come una password.</p>
<div class="row"><code id="u1" class="grow"></code><button class="sec sm" data-copy="u1">Copia</button></div>
<details style="margin-top:10px"><summary class="mut">Altri modi (header Authorization, Claude Code)</summary>
<p>URL senza segreto, da usare con l'header <code>Authorization: Bearer &lt;MCP_TOKEN&gt;</code>:</p><div class="row"><code id="u2" class="grow"></code><button class="sec sm" data-copy="u2">Copia</button></div>
<p>Claude Code:</p><div class="row"><code id="u3" class="grow"></code><button class="sec sm" data-copy="u3">Copia</button></div></details></section>

<section class="card"><h2>File FIT</h2>
<div class="drop" id="drop">Trascina qui i file <b>.fit</b> oppure <label style="color:var(--acc);cursor:pointer;text-decoration:underline">scegli<input type="file" id="file" accept=".fit" multiple hidden></label> <span class="mut">(max ~4,4 MB ciascuno)</span></div>
<div class="scroll" style="margin-top:10px"><table><thead><tr><th>ID</th><th>Nome</th><th>Sport</th><th>Inizio (UTC)</th><th>km</th><th>Durata</th><th>Record</th><th></th></tr></thead><tbody id="fits"></tbody></table></div>
<pre id="sum" class="hide"></pre></section>

<section class="card"><h2>Meteo e stazioni</h2>
<div class="row"><label>Provincia <select id="prov"></select></label><label>Località meteo <input id="place" placeholder="vuoto = capoluogo" size="22"></label><button class="sec" id="save">Salva impostazioni</button><span id="saved" class="ok"></span></div>
<div class="btns"><button id="upd">Aggiorna ora (attendi)</button><button class="sec" id="stz">Mostra stazioni provincia</button><button class="sec" id="syl">Scarica tutto LaMMA</button><button class="sec" id="sym">Scarica meteoAM Toscana</button></div>
<pre id="log" class="hide"></pre><div class="scroll hide" id="stations" style="margin-top:12px"></div></section>

<section class="card"><h2>Dati salvati</h2><div class="row"><button class="sec" id="cch">Elenco snapshot</button><span class="mut">Tutto ciò che viene scaricato resta su Backblaze B2 (bucket privato).</span></div><div class="scroll hide" id="cache" style="margin-top:10px"></div></section>
</div></main>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let TOKEN=sessionStorage.getItem('tok')||'';
function logout(msg){sessionStorage.removeItem('tok');TOKEN='';$('#login').classList.remove('hide');$('#app').classList.add('hide');$('#logout').classList.add('hide');$('#lerr').textContent=msg||''}
async function api(path,o={}){const r=await fetch(path,{...o,headers:{...(o.headers||{}),Authorization:'Bearer '+TOKEN}});
 if(r.status===401){logout('Token non valido');throw new Error('401')}
 if(!r.ok){let t=await r.text();try{t=JSON.parse(t).detail||t}catch(e){}throw new Error(r.status+': '+String(t).slice(0,300))}return r}
const J=async(p,o)=>(await api(p,o)).json();
function say(t,cls){const l=$('#log');l.classList.remove('hide');l.insertAdjacentHTML('beforeend',`<div class="${cls||''}">${esc(t)}</div>`);l.scrollTop=l.scrollHeight}
function busy(b,on){b.disabled=on}
async function start(){
 try{const st=await J('/api/status');$('#login').classList.add('hide');$('#app').classList.remove('hide');$('#logout').classList.remove('hide');
  $('#ver').textContent='v'+st.version;$('#backend').textContent='storage: '+st.backend+(st.storage_ok?'':' (NON RAGGIUNGIBILE)');
  const o=location.origin;$('#u1').textContent=o+'/mcp/'+TOKEN;$('#u2').textContent=o+'/mcp';$('#u3').textContent=`claude mcp add --transport http fit-meteo ${o}/mcp --header "Authorization: Bearer ${TOKEN}"`;
  const sel=$('#prov');sel.innerHTML='<option value="">Tutte le province</option>'+Object.entries(st.provinces).map(([k,v])=>`<option value="${k}">${k} — ${esc(v)}</option>`).join('');
  sel.value=st.settings.province||'';$('#place').value=st.settings.place||'';await loadFit()}
 catch(e){if(String(e).indexOf('401')<0)$('#lerr').textContent=String(e.message||e)}}
async function loadFit(){const d=await J('/api/fit');$('#fits').innerHTML=d.files.map(f=>`<tr><td>${f.id}</td><td>${esc(f.name)}</td><td>${esc(f.sport||'')}</td><td>${esc((f.start_time||'').slice(0,16))}</td><td>${((f.distance_m||0)/1000).toFixed(2)}</td><td>${fmt(f.duration_s)}</td><td>${f.records}</td>
 <td><button class="sec sm" onclick="sumf(${f.id})">Riepilogo</button> <button class="sec sm" onclick="dl(${f.id},'xml')">XML</button> <button class="sec sm" onclick="dl(${f.id},'tcx')">TCX</button> <button class="sec sm" onclick="del(${f.id})">Elimina</button></td></tr>`).join('')||'<tr><td colspan="8" class="mut">Nessun file importato</td></tr>'}
const fmt=s=>{s=Math.round(s||0);return Math.floor(s/3600)+':'+String(Math.floor(s%3600/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0')};
async function sumf(id){const p=$('#sum');p.classList.remove('hide');p.textContent=JSON.stringify(await J('/api/fit/'+id+'/summary'),null,1)}
async function dl(id,k){try{const r=await api(`/api/fit/${id}/${k}`);const b=await r.blob();const a=document.createElement('a');a.href=URL.createObjectURL(b);a.download=(r.headers.get('content-disposition')||'').split('filename=')[1]?.replace(/"/g,'')||`fit_${id}.${k}`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),5000)}catch(e){alert(e.message)}}
async function del(id){if(confirm('Eliminare il file FIT '+id+' (con XML e TCX)? Non si può annullare.')){await api('/api/fit/'+id,{method:'DELETE'});loadFit()}}
async function upload(files){for(const f of files){const fd=new FormData();fd.append('file',f);try{const r=await J('/api/fit',{method:'POST',body:fd});say(`${f.name}: ${r.duplicate?'già presente (id '+r.id+')':'importato (id '+r.id+', '+r.records+' record)'}`,'ok')}catch(e){say(`${f.name}: ${e.message}`,'err')}}loadFit()}
$('#file').onchange=e=>upload(e.target.files);const dz=$('#drop');
['dragenter','dragover'].forEach(t=>dz.addEventListener(t,e=>{e.preventDefault();dz.classList.add('on')}));['dragleave','drop'].forEach(t=>dz.addEventListener(t,e=>{e.preventDefault();dz.classList.remove('on')}));
dz.addEventListener('drop',e=>upload(e.dataTransfer.files));
$('#save').onclick=async()=>{await J('/api/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({province:$('#prov').value,place:$('#place').value})});$('#saved').textContent='Salvato';setTimeout(()=>$('#saved').textContent='',2500)};
$('#upd').onclick=async function(){busy(this,true);$('#log').classList.remove('hide');$('#log').innerHTML='';
 try{const r=await api('/api/update',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({province:$('#prov').value,place:$('#place').value})});
  const rd=r.body.getReader(),dec=new TextDecoder();let buf='';
  for(;;){const {value,done}=await rd.read();if(done)break;buf+=dec.decode(value,{stream:true});let i;while((i=buf.indexOf('\n'))>=0){const line=buf.slice(0,i);buf=buf.slice(i+1);if(!line.trim())continue;const m=JSON.parse(line);
   if(m.done){say(m.error?('ERRORE: '+m.error):`Completato in ${m.seconds} s: ${m.ok} con dati, ${m.empty||0} vuoti (acquisizione riuscita ma senza dati), ${m.errors||0} errori su ${m.total} passaggi.`,m.error?'err':'ok')}
   else if(m.state==='in corso')say(`[${m.i}/${m.n}] ${m.step} …`);else say(`      → ${m.state}: ${m.detail}`,m.state==='OK'?'ok':(m.state==='VUOTO'?'empty':'err'))}}}
 catch(e){say(e.message,'err')}busy(this,false)};
for(const [id,what] of [['#syl','lamma'],['#sym','meteoam']])$(id).onclick=async function(){busy(this,true);$('#log').classList.remove('hide');say('Sync '+what+' in corso… (può richiedere fino a 1-2 minuti)');
 try{const r=await J('/api/sync/'+what,{method:'POST'});say(JSON.stringify(r).slice(0,400),'ok')}catch(e){say(e.message,'err')}busy(this,false)};
$('#stz').onclick=async function(){busy(this,true);const box=$('#stations');box.classList.remove('hide');box.innerHTML='<span class="mut">Lettura in corso…</span>';
 try{const d=await J('/api/stations?province='+encodeURIComponent($('#prov').value||'tutte'));
  box.innerHTML=`<p class="mut">Provincia <b>${esc(d.province)}</b> · ${d.stations_distinct} stazioni con dati · ${esc(d.generated)} · ${esc(d.source)}</p>`+(d.status==='empty'?`<p class="empty">Nessun dato live dal CFR per questa provincia (acquisizione riuscita, dati non presenti). Anagrafica SIR: ${d.sir_registry_province?d.sir_registry_province.count:0} stazioni senza valori. Diagnostica: ${esc(JSON.stringify(d.diagnostics||[]).slice(0,600))}</p>`:'')+d.tables.map(t=>`<h2 style="margin-top:14px">${esc(t.kind)} <span class="mut" style="font-weight:400">${esc(t.reference||'')} · filtro: ${esc(t.filter)} · ${t.rows.length}/${t.rows_total} righe</span></h2><table><thead><tr>${t.header.map(h=>`<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${t.rows.map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`).join('')+(Object.keys(d.errors||{}).length?`<p class="err">Errori: ${esc(JSON.stringify(d.errors))}</p>`:'')}
 catch(e){box.innerHTML=`<span class="err">${esc(e.message)}</span>`}busy(this,false)};
$('#cch').onclick=async()=>{const d=await J('/api/cache');const b=$('#cache');b.classList.remove('hide');b.innerHTML='<table><thead><tr><th>Chiave</th><th>Fonte</th><th>Aggiornato (UTC)</th><th>Byte</th></tr></thead><tbody>'+d.items.map(i=>`<tr><td>${esc(i.key)}</td><td>${esc(i.source)}</td><td>${esc(String(i.fetched_at).replace('T',' ').replace('Z',''))}</td><td>${i.size}</td></tr>`).join('')+'</tbody></table>'};
document.addEventListener('click',e=>{const id=e.target.dataset&&e.target.dataset.copy;if(id){navigator.clipboard.writeText($('#'+id).textContent);e.target.textContent='Copiato';setTimeout(()=>e.target.textContent='Copia',1500)}});
$('#go').onclick=()=>{TOKEN=$('#tok').value.trim();sessionStorage.setItem('tok',TOKEN);start()};$('#tok').onkeydown=e=>{if(e.key==='Enter')$('#go').click()};$('#logout').onclick=()=>logout();
if(TOKEN)start();
</script></body></html>
"""
