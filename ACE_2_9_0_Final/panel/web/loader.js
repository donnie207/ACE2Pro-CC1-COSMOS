// ACE dual frontend panel 2.9.0
(()=>{'use strict';
// Extend the live native AFC widget; never clone its lane controls or Vue events.
if(window.__aceNative34)return;window.__aceNative34=true;
const isMainsail=document.documentElement.dataset.aceFrontend==='mainsail';
const q=(s,r=document)=>r.querySelector(s), qa=(s,r=document)=>[...r.querySelectorAll(s)], node=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e};
const ACE2_MAX_SPEED=100, aceSpeedKeys=new Set(['feed_speed','retract_speed','load_approach_speed']);
const safe=x=>typeof x==='string'&&/^[A-Za-z0-9_-]+$/.test(x), norm=x=>x.trim().replace(/\s+/g,' ').toUpperCase();
let printerState=null, status={}, names=[], ready=false, fresh=0, busy=false, polling=null, card=null, extras=null, dialog=null, mode='', selected='', selectedLane='', snapshot='', settingsSession=null, settingsDraft=null, fields=new Map(), menuList=null, hiddenRows=new Set(), lastSignature='', menuSignature='', progress=null, msg='', nativeTitle=null;
const de=()=>{const locale=fluiddLocale();if(locale)return /^de(?:[-_]|$)/i.test(locale);const titles=qa('.collapsable-card-title .font-weight-light,.v-card__title .font-weight-light').map(x=>norm(x.textContent));if(titles.some(x=>['DRUCKKOPF','TEMPERATUREN','KAMERAS','KONSOLE','AUFTRÄGE'].includes(x)))return true;if(titles.some(x=>['TOOLHEAD','TEMPERATURES','CAMERAS','CONSOLE','JOBS'].includes(x)))return false;return /^de(?:[-_]|$)/i.test(document.documentElement.lang||'');};
const tr=(d,e)=>de()?d:e;
// Native ACE2 status adapter. Do not synthesize safety/capability flags.
const nativeUnit=n=>n.startsWith('AFC_ACE2 ')&&safe(n.slice(9));
const un=n=>n.slice(9);
function nativeStatus(raw){
 const current=raw.ace_connected===true&&raw.ace_status_stale===false&&typeof raw.ace_status_age==='number'&&Number.isFinite(raw.ace_status_age)&&raw.ace_status_age>=0;
 return {connected:current,panel_protocol:'ace2',ace:{temp:current?raw.ace_temp:null,humidity:current?raw.ace_humidity:null,dryer:{status:current?raw.ace_dryer:null,target_temp:current?raw.ace_dryer_target:null,remain_time:current?raw.ace_dryer_remain:null}}};
}
function calibrationUnit(n){
 const raw=status[n]||{},u=nativeStatus(raw),p=status.ace2_cc1||{};
 const h=Array.isArray(raw.hubs)&&raw.hubs.length===1?status['AFC_hub '+raw.hubs[0]]:null;
 const e=Array.isArray(raw.extruders)&&raw.extruders.length===1?status['AFC_extruder '+raw.extruders[0]]:null;
 const active=p.activation==='active'&&p.unit===un(n);
 return {...u,lanes:Array.isArray(raw.lanes)?raw.lanes:[],panel_sensors:{hub:h?.state,tool:e?.tool_start_status},panel_bowden:h?.afc_bowden_length,panel_calibration:active?p.calibration:null,panel_supply:active?p.supply_calibration:null,panel_park_calibrate_supported:active,panel_vendor_supported:active&&p.vendor_edit_supported===true,panel_settings_supported:active,panel_settings:active?p.settings:null,panel_settings_values:active?p.settings_values:null,panel_feed_info:active&&u.connected?p.encoder:null,panel_encoder_diagnostic:active&&u.connected?p.encoder_diagnostic:null};
}
// CMD76 counters are never live. Keep timeouts distinct from missing data.
function encoderMessages(rows,d){
 const messages=[];
 if(d.state==='timeout')messages.push(tr('Letzter CMD76-Abruf: keine Antwort (Zeitüberschreitung).','Last CMD76 request: no reply (timeout).'));
 if(d.state==='error')messages.push(tr('Letzter Diagnoseabruf fehlgeschlagen.','Last diagnostic request failed.'));
 if(!rows.length)messages.push(tr('Keine bestätigten Messwerte in dieser Verbindung.','No verified readings in this connection session.'));
 else messages.push(d.source==='operation'?tr('Letzte bestätigte CMD76-Werte aus einem Bewegungsvorgang (ggf. Zwischenwerte).','Last verified CMD76 sample from an operation (may be intermediate).'):tr('Zuletzt bestätigte CMD76-Werte (Momentaufnahme, keine Live-Messung).','Last verified CMD76 readings (snapshot, not a live measurement).'));
 return messages;
}
const units=()=>names.filter(nativeUnit), unit=n=>calibrationUnit(n), valid=()=>ready&&Date.now()-fresh<7000&&(!isMainsail||mainsailLocal(card)), connected=()=>units().filter(n=>unit(n).connected), single=()=>false;
// Native AFC advertises all configured units, including non-ACE units.
// Fail open (retain stock actions) if identity, coverage or data is uncertain.
function aceOnlyMenu(){
 const a=status.AFC||{},ns=units();
 if(!valid()||ns.length!==1||!Array.isArray(a.units)||a.units.length!==1)return false;
 const n=ns[0],u=unit(n);
 return a.units[0]==='ACE2 '+un(n)&&u.panel_settings_supported===true&&Array.isArray(u.panel_settings_values)&&u.panel_settings_values.length>0&&u.lanes.length>0&&Array.isArray(a.lanes)&&a.lanes.length===u.lanes.length&&new Set(a.lanes).size===u.lanes.length&&a.lanes.every(l=>u.lanes.includes(l));
}
const dialogUnits=m=>m==='settings'?units().filter(n=>supports(n,m)):connected().filter(n=>supports(n,m));
const hybrid=()=>connected().filter(n=>unit(n).panel_hybrid&&unit(n).panel_protocol==='ace2'), idle=()=>valid()&&status.print_stats&&['standby','complete','cancelled','error'].includes(status.print_stats.state)&&status.idle_timeout&&status.idle_timeout.state!=='Printing'&&status.AFC&&!status.AFC.in_toolchange&&!status.AFC.error_state;
const safeIdle=(n,ignoreBusy=false)=>idle()&&(!busy||ignoreBusy)&&unit(n).connected&&!unit(n).panel_busy&&!unit(n).panel_monitor_only&&!status.AFC.bypass_state;
// Read-only encoder requests may inspect a failed AFC transaction. The backend
// independently requires an exclusive operation and fresh stationary CMD6.
const encoderAllowed=n=>valid()&&!busy&&unit(n).connected&&!unit(n).panel_busy&&!unit(n).panel_monitor_only&&status.AFC&&status.AFC.in_toolchange!==true&&!status.AFC.bypass_state&&status.pause_resume?.is_paused===false&&['standby','complete','cancelled','error'].includes(status.print_stats?.state)&&!!status.idle_timeout&&status.idle_timeout.state!=='Printing'&&supports(n,'encoder');
const clear=n=>!calibrationBlock(n,false);
// dev48: show recovery even when the healthy-unloaded gate is false. The
// driver owns the entire checked, no-motion transaction; no native UNSET chain.
const parkClear=v=>v===false||v===0;
function parkPlan(n,lane=selectedLane){
 const a=status.AFC||{},raw=status[n]||{},u=unit(n),p=status.ace2_cc1||{},r=p.park_recovery;
 const no=reason=>({reason,loaded:false,failure:false});
 if(!supports(n,'park')||units().length!==1||!valid()||!u.connected)return no('connection_changed');
 if(r?.supported!==true||typeof r.in_toolchange!=='boolean'||typeof r.operation_active!=='boolean')return no('recovery_version');
 if(status.pause_resume?.is_paused!==false)return no('paused');
 if(!['standby','complete','cancelled','error'].includes(status.print_stats?.state)||!['Idle','Ready'].includes(status.idle_timeout?.state))return no('printing');
 if(a.bypass_state!==false)return no('bypass');
 if(r.operation_active||a.next_lane!==null||p.supply_calibration?.state||p.calibration_activity?.state==='running'||raw.ace_status!=='ready'||raw.ace_action!=='')return no('operation_active');
 if(p.calibration_state==='applied'||u.panel_calibration?.state==='applied'||u.panel_settings?.state==='applied')return no('restart_required');
 if(!Array.isArray(raw.hubs)||raw.hubs.length!==1||!Array.isArray(raw.extruders)||raw.extruders.length!==1||u.lanes.length!==4||!Array.isArray(a.lanes)||a.lanes.length!==u.lanes.length||new Set(a.lanes).size!==u.lanes.length||!a.lanes.every(l=>u.lanes.includes(l)))return no('failure_recovery_not_safe');
 const l=status['AFC_lane '+lane];
 if(!safe(lane)||!u.lanes.includes(lane)||l?.prep!==true)return no('failure_recovery_not_safe');
 if(!parkClear(u.panel_sensors.hub)||!parkClear(u.panel_sensors.tool))return no('sensor_unavailable');
 if(typeof a.error_state!=='boolean'||typeof a.position_saved!=='boolean'||!['Idle','Error'].includes(a.current_state))return no('failure_recovery_not_safe');
 const e=status['AFC_extruder '+raw.extruders[0]];
 // A partly cleared target is recoverable; no unrelated lane may own the path.
 if(![null,lane].includes(a.current_load)||![null,lane].includes(e?.lane_loaded)||![null,lane].includes(a.current_lane)||u.lanes.some(x=>typeof status['AFC_lane '+x]?.tool_loaded!=='boolean'||(x!==lane&&status['AFC_lane '+x].tool_loaded)))return no('loaded_recovery_not_safe');
 const loaded=a.current_load===lane||e.lane_loaded===lane||l.tool_loaded;
 const failure=a.error_state||a.position_saved||a.current_state==='Error'||r.in_toolchange||a.current_lane===lane||['None','Error','Tool Loading','Tool Unloading','Tooled','Tool Loaded'].includes(l.status);
 return {reason:'',loaded,failure};
}
const parkBase=n=>!busy&&!parkPlan(n).reason;
const parkRecovery=n=>{const p=parkPlan(n);return !p.reason&&(p.loaded||p.failure);};
const parkConfirmed=n=>!!q('#ace-native-tail',dialog)?.checked;
const parkAllowed=n=>!!(parkBase(n)&&parkConfirmed(n)&&(!parkRecovery(n)||q('#ace-native-recover',dialog)?.checked));
// One mutation only. A timeout is not retried; show the current state instead.
async function executePark(n,lane,expected,recover,check,send,reload){
 const read=()=>{if(!check())throw Error(tr('Druckerzustand geändert. Parkposition erneut prüfen.','Printer state changed. Recheck park position.'));const p=parkPlan(n,lane);if(p.reason)throw Error(parkReasonLabel(p.reason));return p;};
 await reload();let p=read();if(JSON.stringify(p)!==JSON.stringify(expected))throw Error(tr('AFC-Zustand geändert. Erneut bestätigen.','AFC state changed. Confirm again.'));
 if((p.loaded||p.failure)&&!recover)throw Error(tr('AFC-Rücksetzung separat bestätigen.','Confirm AFC reset separately.'));
 await send(`CC_ACE_CONFIRM_PARK UNIT=${un(n)} LANE=${lane} PARKED=1${recover?' RECOVER=1':''}`);
 await reload();p=read();if(p.loaded||p.failure||status['AFC_lane '+lane]?.loaded_to_hub!==true)throw Error(tr('Parkbestätigung nicht verifiziert.','Park acknowledgement not verified.'));
}
async function refreshPark(){if(polling)await polling;await refresh();}
async function performPark(n,lane,expected,opened){
 if(busy||!parkAllowed(n))return;
 const recover=!!q('#ace-native-recover',opened)?.checked;
 busy=true;msg=tr('Parkposition wird bestätigt…','Confirming park position…');updateDialog();renderExtras(true);renderBypass();
 try{
  await executePark(n,lane,expected,recover,()=>dialog===opened&&selected===n&&selectedLane===lane&&opened.open&&parkConfirmed(n)&&!!q('#ace-native-recover',opened)?.checked===recover,script=>api('/printer/gcode/script',{script}),refreshPark);
  msg='OK';opened.close();
 }catch(e){msg=String(e.message||e);}
 finally{await refreshPark();busy=false;if(dialog===opened){for(const x of qa('#ace-native-tail,#ace-native-recover',opened))x.checked=false;}updateDialog();renderExtras(true);renderBypass();}
}
const parkReasonLabel=r=>{const labels={recovery_version:['Wiederherstellung nicht verfügbar. Panel und Treiber prüfen.','Recovery unavailable. Check panel and driver.'],printer_shutdown:['Drucker nicht bereit.','Printer not ready.'],monitor_only:['Überwachungsmodus aktiv.','Monitor-only mode active.'],printing:['Druck läuft.','Print active.'],paused:['Drucker pausiert.','Printer paused.'],printer_moving:['Drucker bewegt sich.','Printer moving.'],bypass:['Bypass aktiv.','Bypass active.'],feed_assist:['Feed Assist aktiv.','Feed assist active.'],reload_pending:['Nachladen ausstehend.','Reload pending.'],early_feed_pending:['Early Feed ausstehend.','Early feed pending.'],other_tail_pending:['Restfilament einer anderen Spur.','Tail pending on another lane.'],other_path_owner:['Filamentpfad gehört einer anderen Spur.','Path owned by another lane.'],other_retract_pending:['Rückzug einer anderen Spur ausstehend.','Retract pending on another lane.'],sensor_unavailable:['Sensor nicht verfügbar.','Sensor unavailable.'],hub_occupied:['Hub belegt.','Hub occupied.'],toolhead_occupied:['Toolhead belegt.','Toolhead occupied.'],connection_changed:['ACE-Verbindung nicht bereit.','ACE connection unavailable.'],restart_required:['Neustart nach Konfigurationsänderung erforderlich.','Restart required after configuration change.'],failure_recovery_not_safe:['AFC-Fehler kann für diese Spur nicht sicher zurückgesetzt werden.','AFC failure cannot safely be reset for this lane.'],loaded_recovery_not_safe:['Geladene Spur stimmt nicht überein.','Loaded lane does not match.'],afc_reset_required:['AFC-Zustand muss zurückgesetzt werden.','AFC state requires reset.'],operation_active:['ACE-Befehl läuft.','ACE operation active.'],'ACE not idle/slot not ready':['ACE nicht im Leerlauf oder Spur nicht bereit.','ACE not idle or lane not ready.'],'internal sensor clear':['Interner Filamentsensor frei.','Internal filament sensor clear.'],'AFC state changed':['AFC-Zustand hat sich geändert.','AFC state changed.'],'toolhead still registered loaded':['Toolhead noch als geladen registriert.','Toolhead still registered loaded.']};return r?(labels[r]?tr(...labels[r]):String(r).slice(0,240)):'';};
const parkReason=n=>parkReasonLabel(parkPlan(n)?.reason);
function blockedReason(n,g){if(g==='calibrate'){const blocked=calibrationBlock(n,false);if(blocked)return blocked;if(unit(n).panel_calibration?.state==='applied')return tr('Klipper zuerst neu starten.','Restart Klipper first.');return calibrationStart(n,selectedLane)?'':tr('Filamentspur nicht bereit.','Filament lane not ready.');}const u=unit(n),a=status.AFC||{},s=u.panel_sensors||{};if(busy)return tr('Ein Befehl läuft.','A command is running.');if(!valid()||!u.connected)return tr('Keine aktuelle ACE-Verbindung.','No current ACE connection.');if(g==='idle'){if(status.pause_resume?.is_paused!==false)return tr('Drucker darf nicht pausiert sein.','Printer must not be paused.');if(!supports(n,'encoder'))return tr('Encoderdiagnose nicht verfügbar.','Encoder diagnostics unavailable.');}if(g==='park'){if(!status['AFC_lane '+selectedLane]?.prep)return tr('Filamentspur nicht bereit.','Filament lane not ready.');if(!parkClear(s.hub)||!parkClear(s.tool))return tr('Sensoren müssen frei sein: ','Sensors must be clear: ')+`Hub: ${sensor(s.hub)} · Toolhead: ${sensor(s.tool)}`;if(!supports(n,'park'))return tr('CC1-Erweiterung nicht aktiv.','CC1 extension not active.');if(parkReason(n))return parkReason(n);if(!parkBase(n))return tr('Drucker muss entladen und im fehlerfreien Leerlauf sein.','Printer must be unloaded, idle and free of errors.');if(!parkConfirmed(n))return tr('Physische Parkposition bestätigen.','Confirm physical park position.');if(parkRecovery(n)&&!q('#ace-native-recover',dialog)?.checked)return tr('AFC-Rücksetzung separat bestätigen.','Confirm AFC reset separately.');return parkAllowed(n)?'':tr('Parkposition nicht verfügbar.','Park acknowledgement unavailable.');}if(!status.print_stats||!['standby','complete','cancelled','error'].includes(status.print_stats.state)||!status.idle_timeout||status.idle_timeout.state==='Printing')return tr('Drucker muss im Leerlauf sein.','Printer must be idle.');if(a.in_toolchange||u.panel_busy)return tr('Filamentbewegung oder Werkzeugwechsel läuft.','Filament movement or tool change in progress.');if(g!=='park'&&g!=='idle'&&a.error_state)return tr('AFC-Fehlerstatus zuerst beheben.','Resolve AFC error first.');if(!status.AFC||u.panel_monitor_only||a.bypass_state)return tr('AFC muss verfügbar und Bypass aus sein.','AFC must be available and bypass off.');if(g!=='idle'){if(g==='park'&&!u.panel_park_recovery&&u.panel_protocol!=='ace1')return tr('Hybrid-Treiber 2.8.4 erforderlich.','Hybrid driver 2.8.4 required.');if(a.current_load){if(g!=='park'||!parkRecovery(n))return tr('Toolhead zuerst entladen.','Unload the toolhead first.');if(a.error_state)return tr('AFC-Fehlerstatus zuerst beheben.','Resolve AFC error first.');if(!parkConfirmed(n))return tr('Physische Parkposition bestätigen.','Confirm physical park position.');}if(s.hub!==false||s.tool!==false)return tr('Sensoren müssen frei sein: ','Sensors must be clear: ')+`Hub: ${sensor(s.hub)} · Toolhead: ${sensor(s.tool)}`;if((g==='park'||g==='calibrate')&&!status['AFC_lane '+selectedLane]?.prep)return tr('Filamentspur nicht bereit.','Filament lane not ready.');}return '';}
function guardHint(b,g){const reason=blockedReason(selected,g);b.title=reason;let h=b.parentElement?.querySelector(':scope > [data-ace-hint="'+g+'"]');if(!h&&b.parentElement){h=node('small',undefined,'ace-native-hint');h.dataset.aceHint=g;h.setAttribute('role','status');b.parentElement.append(h);}if(h){setText(h,reason);h.hidden=!reason;}}
// ACE2 native DRY_STATES; retain legacy aliases for compatibility.
const dryerState=n=>{const d=String(unit(n).ace?.dryer?.status||'').trim().toLowerCase();return ['stop','stopped','idle'].includes(d)?'idle':['starting','keeping','stopping','ptc_error','ntc_error'].includes(d)?d:['drying','running'].includes(d)?'keeping':'unknown';};
const dryerAllowed=(n,action)=>valid()&&!busy&&unit(n).connected&&(action==='start'?dryerState(n)==='idle':action==='stop'&&['starting','keeping','ptc_error','ntc_error'].includes(dryerState(n)));
const dryerText=n=>{const d=unit(n).ace?.dryer||{},state=dryerState(n),seconds=Number(d.remain_time),labels={idle:['Standby','Standby'],starting:['Heizt auf','Heating up'],keeping:['Trocknet','Drying'],stopping:['Schaltet ab','Stopping'],ptc_error:['Heizungsfehler','Heater error'],ntc_error:['Temperatursensorfehler','Temperature sensor error'],unknown:['Unbekannt','Unknown']};return tr(...labels[state])+' · '+format(d.target_temp)+' °C · '+tr('Restzeit','Remaining')+': '+(d.remain_time==null||!Number.isFinite(seconds)||seconds<0?'—':Math.ceil(seconds/60)+' min');};
async function restartPanel(script,guard){const target=dialog;const ok=await run(script,guard);if(ok&&dialog===target&&target?.open)target.close();}
// Only the two calibrated movement dialogs are enabled; remaining legacy actions stay disabled.
const supports=(n,m)=>nativeUnit(n)&&(m==='vendor'?unit(n).panel_vendor_supported===true:m==='supply'?unit(n).panel_supply?.supported===true:['park_calibration','calibration','settings','encoder','park'].includes(m)&&unit(n).panel_park_calibrate_supported===true);
function calibrationBlock(n,allowLoaded,ignoreBusy=false,allowSupply=false){
 const a=status.AFC||{},raw=status[n]||{},u=unit(n);
 if(!supports(n,'calibration')||units().length!==1||!valid()||!u.connected)return tr('Keine aktuelle ACE-Verbindung.','No current ACE connection.');
 if(!allowSupply&&status.ace2_cc1?.supply_calibration?.state)return tr('Zuführlängen-Kalibrierung zuerst abschließen.','Complete supply length calibration first.');
 if(status.ace2_cc1?.calibration_activity?.state==='running')return tr('Kalibrierung läuft.','Calibration running.');
 if(!safeIdle(n,ignoreBusy)||status.pause_resume?.is_paused!==false||a.current_state!=='Idle'||a.error_state!==false||a.position_saved!==false||a.next_lane||a.bypass_state!==false)return tr('Drucker muss im fehlerfreien Leerlauf sein, Bypass aus.','Printer must be idle and free of errors, bypass off.');
 if(!Array.isArray(raw.hubs)||raw.hubs.length!==1||!Array.isArray(raw.extruders)||raw.extruders.length!==1||!u.lanes.length||!Array.isArray(a.lanes)||a.lanes.length!==u.lanes.length||!a.lanes.every(l=>u.lanes.includes(l)))return tr('ACE-Zuordnung unklar.','ACE mapping uncertain.');
 const e=status['AFC_extruder '+raw.extruders[0]],l=a.current_load;
 if(l!==null&&(!allowLoaded||!safe(l)||!u.lanes.includes(l)||status['AFC_lane '+l]?.prep!==true))return tr('Geladene Spur prüfen.','Check loaded lane.');
 if(e?.lane_loaded!==l||u.panel_sensors.hub!==(l!==null)||u.panel_sensors.tool!==(l!==null))return tr('Filamentweg prüfen.','Inspect filament path.');
 return '';
}
const calibrationStart=(n,l)=>clear(n)&&unit(n).panel_calibration?.state!=='applied'&&safe(l)&&unit(n).lanes.includes(l)&&status['AFC_lane '+l]?.prep===true;
const calibrationApply=(n,id)=>clear(n)&&safe(id)&&unit(n).panel_calibration?.id===id&&unit(n).panel_calibration.state==='ready'&&unit(n).panel_calibration.save_available===true&&calibrationStart(n,unit(n).panel_calibration.lane);
const calibrationRestart=(n,id)=>clear(n)&&safe(id)&&unit(n).panel_calibration?.id===id&&unit(n).panel_calibration.state==='applied';
function shortError(value,fallback){const text=typeof value==='string'?value:'';const lines=text.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);const calibrationError=lines.find(x=>x.includes('Park calibration aborted:'));if(calibrationError)return calibrationError.replace(/^.*?Park calibration aborted:/,tr('Kalibrierung abgebrochen:','Park calibration aborted:')).slice(0,400);const known=lines.find(x=>x.includes('PARKED acknowledgement refused:'))||lines.find(x=>x.includes('Recovery requires'));if(known){const clean=known.replace(/^.*?(PARKED acknowledgement refused:|Recovery requires)/,'$1').slice(0,300);const reason=clean.match(/^PARKED acknowledgement refused: (.+)$/);return reason?tr('Parkposition verweigert: ','Park acknowledgement refused: ')+parkReasonLabel(reason[1]):clean;}if(lines.length===1&&!/Traceback|\bFile \"|HTTPException|Internal Server Error/i.test(lines[0]))return lines[0].slice(0,300);return fallback;}
async function api(path,data){const r=await fetch(path,{method:data===undefined?'GET':'POST',credentials:'same-origin',cache:'no-store',headers:data===undefined?{}:{'Content-Type':'application/json'},body:data===undefined?undefined:JSON.stringify(data)});if(!r.ok){let detail='';try{const j=JSON.parse(await r.text());detail=j.error?.message||j.message||'';}catch(e){}throw Error(shortError(detail,tr('Befehl fehlgeschlagen (HTTP ','Command failed (HTTP ')+r.status+'). '+tr('Fluidd-Konsole prüfen.','Check Fluidd console.')));}const j=await r.json();if(j.error)throw Error(shortError(j.error.message,tr('Befehl fehlgeschlagen. Fluidd-Konsole prüfen.','Command failed. Check Fluidd console.')));return j.result;}
async function refresh(){if(polling)return polling;polling=(async()=>{try{printerState=(await api('/printer/info')).state;ready=printerState==='ready';if(ready){names=(await api('/printer/objects/list')).objects||[];const wanted=names.filter(n=>n==='AFC'||n==='print_stats'||n==='idle_timeout'||n==='pause_resume'||n==='ace2_cc1'||nativeUnit(n)||n.startsWith('AFC_lane ')||n.startsWith('AFC_hub ')||n.startsWith('AFC_extruder '));status=(await api('/printer/objects/query?'+wanted.map(encodeURIComponent).concat(names.includes('configfile')?['configfile=save_config_pending']:[]).join('&'))).status||{};fresh=Date.now();}else{names=[];status={};fresh=0;}}catch(e){printerState=null;ready=false;status={};fresh=0;}finally{polling=null;sync();updateDialog();}})();return polling;}
// A calibration can outlive an HTTP proxy timeout. Send once via Moonraker
// JSON-RPC WebSocket; never resend an ambiguous request.
function calibrationRpc(script){
 return new Promise((resolve,reject)=>{
  let ws,sent=false,done=false;
  const finish=(error)=>{if(done)return;done=true;clearTimeout(timer);if(ws)ws.close();error?reject(error):resolve();};
  const lost=()=>{const e=Error(tr('Kalibrierverbindung unterbrochen.','Calibration connection interrupted.'));e.uncertain=sent;finish(e);};
  const timer=setTimeout(()=>{if(!sent)lost();},10000);
  try{ws=new WebSocket((location.protocol==='https:'?'wss:':'ws:')+'//'+location.host+'/websocket');}catch(e){finish(e);return;}
  ws.onopen=()=>{if(done)return;try{ws.send(JSON.stringify({jsonrpc:'2.0',method:'printer.gcode.script',params:{script},id:1}));sent=true;clearTimeout(timer);}catch(e){lost();}};
  ws.onmessage=event=>{let r;try{r=JSON.parse(event.data);}catch(e){return;}if(r.id!==1)return;if(r.error)finish(Error(shortError(r.error.message,tr('Kalibrierung fehlgeschlagen. Konsole prüfen.','Calibration failed. Check console.'))));else if(Object.prototype.hasOwnProperty.call(r,'result'))finish();};
  ws.onerror=lost;ws.onclose=lost;
 });
}
const calibrationActivity=()=>status.ace2_cc1?.calibration_activity||{};
function calibrationProgress(){const a=calibrationActivity();return a.state==='running'&&a.current&&a.total?`${tr('Messung','Sample')} ${a.current}/${a.total} · ${a.lane||''}`:'';}
async function awaitCalibrationOutcome(before,kind){
 // The request may already have reached Klipper. Keep the existing UI busy
 // until a newer terminal status is seen, or Klipper is confirmed stopped.
 for(;;){await refresh();const a=calibrationActivity();if(valid()&&a.kind===kind&&typeof a.started==='number'&&a.started!==before){if(a.state==='completed')return;if(a.state==='failed')throw Error(a.error||tr('Kalibrierung fehlgeschlagen.','Calibration failed.'));}
  if(['shutdown','error'].includes(printerState))throw Error(tr('Klipper nicht bereit. Kalibrierung nicht bestätigt; Filamentweg prüfen.','Klipper not ready. Calibration unconfirmed; inspect filament path.'));
  msg=tr('Verbindung unterbrochen; Kalibrierstatus wird geprüft. Nicht erneut starten.','Connection interrupted; checking calibration status. Do not start again.');updateDialog();
  // No transport retry and no speculative success. Unknown outcomes require
  // operator verification in the console; a page reload is not a new command.
  await new Promise(resolve=>setTimeout(resolve,2000));
 }
}
async function run(script,guard){if(busy)return false;busy=true;let ok=false;try{await refresh();busy=false;const allowed=guard();busy=true;if(!allowed)throw Error(tr('Druckerzustand erlaubt die Aktion nicht.','Printer state does not permit this action.'));msg=tr('Befehl läuft…','Command running…');updateDialog();renderExtras(true);renderBypass();const kind=script.startsWith('CC_ACE_BOWDEN_CALIBRATE ')?'bowden':script.startsWith('AFC_ACE_PARK_CALIBRATE ')?'park':script.startsWith('CC_ACE_SUPPLY_MEASURE ')?'supply':null;if(kind){const before=calibrationActivity().started;try{await calibrationRpc(script);}catch(e){if(!e.uncertain)throw e;await awaitCalibrationOutcome(before,kind);}}else await api('/printer/gcode/script',{script});ok=true;msg='OK';}catch(e){msg=e.message;}finally{await refresh();busy=false;updateDialog();renderExtras(true);renderBypass();}return ok;}
function findCard(){if(isMainsail)return mainsailCard();for(const h of qa('.collapsable-card-title,.v-card__title,.v-card-title')){if(h.closest('.ace-native-dialog,.v-dialog'))continue;const c=h.closest('.v-card');if(!c||!q('button',c))continue;let v=c.__vue__;let native=false;for(let i=0;v&&i<6;i++,v=v.$parent){if(v.$el!==c)break;if(v.$props?.layoutPath==='dashboard.afc-card'){native=true;break;}}if(native||q('[data-ace-native-title]',h)||qa('span,h2,h3',h).some(x=>norm(x.textContent)==='AFC')||norm(h.textContent)==='AFC')return c;}return null;}
function nativeBtn(label,fn,ref=null){const b=node('button');b.type='button';const theme=card?.closest('.v-application')?.classList.contains('theme--light')?'theme--light':'theme--dark';b.className=ref?[...ref.classList].filter(c=>!/(disabled|loading|active|focused)/.test(c)).join(' '):`v-btn v-btn--has-bg v-btn--is-elevated ${theme} v-size--small btncolor`;b.classList.add('ace-native-action');const inner=node('span',label,'v-btn__content');b.append(inner);b.onclick=e=>{e.stopPropagation();fn(e)};return b;}
function setDisabled(b,disabled){b.disabled=!!disabled;b.classList.toggle('v-btn--disabled',!!disabled);}
function sensor(v){return v===true?tr('Belegt','Occupied'):v===false?tr('Frei','Clear'):tr('Unbekannt','Unknown');}
function format(n){return n===null||n===undefined?'—':String(n);}
function icon(path){const s=document.createElementNS('http://www.w3.org/2000/svg','svg'),p=document.createElementNS(s.namespaceURI,'path');s.setAttribute('viewBox','0 0 24 24');s.setAttribute('aria-hidden','true');s.setAttribute('class','ace-native-icon');p.setAttribute('d',path);p.setAttribute('fill','currentColor');s.append(p);return s;}
function renderExtras(force=false){if(!extras)return;const uu=units();const signature=JSON.stringify([valid(),busy,de(),uu.map(n=>{const u=unit(n);return [n,u.connected,u.ace?.temp,u.ace?.humidity,u.ace?.dryer,u.panel_sensors,u.panel_bowden,u.panel_protocol];})]);if(!force&&signature===lastSignature)return;if(extras.contains(document.activeElement)&&!force&&extras.dataset.locale===String(de())){for(const b of qa('button[data-dryer-action]',extras))setDisabled(b,!dryerAllowed(b.dataset.unit,b.dataset.dryerAction));for(const t of qa('[data-dryer-status]',extras))setText(t,dryerText(t.dataset.dryerStatus));return;}lastSignature=signature;extras.dataset.locale=String(de());const previous=new Map(qa('input',extras).map(i=>[i.dataset.key,i.value]));extras.replaceChildren();for(const n of uu){const u=unit(n),a=u.ace||{},d=a.dryer||{},section=node('div',undefined,'ace-native-section');const line=node('div',undefined,'ace-native-line');line.append(node('strong',`${un(n)} · ${u.panel_protocol==='ace2'?'ACE 2 Pro':'ACE Pro'}`),node('span',valid()&&u.connected?tr('Verbunden','Connected'):tr('Nicht verbunden','Disconnected'),'dim--text'));section.append(line);const readings=node('div',undefined,'ace-native-line');readings.append(node('span',`🌡 ${format(a.temp)} °C`),node('span',`💧 ${format(a.humidity)} %`));if(u.panel_sensors){readings.append(node('span',`Hub: ${sensor(u.panel_sensors.hub)}`),node('span',`${tr('Druckkopf','Toolhead')}: ${sensor(u.panel_sensors.tool)}`),node('span',`Bowden: ${format(u.panel_bowden)} mm`));}section.append(readings);const row=node('div',undefined,'ace-native-line');const temp=node('input'),duration=node('input');for(const [input,key,lo,hi,def] of [[temp,'temp',35,65,45],[duration,'duration',1,720,240]]){input.type='number';input.min=lo;input.max=hi;input.step=1;input.dataset.key=n+key;input.value=previous.get(input.dataset.key)||def;input.setAttribute('aria-label',key==='temp'?tr('Trocknertemperatur','Dryer temperature'):tr('Trocknungsdauer','Dryer duration'));}const start=nativeBtn(tr('Starten','Start'),()=>{if(temp.reportValidity()&&duration.reportValidity()&&Number.isInteger(+temp.value)&&Number.isInteger(+duration.value)){run(`AFC_ACE_DRY UNIT=${un(n)} TEMP=${+temp.value} DURATION=${+duration.value}`,()=>dryerAllowed(n,'start')).then(ok=>{if(!ok)alert(msg);});}}),stop=nativeBtn(tr('Stoppen','Stop'),()=>run(`AFC_ACE_DRY_STOP UNIT=${un(n)}`,()=>dryerAllowed(n,'stop')).then(ok=>{if(!ok)alert(msg);}));for(const [b,action] of [[start,'start'],[stop,'stop']]){b.dataset.unit=n;b.dataset.dryerAction=action;setDisabled(b,!dryerAllowed(n,action));}const dryerLabel=node('span',dryerText(n),'dim--text');dryerLabel.dataset.dryerStatus=n;row.append(node('strong',tr('Trockner','Dryer')),dryerLabel,temp,node('span','°C'),duration,node('span','min'),start,stop);section.append(row);extras.append(section);}extras.hidden=!uu.length;}
// Bypass uses the global AFC state, never a browser-local toggle. Only the
// virtual sensor can be commanded; a hardware bypass remains authoritative.
let bypassMessage=null,bypassPending=null,bypassConfirm=null;
const bypassUnit=()=>units().length===1&&status.ace2_cc1?.activation==='active'&&status.ace2_cc1.unit===un(units()[0])?units()[0]:null;
const bypassCapable=()=>!!bypassUnit()&&names.includes('filament_switch_sensor virtual_bypass')&&!names.includes('filament_switch_sensor bypass');
function bypassBlock(n){
 const a=status.AFC||{},u=status[n]||{};
 if(!bypassCapable()||n!==bypassUnit()||!valid()||!unit(n).connected||typeof a.bypass_state!=='boolean')return tr('Keine aktuelle ACE-Verbindung.','No current ACE connection.');
 if(busy)return tr('Ein Befehl läuft.','A command is running.');
 if(status.ace2_cc1?.supply_calibration?.state)return tr('Zuführlängen-Kalibrierung zuerst abschließen.','Complete supply length calibration first.');
 if(!idle()||status.pause_resume?.is_paused!==false||a.current_state!=='Idle'||a.error_state!==false||a.position_saved!==false||a.next_lane)return tr('Drucker muss im fehlerfreien Leerlauf sein.','Printer must be idle and free of errors.');
 if(status.ace2_cc1.calibration_state==='applied'||status.ace2_cc1.settings?.state==='applied')return tr('Klipper zuerst neu starten.','Restart Klipper first.');
 if(!Array.isArray(u.hubs)||u.hubs.length!==1||!Array.isArray(u.extruders)||u.extruders.length!==1||!Array.isArray(u.lanes)||!u.lanes.length||!Array.isArray(a.lanes)||a.lanes.length!==u.lanes.length||!a.lanes.every(l=>u.lanes.includes(l)))return tr('ACE-Zuordnung unklar.','ACE mapping uncertain.');
 const h=status['AFC_hub '+u.hubs[0]],e=status['AFC_extruder '+u.extruders[0]];
 if(a.current_load!==null){
  if(a.bypass_state||!safe(a.current_load)||!u.lanes.includes(a.current_load)||status['AFC_lane '+a.current_load]?.prep!==true||h?.state!==true||e?.tool_start_status!==true||e?.lane_loaded!==a.current_load)return tr('Geladene Spur oder Filamentpfad unklar. Zustand prüfen.','Loaded lane or filament path uncertain. Check state.');
 }else if(h?.state!==false||e?.tool_start_status!==false||e?.lane_loaded!==null)return tr('Filament vollständig aus dem gemeinsamen Pfad entfernen.','Remove filament completely from the shared path.');
 return '';
}
function bypassMatches(n,enable,lane,guarded){return bypassCapable()&&bypassUnit()===n&&!bypassBlock(n)&&status.AFC.bypass_state===!enable&&status.AFC.current_load===lane&&guarded===true;}
async function performBypass(n,enable,lane,guarded){
 if(busy||!bypassMatches(n,enable,lane,guarded))return;
 bypassMessage=null;bypassPending={lane,enable};
 const script=`AFC_ACE_BYPASS ENABLE=${enable?1:0}`+(enable&&guarded?` EXPECT_LANE=${lane??'NONE'}`:'');
 try{
  const ok=await run(script,()=>bypassMatches(n,enable,lane,guarded));
  if(!ok)bypassMessage={error:true};
  else if(!valid()||status.AFC?.bypass_state!==enable)bypassMessage={unverified:true};
 }finally{bypassPending=null;renderBypass();}
}
function updateBypassConfirm(){
 if(!bypassConfirm?.d.open)return;
 const {n,lane,ok,hint}=bypassConfirm;
 if(!bypassMatches(n,true,lane,true))bypassConfirm.invalidated=true;
 const allowed=!bypassConfirm.invalidated;
 setDisabled(ok,!allowed);
 setText(hint,allowed?'':tr('Druckerzustand hat sich geändert. Abbrechen und erneut öffnen.','Printer state changed. Cancel and reopen.'));
 hint.hidden=allowed;
}
function confirmBypass(n,lane){
 if(dialog?.open||bypassConfirm||!bypassMatches(n,true,lane,true))return;
 const app=card?.closest('.v-application')||document.body;
 const d=node('dialog',undefined,'ace-native-dialog '+(app.classList.contains('theme--light')?'theme--light':'theme--dark'));
 d.dataset.bypassConfirm='1';d.setAttribute('aria-labelledby','ace-bypass-confirm-title');
 const head=node('div',undefined,'ace-native-dialog-head'),title=node('span',tr('Bypass aktivieren','Enable bypass'),'font-weight-light');title.id='ace-bypass-confirm-title';head.append(title);
 const body=node('div',undefined,'ace-native-dialog-body');
 body.append(node('p',tr(`${lane} wird entladen und das Filament auf Parkposition zurückgezogen.`,`${lane} will be unloaded and the filament retracted to its park position.`)),node('p',tr('Anschließend wird der Bypass aktiviert. Mit OK bestätigen, um fortzufahren.','Bypass will then be enabled. Confirm with OK to continue.')));
 const hint=node('p',undefined,'ace-native-hint');hint.setAttribute('role','status');hint.hidden=true;body.append(hint);
 const actions=node('div',undefined,'ace-native-dialog-actions'),cancel=nativeBtn(tr('Abbrechen','Cancel'),()=>d.close()),ok=nativeBtn('OK',()=>{if(bypassConfirm?.invalidated||!bypassMatches(n,true,lane,true)){updateBypassConfirm();return;}d.close();performBypass(n,true,lane,true);});
 cancel.dataset.bypassCancel='1';ok.dataset.bypassOk='1';cancel.autofocus=true;actions.append(cancel,ok);body.append(actions);d.append(head,body);app.append(d);
 bypassConfirm={d,n,lane,ok,hint,invalidated:false};d.addEventListener('close',()=>{if(bypassConfirm?.d===d)bypassConfirm=null;d.remove();});
 try{d.showModal();updateBypassConfirm();}catch(e){bypassConfirm=null;d.remove();console.error('ACE bypass dialog',e);}
}
function switchBypass(n,enable){
 if(busy||bypassPending||bypassConfirm||dialog?.open||bypassBlock(n)||!bypassCapable())return;
 const lane=status.AFC.current_load,guarded=true;
 if(enable&&lane!==null){if(guarded)confirmBypass(n,lane);return;}
 performBypass(n,enable,lane,guarded);
}
function renderBypass(){
 updateBypassConfirm();
 if(!extras)return;
 let row=q('[data-ace-bypass]',extras);const n=bypassUnit();
 if(!bypassCapable()){row?.remove();return;}
 if(!row){row=node('div',undefined,'ace-native-line ace-native-bypass');row.dataset.aceBypass='1';const title=node('strong','Bypass'),state=node('span',undefined,'dim--text'),b=nativeBtn('',()=>{const current=status.AFC?.bypass_state;if(typeof current==='boolean')switchBypass(bypassUnit(),!current);}),hint=node('small',undefined,'ace-native-hint');state.dataset.bypassState='1';state.setAttribute('role','status');b.dataset.bypassToggle='1';hint.dataset.bypassHint='1';hint.setAttribute('role','status');row.append(title,state,b,hint);const section=q('.ace-native-section',extras);if(!section)return;section.insertBefore(row,section.lastElementChild);}
 const a=status.AFC||{},known=valid()&&unit(n).connected&&typeof a.bypass_state==='boolean',active=known&&a.bypass_state,b=q('[data-bypass-toggle]',row),reason=bypassBlock(n);
 setText(q('[data-bypass-state]',row),known?(active?tr('Aktiv','Active'):tr('Inaktiv','Inactive')):tr('Unbekannt','Unknown'));
 setText(q('.v-btn__content',b),active?tr('Bypass deaktivieren','Disable bypass'):tr('Bypass aktivieren','Enable bypass'));
 setDisabled(b,!known||!!reason);b.title=reason;
 const hint=q('[data-bypass-hint]',row),instruction=active?tr('Direktspule verwenden. Vor Deaktivierung entladen und Filament herausziehen.','Use a direct spool. Before disabling, unload and remove filament.') : '';
 setText(hint,(bypassPending?.enable&&bypassPending.lane?tr(`${bypassPending.lane} wird entladen. Bypass folgt nach erfolgreicher Parkposition.`,`${bypassPending.lane} is being unloaded. Bypass follows after successful parking.`):'')||(bypassMessage?.error?tr('Umschaltung fehlgeschlagen. Fluidd-Konsole prüfen.','Switch failed. Check Fluidd console.'):'')|| (bypassMessage?.unverified?tr('Umschaltung nicht bestätigt. Aktuellen Zustand prüfen.','Switch not confirmed. Check current state.'):'')||reason||instruction);
 hint.hidden=!hint.textContent;
}
let menuButtons=[],nativeMenuText=new Map();
function restoreMenu(){for(const [text,entry] of nativeMenuText){if(text.nodeValue===entry.applied)text.nodeValue=entry.original;}nativeMenuText.clear();menuButtons=[];for(const row of hiddenRows)row.classList.remove('ace-native-hidden');hiddenRows.clear();if(menuList)qa('[data-ace-menu]',menuList).forEach(n=>n.remove());menuList=null;menuSignature='';}
const labels={supply:()=>tr('ACE-Zuführlänge kalibrieren','Calibrate ACE supply length'),park_calibration:()=>tr('Filamentpositionen kalibrieren','Calibrate filament positions'),calibration:()=>tr('Bowden kalibrieren','Calibrate Bowden'),encoder:()=>tr('Encoderdiagnose','Encoder diagnostics'),park:()=>tr('Parkposition bestätigen','Confirm park position'),settings:()=>tr('ACE-Einstellungen','ACE settings')};
const paths={supply:'M2 7h20v10H2zM6 7v5M10 7v3M14 7v5M18 7v3',park_calibration:'M17.65 6.35A8 8 0 1 0 20 12h-2a6 6 0 1 1-1.76-4.24L13 11h9V2z',calibration:'M22 18l-8-8a6 6 0 0 0-7-7l4 4-4 4-4-4a6 6 0 0 0 7 7l8 8z',encoder:'M3 12h4l3-7 4 14 3-7h4v2h-3l-4 9-4-14-2 5H3z',park:'M12 2a7 7 0 0 0-7 7c0 5 7 13 7 13s7-8 7-13a7 7 0 0 0-7-7zm0 10a3 3 0 1 1 0-6 3 3 0 0 1 0 6',settings:'M19.4 13a7 7 0 0 0 0-2l2-1.5-2-3.5-2.4 1a7 7 0 0 0-1.7-1L15 3h-4l-.4 3a7 7 0 0 0-1.7 1l-2.4-1-2 3.5 2 1.5a7 7 0 0 0 0 2l-2 1.5 2 3.5 2.4-1a7 7 0 0 0 1.7 1l.4 3h4l.4-3a7 7 0 0 0 1.7-1l2.4 1 2-3.5zM13 15a3 3 0 1 1 0-6 3 3 0 0 1 0 6'};
// Stock COSMOS Fluidd v1.37.4: AfcCardButtons has commands, macros,
// showAfcSettings and downloadDebugJson. Identify the owning Vue component,
// not the rendered translation. Exact stock locale labels are a fallback for
// environments where Vue instance metadata is not exposed.
const stockLabels={"AfcSettings":["AFC Nastavitve","AFC Settings","AFC-Einstellungen","AFC-Inställningar","AFC-Settings","Configurações AFC","Paramètres AFC","Ustawienia AFC","Налаштування AFC"],"DebugJson":["Debug JSON","Debug-JSON","Debugowanie JSON","Déboguer JSON","Felsöka JSON","Odpravljanje JSON napak","Налагодження JSON"],"Calibrate":["Calibrar","Calibrate","Calibrer","Kalibrera","Kalibrieren","Kalibriraj","Kalibruj","Калібрування"],"LedOff":["Izklop LED","LEDs Off","LEDs aus","LEDs desligados","LEDs éteintes","Oświetlenie wył.","Світлодіоди вимкнено"],"LedOn":["LEDs Allumées","LEDs On","LEDs an","LEDs ein","LEDs ligados","Oświetlenie wł.","Vklop LED","Світлодіоди увімкнено"],"FilamentForLane":["Filament dla {name}","Filament for {name}","Filament för {name}","Filament für {name}","Filament pour {name}","Filament za {name}","Нитка для {name}"],"ParkNozzle":["Düse parken","Park Nozzle","Parkiraj šobo","Ranger Buse","Zaparkuj dyszę","Паркувальна насадка"],"BrushNozzle":["Borstmunstycke","Brush Nozzle","Bürstendüse","Düse reinigen","Nettoyer Brosse","Skrtači šobo","Szczotkowanie dyszy","Щітка-насадка"],"CaptureTd":["Capture TD","Fånga TD","Przechwyć TD","TD erfassen","Zajemi TD","Захоплення ТД"]};
const retainedMenuLabels={"AfcSettings":["AFC-Einstellungen","AFC-Settings"],"DebugJson":["Debug JSON","Debug JSON"],"Calibrate":["Kalibrieren","Calibrate"],"LedOff":["LEDs aus","LEDs Off"],"LedOn":["LEDs ein","LEDs On"],"ParkNozzle":["Düse parken","Park Nozzle"],"BrushNozzle":["Düse reinigen","Brush Nozzle"],"CaptureTd":["TD erfassen","Capture TD"]};
const menuRoleKeys=Object.keys(retainedMenuLabels);
function nativeButtonTextNodes(b){const content=q('.v-btn__content',b)||b,walker=document.createTreeWalker(content,NodeFilter.SHOW_TEXT),texts=[];for(let t=walker.nextNode();t;t=walker.nextNode()){if(!t.parentElement?.closest('svg,.v-icon,[aria-hidden="true"]')&&t.nodeValue.trim())texts.push(t);}return texts;}
const stockMatch=(key,b)=>stockLabels[key].some(t=>norm(t)===norm(nativeButtonTextNodes(b).map(n=>n.nodeValue).join(' ')));
function nativeMenuContext(list){
 const buttons=qa('button',list).filter(b=>!b.closest('[data-ace-menu]'));
 // A Vuetify menu can be detached into the app root. Vue's parent/context
 // links still identify AfcCardButtons and the card that owns this menu.
 let owner=null;const roots=[list.__vue__,list.parentElement?.__vue__,...buttons.map(b=>b.__vue__)];
 for(const root of roots){for(let v=root;v;v=v.$parent){if(typeof v.downloadDebugJson==='function'&&typeof v.showAfcSettings==='boolean'&&(isMainsail||Array.isArray(v.commands))&&Array.isArray(v.macros)){owner=v;break;}}if(owner)break;}
 if(owner){
  let belongs=false;for(let v=owner;v;v=v.$parent){if(v.$el===card||v.$el instanceof Element&&card.contains(v.$el)){belongs=true;break;}}
  if(!belongs)return null;
  const commands=isMainsail?[]:owner.commands,macros=owner.macros;
  // Render order in the exact original bundle: commands, macros, settings, debug.
  if(buttons.length!==commands.length+macros.length+2)return null;
  const roleForCommand={AFC_CALIBRATION:'Calibrate',TURN_OFF_AFC_LED:'LedOff',TURN_ON_AFC_LED:'LedOn',AFC_GET_TD_ONE_DATA:'CaptureTd'};
  const roles=isMainsail?macros.map(m=>roleForCommand[m.macroName]||({AFC_PARK:"ParkNozzle",AFC_BRUSH:"BrushNozzle"})[m.macroName]||"native").concat(["AfcSettings","DebugJson"]):commands.map(c=>roleForCommand[c.command]||'native').concat(macros.map(m=>['ParkNozzle','BrushNozzle'].find(k=>typeof owner.$t==='function'&&m.text===String(owner.$t('app.afc.'+k)))||'native'),['AfcSettings','DebugJson']);
  return {list,buttons,roles};
 }
 // Detached Vuetify lists without a Vue reference: require both identifying
 // labels from the shipped locale bundles, never just one generic label.
 const roles=buttons.map(b=>menuRoleKeys.find(k=>stockMatch(k,b))||'native');
 return roles.filter(r=>r==='AfcSettings').length===1&&roles.filter(r=>r==='DebugJson').length===1?{list,buttons,roles}:null;
}
function localizeMenuButtons(ctx){
 // Change text nodes only, never native icons, DOM buttons or click handlers.
 for(const [text,entry] of nativeMenuText)if(!ctx.list.contains(text)){nativeMenuText.delete(text);}
 ctx.buttons.forEach((b,i)=>{
  const role=ctx.roles[i],pair=retainedMenuLabels[role];if(!pair||b.closest('.ace-native-hidden'))return;
  for(const t of nativeButtonTextNodes(b)){
   const old=nativeMenuText.get(t),source=old&&t.nodeValue===old.applied?old.original:t.nodeValue;
   // Exact native role or a previously translated text node; do not touch unrelated text.
   if(!stockLabels[role].some(x=>norm(x)===norm(source))&&!(old&&t.nodeValue===old.applied))continue;
   const translated=source.replace(source.trim(),pair[de()?0:1]);
   if(t.nodeValue!==translated)t.nodeValue=translated;
   if(translated!==source)nativeMenuText.set(t,{original:source,applied:translated});else nativeMenuText.delete(t);
  }
 });
}
function updateMenu(){
 const contexts=card?qa('.v-menu__content.menuable__content__active .v-list,.v-menu__content.v-menu__content--active .v-list').map(nativeMenuContext).filter(Boolean):[];
 const ctx=contexts.length===1?contexts[0]:null,list=ctx?.list||null;
 const sig=JSON.stringify([valid(),aceOnlyMenu(),connected().map(n=>[n,unit(n).panel_protocol,unit(n).panel_hybrid,unit(n).panel_settings_supported,unit(n).panel_afc_leds,unit(n).panel_park_calibrate_supported,unit(n).panel_supply?.supported,unit(n).panel_vendor_supported]),de(),ctx?.roles]);
 const modes=['park_calibration','supply','calibration','encoder','park','settings'].filter(m=>dialogUnits(m).length);
 if(!ctx||!valid()||!modes.length){if(menuList)restoreMenu();return;}
 if(list===menuList&&sig===menuSignature&&qa('[data-ace-menu]',list).length===modes.length&&ctx.buttons.length===menuButtons.length&&ctx.buttons.every((b,i)=>b===menuButtons[i])&&[...hiddenRows].every(r=>r.isConnected&&r.classList.contains('ace-native-hidden'))){localizeMenuButtons(ctx);return;}
 restoreMenu();menuList=list;menuSignature=sig;menuButtons=ctx.buttons;
 const ref=ctx.buttons[ctx.roles.indexOf('DebugJson')];if(!ref)return;
 const first=list.firstElementChild;for(const m of modes){const item=node('div',undefined,'v-list-item v-list-item--dense');item.dataset.aceMenu=m;const b=nativeBtn(labels[m](),()=>openDialog(m),ref);b.classList.add('fill-width');q('.v-btn__content',b).prepend(icon(paths[m]));item.append(b);list.insertBefore(item,first);}
 if(aceOnlyMenu())ctx.buttons.forEach((b,i)=>{const role=ctx.roles[i];if(['Calibrate','AfcSettings','LedOff','LedOn'].includes(role)){const row=b.closest('.v-list-item');if(row){hiddenRows.add(row);row.classList.add('ace-native-hidden');}}});
 localizeMenuButtons(ctx);
}
const nativeTranslations=Object.assign(Object.create(null),{'Load Lane':'Filament laden','Unload Lane':'Filament entladen','Eject Lane':'Filament auswerfen','Load Tool':'Filament laden','Unload Tool':'Filament entladen','Load Toolhead':'Filament laden','Unload Toolhead':'Filament entladen'});
const originalLabels=new WeakMap();let afcTooltipTarget=false;
// Localize only the stock AFC bypass warning, preserving the native alert/icon.
const bypassWarningLabels=new Set(["Les filaments chargés dans le bypass sont désactivés !", "Filament som laddats i bypassverktygsbyten är inaktiverade!", "Filament załadowany w trybie obejścia, zmiany narzędzi są dezaktywowane!", "Filamenti, vstavljeni v obvozno menjavo orodja, so onemogočeni!", "Filament loaded in bypass tool changes are deactivated!", "Зміни інструменту байпасу, завантаженого з нитки, деактивовано!", "Bypass aktiv – automatische Filamentwechsel sind deaktiviert!", "Bypass active – automatic tool changes are disabled!"].map(norm));
// Keep native alert nodes in Vue's ownership. Only move our own extras below
// the leading AfcCardMessage/AfcCardBypass roots (direct children of card text).
function positionExtras(body){
 if(!body||!extras)return;
 const native=[...body.children].filter(e=>e!==extras);
 const anchor=native.find(e=>!e.matches('.v-alert'))||null;
 if(extras.parentElement!==body||extras.nextElementSibling!==anchor)body.insertBefore(extras,anchor);
}
const bypassLoadLabels=new Set(['Filament loaded in bypass, not doing tool load','Laden nicht möglich – Bypass ist aktiv.','Loading unavailable – bypass is active.'].map(norm));
function localizeBypassWarning(){
 if(!card||!valid()||!bypassUnit())return;
 const label=tr('Bypass aktiv – automatische Filamentwechsel sind deaktiviert!','Bypass active – automatic tool changes are disabled!');
 for(const alert of qa('.v-card__text > .v-alert',card)){
  const content=q('.v-alert__content',alert);if(!content)continue;
  const walker=document.createTreeWalker(content,NodeFilter.SHOW_TEXT);
  for(let t=walker.nextNode();t;t=walker.nextNode()){
   const key=norm(t.nodeValue);
   const translated=bypassLoadLabels.has(key)?tr('Laden nicht möglich – Bypass ist aktiv.','Loading unavailable – bypass is active.'):status.AFC?.bypass_state===true&&bypassWarningLabels.has(key)?label:null;
   if(!translated)continue;
   const next=t.nodeValue.replace(t.nodeValue.trim(),translated);if(t.nodeValue!==next)t.nodeValue=next;
  }
 }
}
function localizeNative(){if(!card)return;const german=de();for(const e of qa('[title],[aria-label]',card)){if(e.closest('.ace-native-extras'))continue;for(const a of ['title','aria-label']){const v=e.getAttribute(a);const originals=originalLabels.get(e)||{};if(nativeTranslations[v]){originals[a]=v;originalLabels.set(e,originals);if(german)e.setAttribute(a,nativeTranslations[v]);}else if(!german&&originals[a]&&v===nativeTranslations[originals[a]])e.setAttribute(a,originals[a]);}}const tips=qa(german?'.v-tooltip__content.menuable__content__active,.v-tooltip__content.v-tooltip__content--active,[role="tooltip"]':'.v-tooltip__content,[role="tooltip"]');for(const tip of tips){for(const e of (tip.children.length?qa('*',tip).filter(x=>!x.children.length):[tip])){const v=e.textContent.trim(),originals=originalLabels.get(e)||{};if(german&&afcTooltipTarget&&nativeTranslations[v]){originals.text=v;originalLabels.set(e,originals);setText(e,nativeTranslations[v]);}else if(!german&&originals.text&&v===nativeTranslations[originals.text])setText(e,originals.text);}}}
function noteTooltip(e){afcTooltipTarget=!!(card&&e.target instanceof Element&&card.contains(e.target)&&!e.target.closest('.ace-native-extras'));schedule();}
document.addEventListener('pointerover',noteTooltip,true);document.addEventListener('focusin',noteTooltip,true);
// Translate only the native ACE eject prompt's known text nodes; never touch its Vue state,
// buttons, handlers or console output. Exact bilingual pairs allow live locale switching.
const ejectPromptPairs=[
 ['Remove filament','Filament entnehmen'],
 ['Eject not confirmed','Auswurf nicht bestätigt'],
 ['Motor stopped. Remove the filament at the ACE inlet only if it slides out freely. Do not force it.','Motor gestoppt. Bitte das Filament am ACE-Eingang nur entnehmen, wenn es sich ohne Widerstand herausziehen lässt. Nicht mit Kraft ziehen.'],
 ['Wait up to 120 seconds. OK appears after verified sensor release. Do not insert new filament.','Bis zu 120 Sekunden Wartezeit. OK erscheint nach bestätigter Sensorfreigabe. Bitte kein neues Filament einlegen.'],
 ['Filament removed, sensor release confirmed.','Filament entnommen, Sensorfreigabe bestätigt.'],
 ['OK closes this notice.','OK schließt diesen Hinweis.'],
 ['Removal not safely verified. Do not pull further. Inspect the filament path and console.','Entnahme nicht sicher bestätigt. Nicht weiterziehen. Filamentpfad und Konsole prüfen.'],
 ['OK does not reset the error.','OK setzt den Fehler nicht zurück.']
];
// Read the actual shared i18n singleton from the original COSMOS module.
// This exact build is identified by its modulepreload link; never guess exports
// of an unknown build or load a different copy of the module with a cache suffix.
let nativeI18n=null;
const fluiddLocale=()=>{const l=card?.__vue__?.$i18n?.locale||nativeI18n?.locale;if(typeof l==='string'&&l)return l;
 for(const el of qa('#app,.v-application')){const v=el.__vue__?.$root?.$i18n?.locale||el.__vue__?.$i18n?.locale;if(typeof v==='string'&&v)return v;}
 return '';};
function connectNativeLocale(){if(isMainsail)return;
 const link=qa('link[rel="modulepreload"]').find(e=>{try{const u=new URL(e.href);return u.origin===new URL(document.baseURI).origin&&u.pathname.endsWith('/assets/state-CbSAzLJT.js')&&!u.search&&!u.hash;}catch{return false;}});
 if(!link)return;
 import(link.href).then(m=>{if(typeof m.o?.locale==='string'){nativeI18n=m.o;schedule();}}).catch(()=>{/* use rendered dashboard evidence */});
}
function ejectPromptGerman(){return de();}
function localizeEjectPrompt(){
 for(const d of qa('.v-dialog--active')){
  const heading=q('.card-heading .focus--text',d);if(!heading||!ejectPromptPairs.slice(0,2).some(pair=>pair.includes(heading.textContent.trim())))continue;
  const body=q('.v-card__text',d);if(!body)continue;
  const german=ejectPromptGerman(), walker=document.createTreeWalker(body,NodeFilter.SHOW_TEXT), texts=[];
  while(walker.nextNode())texts.push(walker.currentNode);
  // Require a driver-specific lane-prefixed line, not merely a generic title.
  const laneLine=t=>{const m=t.trim().match(/^([A-Za-z0-9_-]+: )(.*)$/);return m&&[2,4,6].some(i=>ejectPromptPairs[i].includes(m[2]));};
  if(!texts.some(t=>laneLine(t.nodeValue)))continue;
  function translate(t){const v=t.nodeValue, trimmed=v.trim(), m=trimmed.match(/^([A-Za-z0-9_-]+: )(.*)$/), prefix=m?m[1]:'', value=m?m[2]:trimmed;
   const pair=ejectPromptPairs.find(p=>p.includes(value));if(!pair)return;const next=v.replace(trimmed,prefix+pair[german?1:0]);if(next!==v)t.nodeValue=next;}
  // Native heading is a simple text span; preserve its element and Vue bindings.
  if(heading.childNodes.length===1&&heading.firstChild.nodeType===3)translate(heading.firstChild);
  texts.forEach(translate);
 }
}

// dev78: supply the AFC translations missing from the shipped German locale.
// Merge only missing keys into the active Vue-i18n instance; no stock file changes.
const afcGerman={
 BypassActive:'Bypass aktiv – automatische Filamentwechsel sind deaktiviert!',CaptureTd:'TD erfassen',ClearSpoolId:'Zugewiesene Spulen-ID entfernen',DebugJson:'Debug-JSON',Hub:'Hub',HubLoad:'Hub belegt',InfiniteSpoolDescription:'Nächste Filamentspur, wenn {name} leer ist',InfiniteSpoolHeadline:'Endlosspule',LaneControls:'Filamentspur-Steuerung',LaneMappingToCommand:'{name} einem Werkzeugbefehl zuordnen',Moving:'Bewegung',ParkNozzle:'Düse parken',PostExtruderSensor:'Sensor hinter dem Extruder',PreExtruderSensor:'Sensor vor dem Extruder',Printing:'Druckt',RammingSensor:'Ramming-Sensor',Restoring:'Wiederherstellung',SelectTool:'Werkzeug auswählen',SetSpool:'Spule speichern',Settings:'Einstellungen',SettingsForLane:'Einstellungen für {lane}',ShowFilamentName:'Filamentname anzeigen',ShowLaneInfinite:'Endlosspulen-Schaltfläche anzeigen',ShowTool:'Werkzeug „{name}“ anzeigen',ShowUnit:'Einheit „{name}“ anzeigen',ShowUnitIcons:'Einheitssymbole anzeigen',ShowTd1Color:'TD-1-Farbe anzeigen',ToolSwap:'Druckköpfe werden gewechselt',ToolPickup:'Druckkopf wird aufgenommen',ToolDock:'Druckkopf wird abgelegt',Unloading:'Entladen',UnloadLane:'Filament entladen',UnselectTool:'Werkzeug abwählen',Weight:'Filamentgewicht',WeightRemaining:'{weight} g verbleibend',WeightSubtitle:'Filamentgewicht in Gramm (ohne Spule).',WeightUsed:'{weight} g verbraucht',
 PrintStartDialog:{AutoMap:'Automatisch zuordnen',AutoMapNoLanes:'Keine Filamentspur belegt',AutoMapUnchanged:'Die Filamentspuren stimmen bereits mit der Datei überein',AutoMapUnmapped:'Keine weitere belegte Spur für {tools}',StartJob:'Druck starten',Title:'AFC-Filamentzuordnung',NoLane:'Keine Filamentspur',NoLaneMapped:'Keine Spur für {tool} zugeordnet',NoFilamentLoaded:'Kein Filament in {lane} geladen',FilamentTypeMismatch:'Materialtyp stimmt nicht überein: Datei benötigt {file}, Spur enthält {lane}',FilamentWeightNotEnough:'Nicht genügend Filament in {lane}: benötigt {required}, verfügbar {available}',Question:'Möchtest du {filename} drucken?',QuestionWithSpool:'Möchtest du {filename} mit der aktiven Spule drucken?',SpoolId:'ID #{id}',SpoolWeightRemaining:'{remaining} g verbleibend ({used} g verbraucht)',LaneWeightRemaining:'Verbleibendes Gewicht: {weight} g'},
 SettingsDialog:{BowdenLength:'Bowdenlänge',BowdenLengthDescription:'Länge des Bowdenschlauchs zwischen Hub und Druckkopf.',DistHub:'Abstand zum Hub',DistHubDescription:'Abstand von den Förderzahnrädern der Spur zum Hub in mm.',Help:'Hilfe',Length:'Länge',LoadUnloadLane:'Filamentspur laden / entladen',LoadUnloadLaneDescription:'Mit diesen Schaltflächen das Filament zum Extruder laden oder entladen.',SaveExtruderValues:'Extruderwerte speichern',SaveExtruderValuesDescription:'Schreibt die aktuellen Extruderwerte in die Konfigurationsdatei.',SaveHubDist:'Spurwerte speichern',SaveHubDistDescription:'Schreibt die Werte der gewählten Filamentspur in die Konfigurationsdatei.',SensorAfterExtruder:'Sensor hinter dem Extruder',SettingsForTitle:'Einstellungen für {name}',ToolSensorAfterExtruder:'Druckkopfsensor hinter dem Extruder',ToolSensorAfterExtruderDescription:'Abstand von den Extruderzahnrädern zum tool_end-Sensor in mm. Wird zum Entladen verwendet, nachdem tool_end frei meldet.',ToolStn:'Ladeweg im Druckkopf',ToolStnDescriptionWithEndSensor:'Abstand vom tool_end-Sensor bis zum Beginn der Schmelzzone in mm.',ToolStnDescriptionWithoutEndSensor:'Abstand vom tool_start-Sensor bis zum Beginn der Schmelzzone in mm.',ToolStnDescriptionWithRamming:'Abstand von den Extruderzahnrädern bis zum Beginn der Schmelzzone in mm.',ToolStnUnload:'Entladeweg im Druckkopf',ToolStnUnloadDescription:'Rückzugsstrecke zum Entladen des Filaments aus dem Druckkopf in mm.',WriteToFile:'In Datei speichern'}
};
function missingTranslations(source,current){const result={};for(const [k,v] of Object.entries(source)){if(typeof v==='object'){const child=missingTranslations(v,current?.[k]);if(Object.keys(child).length)result[k]=child;}else if(typeof current?.[k]!=='string'||!current[k])result[k]=v;}return result;}
function completeAfcGerman(){
 const i18n=card?.__vue__?.$i18n||q('#app')?.__vue__?.$i18n||q('.v-application')?.__vue__?.$root?.$i18n||nativeI18n;
 if(!i18n||typeof i18n.getLocaleMessage!=='function'||typeof i18n.mergeLocaleMessage!=='function'||!/^de(?:[-_]|$)/i.test(i18n.locale||''))return;
 const locale=i18n.locale,messages=i18n.getLocaleMessage(locale),current=isMainsail?messages?.Panels?.AfcPanel:messages?.app?.afc;if(!current||!Object.keys(current).length)return;
 const missing=missingTranslations(afcGerman,current);
 if(isMainsail)for(const k of ['ShowFilamentName','ShowLaneInfinite','ShowUnitIcons','ShowTool','ShowUnit','ShowTd1Color','SetSpool','Weight','WeightSubtitle'])if(current[k]!==afcGerman[k])missing[k]=afcGerman[k];
 if(Object.keys(missing).length)i18n.mergeLocaleMessage(locale,isMainsail?{Panels:{AfcPanel:missing}}:{app:{afc:missing}});
}
// Display preference is local to this browser/origin, independent of the native
// name setting. No mutation of printer or AFC metadata, even during a print.
const vendorDisplayKey='ace-fluidd.showFilamentVendor';
let showFilamentVendor=false;try{showFilamentVendor=localStorage.getItem(vendorDisplayKey)==='true';}catch{}
window.addEventListener('storage',e=>{if(e.key===vendorDisplayKey||e.key===null){showFilamentVendor=e.newValue==='true';schedule();}});
function displaySettingsOwner(list){
 const roots=[list.__vue__,list.parentElement?.__vue__,...qa('.v-list-item',list).map(x=>x.__vue__)];
 for(const root of roots)for(let v=root;v;v=v.$parent){
  if(typeof v.showFilamentName==='boolean'&&typeof v.showLaneInfinite==='boolean'&&typeof v.showUnitIcons==='boolean'){
   for(let p=v;p;p=p.$parent)if(p.$el===card||p.$el instanceof Element&&card.contains(p.$el))return v;
   break;
  }
 }
 return null;
}
const displayMenuPairs=[['Show Filament Name',afcGerman.ShowFilamentName],['Show Infinite Button',afcGerman.ShowLaneInfinite],['Show Unit Icons',afcGerman.ShowUnitIcons],['Show TD-1 Color',afcGerman.ShowTd1Color]];
function localizeDisplayMenu(list){
 // Fallback for locale bundles not yet refreshed; operate only on the confirmed settings list.
 for(const title of qa('.v-list-item__title',list)){
  if(title.closest('[data-ace-vendor-display]'))continue;
  const text=title.textContent.trim(),pair=displayMenuPairs.find(p=>p.includes(text));let translated=pair?.[de()?1:0];
  const en=text.match(/^Show (Tool|Unit) "(.+)"$/),ger=text.match(/^(Werkzeug|Einheit) „(.+)“ anzeigen$/);
  if(en&&de())translated=`${en[1]==='Tool'?'Werkzeug':'Einheit'} „${en[2]}“ anzeigen`;
  if(ger&&!de())translated=`Show ${ger[1]==='Werkzeug'?'Tool':'Unit'} "${ger[2]}"`;
  if(translated&&translated!==text&&title.childNodes.length===1&&title.firstChild.nodeType===3)title.firstChild.nodeValue=title.firstChild.nodeValue.replace(text,translated);
 }
}
// Mainsail uses native Vuetify checkbox rows (not Fluidd list titles).
// Clone only the presentation, never Vue handlers or native setting state.
let msVendorCheckboxId=0;
function mainsailVendorSetting(list){
 const stock=[...list.children].find(r=>!r.hasAttribute('data-ace-vendor-display')&&q('.v-input--checkbox input[type=checkbox]',r));
 if(!stock)return;
 let item=q('[data-ace-vendor-display]',list);
 if(!item){
  item=stock.cloneNode(true);item.removeAttribute('id');item.dataset.aceVendorDisplay='1';
  const input=q('input[type=checkbox]',item),label=q('.v-label',item);
  const id='ace-ms-vendor-display-'+(++msVendorCheckboxId);input.id=id;label.htmlFor=id;
  input.addEventListener('change',()=>{showFilamentVendor=input.checked;try{localStorage.setItem(vendorDisplayKey,String(showFilamentVendor));}catch{}mainsailVendorSetting(list);renderLaneVendors();});
  // cloneNode copies the ripple DOM, not Vuetify's click handler. Forward
  // clicks on that area to our real input, but never re-toggle input clicks.
  const hitArea=q('.v-input--selection-controls__input',item);
  hitArea.addEventListener('click',e=>{if(e.target===input)return;e.preventDefault();input.focus();input.click();});
  list.insertBefore(item,stock.nextSibling);
 }
 const input=q('input[type=checkbox]',item),label=q('.v-label',item),control=q('.v-input--checkbox',item),icon=q('.v-icon',item),ripple=q('.v-input--selection-controls__ripple',item),path=q('svg path',icon);
 // Follow theme/class changes from the stock row, then apply our own selection.
 const mirror=(target,source,selected=[])=>{const classes=[...source.classList].filter(c=>!selected.includes(c));if(showFilamentVendor)classes.push(...selected);const next=classes.join(' ');if(target.className!==next)target.className=next;};
 mirror(item,stock);mirror(control,q('.v-input--checkbox',stock),['v-input--is-label-active','v-input--is-dirty','primary--text']);mirror(icon,q('.v-icon',stock),['primary--text']);mirror(label,q('.v-label',stock));mirror(ripple,q('.v-input--selection-controls__ripple',stock),['primary--text']);
 input.checked=showFilamentVendor;input.setAttribute('aria-checked',String(showFilamentVendor));
 path.setAttribute('d',showFilamentVendor?'M10,17L5,12L6.41,10.58L10,14.17L17.59,6.58L19,8M19,3H5C3.89,3 3,3.89 3,5V19C3,20.1 3.9,21 5,21H19C20.1,21 21,20.1 21,19V5C21,3.89 20.1,3 19,3Z':'M19,3H5C3.89,3 3,3.89 3,5V19C3,20.1 3.9,21 5,21H19C20.1,21 21,20.1 21,19V5C21,3.89 20.1,3 19,3M19,5V19H5V5H19Z');
 setText(label,tr('Hersteller anzeigen','Show Filament Manufacturer'));
}
function renderVendorSetting(){
 const active=card?qa('.v-menu__content.menuable__content__active .v-list,.v-menu__content.v-menu__content--active .v-list').filter(l=>displaySettingsOwner(l)):[];
 for(const item of qa('[data-ace-vendor-display]'))if(!active.includes(item.parentElement)||!units().length)item.remove();
 for(const list of active){
  localizeDisplayMenu(list);if(!units().length)continue;
  if(isMainsail){mainsailVendorSetting(list);continue;}
  let item=q('[data-ace-vendor-display]',list);
  if(!item){
   item=node('div',undefined,'v-list-item v-list-item--dense ace-vendor-display-option');item.dataset.aceVendorDisplay='1';
   const label=node('label',undefined,'ace-vendor-display-label'),input=node('input');input.type='checkbox';
   // Match the stock Vuetify MDI checkbox artwork; keep the real input for keyboard/AT.
   const check=node('span',undefined,'ace-vendor-display-check');
   const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('aria-hidden','true');svg.setAttribute('focusable','false');
   for(const [cls,d] of [['ace-check-off','M19,3H5C3.89,3 3,3.89 3,5V19C3,20.1 3.9,21 5,21H19C20.1,21 21,20.1 21,19V5C21,3.89 20.1,3 19,3M19,5V19H5V5H19Z'],['ace-check-on','M10,17L5,12L6.41,10.58L10,14.17L17.59,6.58L19,8M19,3H5C3.89,3 3,3.89 3,5V19C3,20.1 3.9,21 5,21H19C20.1,21 21,20.1 21,19V5C21,3.89 20.1,3 19,3Z']]){const path=document.createElementNS(svg.namespaceURI,'path');path.setAttribute('class',cls);path.setAttribute('d',d);path.setAttribute('fill-rule','evenodd');svg.append(path);}
   check.append(input,svg);
   const text=node('span',undefined,'v-list-item__title');label.append(check,text);item.append(label);
   input.addEventListener('change',()=>{showFilamentVendor=input.checked;try{localStorage.setItem(vendorDisplayKey,String(showFilamentVendor));}catch{}renderLaneVendors();});
   const first=list.firstElementChild;list.insertBefore(item,first?.nextSibling||null);
  }
  q('input',item).checked=showFilamentVendor;setText(q('.v-list-item__title',item),tr('Hersteller anzeigen','Show Filament Manufacturer'));
 }
}
function reelBody(reel){
 for(let v=reel.__vue__;v;v=v.$parent){
  if(typeof v.name==='string'&&'spoolFilamentVendor' in v&&'spoolFilamentName' in v&&v.$el instanceof Element&&v.$el.contains(reel)&&card.contains(v.$el))return v;
 }
 return null;
}
function renderLaneVendors(){
 const keep=new Set();
 if(card&&showFilamentVendor&&valid())for(const reel of qa('.afc-unit-lane .filamentSpool',card)){
  const v=reelBody(reel);if(!v||!units().some(n=>unit(n).lanes.includes(v.name)))continue;
  // Stock Fluidd's vendor getter only covers Spoolman. Native AFC's manually
  // entered manufacturer is spool_vendor in the polled lane object.
  const lane=status['AFC_lane '+v.name];if(lane?.prep!==true||lane?.load===false)continue;
  const vendor=[v.spoolFilamentVendor,lane.spool_vendor].find(x=>typeof x==='string'&&x.trim())?.trim();if(!vendor)continue;
  const body=v.$el,first=body.firstElementChild;if(!first||!first.contains(reel))continue;
  let row=[...body.children].find(x=>x.hasAttribute('data-ace-lane-vendor'));
  if(!row){row=node('div',undefined,'ace-lane-vendor-name');row.dataset.aceLaneVendor=v.name;}
  if(first.nextElementSibling!==row)body.insertBefore(row,first.nextSibling);
  setText(row,vendor);if(row.title!==vendor)row.title=vendor;keep.add(row);
 }
 for(const row of qa('[data-ace-lane-vendor]'))if(!keep.has(row))row.remove();
}

function sync(){const found=findCard();if(found!==card||!extras?.isConnected){extras?.remove();restoreMenu();if(nativeTitle){setText(nativeTitle,'AFC');nativeTitle.removeAttribute('data-ace-native-title');nativeTitle=null;}card=found;extras=null;lastSignature='';if(card){const body=q('.v-card__text',card);if(body){extras=node('div',undefined,'ace-native-extras');body.prepend(extras);}}}if(card){const body=q('.v-card__text',card);positionExtras(body);const h=q(isMainsail?'.panel-toolbar':'.collapsable-card-title,.v-card__title',card);if(h&&(!nativeTitle?.isConnected||!h.contains(nativeTitle)))nativeTitle=qa('span,h2,h3',h).find(e=>!e.children.length&&norm(e.textContent)==='AFC')||null;if(nativeTitle){nativeTitle.dataset.aceNativeTitle='1';const n=connected()[0];setText(nativeTitle,valid()&&single()?(unit(n).panel_protocol==='ace2'?'ACE 2 Pro':'ACE Pro'):'AFC');}}renderExtras();renderBypass();updateMenu();completeAfcGerman();renderVendorSetting();renderLaneVendors();localizeNative();localizeBypassWarning();if(isMainsail)msEnhanceDialogs();else enhanceSpoolDialogs();localizeEjectPrompt();}
function setText(target,value){if(target&&target.textContent!==value)target.textContent=value;}
// AFC supports both legacy string maps and arrays of mapped tools.
function toolLabel(value){const entries=Array.isArray(value)?value:[value];const tools=entries.filter(v=>typeof v==='string'&&v.trim()).map(v=>v.trim().toUpperCase());return [...new Set(tools)].join(', ')||'—';}
function optionSelect(vals,value){const s=node('select');for(const [v,label] of vals){const o=node('option',label);o.value=v;s.append(o);}if(vals.some(x=>x[0]===value))s.value=value;return s;}
function field(label,input){const l=node('label',undefined,'ace-native-field');l.append(node('span',label),input);return l;}
function buttonRow(...buttons){const r=node('div',undefined,'ace-native-dialog-actions');r.append(...buttons);return r;}
function openDialog(m){if(dialog?.open)return;mode=m;selected=dialogUnits(m)[0]||'';selectedLane='';snapshot='';settingsSession=null;settingsDraft=null;fields.clear();msg='';dialog=node('dialog',undefined,'ace-native-dialog '+(card?.closest('.v-application')?.classList.contains('theme--light')?'theme--light':'theme--dark'));const app=card?.closest('.v-application')||document.body;app.append(dialog);dialog.addEventListener('cancel',e=>{if(busy)e.preventDefault();});const opened=dialog;dialog.addEventListener('close',()=>{opened.remove();if(dialog===opened){dialog=null;mode='';settingsSession=null;settingsDraft=null;fields.clear();}});const h=node('div',undefined,'ace-native-dialog-head');const close=nativeBtn('×',()=>{if(!busy)dialog.close();});close.classList.add('ace-native-close');close.setAttribute('title',tr('Schließen','Close'));h.append(node('span',labels[m](),'font-weight-light'),close);const body=node('div',undefined,'ace-native-dialog-body');body.id='ace-native-dialog-body';const unitSelect=optionSelect(dialogUnits(m).map(n=>[n,un(n)]),selected);unitSelect.id='ace-native-unit';unitSelect.onchange=()=>{selected=unitSelect.value;selectedLane='';snapshot='';settingsSession=null;settingsDraft=null;fields.clear();buildBody();};const footer=node('div',undefined,'ace-native-message');footer.setAttribute('role','status');const unitField=field(tr('Einheit','Unit'),unitSelect);unitField.hidden=unitSelect.options.length===1;dialog.append(h,unitField,body,footer);try{buildBody();dialog.showModal();updateDialog();}catch(e){console.error('ACE panel: dialog initialization',e);body.replaceChildren(node('p',tr('Dialog konnte nicht aufgebaut werden: ','Could not build dialog: ')+String(e.message||e)));if(!dialog.open)dialog.showModal();}}
// Manual park calibration: explicit lane selection, never an automatic motion.
const parkCalibrationLanes=n=>(Array.isArray(unit(n).lanes)?unit(n).lanes:[]).filter(safe);
const parkCalibrationSelection=()=>dialog?qa('input[data-park-calibration-lane]',dialog).filter(x=>x.checked).map(x=>x.value):[];
function parkCalibrationReason(n,chosen){
    const u=unit(n),a=status.AFC||{},s=u.panel_sensors||{};
    if(busy)return tr('Kalibrierung läuft.','Calibration running.');
    if(!u.panel_park_calibrate_supported)return tr('CC1-ACE2-Erweiterung nicht aktiv.','CC1 ACE2 extension not active.');
    const blocked=calibrationBlock(n,true);if(blocked)return blocked;
    if(u.panel_settings?.state==='applied'||u.panel_calibration?.state==='applied')return tr('Konfiguration gespeichert. Zuerst Klipper neu starten.','Configuration saved. Restart Klipper first.');
    if(!chosen.length)return tr('Mindestens eine belegte Lane auswählen.','Select at least one occupied lane.');
    const lanes=parkCalibrationLanes(n);
    if(new Set(chosen).size!==chosen.length||chosen.some(l=>!lanes.includes(l)||status['AFC_lane '+l]?.prep!==true))return tr('Ausgewählte Filamentspur nicht bereit.','Selected filament lane not ready.');
    const loaded=a.current_load;
    if(loaded&&(!lanes.includes(loaded)||status['AFC_lane '+loaded]?.prep!==true))return tr('Geladene Filamentspur nicht eindeutig bereit.','Loaded filament lane not confirmed ready.');
    if(s.hub!==!!loaded||s.tool!==!!loaded)return tr('Sensorzustand passt nicht zum Ladezustand. Filamentweg prüfen.','Sensors do not match loaded state. Inspect filament path.');
    return '';
}
function buildParkCalibration(body){
    const all=node('input');all.type='checkbox';all.id='ace-native-park-calibration-all';
    body.append(field(tr('Alle belegten Lanes auswählen','Select all occupied lanes'),all));
    const list=node('div');list.id='ace-native-park-calibration-lanes';
    for(const lane of parkCalibrationLanes(selected)){
        const check=node('input');check.type='checkbox';check.value=lane;check.dataset.parkCalibrationLane='1';
        check.onchange=updateDialog;list.append(field(lane,check));
    }
    all.onchange=()=>{for(const x of qa('input[data-park-calibration-lane]',list))x.checked=all.checked&&!x.disabled;updateDialog();};
    body.append(list);
    const warning=node('div',undefined,'ace-native-park-calibration-warning');warning.append(node('strong',tr('Hinweis','Notice')),node('p',tr('Ein im Toolhead geladenes Filament wird vor der Kalibrierung automatisch entladen. Nach der Kalibrierung wird es nicht automatisch wieder geladen.','Filament loaded in the toolhead is automatically unloaded before calibration. It is not automatically reloaded afterwards.')));body.append(warning);
    const cancel=nativeBtn(tr('Abbrechen','Cancel'),()=>{if(!busy)dialog.close();});cancel.id='ace-native-park-calibration-cancel';
    const start=nativeBtn(tr('Kalibrieren','Calibrate'),()=>{
        const n=selected, chosen=parkCalibrationSelection(), opened=dialog;
        if(!safe(un(n))||parkCalibrationReason(n,chosen))return;
        run(`AFC_ACE_PARK_CALIBRATE UNIT=${un(n)} LANES=${chosen.join(',')}`,()=>dialog===opened&&selected===n&&!parkCalibrationReason(n,chosen)).then(ok=>{if(ok&&dialog===opened)opened.close();else updateDialog();});
    });start.id='ace-native-park-calibration-start';
    body.append(buttonRow(cancel,start));const hint=node('small',undefined,'ace-native-hint');hint.id='ace-native-park-calibration-hint';hint.setAttribute('role','status');body.append(hint);
}
function updateParkCalibration(){
    const all=q('#ace-native-park-calibration-all',dialog),start=q('#ace-native-park-calibration-start',dialog),cancel=q('#ace-native-park-calibration-cancel',dialog),hint=q('#ace-native-park-calibration-hint',dialog);
    if(!all||!start||!cancel||!hint)return;
    const boxes=qa('input[data-park-calibration-lane]',dialog), lanes=parkCalibrationLanes(selected);
    const eligible=boxes.filter(x=>lanes.includes(x.value)&&status['AFC_lane '+x.value]?.prep===true);
    for(const x of boxes){x.disabled=busy||!eligible.includes(x);if(!busy&&!eligible.includes(x))x.checked=false;}
    all.disabled=busy||!eligible.length;all.checked=!!eligible.length&&eligible.every(x=>x.checked);all.indeterminate=eligible.some(x=>x.checked)&&!all.checked;
    const reason=parkCalibrationReason(selected,parkCalibrationSelection());setDisabled(start,!!reason);setDisabled(cancel,busy);start.title=reason;setText(hint,busy?'':reason);hint.hidden=busy||!reason;
}

// Server-owned supply calibration session. Closing the dialog does not release
// the reservation; reopen to resume or explicitly cancel. No replay on timeout.
function supplyBlock(n){
 const p=status.ace2_cc1||{},r=p.park_recovery,raw=status[n]||{};
 if(!supports(n,'supply'))return tr('Zuführlängen-Kalibrierung nicht verfügbar.','Supply length calibration unavailable.');
 const block=calibrationBlock(n,false,false,true);if(block)return block;
 if(r?.operation_active!==false||r?.in_toolchange!==false||raw.ace_status!=='ready'||raw.ace_action!=='')return tr('ACE muss stillstehen.','ACE must be stationary.');
 if(['ready','applied'].includes(p.calibration_state)||['ready','applied'].includes(p.settings?.state))return tr('Andere Kalibrierung oder Einstellungen zuerst abschließen.','Finish the other calibration or settings review first.');
 return '';
}
function supplyPrepareAllowed(n,l,all){
 return !supplyBlock(n)&&!unit(n).panel_supply?.state&&safe(l)&&unit(n).lanes.includes(l)
  &&['0','1'].includes(all)&&status['AFC_lane '+l]?.prep===false&&status.configfile?.save_config_pending===false;
}
function supplySessionAllowed(n,id,action){
 const r=unit(n).panel_supply||{};
 if(supplyBlock(n)||!safe(id)||r.id!==id||!safe(r.lane)||!unit(n).lanes.includes(r.lane))return false;
 const l=status['AFC_lane '+r.lane];
 if(action==='measure')return r.state==='prepared'&&l?.prep===true;
 if(action==='save')return ['ready','applied'].includes(r.state)&&l?.prep===true&&l.loaded_to_hub===true&&status.configfile?.save_config_pending===false;
 if(action==='cancel')return ['prepared','ready','failed','interrupted'].includes(r.state)
   &&(l?.prep===false||r.state==='ready'&&l?.loaded_to_hub===true);
 return false;
}
function buildSupply(body){
 const root=node('div');root.id='ace-native-supply';body.append(root);
 const hint=node('small',undefined,'ace-native-hint');hint.id='ace-native-supply-hint';hint.setAttribute('role','status');body.append(hint);
}
function updateSupply(){
 const root=q('#ace-native-supply',dialog),hint=q('#ace-native-supply-hint',dialog);if(!root)return;
 const n=selected,r=unit(n).panel_supply||{},key=JSON.stringify([r.state||'',r.id||'',r.error||'',r.proposed||null,n]);
 if(root.dataset.key!==key){
  root.dataset.key=key;root.replaceChildren();
  if(!r.state){
   root.append(node('p',tr('Haben alle vier Lanes die gleiche Schlauchlänge bis zum 4-in-1-Verteiler?','Do all four lanes have the same tube length up to the 4-in-1 merger?')));
   const all=optionSelect([['','—'],['1',tr('Ja – eine Lane messen, Wert für alle vier','Yes – measure one lane, use value for all four')],['0',tr('Nein – Lanes einzeln messen','No – measure lanes individually')]],'');all.id='ace-native-supply-all';all.onchange=updateSupply;root.append(field(tr('Gleiche Schlauchlängen','Equal tube lengths'),all));
   const lanes=unit(n).lanes.filter(safe).map(l=>[l,l.toUpperCase()]);const l=optionSelect([['','—'],...lanes],'');l.id='ace-native-supply-lane';l.onchange=updateSupply;root.append(field(tr('Zu messende Lane','Lane to measure'),l));
   root.append(node('p',tr('Die ausgewählte Lane muss leer sein. Andere bereits geparkte Lanes dürfen eingesetzt bleiben. Die Vorbereitung sperrt den automatischen Einzug, startet aber keine Bewegung.','The selected lane must be empty. Other parked lanes may remain inserted. Preparation disables automatic staging but starts no motion.')));
   const prepare=nativeBtn(tr('Kalibrierung vorbereiten','Prepare calibration'),()=>{const lane=l.value,a=all.value;if(!supplyPrepareAllowed(n,lane,a))return;run(`CC_ACE_SUPPLY_PREPARE UNIT=${un(n)} LANE=${lane} ALL=${a}`,()=>selected===n&&supplyPrepareAllowed(n,lane,a));});prepare.id='ace-native-supply-prepare';root.append(prepare);
  }else{
   root.append(node('p',`${r.lane?.toUpperCase()||''} · ${r.all_lanes?tr('Alle vier Lanes','All four lanes'):tr('Nur ausgewählte Lane','Selected lane only')}`));
   root.append(node('p',tr('Automatischer Einzug gesperrt. Der Zustand bleibt auch beim Schließen des Dialogs erhalten.','Automatic staging disabled. The reservation persists if the dialog is closed.')));
   if(r.state==='prepared'){
    root.append(node('p',tr('Filament bis zum mechanischen Anschlag in die ausgewählte Lane einführen. Erst danach die Messung bestätigen.','Insert filament to the mechanical stop in the selected lane. Confirm measurement only afterwards.')));
    const measure=nativeBtn(tr('Filament eingeführt – Messung starten','Filament inserted – start measurement'),()=>run(`CC_ACE_SUPPLY_MEASURE UNIT=${un(n)} ID=${r.id} INSERTED=1`,()=>selected===n&&supplySessionAllowed(n,r.id,'measure')));measure.id='ace-native-supply-measure';root.append(measure);
   }else if(r.state==='running')root.append(node('p',tr('Messung läuft: Hub anfahren, parken, erneut anfahren und wieder parken.','Measuring: approach hub, retract, approach again, then park.')));
   else if(r.state==='ready'){
    root.append(table([tr('Messwert','Measurement'),'mm'],[[tr('Erste Sensoranfahrt','First sensor approach'),r.first],[tr('Gemessener Rückzug','Measured retract'),r.retract],[tr('Zweite Anfahrt ab Parkposition','Second approach from park'),r.approach],[tr('Zweite absolute Sensorposition','Second absolute sensor position'),r.second],[tr('Mittelwert','Mean'),r.proposed],[tr('Letzter Rückzug','Final park retract'),r.final_park]]));
    root.append(table(['Lane',tr('Bisher (mm)','Previous (mm)'),tr('Neu (mm)','New (mm)')],Object.entries(r.old||{}).map(([lane,old])=>[lane,old,r.proposed])));
    root.append(node('p',tr('Filament ist wieder geparkt. Speichern aktualisiert dist_hub und startet Klipper neu.','Filament is parked again. Save updates dist_hub and restarts Klipper.')));
    const save=nativeBtn(tr('Speichern & Klipper neu starten','Save & restart Klipper'),()=>restartPanel(`CC_ACE_SUPPLY_SAVE UNIT=${un(n)} ID=${r.id}`,()=>selected===n&&supplySessionAllowed(n,r.id,'save')));save.id='ace-native-supply-save';root.append(save);
   }else if(r.state==='applied'){
    root.append(node('p',tr('Konfiguration gespeichert. Neustart erforderlich.','Configuration saved. Restart required.')));
    const save=nativeBtn(tr('Klipper neu starten','Restart Klipper'),()=>restartPanel(`CC_ACE_SUPPLY_SAVE UNIT=${un(n)} ID=${r.id}`,()=>selected===n&&supplySessionAllowed(n,r.id,'save')));save.id='ace-native-supply-save';root.append(save);
   }else if(r.state==='failed'||r.state==='interrupted'){
    root.append(node('p',r.error||tr('Messung nicht bestätigt.','Measurement unconfirmed.')));
    root.append(node('p',tr('Filament aus der ausgewählten Lane entfernen, gemeinsamen Weg prüfen und danach Abbruch bestätigen.','Remove the selected filament, inspect the shared path, then confirm cancellation.')));
   }
   if(['prepared','ready','failed','interrupted'].includes(r.state)){
    const cancel=nativeBtn(tr('Abbrechen / Messwert verwerfen','Cancel / discard measurement'),()=>run(`CC_ACE_SUPPLY_CANCEL UNIT=${un(n)} ID=${r.id}`,()=>selected===n&&supplySessionAllowed(n,r.id,'cancel')));cancel.id='ace-native-supply-cancel';root.append(cancel);
   }
  }
 }
 const all=q('#ace-native-supply-all',root),lane=q('#ace-native-supply-lane',root),prepare=q('#ace-native-supply-prepare',root);
 if(prepare){setDisabled(prepare,!supplyPrepareAllowed(n,lane.value,all.value));all.disabled=lane.disabled=busy;}
 for(const a of ['measure','save','cancel']){const b=q('#ace-native-supply-'+a,root);if(b)setDisabled(b,!supplySessionAllowed(n,r.id,a));}
 const block=supplyBlock(n);setText(hint,block||(!r.state&&lane?.value&&status['AFC_lane '+lane.value]?.prep!==false?tr('Ausgewählte Lane zuerst leeren.','Empty the selected lane first.'):
    r.state==='prepared'&&status['AFC_lane '+r.lane]?.prep===true?tr('Bei Abbruch zuerst Filament entfernen.','Remove filament before cancelling.'):'') );
 if(hint)hint.hidden=!hint.textContent;
 const selector=q('#ace-native-unit',dialog);if(selector)selector.disabled=busy||!!r.state;
}
function vendorAllowed(n,l){const p=status.ace2_cc1, row=status['AFC_lane '+l];return valid()&&!busy&&supports(n,'vendor')&&unit(n).lanes.includes(l)&&safe(l)&&(typeof row?.spool_vendor==='string'||row?.spool_vendor===null)&&p?.park_recovery?.operation_active===false&&p?.park_recovery?.in_toolchange===false;}
function buildBody(){if(!dialog)return;const body=q('#ace-native-dialog-body',dialog);body.replaceChildren();const u=unit(selected);if(mode==='supply'){buildSupply(body);updateDialog();return;}if(mode==='park_calibration'){buildParkCalibration(body);updateDialog();return;}if(mode==='calibration'||mode==='park'){const lanes=(Array.isArray(u.lanes)?u.lanes:[]).filter(safe).map(l=>[l,toolLabel(status['AFC_lane '+l]?.map)+' > '+l.toUpperCase()]);const l=optionSelect(lanes,selectedLane);selectedLane=l.value;l.id='ace-native-lane';l.onchange=()=>{selectedLane=l.value;for(const x of qa('#ace-native-tail,#ace-native-recover',dialog))x.checked=false;updateDialog();};body.append(field(tr('Filamentspur','Filament lane'),l));}if(mode==='calibration'){body.append(node('p',tr('Drucker im Leerlauf, beide Sensoren frei, Toolhead entladen und Bypass aus.','Idle printer, both sensors clear, tool unloaded, bypass off.')));const bowden=node('p');bowden.id='ace-native-current-bowden';body.append(bowden);const samples=optionSelect([['1','1'],['3','3'],['5','5']],'3');samples.id='ace-native-samples';body.append(field(tr('Messdurchläufe','Samples'),samples));const start=nativeBtn(tr('Kalibrierung starten','Start calibration'),()=>{const n=selected,l=selectedLane,count=samples.value;if(!calibrationStart(n,l)||!['1','3','5'].includes(count))return;run(`CC_ACE_BOWDEN_CALIBRATE UNIT=${un(n)} LANE=${l} SAMPLES=${count}`,()=>selected===n&&selectedLane===l&&calibrationStart(n,l));});start.dataset.guard='calibrate';body.append(start);progress=node('div');progress.id='ace-native-result';body.append(progress);}else if(mode==='encoder'){const b=nativeBtn(tr('Messwerte abrufen','Read counters'),()=>run(`CC_ACE_FEED_INFO UNIT=${un(selected)}`,()=>encoderAllowed(selected)));b.dataset.guard='idle';body.append(b,node('div',undefined,'ace-native-result'));body.lastChild.id='ace-native-result';body.insertBefore(node('p',tr('Gespeicherte Bewegungsdaten der letzten bzw. aktuellen Bewegung; keine Live-Schlupfmessung.','Stored last/current movement counters; not a live slip measurement.'),'dim--text'),body.lastChild);if(safeIdle(selected)&&status.pause_resume?.is_paused===false)b.click();}else if(mode==='park'){body.append(node('p',tr('Nur bestätigen, wenn die gewählte Spur tatsächlich vor dem 4-in-1-Adapter geparkt und der gesamte gemeinsame Filamentpfad frei ist.','Confirm only when this lane is physically parked upstream of the merger and the entire shared path is clear.')));const tail=node('input');tail.type='checkbox';tail.id='ace-native-tail';tail.onchange=updateDialog;body.append(field(tr('Parkposition und freien Filamentweg persönlich geprüft','I verified the park position and clear filament path'),tail));const recovery=node('div');recovery.id='ace-native-recovery';recovery.hidden=false;const recoveryText=node('p');recoveryText.id='ace-native-recovery-text';recovery.append(recoveryText);const recover=node('input');recover.type='checkbox';recover.id='ace-native-recover';recover.onchange=updateDialog;recovery.append(field(tr('Ladezuordnung und AFC-Fehler zurücksetzen','Reset loaded assignment and AFC error'),recover));body.append(recovery);const b=nativeBtn(tr('Parkposition bestätigen','Confirm park position'),()=>{if(!parkAllowed(selected))return;performPark(selected,selectedLane,parkPlan(selected),dialog);});b.dataset.guard='park';body.append(b);}else{const result=node('div');result.id='ace-native-result';body.append(result);}updateDialog();}
function table(headers,rows){const t=node('table',undefined,'ace-native-table'),h=node('tr');headers.forEach(x=>h.append(node('th',x)));t.append(h);for(const row of rows){const r=node('tr');row.forEach(x=>r.append(node('td',format(x))));t.append(r);}return t;}
const settingLabels={initial_target:['Automatisches Einzugsziel','Automatic initial target','mm'],stage_initial_dist:['Initiale Einzugslänge','Initial feed length','mm'],dist_hub:['Distanz zum Hub','Distance to hub','mm'],afc_bowden_length:['Gemeinsame Bowdenlänge','Shared Bowden length','mm'],afc_unload_bowden_length:['Bowdenlänge Entladen','Unload Bowden length','mm'],hub_clear_move_dis:['Parkstrecke','Park distance','mm'],feed_speed:['ACE-Ladegeschwindigkeit','ACE feed speed','mm/s'],retract_speed:['ACE-Entladegeschwindigkeit','ACE retract speed','mm/s'],load_approach_speed:['Sensoranfahrt','Sensor approach speed','mm/s'],load_approach_length:['Langsame Anfahrstrecke','Slow approach distance','mm'],sensor_approach_mm:['Toolhead-Suchreserve','Toolhead search reserve','mm'],load_gear_push:['Synchronisierte Extruderübergabe','Synchronized extruder handoff','mm'],sync_unload_mm:['Maximale Entlade-Suchstrecke','Maximum unload search distance','mm'],tool_stn:['Druckkopf-Ladestrecke','Toolhead loading distance','mm'],tool_stn_unload:['Druckkopf-Entladestrecke','Toolhead unloading distance','mm'],tool_load_speed:['Extruder-Ladegeschwindigkeit','Extruder loading speed','mm/s'],tool_unload_speed:['Synchronisierte Entladegeschwindigkeit','Synchronized unload speed','mm/s'],eject_buffer:['Zusätzliche Auswurfstrecke','Extra eject distance','mm'],bowden_overshoot:['Zusätzliche Hub-Suchstrecke','Extra hub search distance','mm']};
function updateDialog(){if(!dialog?.open)return;const message=q('.ace-native-message',dialog);const liveProgress=calibrationProgress();const notes=[liveProgress,msg==='OK'?'':msg].filter(Boolean).join(' · ');setText(message,notes);message.hidden=!notes;const u=unit(selected);if(mode==='supply'){updateSupply();return;}if(mode==='park_calibration'){q('#ace-native-unit',dialog).disabled=busy;updateParkCalibration();return;}const root=q('#ace-native-result',dialog);const recovery=q('#ace-native-recovery',dialog);if(recovery){const plan=parkPlan(selected);const key=JSON.stringify([selected,selectedLane,plan?.loaded,plan?.failure,plan?.reason]);if(!busy&&recovery.dataset.plan&&recovery.dataset.plan!==key){q('#ace-native-recover',dialog).checked=false;q('#ace-native-tail',dialog).checked=false;}recovery.dataset.plan=key;setText(q('#ace-native-recovery-text',dialog),tr('Entfernt die logische Zuordnung zum Druckkopf und setzt den AFC-Fehlerstatus zurück. Material, Farbe und Spulendaten bleiben erhalten. Keine Filamentbewegung.','Clears the logical toolhead assignment and AFC error state. Material, colour and spool data are preserved. No filament movement.'));recovery.hidden=false;}setText(q('#ace-native-current-bowden',dialog),tr('Aktuelle Bowdenlänge: ','Current Bowden length: ')+format(u.panel_bowden)+' mm');for(const b of qa('button[data-guard]',dialog)){const g=b.dataset.guard;setDisabled(b,g==='idle'?!encoderAllowed(selected):g==='park'?!parkAllowed(selected)||!status['AFC_lane '+selectedLane]?.prep:!clear(selected)||(g==='calibrate'&&!calibrationStart(selected,selectedLane)));guardHint(b,g);}for(const s of qa('#ace-native-unit,#ace-native-lane,#ace-native-samples,#ace-native-tail,#ace-native-recover',dialog))s.disabled=busy;if(!root)return;if(mode==='encoder'){const r=Array.isArray(u.panel_feed_info)?u.panel_feed_info:[],d=u.panel_encoder_diagnostic||{};const k=JSON.stringify([r,d]);if(root.dataset.key===k)return;root.dataset.key=k;root.replaceChildren();for(const note of encoderMessages(r,d))root.append(node('p',note,'dim--text'));if(r.length)root.append(table(['Slot','Motor (mm)','Encoder (mm)','Δ (mm)','Δ (%)'],r.map((v,i)=>{const m=Math.abs(Number(v.length)),e=Math.abs(Number(v.decoder));return [i+1,v.length,v.decoder,Number.isFinite(m-e)?(m-e).toFixed(1):'—',m>0&&Number.isFinite(e)?((m-e)/m*100).toFixed(1):'—'];})));}else if(mode==='calibration'){const r=u.panel_calibration||{},k=JSON.stringify([r,clear(selected),busy,calibrationActivity()]);if(root.dataset.key===k)return;root.dataset.key=k;root.replaceChildren();if(r.state==='running'){const p=node('progress');p.max=r.samples||1;p.value=r.rows?.length||0;root.append(node('p',`${tr('Messung','Sample')} ${p.value}/${p.max}`),p);}if(r.rows?.length)root.append(table(['#','Motor (mm)','Encoder (mm)','Δ (mm)'],r.rows.map((v,i)=>[i+1,v.motor,v.encoder,v.motor-v.encoder])));if(r.state==='ready'){root.append(node('p',`${r.lane} · [${r.section}] afc_bowden_length: ${r.old} → ${r.proposed} mm`),node('p',`${tr('Streuung','Spread')}: ${r.spread} mm · ${tr('Bisherige Entladelänge (wird ebenfalls aktualisiert)','Previous unload length (also updated)')}: ${r.unload} mm`));const discard=nativeBtn(tr('Verwerfen','Discard'),()=>run(`AFC_ACE_CALIBRATION_DISCARD UNIT=${un(selected)} ID=${r.id}`,()=>valid()&&safe(r.id)&&unit(selected).panel_calibration?.id===r.id&&unit(selected).panel_calibration.state==='ready')),apply=nativeBtn(tr('Wert speichern','Save value'),()=>{run(`AFC_ACE_CALIBRATION_APPLY UNIT=${un(selected)} ID=${r.id}`,()=>calibrationApply(selected,r.id));});setDisabled(discard,busy||!valid()||!safe(r.id));setDisabled(apply,!calibrationApply(selected,r.id));root.append(buttonRow(discard,apply));}else if(r.state==='applied'){root.append(node('p',tr('Gespeichert. Neustart erforderlich. ','Saved. Restart required. ')+(r.backup||'')));const b=nativeBtn(tr('Klipper neu starten','Restart Klipper'),()=>{restartPanel('RESTART',()=>calibrationRestart(selected,r.id));});setDisabled(b,!calibrationRestart(selected,r.id));root.append(b);}else if(r.state==='measurement_only')root.append(node('p',`${r.lane}: ${r.proposed} mm`),node('p',tr('Messwert vorhanden, keine sichere lokale Speicherung möglich. Keine Änderung gespeichert.','Measurement available, safe local save unavailable. No changes saved.')));else if(['failed','inconsistent'].includes(r.state))root.append(node('p',tr('Kalibrierung fehlgeschlagen oder inkonsistent. Keine Änderung gespeichert.','Calibration failed or inconsistent. No changes saved.')));}else if(mode==='settings'){renderSettings(root,u);}}
// Display is driven by the existing objects/query poll, not printer.gcode.script.
function settingsEditBlock(n,allowApplied=false){
 if(valid()&&(['printing','paused'].includes(status.print_stats?.state)||status.pause_resume?.is_paused===true))return tr('Einstellungen nur lesbar. Während eines laufenden oder pausierten Drucks sind Änderungen gesperrt.','Settings are read only. Changes are disabled during an active or paused print.');
 const block=calibrationBlock(n,false,true);if(block){
  const a=status.AFC||{},raw=status[n]||{},l=a.current_load;
  if(block===tr('Geladene Spur prüfen.','Check loaded lane.')&&safe(l)&&unit(n).lanes.includes(l)&&status['AFC_lane '+l]?.prep===true&&status['AFC_extruder '+raw.extruders?.[0]]?.lane_loaded===l&&[true,1].includes(unit(n).panel_sensors.hub)&&[true,1].includes(unit(n).panel_sensors.tool))return tr('Einstellungen nur lesbar. Zum Bearbeiten zuerst Filament aus dem Druckkopf entladen.','Settings are read only. Unload the toolhead before editing.');
  return block;
 }
 const p=status.ace2_cc1||{},r=p.park_recovery,raw=status[n]||{};
 if(r?.operation_active!==false||r?.in_toolchange!==false||raw.ace_status!=='ready'||raw.ace_action!=='')return tr('Filamentbewegung oder Werkzeugwechsel läuft.','Filament movement or tool change in progress.');
 if(['ready','applied'].includes(p.calibration_state))return tr('Ausstehende Kalibrierung zuerst abschließen.','Complete the pending calibration first.');
 if(status.configfile?.save_config_pending!==false)return tr('Konfigurationsstatus prüfen; SAVE_CONFIG darf nicht ausstehen.','Check configuration status; SAVE_CONFIG must not be pending.');
 if(!allowApplied&&p.settings?.state==='applied')return tr('Klipper zuerst neu starten.','Restart Klipper first.');
 if(!Array.isArray(p.settings_values)||!p.settings_values.length)return tr('Einstellungswerte nicht verfügbar.','Settings values unavailable.');
 return '';
}
function settingsRowsMatch(values,rows){
 if(!Array.isArray(values)||!values.length||!Array.isArray(rows)||values.length!==rows.length)return false;
 const keys=['key','option','section','value','kind','min','max','hub_reserve','unload_value'];
 return values.every((v,i)=>keys.every(k=>v[k]===rows[i][k]));
}
function settingsVerified(n,r){
 const u=unit(n),current=u.panel_settings;
 return settingsSession?.unit===n&&settingsSession.id===r?.id&&r.state==='ready'&&current?.id===r.id&&current.state==='ready'&&settingsRowsMatch(u.panel_settings_values,r.rows)&&settingsRowsMatch(u.panel_settings_values,current.rows);
}
function settingsDraftAllowed(n,d=settingsDraft){
 return !busy&&!settingsEditBlock(n)&&d?.unit===n&&d===settingsDraft&&settingsRowsMatch(unit(n).panel_settings_values,d.rows);
}
function settingsCanEdit(n,r){
 return settingsDraftAllowed(n)&&settingsVerified(n,r);
}
// Runtime rows are read-only snapshots, not CFG permissions. Local edits are
// provisional until the explicit review performs the existing checked read.
function settingsGeometryLocked(n,key){
 return (key==='stage_initial_dist'||key.startsWith('dist_hub_'))&&unit(n).lanes.some(l=>{const row=status['AFC_lane '+l];return !row||row.prep!==false||row.load===true||row.tool_loaded===true;});
}
function settingsRowForDraft(n,row,verified){
 if(row.source==='derived')return {...row,editable:false};
 const r=verified?{...row}:{...row,editable:true,source:'draft'};
 if(settingsGeometryLocked(n,r.key))return {...r,editable:false,reason:tr('Zum Ändern alle ACE-Spuren leeren.','Empty all ACE lanes before changing this setting.')};
 return r;
}
function settingsNote(note,block,editing,verified,available){
 if(!note)return;
 const locked=!!block;
 note.classList.toggle('ace-native-settings-locked',locked);
 note.classList.toggle('dim--text',!locked);
 setText(note,locked?tr('Bearbeitung gesperrt: ','Editing locked: ')+block:
   !available?tr('Einstellungswerte nicht verfügbar.','Settings values unavailable.'):
   busy?tr('Einstellungen werden geprüft…','Checking settings…'):
   verified?tr('Änderungen werden erst nach ausdrücklicher Bestätigung gespeichert.','Changes are saved only after explicit confirmation.'):
   tr('Änderungen sind zunächst ein lokaler Entwurf. Die Konfiguration wird bei „Änderungen prüfen“ geprüft.','Changes are a local draft. The configuration is checked when you choose Review changes.'));
}
function updateInitialBound(root){
 for(const [key,entry] of fields){
  if(!key.startsWith('initial_target_'))continue;
  const dist=fields.get('dist_hub_'+key.slice(15)),park=fields.get('hub_clear_move_dis');
  const d=dist?.input,p=park?.input;
  const target=d&&p&&d.value!==''&&p.value!==''&&Number.isFinite(Number(d.value))&&Number.isFinite(Number(p.value))?Math.floor(Number(d.value)-Number(p.value)):entry.row.value;
  entry.input.max=target;entry.input.value=target;
 }
 const entry=fields.get('stage_initial_dist');if(!entry||!Number.isFinite(entry.row.hub_reserve))return;
 const distances=[...fields].filter(([key])=>key.startsWith('dist_hub_')).map(([,v])=>v);
 const parkField=fields.get('hub_clear_move_dis');
 const reserve=parkField?Number(parkField.input.value):entry.row.hub_reserve;
 const validPark=Number.isFinite(reserve)&&reserve>=1&&(!parkField||parkField.input.value!==''&&(!parkField.row.editable||parkField.input.validity.valid));
 const validDistances=distances.length>0&&distances.every(({row,input})=>input.value!==''&&Number.isFinite(Number(input.value))&&(!row.editable||input.validity.valid));
 const max=validPark&&validDistances?Math.floor(Math.min(...distances.map(({input})=>Number(input.value)))-reserve):entry.row.max;
 entry.input.max=max;
 const hint=q('[data-initial-bound]',root);
 setText(hint,tr('Encoder-Ziel: '+entry.row.min+'–'+max+' mm; Obergrenze ist die Parkposition (Hub-Distanz minus Parkstrecke '+reserve+' mm). Zum Ändern der Einzugslänge oder Hub-Distanzen alle ACE-Spuren leeren.','Encoder target: '+entry.row.min+'–'+max+' mm; upper limit is the park position (hub distance minus park distance '+reserve+' mm). Empty all ACE lanes before changing the initial length or hub distances.'));
}
function renderSettings(root,u){
 const live=u.panel_settings_values,r=u.panel_settings||{},block=settingsEditBlock(selected);
 const available=valid()&&Array.isArray(live)&&live.length>0;
 const showEditor=available&&!block;
 // A real state/value transition invalidates local edits and any verified ID.
 // Our own request's busy flag is not a printer state transition.
 if(settingsDraft&&(!showEditor||settingsDraft.unit!==selected||!settingsRowsMatch(live,settingsDraft.rows))){
  if(settingsDraft.values.size&&r.state!=='applied'){
   msg=tr('Bearbeitung beendet: Zustand oder Werte geändert. Nicht gespeicherte Änderungen wurden verworfen.','Editing ended: state or values changed. Unsaved changes were discarded.');
   const message=q('.ace-native-message',dialog);setText(message,msg);if(message)message.hidden=false;
  }
  settingsDraft=null;settingsSession=null;
 }
 if(showEditor&&!settingsDraft){settingsDraft={unit:selected,rows:live.map(row=>({...row})),values:new Map()};settingsSession=null;}
 if(settingsSession&&!settingsVerified(selected,r))settingsSession=null;
 const verified=showEditor&&settingsVerified(selected,r),editing=showEditor&&!busy;
 // Changes in lane occupancy affect the already-existing geometry write guard.
 const dataRows=showEditor?(verified?r.rows:live).map(row=>settingsRowForDraft(selected,row,verified)):(available?live:[]);
 if(showEditor){for(const row of dataRows)if(!row.editable&&settingsDraft.values.has(row.key)){settingsDraft.values.delete(row.key);msg=tr('Nicht mehr bearbeitbare Eingabe verworfen.','A setting is no longer editable; its draft value was discarded.');}}
 const driverVersion=status.ace2_cc1?.version;
 const key=JSON.stringify([selected,available,showEditor?['edit',dataRows,verified?r.id:null]:['view',available?live:null,r.state==='applied'?r.id:null],de(),driverVersion]);
 if(snapshot===key){
  for(const {row,input} of fields.values())input.disabled=!editing||!row.editable;
  for(const b of qa('button[data-settings-save]',root))setDisabled(b,!editing);
  const discard=q('[data-settings-discard]',root);if(discard)setDisabled(discard,!editing);
  const restart=q('[data-settings-restart]',root);if(restart)setDisabled(restart,busy||!!settingsEditBlock(selected,true));
  settingsNote(q('[data-settings-note]',root),block,editing,verified,available);
  return;
 }
 snapshot=key;root.replaceChildren();fields.clear();
 if(typeof driverVersion==='string')root.append(node('p','ACE 2 Pro · '+driverVersion,'dim--text'));
 const note=node('p','','dim--text');note.dataset.settingsNote='1';note.setAttribute('role','status');root.append(note);
 settingsNote(note,block,editing,verified,available);
 if(!available){root.append(node('p',tr('Keine aktuellen Einstellungsdaten verfügbar. Status wird automatisch aktualisiert.','No current settings data available. Status refreshes automatically.')));return;}
 const data={rows:dataRows};
 if(r.state==='applied')root.append(node('p',tr('Gespeichert. Aktive Werte ändern sich erst nach Klipper-Neustart. ','Saved. Active values change after Klipper restart. ')+(r.backup||'')));
for(const [heading,keys] of [[tr('Filamentwege','Filament paths'),[...(data.rows||[]).filter(x=>x.key.startsWith('dist_hub_')).map(x=>x.key),'afc_bowden_length','hub_clear_move_dis','tool_stn','stage_initial_dist',...(data.rows||[]).filter(x=>x.key.startsWith('initial_target_')).map(x=>x.key)]],[tr('Fördergeschwindigkeiten','Speeds'),['feed_speed','retract_speed','load_approach_speed','tool_load_speed','tool_unload_speed']],[tr('Erweiterte Einstellungen','Advanced settings'),['load_approach_length','sensor_approach_mm','load_gear_push','sync_unload_mm','eject_buffer','bowden_overshoot']]]){if(!keys.some(key=>(data.rows||[]).some(row=>row.key===key)))continue;const section=node('details',undefined,'ace-native-settings-section');section.open=heading!==tr('Erweiterte Einstellungen','Advanced settings');section.append(node('summary',heading));for(const key of keys){const row=(data.rows||[]).find(x=>x.key===key);if(!row)continue;const label=settingLabels[row.option]||[row.option,row.option,''], input=node('input');if(row.kind==='bool'){input.type='checkbox';input.checked=!!row.value;}else{input.type='number';input.min=key==='sync_unload_mm'?50:row.min;input.max=key==='sync_unload_mm'?150:aceSpeedKeys.has(key)?Math.min(ACE2_MAX_SPEED,row.max):row.max;input.step=row.kind==='int'?1:'any';input.value=row.value??'';}if(showEditor&&row.editable&&settingsDraft.values.has(key)){const v=settingsDraft.values.get(key);if(input.type==='checkbox')input.checked=v;else input.value=v;}input.disabled=!editing||!row.editable;input.addEventListener('input',()=>{if(!settingsDraftAllowed(selected)||!row.editable)return;settingsDraft.values.set(key,input.type==='checkbox'?input.checked:input.value);input.setCustomValidity('');q('.ace-native-review',root)?.remove();updateInitialBound(root);});fields.set(key,{row,input});const f=field((de()?label[0]:label[1])+(key.startsWith('dist_hub_')?' · '+key.slice(9):key.startsWith('initial_target_')?' · '+key.slice(15):'')+(label[2]?' ('+label[2]+')':''),input);f.title=row.reason||`${row.section} · ${key}`;if(showEditor&&!row.editable)f.append(node('small',tr('Nur lesbar','Read only')+(row.reason?': '+settingReason(row.reason):''),'dim--text'));else if(showEditor&&row.source==='new')f.append(node('small',tr('Wird bei Änderung als lokaler Override angelegt','A local override will be created if changed'),'dim--text'));if(key.startsWith('initial_target_'))f.append(node('small',tr('Automatisch: Hub-Distanz minus Parkstrecke.','Automatic: hub distance minus park distance.'),'dim--text'));if(key==='stage_initial_dist'&&Number.isFinite(row.hub_reserve)){const hint=node('small','','dim--text');hint.dataset.initialBound='1';f.append(hint);}if(key==='afc_bowden_length')f.append(node('small',tr('Ein Wert für Laden und Entladen. Beide nativen AFC-Werte werden gemeinsam gespeichert.','One value for loading and unloading. Both native AFC values are saved together.'),'dim--text'));if(aceSpeedKeys.has(key))f.append(node('small',tr('Serienfirmware: maximal 100 mm/s.','Stock firmware: maximum 100 mm/s.'),'dim--text'));if(key==='tool_unload_speed')f.append(node('small',tr('Ganzzahlige mm/s; Kaltentladung weiterhin maximal 10 mm/s. Höhere Werte praktisch testen.','Integer mm/s; cold unload remains capped at 10 mm/s. Test higher speeds on hardware.'),'dim--text'));if(key==='sync_unload_mm')f.append(node('small',tr('Zulässig: 50–150 mm. Der tatsächliche Rückzugsweg wird sensorabhängig ermittelt.','Allowed: 50–150 mm. Actual retract distance is sensor-controlled.'),'dim--text'));section.append(f);}root.append(section);}
 updateInitialBound(root);
 if(!showEditor){
  if(r.state==='applied'){
   const b=nativeBtn(tr('Klipper neu starten','Restart Klipper'),()=>restartPanel(`AFC_ACE_SETTINGS_RESTART UNIT=${un(selected)} ID=${r.id}`,()=>!settingsEditBlock(selected,true)&&unit(selected).panel_settings?.id===r.id&&unit(selected).panel_settings?.state==='applied'));b.dataset.settingsRestart='1';setDisabled(b,busy||!!settingsEditBlock(selected,true));root.append(b);
  }
  return;
 }
 const discard=nativeBtn(tr('Verwerfen','Discard'),async()=>{
  const n=selected,d=settingsDraft,opened=dialog,current=unit(n).panel_settings;
  if(!settingsDraftAllowed(n,d))return;
  if(settingsVerified(n,current)){
   const ok=await run(`AFC_ACE_SETTINGS_DISCARD UNIT=${un(n)} ID=${current.id}`,()=>dialog===opened&&selected===n&&settingsDraft===d&&settingsCanEdit(n,current));
   if(!ok||dialog!==opened||selected!==n||settingsDraft!==d)return;
  }
  settingsSession=null;settingsDraft=null;snapshot='';msg='';updateDialog();
 });discard.dataset.settingsDiscard='1';
 const save=nativeBtn(tr('Änderungen prüfen','Review changes'),review);save.dataset.settingsSave='1';setDisabled(discard,!editing);setDisabled(save,!editing);const actions=buttonRow(discard,save);actions.classList.add('ace-native-sticky-actions');root.append(actions);
}
function settingReason(reason){if(!de())return reason;const translations={'Per-lane override exists; use manual configuration':'Individuelle Lane-Einstellung vorhanden; bitte manuell konfigurieren','Effective value unavailable':'Aktiver Wert nicht verfügbar','Include after target section; edit manually':'Include nach dem Zielabschnitt; bitte manuell bearbeiten','Include after override; edit manually':'Include nach dem Override; bitte manuell bearbeiten','Target occurs in SAVE_CONFIG; edit manually':'Eintrag befindet sich im SAVE_CONFIG-Block; bitte manuell bearbeiten','Invalid boolean override':'Ungültiger boolescher Konfigurationswert','Invalid numeric override':'Ungültiger numerischer Konfigurationswert','Unexpected continuation after setting':'Unerwartete Fortsetzungszeile nach dem Eintrag'};if(reason.startsWith('Local override differs from active setting: '))return 'Lokaler Wert weicht vom aktiven Wert ab: '+reason.split(': ')[1];if(reason.startsWith('Ambiguous override in '))return 'Mehrdeutiger Konfigurationseintrag in '+reason.slice('Ambiguous override in '.length);return translations[reason]||reason;}
function settingsChanges(){
 const changes={};
 for(const [key,{row,input}] of fields){
  if(!row.editable)continue;
  if(!input.reportValidity()||input.type==='number'&&input.value==='')return null;
  const value=row.kind==='bool'?input.checked:Number(input.value);
  if(!Number.isFinite(value)&&row.kind!=='bool')return null;
  if(aceSpeedKeys.has(key)&&!(value>=1&&value<=ACE2_MAX_SPEED)){input.setCustomValidity(tr('ACE 2 Pro: maximal 100 mm/s.','ACE 2 Pro: maximum 100 mm/s.'));input.reportValidity();return null;}
  if(key==='sync_unload_mm'&&!(Number.isInteger(value)&&value>=50&&value<=150)){
   input.setCustomValidity(tr('Zulässig: 50–150 mm.','Allowed: 50–150 mm.'));input.reportValidity();return null;
  }
  if(value!==row.value)changes[key]=value;
 }
 return changes;
}
async function review(){
 const n=selected,d=settingsDraft,opened=dialog,old=unit(n).panel_settings?.id;
 if(!settingsDraftAllowed(n,d))return;
 const changes=settingsChanges();if(!changes)return;
 if(!Object.keys(changes).length){msg=tr('Keine Änderungen.','No changes.');updateDialog();return;}
 // Every explicit review gets a fresh backend CFG digest and permissions.
 // No read command is sent just for opening or refreshing the dialog.
 settingsSession=null;
 const ok=await run(`AFC_ACE_SETTINGS_READ UNIT=${un(n)}`,()=>dialog===opened&&mode==='settings'&&selected===n&&settingsDraft===d&&settingsDraftAllowed(n,d));
 if(dialog!==opened||selected!==n||mode!=='settings'||settingsDraft!==d)return;
 const r=unit(n).panel_settings;
 if(!ok||!settingsDraftAllowed(n,d)||r?.state!=='ready'||!safe(r.id)||r.id===old||!settingsRowsMatch(d.rows,r.rows)){
  if(ok)msg=tr('Konfigurationsprüfung nicht bestätigt. Bitte erneut prüfen.','Configuration review not confirmed. Please review again.');
  snapshot='';updateDialog();return;
 }
 settingsSession={unit:n,id:r.id};
 const rejected=Object.keys(changes).filter(k=>{const row=r.rows.find(x=>x.key===k);return !row||!row.editable||settingsGeometryLocked(n,k);});
 if(rejected.length){
  for(const k of rejected)d.values.delete(k);
  const names=rejected.map(k=>{const row=r.rows.find(x=>x.key===k);const labels=settingLabels[row?.option]||[k,k,''];return (de()?labels[0]:labels[1])+(k.startsWith('dist_hub_')?' · '+k.slice(9):'');});
  msg=tr('Konfiguration erlaubt diese Änderungen nicht: ','Configuration does not allow changes to: ')+names.join(', ')+tr('. Betroffene Eingaben zurückgesetzt. Bitte übrige Änderungen erneut prüfen.','. Affected inputs reset. Review remaining changes again.');
  snapshot='';updateDialog();return;
 }
 snapshot='';updateDialog();
 if(!settingsCanEdit(n,r)||settingsDraft!==d)return;
 const checked=settingsChanges();
 if(!checked||JSON.stringify(checked)!==JSON.stringify(changes)){msg=tr('Eingaben haben sich geändert. Bitte erneut prüfen.','Inputs changed. Please review again.');updateDialog();return;}
 const rows=r.rows.filter(row=>Object.prototype.hasOwnProperty.call(changes,row.key)).map(row=>{
  const key=row.key,labels=settingLabels[row.option]||[row.option,row.option,''];const name=(de()?labels[0]:labels[1])+(key.startsWith('dist_hub_')?' · '+key.slice(9):'');
  return [`${name} [${row.section}] ${row.option}${row.source==='new'?tr(' (neu)',' (new)'):''}`,row.value,changes[key]];
 });
 const root=q('#ace-native-result',dialog);q('.ace-native-review',root)?.remove();const box=node('div',undefined,'ace-native-review');box.append(node('h3',tr('Geplante Änderungen in printer.cfg','Proposed changes in printer.cfg')),table([tr('Parameter','Setting'),tr('Bisher','Old'),tr('Neu','New')],rows));
 const guard=()=>dialog===opened&&selected===n&&settingsDraft===d&&box.isConnected&&settingsCanEdit(n,r)&&Object.keys(changes).every(k=>!settingsGeometryLocked(n,k));
 const save=nativeBtn(tr('Bestätigen und speichern','Confirm and save'),async()=>{
  if(!guard())return;
  const hex=[...new TextEncoder().encode(JSON.stringify(changes))].map(x=>x.toString(16).padStart(2,'0')).join('');
  const saved=await run(`AFC_ACE_SETTINGS_APPLY UNIT=${un(n)} ID=${r.id} DATA=${hex}`,guard);
  if(!saved&&dialog===opened&&selected===n&&settingsDraft===d){settingsSession=null;snapshot='';updateDialog();}
 });save.dataset.settingsSave='1';setDisabled(save,!guard());box.append(buttonRow(nativeBtn(tr('Zurück','Back'),()=>box.remove()),save));root.insertBefore(box,q('.ace-native-sticky-actions',root));setDisabled(save,!guard());box.scrollIntoView({block:'nearest'});
}

// Native manual AFC spool dialog in COSMOS Fluidd 1.38.1.
// Keep the real v-text-field and its v-model. Extend the native save callback only for ACE vendor metadata.
const spoolMaterials=['PLA','PLA+','PLA-LW','PLA Silk','PLA-CF','PETG','PETG-CF','PETG-GF','ABS','ABS-CF','ABS-GF','ASA','ASA-CF','TPU','TPE','PA','PA-CF','PA-GF','PC','PC-CF','PVA','HIPS'];
const spoolTranslations=new Map([
 ['Weight','Filamentgewicht'],
 ['The weight of the filament in grams (without spool).','Filamentgewicht in Gramm (ohne Spule).'],
 ['Set Spool','Spule speichern']
]);
const spoolPickers=new Map();
function spoolContext(root){
    const title=q('.card-heading .focus--text',root)?.textContent.trim()||'';
    if(!stockLabels.FilamentForLane.some(t=>{const [a,b='']=t.split('{name}');return t.includes('{name}')&&title.startsWith(a)&&title.endsWith(b)&&title.length>a.length+b.length;}))return null;
    const material=qa('input[placeholder="ABS"]',root);
    const weight=qa('input[type="number"][placeholder="1000"]',root);
    if(material.length!==1||weight.length!==1||material[0].type!=='text')return null;
    const field=material[0].closest('.v-input');
    if(!field||!field.parentElement?.classList.contains('sc-content')||!field.closest('.app-setting-control')||!root.contains(field))return null;
    const slot=material[0].closest('.v-input__slot');
    if(!slot||slot.parentElement?.parentElement!==field||!material[0].closest('.v-text-field__slot'))return null;
    return {input:material[0],field,slot,german:de()};
}
function translateSpool(root,german){
    const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);
    for(let text=walker.nextNode();text;text=walker.nextNode()){
        if(!text.parentElement?.closest('.sc-label,button[type=submit]'))continue;
        const raw=text.nodeValue,clean=raw.trim();
        const replacement=german?spoolTranslations.get(clean):[...spoolTranslations].find(([,v])=>v===clean)?.[0];
        if(replacement&&replacement!==clean)text.nodeValue=raw.replace(clean,replacement);
    }
}
function closeSpoolMenu(entry,focus=false){
    entry.menu.hidden=true;entry.button.setAttribute('aria-expanded','false');
    if(focus&&entry.button.isConnected)entry.button.focus();
}
function refreshSpoolPicker(entry,german){
    const {input,button,menu}=entry;
    const label=german?'Material aus Liste wählen':'Choose material from list';
    if(button.getAttribute('aria-label')!==label)button.setAttribute('aria-label',label);
    if(button.title!==label)button.title=label;
    updateMaterialOptions(entry,german);
    for(const option of menu.children){const selected=option.dataset.material===input.value;const value=String(selected);if(option.getAttribute('aria-pressed')!==value)option.setAttribute('aria-pressed',value);}
    const disabled=input.disabled||entry.originalReadonly;
    if(button.disabled!==disabled)button.disabled=disabled;
    if(disabled&&!menu.hidden)closeSpoolMenu(entry);
}
// Match the actual native Vue spool editor, not just translated lane text.
// This adapter targets the stock COSMOS Fluidd 1.38.1 setSpool/sendGcode contract.
// The local catalog is embedded by panel_manager in the overlay HTML, not fetched online.
const spoolCatalogData=(()=>{try{const c=JSON.parse(document.getElementById('ace-filament-catalog')?.textContent||'null');return c&&Array.isArray(c.vendors?.Generic)?c:null;}catch(e){return null;}})();
const spoolCatalog=spoolCatalogData?.vendors||null;
const spoolVendors=spoolCatalog?Object.keys(spoolCatalog):[];
function spoolMaterialList(entry){if(!entry.vendor)return spoolMaterials;const key=entry.vendor.select.value;return ((spoolCatalog&&Object.hasOwn(spoolCatalog,key)?spoolCatalog[key]:spoolCatalog?.Generic)||[]).map(r=>r.name);}
function catalogRow(entry,material=entry.input.value){
    const key=entry.vendor?.select.value;
    return spoolCatalog&&Object.hasOwn(spoolCatalog,key)?spoolCatalog[key].find(r=>r.name===material):undefined;
}
function refreshSpoolMetadata(entry){
    const v=entry.vendor;if(!v)return;
    const row=catalogRow(entry);
    let msg='';
    if(row?.outside_cc1)msg=tr('Herstellerempfehlung außerhalb der CC1-Grenzen: ','Manufacturer recommendation outside CC1 limits: ')+`${row.extruder_temp??'—'} / ${row.bed_temp??'—'} °C. `+tr('Nicht automatisch übernommen.','Not applied automatically.');
    else if(!row||row.extruder_temp==null||row.bed_temp==null)msg=tr('Temperaturangaben fehlen teilweise oder vollständig. Bitte prüfen.','Temperature data missing in part or entirely. Please check.');
    setText(v.note,msg);v.note.hidden=!msg;
}
function applySpoolSelection(entry,material){
    const v=entry.vendor;if(!v)return;
    const row=catalogRow(entry,material);
    v.idInput.value=row?.filament_id||'';
    if(v.vm.hasSpoolTempMacro){
        // Missing or out-of-range recommendations must not inherit another product's heat settings.
        const n=row?.extruder_temp,b=row?.bed_temp;
        v.vm.extruderTemp=Number.isInteger(n)&&n>=180&&n<=320?n:0;
        v.vm.bedTemp=Number.isInteger(b)&&b>=0&&b<=110?b:0;
    }
    refreshSpoolMetadata(entry);
}
function isCatalogRestricted(entry){return !!entry.vendor&&entry.vendor.select.value!=='__custom__';}
function updateMaterialOptions(entry,german){
    const restricted=isCatalogRestricted(entry), list=spoolMaterialList(entry);
    const options=restricted?list:['',...list];
    const signature=JSON.stringify(options);
    if(entry.optionsSignature!==signature){
        entry.optionsSignature=signature;entry.menu.replaceChildren();
        for(const material of options){
            const option=node('button',material,'ace-material-option');option.type='button';option.dataset.material=material;
            Object.assign(option.style,{display:'block',width:'100%',textAlign:'left',padding:'8px',color:'inherit',background:'transparent',border:'0',cursor:'pointer'});
            option.addEventListener('click',ev=>{ev.preventDefault();ev.stopPropagation();const current=spoolContext(entry.root);if(!entry.root.classList.contains('v-dialog--active')||current?.input!==entry.input||entry.input.disabled||(!isCatalogRestricted(entry)&&entry.input.readOnly)){closeSpoolMenu(entry);return;}if(material&&entry.input.value!==material){entry.input.value=material;entry.input.dispatchEvent(new Event('input',{bubbles:true}));}if(material)applySpoolSelection(entry,material);closeSpoolMenu(entry);entry.input.focus();refreshSpoolPicker(entry,current.german);});entry.menu.append(option);
        }
    }
    if(!restricted)setText(entry.menu.firstElementChild,german?'Eigene Eingabe …':'Custom entry …');
    if(entry.input.readOnly!==(entry.originalReadonly||restricted))entry.input.readOnly=entry.originalReadonly||restricted;
}
function changeSpoolVendor(entry){
    closeSpoolMenu(entry);
    if(isCatalogRestricted(entry)&&!spoolMaterialList(entry).includes(entry.input.value)){
        entry.input.value='';entry.input.dispatchEvent(new Event('input',{bubbles:true}));
    }
    applySpoolSelection(entry,entry.input.value);
    refreshSpoolPicker(entry,de());
}
function spoolEditor(root,ctx){
    const title=q('.card-heading .focus--text',root)?.textContent.trim()||'';
    for(let el=ctx.input;el&&root.contains(el);el=el.parentElement){
        for(let vm=el.__vue__,depth=0;vm&&depth<24;vm=vm.$parent,depth++){
            if(!safe(vm.name)||typeof vm.setSpool!=='function'||typeof vm.sendGcode!=='function'||typeof vm.$forceUpdate!=='function'||typeof vm.show!=='boolean'||typeof vm.disableSetBtn!=='boolean'||typeof vm.currentMaterial!=='string')continue;
            const lane=vm.name;
            const matches=stockLabels.FilamentForLane.some(t=>{const [a,b='']=t.split('{name}');return t.includes('{name}')&&title.startsWith(a)&&title.endsWith(b)&&norm(title.slice(a.length,b.length?-b.length:undefined))===norm(lane);});
            if(!matches)continue;
            const targets=units().filter(n=>supports(n,'vendor')&&unit(n).lanes.includes(lane));
            return {vm,lane,unit:targets.length===1?targets[0]:null};
        }
    }
    return null;
}
function vendorDraft(v){return (v.select.value==='__custom__'?v.input.value:v.select.value).trim();}
function removeSpoolVendor(entry){
    const v=entry.vendor;if(!v)return;
    if(v.vm.setSpool===v.save){v.vm.setSpool=v.original;if(!v.vm._isDestroyed)v.vm.$forceUpdate();}
    v.row.remove();entry.vendor=null;entry.input.readOnly=entry.originalReadonly;
}
function enhanceSpoolVendor(root,entry,ctx){
    const target=spoolEditor(root,ctx);
    let v=entry.vendor;
    if(v&&(!target||target.vm!==v.vm||target.lane!==v.lane||(target.unit!==null&&target.unit!==v.unit)||v.vm.setSpool!==v.save||!v.row.isConnected||v.row.parentElement!==ctx.field.closest('.app-setting-control').parentElement)){removeSpoolVendor(entry);v=null;}
    if(!v){
        if(!target?.unit||!spoolCatalog)return;
        const stored=status['AFC_lane '+target.lane]?.spool_vendor;
        if(typeof stored!=='string'&&stored!==null)return;
        const initial=stored??'';
        const initialChoice=spoolVendors.find(x=>x.toLowerCase()===initial.toLowerCase())||(!initial?'Generic':'__custom__');
        const initialMaterial=ctx.input.value;
        const row=node('div',undefined,'ace-spool-vendor');row.dataset.aceSpoolVendor='1';
        const label=node('label',undefined,'ace-spool-vendor-label');const hint=node('small');label.append(node('span'),hint);
        const controls=node('div',undefined,'ace-spool-vendor-controls');
        const select=optionSelect([...spoolVendors.map(x=>[x,x]),['__custom__','']],initialChoice);
        const input=node('input');input.type='text';input.value=initialChoice==='__custom__'?initial:'';input.hidden=select.value!=='__custom__';
        const error=node('small','','ace-spool-vendor-error');error.setAttribute('role','alert');error.hidden=true;
        const metadata=status['AFC_lane '+target.lane]||{};
        const initialId=typeof metadata.filament_id==='string'?metadata.filament_id:'';
        const initialName=typeof metadata.filament_name==='string'?metadata.filament_name:'';
        const idLabel=node('label',tr('Orca-Filament-ID','Orca filament ID'));
        const idInput=node('input');idInput.type='text';idInput.maxLength=128;idInput.placeholder=tr('Optional','Optional');idInput.setAttribute('aria-label','Orca filament ID');
        const note=node('small','','ace-spool-catalog-note');note.setAttribute('role','status');note.hidden=true;
        controls.append(select,input,idLabel,idInput,note,error);row.append(label,controls);
        v={...target,initial,initialMaterial,initialId,initialName,row,label,hint,select,input,idLabel,idInput,note,error,original:target.vm.setSpool,save:null,touched:false};entry.vendor=v;
        idInput.value=initialId||catalogRow(entry)?.filament_id||'';
        idInput.addEventListener('input',()=>{error.hidden=true;});
        refreshSpoolMetadata(entry);
        select.addEventListener('change',()=>{v.touched=true;input.hidden=select.value!=='__custom__';error.hidden=true;changeSpoolVendor(entry);if(!input.hidden)input.focus();});
        input.addEventListener('input',()=>{v.touched=true;v.idInput.value='';error.hidden=true;});
        // Vue's existing save event is rebound by $forceUpdate. Run the native
        // save implementation, collecting its original commands unchanged. Append
        // the hex-encoded vendor last (after any native spool-ID clearing), and
        // send one script through Fluidd's original sendGcode method.
        v.save=function(...args){
            if(this!==v.vm||this.name!==v.lane||!this.show||this.disableSetBtn)return;
            const value=vendorDraft(v),fid=v.idInput.value.trim();
            const selectionChanged=value!==v.initial||this.material!==v.initialMaterial||this.clearSpoolId===true;
            const product=selectionChanged||(!v.initialName&&catalogRow(entry,this.material))?this.material:v.initialName;
            const changed=selectionChanged||fid!==v.initialId||product!==v.initialName;
            if(fid.length>128||/[\s\p{C}]/u.test(fid)){setText(error,tr('Ungültige Orca-Filament-ID.','Invalid Orca filament ID.'));error.hidden=false;return;}
            if(!value){setText(error,tr('Bitte einen Herstellernamen eingeben.','Enter a manufacturer name.'));error.hidden=false;return;}
            // Existing off-catalog metadata is preserved when the manufacturer and material are untouched.
            if(isCatalogRestricted(entry)&&!spoolMaterialList(entry).includes(this.material)&&
                (v.touched||this.material!==v.initialMaterial)){
                setText(error,tr('Bitte ein Material aus der Herstellerliste wählen.','Select a material from the manufacturer list.'));error.hidden=false;return;
            }
            // Preserve untouched stored values. Only reject newly entered invalid temperatures.
            if(this.hasSpoolTempMacro){
                const invalid=(value,current,max)=> (this.clearSpoolId||value!==current)&&value!==null&&(!Number.isInteger(value)||value<0||value>max);
                if(invalid(this.extruderTemp,this.currentExtruderTemp,320)||invalid(this.bedTemp,this.currentBedTemp,110)){
                    setText(error,tr('Temperaturen prüfen (Düse 0–320 °C, Bett 0–110 °C).','Check temperatures (nozzle 0–320 °C, bed 0–110 °C).'));error.hidden=false;return;
                }
            }
            if(!changed)return v.original.apply(this,args);
            if(!root.classList.contains('v-dialog--active')||spoolEditor(root,ctx)?.unit!==v.unit||!vendorAllowed(v.unit,v.lane)||[...value,...product].some(ch=>ch!==' '&&/[\p{C}\p{Z}]/u.test(ch))){
                setText(error,tr('Hersteller momentan nicht speicherbar. Druckerzustand und Eingabe prüfen.','Manufacturer cannot be saved now. Check printer state and input.'));error.hidden=false;return;
            }
            const send=this.sendGcode,scripts=[];
            this.sendGcode=script=>{scripts.push(script);};
            try{v.original.apply(this,args);}finally{this.sendGcode=send;}
            const hex=[...new TextEncoder().encode(JSON.stringify({vendor:value,name:product,filament_id:fid}))].map(x=>x.toString(16).padStart(2,'0')).join('');
            scripts.push(`CC_ACE_SET_VENDOR UNIT=${un(v.unit)} LANE=${v.lane} DATA=${hex}`);
            return send.call(this,scripts.join('\n'));
        }.bind(v.vm);
        v.vm.setSpool=v.save;v.vm.$forceUpdate();
        // Insert beside the native material setting, not inside its Vue input.
        ctx.field.closest('.app-setting-control').before(row);
    }
    const label=tr('Hersteller','Manufacturer');setText(v.label.firstElementChild,label);
    setText(v.hint,(spoolCatalogData?.warning==='fallback'?tr('Ersatzkatalog aktiv: lokale JSON-Datei prüfen. ','Fallback catalog active: check local JSON file. '):'')+tr('Aus Liste wählen oder eigenen Namen eingeben.','Choose from the list or enter your own name.'));
    setText(v.select.firstElementChild,'Generic');
    setText(v.select.lastElementChild,tr('Eigene Eingabe …','Custom entry …'));
    if(v.select.getAttribute('aria-label')!==label)v.select.setAttribute('aria-label',label);
    const customLabel=tr('Eigener Hersteller','Custom manufacturer');if(v.input.getAttribute('aria-label')!==customLabel)v.input.setAttribute('aria-label',customLabel);
    const allowed=target?.unit===v.unit&&vendorAllowed(v.unit,v.lane);v.select.disabled=!allowed;v.input.disabled=!allowed;v.idInput.disabled=!allowed;setText(v.idLabel,tr('Orca-Filament-ID','Orca filament ID'));refreshSpoolMetadata(entry);
}
function removeSpoolPicker(root,entry){
    removeSpoolVendor(entry);entry.input.readOnly=entry.originalReadonly;entry.input.removeEventListener('input',entry.onInput);entry.input.removeEventListener('click',entry.onClick);
    entry.control.remove();entry.menu.remove();spoolPickers.delete(root);
}
function enhanceSpoolDialogs(){
    const active=new Set(qa('.v-dialog.v-dialog--active'));
    for(const [root,entry] of spoolPickers){
        const ctx=active.has(root)?spoolContext(root):null;
        if(!ctx||ctx.input!==entry.input||entry.field!==ctx.field||entry.slot!==ctx.slot||entry.control.parentElement!==ctx.slot||entry.button.parentElement!==entry.control||entry.menu.parentElement!==root)removeSpoolPicker(root,entry);
    }
    for(const root of active){
        const ctx=spoolContext(root);if(!ctx)continue;
        const {input,field,slot,german}=ctx;
        let entry=spoolPickers.get(root);
        if(!entry){
            const control=node('span',undefined,'ace-material-control');
            Object.assign(control.style,{position:'relative',display:'inline-flex',alignSelf:'center',alignItems:'center',justifyContent:'center',flex:'0 0 28px',width:'28px',minWidth:'28px',maxWidth:'28px',height:'30px',margin:'0',padding:'0',boxSizing:'border-box',zIndex:'2'});
            const button=node('button',undefined,'ace-material-picker');button.type='button';button.dataset.aceMaterialPicker='1';button.setAttribute('aria-expanded','false');
            Object.assign(button.style,{display:'flex',alignItems:'center',justifyContent:'center',width:'28px',height:'30px',padding:'0',margin:'0',border:'0',background:'transparent',color:'inherit',cursor:'pointer',pointerEvents:'auto'});
            const arrow=node('span',undefined,'ace-material-arrow');arrow.setAttribute('aria-hidden','true');
            Object.assign(arrow.style,{display:'block',width:'9px',height:'9px',borderRight:'2px solid currentColor',borderBottom:'2px solid currentColor',transform:'translateY(-2px) rotate(45deg)',pointerEvents:'none',opacity:'.75'});
            button.append(arrow);control.append(button);
            const menu=node('div',undefined,'ace-material-menu');menu.hidden=true;
            // Fixed popup stays inside the active dialog for its focus trap, but outside the field flex layout.
            Object.assign(menu.style,{position:'fixed',zIndex:'20',overflowY:'auto',boxSizing:'border-box',padding:'4px',border:'1px solid #888',borderRadius:'4px',boxShadow:'0 4px 12px #0005'});
            entry={root,input,field,slot,control,button,menu,originalReadonly:input.readOnly,onInput:()=>{const current=spoolContext(root);if(current?.input===input){if(entry.vendor&&entry.vendor.select.value==='__custom__')applySpoolSelection(entry,input.value);refreshSpoolPicker(entry,current.german);}},onClick:()=>{if(isCatalogRestricted(entry)&&!button.disabled&&menu.hidden)button.click();}};
            button.addEventListener('click',ev=>{
                ev.preventDefault();ev.stopPropagation();if(button.disabled)return;
                if(!menu.hidden){closeSpoolMenu(entry);return;}
                for(const other of spoolPickers.values())if(other!==entry)closeSpoolMenu(other);
                const r=slot.getBoundingClientRect(), below=window.innerHeight-r.bottom-8, above=r.top-8, up=below<160&&above>below;
                const height=Math.max(40,Math.min(240,up?above:below));
                const dark=!!root.closest('.theme--dark')||!!root.querySelector('.theme--dark');
                Object.assign(menu.style,{left:Math.max(4,r.left)+'px',width:r.width+'px',maxHeight:height+'px',top:up?'auto':r.bottom+'px',bottom:up?(window.innerHeight-r.top)+'px':'auto',background:dark?'#212121':'#fff',color:dark?'#eee':'#222'});
                menu.hidden=false;button.setAttribute('aria-expanded','true');
                (Array.from(menu.children).find(o=>o.dataset.material===input.value)||menu.firstElementChild).focus({preventScroll:true});
            });
            menu.addEventListener('keydown',ev=>{const options=Array.from(menu.children),i=options.indexOf(document.activeElement);if(ev.key==='ArrowDown'||ev.key==='ArrowUp'){ev.preventDefault();options[(i+(ev.key==='ArrowDown'?1:-1)+options.length)%options.length].focus();}});
            input.addEventListener('input',entry.onInput);input.addEventListener('click',entry.onClick);slot.append(control);root.append(menu);spoolPickers.set(root,entry);
        }
        translateSpool(root,german);enhanceSpoolVendor(root,entry,ctx);refreshSpoolPicker(entry,german);
    }
}
// Mainsail 2.19.0 adapter. Shares the dev79 status, commands, guards,
// calibration dialogs, catalog and display preference with Fluidd.
// The overlay manager enables this adapter only for the verified stock build.
function mainsailLocal(root){
 const s=root?.__vue__?.$store?.state?.socket;
 return !!s&&s.isConnected===true&&s.hostname===location.hostname&&
  Number(s.port)===Number(location.port||(location.protocol==='https:'?443:80))&&
  typeof s.path==='string'&&/^\/*$/.test(s.path)&&s.protocol===(location.protocol==='https:'?'wss':'ws');
}
function mainsailCard(){const cards=qa('.v-card.afc-control-panel');return cards.length===1&&mainsailLocal(cards[0])?cards[0]:null;}
// Mainsail has a native manual spool editor, but no temperatures or vendor fields.
// Retain the native color picker and weight field. Only extend the manual editor;
// Spoolman dialogs, lane controls and mapping remain entirely Mainsail-owned.
const msEditors=new Map();
function msEditor(root){
 for(const el of [root,...qa('input,button,.v-card__text',root)]){
  for(let vm=el.__vue__,i=0;vm&&i<20;vm=vm.$parent,i++){
   if(safe(vm.name)&&vm.showDialog===true&&typeof vm.setSpool==='function'&&
    typeof vm.doSend==='function'&&typeof vm.onShowDialogChange==='function'&&
    typeof vm.currentMaterial==='string'&&typeof vm.currentWeight==='number'&&
    vm.afcExistsSpoolman===false)return vm;
  }
 }
 return null;
}
const msText=v=>typeof v==='string'&&!/[\x00-\x1f\x7f;#]/.test(v)&&![...v].some(c=>c!==' '&&/[\p{C}\p{Z}]/u.test(c));
const msQuote=v=>"'"+v.replace(/'/g,"'\\''")+"'";
function msEntryAllowed(e){const row=status['AFC_lane '+e.lane];return e.root.isConnected&&e.root.closest('.v-dialog--active')&&e.vm.showDialog===true&&e.vm.afcExistsSpoolman===false&&mainsailLocal(card)&&vendorAllowed(e.unit,e.lane)&&row?.prep===true&&row?.load===true&&String(row.spool_id||'')===String(e.initial.spool_id||'')&&['spool_vendor','material','filament_id','filament_name','extruder_temp','bed_temp','color'].every(k=>row[k]===e.initial[k]);}
function msDispose(e){if(e.vm.setSpool===e.save){e.vm.setSpool=e.original;if(!e.vm._isDestroyed)e.vm.$forceUpdate();}e.wrapper.remove();e.materialRow.classList.remove('ace-ms-stock-material');msEditors.delete(e.root);}
function msUpdate(e,selectionChanged=false){
 const vendor=e.vendor.value,custom=vendor==='__custom__';e.custom.hidden=!custom;e.materialCustom.hidden=!custom;e.material.hidden=custom;
 if(!custom){
  const rows=spoolCatalog[vendor]||[],prior=e.vm.material;
  const options=rows.map(r=>[r.name,r.name]);
  if(!selectionChanged&&prior&&!options.some(r=>r[0]===prior))options.unshift([prior,prior]);
  const next=options.some(r=>r[0]===prior)?prior:'';
  const sig=JSON.stringify(options);if(e.material.dataset.options!==sig){e.material.replaceChildren(node('option',tr('Material auswählen','Choose material')));e.material.firstChild.value='';for(const [v,label] of options){const o=node('option',label);o.value=v;e.material.append(o);}e.material.dataset.options=sig;}
  e.material.value=next;e.vm.material=next;
 }else e.vm.material=e.materialCustom.value;
 const row=!custom?spoolCatalog[vendor]?.find(r=>r.name===e.vm.material):null;
 if(selectionChanged){e.id.value=row?.filament_id||'';e.nozzle.value=Number.isInteger(row?.extruder_temp)&&row.extruder_temp>=180&&row.extruder_temp<=320?row.extruder_temp:0;e.bed.value=Number.isInteger(row?.bed_temp)&&row.bed_temp>=0&&row.bed_temp<=110?row.bed_temp:0;}
 setText(e.note,row?.outside_cc1?tr('Herstellerempfehlung außerhalb der CC1-Grenzen: ','Manufacturer recommendation outside CC1 limits: ')+`${row.extruder_temp??'—'} / ${row.bed_temp??'—'} °C. `+tr('Nicht automatisch übernommen.','Not applied automatically.'):!row||row.extruder_temp==null||row.bed_temp==null?tr('Temperaturangaben fehlen teilweise oder vollständig. Bitte prüfen.','Temperature data missing in part or entirely. Please check.'):'');e.note.hidden=!e.note.textContent;
}
function msEnhanceDialogs(){
 for(const e of [...msEditors.values()])if(!e.root.isConnected||!e.root.closest('.v-dialog--active')||e.vm.showDialog!==true||!card||!e.wrapper.isConnected)msDispose(e);
 if(!card||!valid()||!spoolCatalog)return;
 for(const root of qa('.v-dialog--active .afc-unit-lane-filament-dialog')){
  if(msEditors.has(root))continue;
  const vm=msEditor(root);if(!vm)continue;
  const lane=vm.name,ns=units().filter(n=>supports(n,'vendor')&&unit(n).lanes.includes(lane));
  const row=status['AFC_lane '+lane];if(ns.length!==1||!row||typeof row.spool_vendor!=='string'&&row.spool_vendor!==null||!vendorAllowed(ns[0],lane))continue;
  const body=q('.v-card__text',root);if(!body)continue;
  const materialInput=q('input[type="text"]',body);if(!materialInput)continue;
  // The actual 2.19.0 dialog renders a settings row containing the material input.
  const materialRow=[...body.children].find(x=>x.contains(materialInput));if(!materialRow)continue;
  const wrapper=node('div',undefined,'ace-ms-filament-fields');const stored=row.spool_vendor||'';
  const choice=spoolVendors.find(v=>v.toLowerCase()===stored.toLowerCase())||(!stored?'Generic':'__custom__');
  const vendor=optionSelect([...spoolVendors.map(v=>[v,v]),['__custom__',tr('Eigene Eingabe …','Custom …')]],choice),custom=node('input');custom.type='text';custom.value=choice==='__custom__'?stored:'';custom.placeholder=tr('Herstellername','Manufacturer name');
  const material=node('select'),materialCustom=node('input');materialCustom.type='text';materialCustom.value=vm.material;
  const id=node('input');id.type='text';id.maxLength=128;id.value=row.filament_id||spoolCatalog[choice]?.find(r=>r.name===vm.material)?.filament_id||'';
  const nozzle=node('input'),bed=node('input');for(const [el,v,max] of [[nozzle,row.extruder_temp,320],[bed,row.bed_temp,110]]){el.type='number';el.min=0;el.max=max;el.step=1;el.value=v??0;}
  const note=node('small',undefined,'ace-native-hint'),error=node('small',undefined,'ace-native-hint error--text');note.setAttribute('role','status');error.setAttribute('role','alert');
  const vendorField=field(tr('Hersteller','Manufacturer'),vendor),customField=field(tr('Eigener Hersteller','Custom manufacturer'),custom),materialField=field(tr('Material','Material'),material),materialCustomField=field(tr('Eigenes Material','Custom material'),materialCustom);
  wrapper.append(vendorField,customField,materialField,materialCustomField,field('Orca-Filament-ID',id),field(tr('Extrudertemperatur (°C)','Nozzle temperature (°C)'),nozzle),field(tr('Betttemperatur (°C)','Bed temperature (°C)'),bed),note,error);
  const e={root,vm,lane,unit:ns[0],initial:{...row},initialWeight:vm.weight,initialColor:vm.color,wrapper,materialRow,vendor,custom,material,materialCustom,id,nozzle,bed,note,error,original:vm.setSpool,save:null,touched:false};
  function updateFields(changed){msUpdate(e,changed);customField.hidden=custom.hidden;materialField.hidden=material.hidden;materialCustomField.hidden=materialCustom.hidden;}
  // Seed the select with the existing material before computing the catalog choices.
  const start=node('option',vm.material);start.value=vm.material;material.append(start);material.value=vm.material;
  updateFields(false);
  vendor.addEventListener('change',()=>{e.touched=true;materialCustom.value=vm.material;updateFields(true);});
  material.addEventListener('change',()=>{e.touched=true;vm.material=material.value;updateFields(true);});
  for(const el of [custom,materialCustom])el.addEventListener('input',()=>{e.touched=true;updateFields(true);});
  e.save=async function(){
   if(busy)return;setText(error,'');
   const v=(vendor.value==='__custom__'?custom.value:vendor.value).trim(),m=vm.material.trim(),fid=id.value.trim(),n=Number(nozzle.value),b=Number(bed.value),w=Number(vm.weight),c=String(vm.color).replace(/^#/,''),product=(!e.touched&&m===e.initial.material&&v===(e.initial.spool_vendor||'Generic')&&e.initial.filament_name)?e.initial.filament_name:m;
   if(!v||!m||!msText(v)||!msText(m)||!msText(product)||fid.length>128||/[\s\p{C}]/u.test(fid)||!Number.isFinite(w)||w<=0||!/^([0-9a-f]{6}|[0-9a-f]{8})$/i.test(c)||nozzle.value===''||bed.value===''||!Number.isInteger(n)||n<0||n>320||!Number.isInteger(b)||b<0||b>110){setText(error,tr('Bitte Filamentdaten und Temperaturen prüfen.','Check filament data and temperatures.'));return;}
   if(vendor.value!=='__custom__'&&(e.touched||m!==e.initial.material)&&!spoolCatalog[vendor.value]?.some(r=>r.name===m)){setText(error,tr('Bitte ein Material aus der Herstellerliste wählen.','Select a material from the manufacturer list.'));return;}
   if(!msEntryAllowed(e)){setText(error,tr('Spur oder Druckerzustand geändert. Dialog erneut öffnen.','Lane or printer state changed. Reopen dialog.'));return;}
   const script=[];if(vm.color!==e.initialColor)script.push(`SET_COLOR LANE=${lane} COLOR=${c}`);if(m!==e.initial.material)script.push(`SET_MATERIAL LANE=${lane} MATERIAL=${msQuote(m)}`);if(w!==Number(e.initialWeight))script.push(`SET_WEIGHT LANE=${lane} WEIGHT=${w}`);
   if(n!==(e.initial.extruder_temp??0)||b!==(e.initial.bed_temp??0))script.push(`AFC_SET_SPOOL_TEMP LANE=${lane} EXTRUDER_TEMP=${n} BED_TEMP=${b}`);
   if(v!==e.initial.spool_vendor||product!==e.initial.filament_name||fid!==(e.initial.filament_id||'')){const hex=[...new TextEncoder().encode(JSON.stringify({vendor:v,name:product,filament_id:fid}))].map(x=>x.toString(16).padStart(2,'0')).join('');script.push(`CC_ACE_SET_VENDOR UNIT=${un(e.unit)} LANE=${lane} DATA=${hex}`);}
   if(!script.length){vm.closeDialog();return;}
   const ok=await run(script.join('\n'),()=>msEntryAllowed(e));if(ok)vm.closeDialog();else setText(error,msg||tr('Speichern fehlgeschlagen. Status prüfen.','Save failed. Check status.'));
  }.bind(vm);
  vm.setSpool=e.save;vm.$forceUpdate();materialRow.classList.add('ace-ms-stock-material');body.insertBefore(wrapper,materialRow);msEditors.set(root,e);
 }
}

document.addEventListener('pointerdown',ev=>{for(const entry of spoolPickers.values())if(!entry.menu.hidden&&!entry.menu.contains(ev.target)&&!entry.control.contains(ev.target))closeSpoolMenu(entry);},true);
document.addEventListener('keydown',ev=>{if(ev.key==='Escape')for(const entry of spoolPickers.values())if(!entry.menu.hidden){ev.preventDefault();ev.stopPropagation();closeSpoolMenu(entry,true);break;}},true);
window.addEventListener('resize',()=>{for(const entry of spoolPickers.values())if(!entry.menu.hidden)closeSpoolMenu(entry);});
document.addEventListener('scroll',ev=>{for(const entry of spoolPickers.values())if(!entry.menu.hidden&&!entry.menu.contains(ev.target))closeSpoolMenu(entry);},true);

let queued=false;function schedule(){if(!queued){queued=true;requestAnimationFrame(()=>{queued=false;sync();});}}new MutationObserver(records=>{if(records.length)schedule();}).observe(document.body,{childList:true,subtree:true,attributes:true,characterData:true,attributeFilter:['class','aria-expanded','lang']});document.addEventListener('click',schedule,true);connectNativeLocale();refresh();setInterval(refresh,2000);
})();
