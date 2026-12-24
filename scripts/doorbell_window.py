# muse-codex-bridge | Author: Gdi01d
HTML = r'''<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Muse Codex Bridge</title><style>
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,"SF Pro Display",system-ui,sans-serif;color:#1d1d1f;background:linear-gradient(160deg,#eef4ff,#f7f7fa 45%,#eafaf3);min-height:100vh}
.wrap{max-width:760px;margin:auto;padding:36px 20px 60px}
.head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px}
h1{font-size:34px;letter-spacing:-.02em;margin:0}.sub{color:#6e6e73;margin-top:6px;font-size:16px}
.lang{display:flex;background:rgba(255,255,255,.55);backdrop-filter:blur(20px) saturate(180%);border:1px solid rgba(255,255,255,.7);border-radius:999px;padding:4px;box-shadow:0 8px 30px rgba(0,0,0,.08)}
.lang button{border:0;background:transparent;padding:10px 26px;font-size:17px;font-weight:700;border-radius:999px;cursor:pointer;color:#1d1d1f;transition:.25s}
.lang button.on{background:#0071e3;color:#fff;box-shadow:0 4px 16px rgba(0,113,227,.35)}
.card{background:rgba(255,255,255,.55);backdrop-filter:blur(24px) saturate(180%);border:1px solid rgba(255,255,255,.75);border-radius:24px;padding:22px;margin-top:18px;box-shadow:0 12px 40px rgba(0,0,0,.07)}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:#30d158;box-shadow:0 0 0 5px rgba(48,209,88,.18);margin-right:8px}
.dot[hidden]{display:none}
.nums{display:flex;gap:44px;margin-top:18px}.nums b{font-size:34px;letter-spacing:-.02em}.nums span{display:block;color:#6e6e73;font-size:13px;margin-top:2px}
.row{display:flex;justify-content:space-between;align-items:center;padding:12px 0;border-bottom:1px solid rgba(0,0,0,.06)}.row:last-child{border:0}
.pill{background:rgba(48,209,88,.16);color:#137333;padding:4px 12px;border-radius:999px;font-size:13px;font-weight:600}
.muted{color:#6e6e73;font-size:14px;margin-top:3px}
.cta{background:#0071e3;color:#fff;border:0;padding:13px 28px;border-radius:999px;font-size:16px;font-weight:700;cursor:pointer;box-shadow:0 8px 24px rgba(0,113,227,.3);transition:.2s}.cta:hover{transform:translateY(-1px)}
select,textarea{width:100%;padding:13px 16px;border-radius:14px;border:1px solid rgba(0,0,0,.08);background:rgba(255,255,255,.7);font-size:15px;margin-top:10px;font-family:inherit}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}@media(max-width:560px){.grid{grid-template-columns:1fr}.nums{gap:26px}}
</style></head><body><div class="wrap">
<div id="update-banner" class="card" hidden></div><div class="head"><div><h1>Muse Codex Bridge</h1><div class="sub">Let Muse work with Codex on this computer</div></div>
<div class="lang"><button id="ben" class="on" type="button">EN</button><button id="bzh" type="button">中文</button></div></div>
<div class="card"><div><span class="dot" hidden></span><b id="status" role="status"></b></div>
<div class="nums"><div><b>—</b><span data-copy>Running</span></div><div><b>—</b><span data-copy>Queued</span></div><div><b>—</b><span data-copy>Completed</span></div><div><b>—</b><span data-copy>Last check-in</span></div></div><div id="task-list"></div></div>
<div id="tailscale-wizard" class="card"><b>Tailscale connection</b><div class="muted">檢查 Tailscale、登入狀態與 100.x 地址</div></div>
<div class="card"><b data-copy>Connect your Muse</b><div class="muted" data-copy>Give your Muse this address and a one-time code. The code expires in 10 minutes.</div>
<div class="muted" id="pairing-address"></div><div class="muted" id="pairing-code" role="status"></div>
<div style="margin-top:14px"><button class="cta" id="pair" data-copy type="button">Start pairing</button></div></div>
<div class="card"><b data-copy>Send a task to Codex</b>
<div class="grid"><select><option value="" data-copy>Choose a linked project</option></select><select><option data-copy>Continue this conversation</option></select>
<select><option value="" data-copy>Model: use Codex setting</option></select><select><option value="" data-copy>Reasoning: use Codex setting</option></select></div>
<textarea id="ta" rows="3" placeholder="Tell Codex what to do"></textarea>
<div style="margin-top:14px"><button class="cta" id="go" data-copy type="button">Send</button></div></div>
<div class="card"><button id="pause">Pause</button> <button id="resume">Resume</button> <button id="stop">Stop</button>
<details style="margin-top:14px"><summary id="advanced">Advanced</summary><select id="reminder" disabled></select><div class="muted" id="limits"></div></details></div>
<footer class="muted">muse-codex-bridge · 0.1.0-rc.10 · Author: Gdi01d</footer>
</div><dialog id="auth"><form method="dialog"><label id="key-label" for="bridge-key"></label>
<input id="bridge-key" type="password" autocomplete="off" required>
<button value="cancel" formnovalidate id="key-cancel"></button><button value="ok" id="key-ok"></button>
</form></dialog><script>
'use strict';
const words = {"你的 Muse 指揮本機 Codex · 打開就能看，不用說明書": "Let Muse work with Codex on this computer", "正在跑": "Running", "排隊中": "Queued", "已完成": "Completed", "上次心跳": "Last check-in", "現在在跑什麼": "Tasks at a glance", "連接自己的 Muse": "Connect your Muse", "把這個地址和一次性配對碼告訴你的 Muse。配對碼 10 分鐘有效，只能使用一次。": "Give your Muse this address and a one-time code. The code expires in 10 minutes.", "需要新配對": "Start a new pairing", "派一單給 Codex": "Send a task to Codex", "繼續同一會話": "Continue this conversation", "開新對話": "Start a new conversation", "模型：跟隨 Codex": "Model: use Codex setting", "推理：跟隨 Codex": "Reasoning: use Codex setting", "要 Codex 做什麼，一句話說清就行": "Tell Codex what to do", "派發": "Send task", "暫停接單": "Pause queue", "恢復": "Resume", "停止常駐": "Stop bridge", "進階設定（一般不用碰）": "Advanced settings", "橋密鑰（安裝時自動生成）": "Bridge key (created during setup)", "失敗重試上限，預設 10": "Retry limit (default: 10)", "換窗提醒": "Conversation reminders", "讀取中": "Loading", "每 5 次": "Every 5 compactions", "每 10 次": "Every 10 compactions", "每 15 次": "Every 15 compactions", "每 20 次": "Every 20 compactions", "不提醒": "Off", "已連接": "Connected", "尚未配對": "Not paired", "配對碼：": "Pairing code:", "配對狀態暫不可用": "Pairing status unavailable", "連線地址暫不可用": "Connection address unavailable", "已儲存。": "Saved.", "儲存失敗，請重試。": "Couldn't save. Try again.", "只提醒，不自動開新對話。": "Reminders won't open a new conversation.", "未能讀取換窗提醒設定。": "Couldn't load reminder settings.", "目前使用自訂門檻": "Using a custom threshold", "等待連線": "Waiting for connection", "執行中": "Running", "等額度恢復": "Waiting for quota", "橋會定時檢查，額度恢復後接著原任務": "The bridge will retry and continue the same task when quota is available.", "桌面 Codex 已連接": "Codex desktop connected", "常駐運行中": "Bridge running", "預設跟隨 Codex，不更改桌面設定。": "Uses your current Codex settings by default.", "續用對話時，手選值須與桌面一致。": "For an existing conversation, match the desktop settings.", "模型清單讀不到；可跟隨 Codex。": "Model list unavailable. You can still use the Codex default.", "常駐未確認": "Bridge status unknown", "桌面連線未確認": "Desktop connection unknown", "正在連接本機控制台": "Connecting to the local console", "請在進階設定輸入橋密鑰": "Enter the bridge key in Advanced settings", "停止中": "Stopping", "心跳未確認": "No recent check-in", "桌面工具這次未授權": "Desktop tools not authorized for this session", "桌面 Codex 未驗證": "Codex desktop connection not verified", "此版本未回報桌面連線狀態": "Desktop connection status unavailable", "最近回傳結果中的完成數": "Completed tasks in recent results", "橋可用，控制台已鑑權": "Bridge ready · console authenticated", "橋可用，本機唯讀已連線": "Bridge ready · local read-only connected", "排程未確認": "Scheduler status unknown", "選擇已綁定項目": "Choose a linked project", "未提供任務標題": "No task title", "未命名任務": "Untitled task", "未命名項目": "Unnamed project", "排程暫停中": "Queue paused", "目前沒有": "Nothing to show", "無執行、排隊或近期結果": "No running, queued, or recent tasks", "上一頁": "Previous", "下一頁": "Next", "尚未開始": "Not started", "卡在原對話還不能接單": "Waiting for the original conversation", "卡在原對話等待逾時，需人工確認": "Conversation wait timed out; please check it", "已接到任務": "Task received", "下一步：連接原對話": "Next: connect to the original conversation", "正在連接原對話": "Connecting to the original conversation", "下一步：把任務交給 Codex": "Next: send the task to Codex", "正在將任務交給 Codex": "Sending the task to Codex", "下一步：等 Codex 開始": "Next: wait for Codex to start", "正在處理交辦事項": "Working on the task", "下一步：等橋回報進度": "Next: wait for a progress update", "可查看完整結果": "Done — full report available", "未成功": "Failed", "下一步：查看失敗原因": "Next: check why it failed", "卡住": "Blocked", "下一步：查看阻塞原因": "Next: check what is blocking it", "已取消": "Cancelled", "不用再等這筆": "This task will not run", "未受理": "Not accepted", "下一步：查看拒絕原因": "Next: check why it was declined", "待確認": "Needs review", "結果未確認": "Result not confirmed", "下一步：核對原對話和結果": "Next: check the conversation and result", "下一步：核對原對話": "Next: check the conversation", "等同工作區的前一筆收尾": "Waiting for the previous task in this workspace", "等同項目的前一筆收尾": "Waiting for the previous task in this project", "等原對話可接單": "Waiting for the original conversation", "等排程安排；目前沒有已確認的卡點": "Waiting for a scheduler slot", "耗時未知": "Elapsed time unknown", "本機自動顯示資料；派發及控制常駐仍須密鑰。": "Local status is available without a key. Sending tasks and controlling the bridge require one.", "輸入密鑰後按 Enter 或離開欄位。密鑰只保留在此頁記憶體；重試上限不在此頁修改。": "Press Enter after entering the key. The key stays in this page's memory. This page does not change retry limits.", "上下文壓縮提醒、模型與推理等級、密鑰更換都在這裡。改完自動保存。": "Choose when to be reminded to consider a new conversation.", "模型": "Model", "推理等級": "Reasoning level", "請輸入任務內容。": "Enter a task.", "輸入 Codex 桌面本機項目 ID（不建工作樹）：": "Enter the local Codex project ID (no worktree will be created):", "確認在指定桌面項目開新對話並發送？": "Start a new conversation in this desktop project and send the task?", "請先選已綁定工作區與對話的項目。": "Choose a project linked to a workspace and conversation.", "新對話建立未確認；同樣內容重試只查原請求。": "New conversation not confirmed. Retrying the same task will check the original request.", "有未結任務；請等收尾再停止。": "Tasks are still open. Wait for them to finish before stopping.", "停止常駐？需要從系統自啟入口重新開啟。": "Stop the bridge? Use the system startup entry to restart it.", "停止請求已接受": "Stop requested", "已建立：": "Created:", "已排隊：": "Queued:", "同項目已有排隊單，可合併補充或取消後重派": "This project already has queued work. You can merge or cancel it.", "要求失敗，請重試。": "The request failed. Try again."};
const langKey='muse-console-language';
let locale='en';
try{const saved=localStorage.getItem(langKey);if(saved==='zh'||saved==='en')locale=saved;}catch{}
const translate=s=>locale==='en'?(words[s]||s):s;
document.documentElement.lang=locale==='en'?'en':'zh-Hant';
const copyZh={
'Let Muse work with Codex on this computer':'你的 Muse 指揮本機 Codex，打開就能看，不用說明書',
Running:'正在跑',Queued:'排隊中',Completed:'已完成','Last check-in':'上次心跳',
'Tasks at a glance · latest 5':'現在在跑什麼 · 最新五條',
'Connect your Muse':'連接你的 Muse',
'Give your Muse this address and a one-time code. The code expires in 10 minutes.':'把地址和一次性配對碼告訴你的 Muse，配對碼 10 分鐘有效。',
'Start pairing':'開始配對','Send a task to Codex':'派一單給 Codex',
'Choose a linked project':'選擇已綁定項目','Continue this conversation':'繼續同一會話',
'Model: use Codex setting':'模型：跟隨 Codex','Reasoning: use Codex setting':'推理：跟隨 Codex',Send:'派發'
};
const $=s=>document.querySelector(s), all=s=>[...document.querySelectorAll(s)];
for(const el of all('[data-copy],.sub'))if(locale==='zh')el.textContent=copyZh[el.textContent]||el.textContent;
for(const [id,value] of [['#ben','en'],['#bzh','zh']]){
 const button=$(id);button.classList.toggle('on',locale===value);button.setAttribute('aria-pressed',String(locale===value));
 button.onclick=()=>{if(locale===value)return;try{localStorage.setItem(langKey,value);location.reload();}catch{alert(translate('儲存失敗，請重試。'));}};
}
const overview=$('.nums').closest('.card'),tasks=$('#task-list'),dispatch=$('#go').closest('.card'),title=$('#status'),nums=all('.nums b');
const [project,,modelChoice,effortChoice]=dispatch.querySelectorAll('select'),spec=$('#ta'),send=$('#go');
spec.placeholder=translate('要 Codex 做什麼，一句話說清就行');
const pairAddress=$('#pairing-address'), pairCode=$('#pairing-code');
const local=location.protocol==='http:'&&location.hostname==='127.0.0.1'&&(/* LOCAL_CONSOLE */ false || location.port==='18766');
let taskRows=[];
let credential='',busy=false,polling=false,ready=false,inflight=null,projects={};
const preferenceKey='muse-codex-dispatch-preferences';
let catalog=[], prefs={};
try{prefs=JSON.parse(localStorage.getItem(preferenceKey))||{};}catch{}
function efforts(model){return [...new Set(catalog.filter(m=>!model||m.model===model).flatMap(m=>
 (m.supportedReasoningEfforts||[]).map(e=>e.reasoningEffort).filter(Boolean)))];}
function renderEfforts(){
 const available=efforts(modelChoice.value);
 effortChoice.replaceChildren(new Option(translate('推理：跟隨 Codex'),''),...available.map(e=>new Option(e,e)));
 effortChoice.value=available.includes(prefs.effort)?prefs.effort:'';
}
function savePreferences(){prefs={model:modelChoice.value,effort:effortChoice.value};try{localStorage.setItem(preferenceKey,JSON.stringify(prefs));}catch{}}
modelChoice.onchange=()=>{renderEfforts();savePreferences();};effortChoice.onchange=savePreferences;
async function loadModels(){
 try{
  let items=[],cursor=null;
  do{const page=await api('/models'+(cursor?'?cursor='+encodeURIComponent(cursor):''));items.push(...page.data);cursor=page.nextCursor;}while(cursor);
  catalog=items.filter(m=>typeof m.model==='string'&&!m.hidden);
  modelChoice.replaceChildren(new Option(translate('模型：跟隨 Codex'),''),...catalog.map(m=>new Option(m.displayName||m.model,m.model)));
  modelChoice.value=catalog.some(m=>m.model===prefs.model)?prefs.model:'';renderEfforts();
 }catch{/* A missing model list leaves the Codex defaults available. */}
}
function buttons(){send.disabled=busy||(!ready&&!!credential);for(const id of ['pause','resume','stop'])$('#'+id).disabled=!ready||busy||!credential;}
function unknown(message){ready=false;title.textContent=message;overview.querySelector('.dot').hidden=true;for(const n of nums)n.textContent='—';for(const row of tasks.querySelectorAll('.row'))row.remove();buttons();}
unknown(local?translate('正在連接本機控制台'):(locale==='en'?'Bridge status unknown':'常駐未確認'));
const pairingNew=$('#pair');
const copy=(en,zh)=>locale==='en'?en:zh;
const pairingHelp=pairAddress.previousElementSibling;
const noPairingHelp=pairingHelp.textContent;
const stopped=()=>copy('Bridge stopped','橋已停止');
function showPairing(x){
 pairAddress.textContent=x.api_address||translate('連線地址暫不可用');
 pairingHelp.textContent=x.code?copy('Give your Muse this address and code. Expires in 10 minutes.','把地址和配對碼告訴你的 Muse，10 分鐘有效。'):noPairingHelp;
 pairingNew.textContent=x.connected?copy('Start a new pairing','重新配對'):copy('Start pairing','開始配對');
 pairingNew.hidden=!local;
 if(x.connected&&!x.code){
  pairingHelp.textContent=copy('After pairing again, update Muse to use the new key. The old connection will stop working when the old key is revoked.','重新配對後，請讓 Muse 使用新密鑰。舊密鑰撤銷後，舊連接就會失效。');
  pairCode.textContent=copy('Muse connected','Muse 已連接');
  return;
 }
 if(x.expired){pairCode.textContent=copy('Code expired — start a new pairing','配對碼已過期，重新開始配對');return;}
 if(x.code){pairCode.textContent=translate('配對碼：')+' '+x.code;}
 else{pairCode.textContent='';}
}
async function refreshPairing(){try{showPairing(await api('/pairing'));}catch{pairCode.textContent=translate('配對狀態暫不可用');}}
pairingNew.hidden=!local;
if(local){pairingNew.onclick=async()=>{pairingNew.disabled=true;try{await api('/pairing/new',{});showPairing(await api('/pairing'));}catch(e){pairCode.textContent=e.message;}finally{pairingNew.disabled=false;}};refreshPairing();setInterval(refreshPairing,3000);}
async function api(path, body, id){
 const headers=credential&&!path.startsWith('/pairing')?{Authorization:'Bearer '+credential}:{'X-Muse-Console':'local-read'};if(body)headers['Content-Type']='application/json';if(id)headers['Idempotency-Key']=id;
 const r=await fetch(path,{method:body?'POST':'GET',headers,body:body?JSON.stringify(body):undefined,cache:'no-store',signal:AbortSignal.timeout(8000)});
 const data=await r.json();if(!r.ok)throw Error(locale==='en'?('Request failed (HTTP '+r.status+').'):(data.error||('HTTP '+r.status)));return data;
}
function row(badge,name,text){
 const item=document.createElement('div');item.className='row';const b=document.createElement('span');b.className='pill';b.textContent=badge;
 const main=document.createElement('div');const t=document.createElement('div'),d=document.createElement('div');t.className='t';d.className='muted';t.textContent=name;d.textContent=text;main.append(t,d);item.append(main);if(badge)item.append(b);tasks.append(item);
}
const stages={
  'waiting_quota':[translate('等額度恢復'),translate('橋會定時檢查，額度恢復後接著原任務')],'等額度恢復':[translate('等額度恢復'),translate('橋會定時檢查，額度恢復後接著原任務')],
 'task/claimed':['已接到任務','下一步：連接原對話'],
 'thread/native_queued':['已排隊等桌面','桌面尚未開始這筆任務'],
 'task/connecting':['正在連接原對話','下一步：把任務交給 Codex'],
 'turn/starting':['正在將任務交給 Codex','下一步：等 Codex 開始'],
 'turn/started':[translate('執行中'),''],
 'thread/writer_wait':['尚未開始','卡在原對話還不能接單'],
 'thread/writer_attention':['尚未開始','卡在原對話等待逾時，需人工確認']
};
const outcomes={done:[translate('已完成'),'可查看完整結果'],failed:['未成功','下一步：查看失敗原因'],blocked:['卡住','下一步：查看阻塞原因'],cancelled:['已取消','不用再等這筆'],rejected:['未受理','下一步：查看拒絕原因'],attention:['待確認','下一步：核對原對話和結果']};
function elapsed(start){const n=Math.floor((Date.now()-Date.parse(start))/1000);return n<0||!Number.isFinite(n)?translate('耗時未知'):locale==='en'?(n>=60?Math.floor(n/60)+'m '+n%60+'s':n+'s'):n>=60?'已跑 '+Math.floor(n/60)+' 分 '+n%60+' 秒':'已跑 '+n+' 秒';}
function projectName(t){const v=t.project||t.request?.project;return typeof v==='string'&&v.trim()&&!/[\\/]/.test(v)?v:translate('未命名項目');}
function waitReason(t){if(t.blockers?.some(b=>b.reason==='effects_unreconciled'))return copy('Waiting for earlier work to be verified','等確認前一筆是否已產生外部效果；不重跑');const scopes=new Set((t.blockers||[]).map(v=>v.scope));if(scopes.has('workspace'))return translate('等同工作區的前一筆收尾');if(scopes.has('project')||scopes.has('project_binding'))return translate('等同項目的前一筆收尾');if(scopes.has('session'))return translate('等原對話可接單');return translate('等排程安排；目前沒有已確認的卡點');}
function renderTaskPage(){
 for(const n of tasks.querySelectorAll('.row'))n.remove();
 for(const entry of taskRows.sort((a,b)=>b.time-a.time).slice(0,5))row(...entry.copy);
}
async function refresh(){
 if((!credential&&!local)||polling)return;polling=true;
 try{
  const [s,r,p]=await Promise.all([api('/status'),api('/results'),api('/projects')]);
  const age=(Date.now()-Date.parse(s.heartbeat?.time))/1000, alive=s.heartbeat?.scheduler_alive===true&&age>=-5&&age<15;
  const schedulerState=s.heartbeat?.scheduler_state, schedulerReady=alive&&schedulerState==='scanning';
  const stalled=alive&&(schedulerState==='stalled'||schedulerState==='degraded');
  const blocked=s.queue.some(t=>t.blockers?.some(b=>b.reason==='effects_unreconciled'));
  const banner=document.querySelector('#update-banner');banner.hidden=!s.update_available;banner.replaceChildren();if(s.update_available&&s.update_url){const link=document.createElement('a');link.href=s.update_url;link.target='_blank';link.rel='noopener';link.textContent=locale==='en'?'A new version is available — Muse will tell you and guide you through updating':'有新版本，Muse 會告訴你並帶你更新';banner.append(link);}
  title.textContent=s.stopping||s.heartbeat?.scheduler_alive===false?stopped():stalled?copy('Scheduler is not making progress','排程器未正常前進，請查看狀態'):blocked?copy('Queue blocked by earlier unverified work','佇列被前單的未對帳結果擋住'):schedulerReady?(s.desktop_tools?.verified_connected===true?copy('Bridge ready · Codex desktop connected','橋可用 · 桌面 Codex 已連接'):copy('Bridge running · Codex desktop not connected yet','橋運行中 · 桌面 Codex 尚未連接')):translate('排程未確認');overview.querySelector('.dot').hidden=!schedulerReady||blocked||s.stopping;
  nums[0].textContent=s.running.length;nums[1].textContent=s.queue.length;nums[2].textContent=r.results.filter(t=>t.status==='done').length;nums[2].title=translate('最近回傳結果中的完成數');nums[3].textContent=Number.isFinite(Date.parse(s.heartbeat?.time))?new Date(s.heartbeat.time).toLocaleTimeString(locale==='en'?'en-US':'zh-TW',{hour:'2-digit',minute:'2-digit',second:'2-digit'}):'—';
  taskRows=[];
  const add=(time,...copy)=>taskRows.push({time:Date.parse(time)||0,copy});
  const active=[...s.running,...(s.waiting||[])];
  const activeIds=new Set(active.map(t=>t.task_id));
  for(const t of active){
   const [doing,next]=stages[t.status==='waiting_quota'?'waiting_quota':t.stage]?.map(translate)||(t.status==='waiting_writer'||t.status==='writer_attention'?[translate('尚未開始'),translate('卡在原對話還不能接單')]:[translate('正在處理交辦事項'),translate('下一步：等橋回報進度')]);
   const started=t.started_at||t.time;
   const quota=t.status==='waiting_quota',running=t.stage==='turn/started'&&!quota;
   const badge=running?copy('Running · ','正在跑 · ')+elapsed(started):doing;
   add(t.time||t.started_at,badge,[projectName(t),t.display_title||translate('未提供任務標題')].join(' · '),quota?copy('Codex quota used up — waiting, will resume automatically','Codex 額度用完，等待恢復後自動續跑'):next);
  }
  for(const t of s.queue)if(!activeIds.has(t.task_id))add(t.accepted_at,copy('Queued · position '+t.position,'排隊中 · 第 '+t.position+' 位'),[projectName(t),t.display_title||translate('未命名任務')].join(' · '),s.paused?translate('排程暫停中'):waitReason(t));
  const recent=[...r.results].sort((a,b)=>String(b.finished_at||b.completed_at||b.time||b.file).localeCompare(String(a.finished_at||a.completed_at||a.time||a.file))).slice(0,5);
  for(const t of recent){const [label,next]=outcomes[t.status]?.map(translate)||[translate('結果未確認'),translate('下一步：核對原對話')];add(t.finished_at||t.completed_at||t.time,label,projectName(t),t.status==='done'&&t.report?copy('Done — full report available','交辦事項已完成，可查看完整結果'):t.status==='failed'&&t.delivery_confirmed===true?copy('Failed — Muse has the details','失敗了，詳情已回報 Muse'):t.status==='done'?'':next);}
  if(!taskRows.length)add(null,'',copy('Nothing running. Tell Muse what you need.','沒有在跑的任務，跟 Muse 說你要什麼。'),'');
  renderTaskPage();
  projects=p.projects||{};const old=project.value;const names=Object.keys(projects).filter(n=>projects[n].workspace&&projects[n].thread_id);
  project.replaceChildren(new Option(translate('選擇已綁定項目'),''),...names.map(n=>new Option(n,n)));if(names.includes(old))project.value=old;
  $('#limits').textContent=copy('Parallel projects','並行項目數')+' · '+(s.slots??'—')+' / '+copy('Auto-retry limit · Not reported','自動重試上限 · 未回報');
  ready=true;buttons();
 }catch(e){unknown(e.message);}finally{polling=false;}
}
function uuid(){return Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');}
async function action(fn){if(!ready||busy)return;busy=true;buttons();try{await fn();}catch(e){alert(e.message);}finally{busy=false;buttons();refresh();}}
const auth=$('#auth'), secret=$('#bridge-key');
$('#key-label').textContent=locale==='en'?'Bridge key':'橋密鑰';
$('#key-cancel').textContent=locale==='en'?'Cancel':'取消';
$('#key-ok').textContent=locale==='en'?'Connect':'連線';
function askForKey(){
 return new Promise(resolve=>{
  auth.returnValue='';
  auth.addEventListener('close',()=>{
   const value=auth.returnValue==='ok'?secret.value.trim():'';
   secret.value='';resolve(value);
  },{once:true});
  auth.showModal();secret.focus();
 });
}
send.onclick=async()=>{
 if(!credential){
  if(auth.open)return;
  const entered=await askForKey();
  if(!entered?.trim())return;
  credential=entered.trim();
  try{await api('/status');}catch(e){credential='';alert(e.message);return;}
  await loadModels();
  if(!local)loadReminder();
  if(!ready)await refresh();
  return;
 }
 return action(async()=>{
 const target=projects[project.value], text=spec.value.trim();if(!text)throw Error(translate('請輸入任務內容。'));
 const path='/task';
 if(!target)throw Error(translate('請先選已綁定工作區與對話的項目。'));
 const body={project:project.value,workspace:target.workspace,thread_id:target.thread_id,mode:'existing',desktop_only:true,model:modelChoice.value||null,effort:effortChoice.value||null,spec:text};
 const fingerprint=JSON.stringify(body);
 if(inflight?.fingerprint!==fingerprint)inflight={fingerprint,id:uuid()};
 const result=await api(path,body,inflight.id);
 spec.value='';inflight=null;
 alert(result.merge_hint?translate('同項目已有排隊單，可合併補充或取消後重派'):translate('已排隊：')+' '+result.queued);
 });
};
for(const [id,label] of Object.entries({pause:copy('Pause','暫停'),resume:copy('Resume','恢復'),stop:copy('Stop','停止'),advanced:copy('Advanced','進階設定')}))$('#'+id).textContent=label;
$('#pause').onclick=()=>action(()=>api('/pause',{}));
$('#resume').onclick=()=>action(()=>api('/resume',{}));
$('#stop').onclick=()=>action(async()=>{if(confirm(translate('停止常駐？需要從系統自啟入口重新開啟。')))await api('/stop',{idle_only:true});});
const reminder=$('#reminder');
reminder.setAttribute('aria-label',copy('Conversation reminders','換窗提醒'));
async function loadReminder(){
 reminder.disabled=true;
 try{
  const {settings}=await api('/context/settings');
  const values=[5,10,15,20];
  reminder.replaceChildren(...values.map(n=>new Option(copy('Remind me after '+n+' compactions','壓縮 '+n+' 次後提醒換窗'),n)),new Option(copy('Off','不提醒'),'0'));
  if(settings.enabled&&(settings.thresholds!==null||!values.includes(settings.interval)))reminder.prepend(new Option(translate('目前使用自訂門檻'),''));
  reminder.value=!settings.enabled?'0':settings.thresholds===null&&values.includes(settings.interval)?String(settings.interval):'';
  reminder.disabled=false;
 }catch{reminder.replaceChildren(new Option(translate('未能讀取換窗提醒設定。'),''));}
}
reminder.onchange=async()=>{
 if(!reminder.value)return;
 const n=Number(reminder.value);reminder.disabled=true;
 try{await api('/context/settings',n?{enabled:true,interval:n,strong_at:n===5?10:n,thresholds:null}:{enabled:false});}
 catch{alert(translate('儲存失敗，請重試。'));}
 await loadReminder();
};
if(local)loadReminder();
refresh();setInterval(refresh,2000);
</script></body></html>'''
