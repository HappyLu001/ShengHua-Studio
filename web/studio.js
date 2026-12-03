"use strict";
const $ = id => document.getElementById(id);
const player = $("player"), narration = new Audio(), music = new Audio(), audition = new Audio();
const template = $("mediaTemplate").content.firstElementChild.cloneNode(true);
const roles = ["自然","激动","温柔","严肃"];
const entries = new Map(), pending = new Map(), savedKeys = new Set();
const engine = $("tabPanel-engine");
const [visionSelect,ttsSelect] = engine.querySelectorAll("select");
const [modelField,visionKey,ttsKey] = engine.querySelectorAll("input");
const [separation,generate,muteSource] = $("tabPanel-voice").querySelectorAll('[type=checkbox]');
const [fontSize,noteSize,burn,backdrop] = $("tabPanel-subtitle").querySelectorAll("input");
const [resolution,container] = $("exportModal").querySelectorAll("select");
const endpoint=modelField.cloneNode();
endpoint.placeholder="API 地址"; endpoint.value=""; endpoint.setAttribute("aria-label","API 地址");
modelField.after(endpoint);
let config, activeMedia=null, reference=null, bgm=null, track=null, revision=0, epoch=0;
let natural=false, duck=false, musicVolume=.2, voiceMuted=false, solo=false, hideSubs=false;
let position=[.5,.92], outputDir="", dirty=false, lastDraft="", exportJob=null, lastView=0, nextId=1;
const multiSelection=new Set();
let defaultSettings;
let draftInFlight=false;
const api=()=>window.pywebview.api;
const escapeHtml=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
window.addEventListener("unhandledrejection",e=>{showToast(e.reason?.message||String(e.reason),"warn");e.preventDefault()});
function markDirty(){
    if(!dirty&&window.pywebview?.api)api().set_dirty(true);
    dirty=true;
    const dot=$("projectTitle").nextElementSibling;
    dot.title="有未保存的更改";dot.classList.replace("bg-emerald-500","bg-amber-400");
}
let savedTimer;
function savedIndicator(){
    const label=document.querySelector('button[onclick="saveProject(false)"] span');
    clearTimeout(savedTimer);label.textContent="✓ 已保存";label.style.color="#6ee7b7";
    savedTimer=setTimeout(()=>{label.textContent="保存";label.style.color=""},2000);
}
function markSaved(caption){
    if(caption!=="草稿已保存")api().set_dirty(false);
    const dot=$("projectTitle").nextElementSibling;
    dot.title=caption;dot.classList.replace("bg-amber-400","bg-emerald-500");
}
function changed(){
    revision++;markDirty();track=null;narration.pause();narration.removeAttribute("src");
    drawPeaks();syncSound();
}
function opts(select,values){select.replaceChildren(...Object.entries(values).map(([label,value])=>new Option(label,value)))}
function providerChanged(){
    const v=config.vision[visionSelect.value]; modelField.value=v.model;endpoint.value=v.base_url;
    visionKey.disabled=visionSelect.value==="本地离线";
    renderKey(visionSelect,visionKey);
}
function voiceOptions(){
    const provider=ttsSelect.value===config.tts[0]?config.tts[1]:ttsSelect.value;
    opts($("voiceSelect"),config.voices[provider]);
    ttsKey.disabled=ttsSelect.value===config.tts[0]||ttsSelect.value===config.tts[1];
    renderKey(ttsSelect,ttsKey);
    $("timelineVoiceLabel").textContent=$("voiceSelect").selectedOptions[0]?.text||"";
}
let keyWrites=Promise.resolve();
function renderKey(select,field){
    const saved=savedKeys.has(select.value);
    field.value="";
    field.placeholder=field.disabled?"当前服务无需密钥":saved?"已在本机保存 · 输入可替换":"输入 API Key，离开输入框后保存";
    $(field===visionKey?"clearVisionKey":"clearTtsKey").hidden=!saved;
}
function writeKey(select,field,value){
    const provider=select.value;
    keyWrites=keyWrites.catch(()=>{}).then(async()=>{
        await api().set_key(provider,value);
        if(value)savedKeys.add(provider);else savedKeys.delete(provider);
        if(select.value===provider && field.value.trim()===value)renderKey(select,field);
    });
    keyWrites.catch(()=>showToast("密钥未能保存，请重新输入。","warn","test"));
}
function normalize(rows){
    return rows.map(row=>({...row,id:nextId++,start:Number(row.start),end:Number(row.end),text:String(row.text||""),
        en:row.translation||row.en||"",roleIdx:Math.max(0,roles.indexOf(row.role))}));
}
function serialize(rows=subtitles){
    return rows.map(s=>({start:s.start,end:s.end,text:s.text,translation:s.en||"",spoken:s.spoken||"",
        role:roles[s.roleIdx||0],voice:s.voice||"",voice_provider:s.voice_provider||"",note:s.note||""}));
}
function settings(){
    const val=(id,unit)=>{const n=Number($(id).value);return (n>=0?"+":"")+n+unit};
    return {ai:{provider:visionSelect.value,model:modelField.value,base_url:endpoint.value},
        tts:{provider:ttsSelect.value,voice:$("voiceSelect").value,rate:val("rateSlider","%"),volume:val("volSlider","%"),pitch:val("pitchSlider","Hz")},
        audio:{generate_voiceover:generate.checked,mute_original:muteSource.checked,background_volume:musicVolume},
        subtitles:{burn:burn.checked,size:+fontSize.value,annotation_size:+noteSize.value,position},
        studio:{resolution:resolution.value,container:container.value,natural,duck,backdrop:backdrop.checked,snap:snapEnabled,zoom:zoomLevel}};
}
function restoreOptions(doc){
    const {ai={},tts={},audio={},studio={},subtitles:style={}}=doc;
    visionSelect.value=Object.hasOwn(config.vision,ai.provider)?ai.provider:defaultSettings.ai.provider;
    providerChanged();modelField.value=ai.model||modelField.value;endpoint.value=ai.base_url||endpoint.value;
    ttsSelect.value=config.tts.includes(tts.provider)?tts.provider:config.tts[0];voiceOptions();
    if(tts.voice){if(!Array.from($("voiceSelect").options).some(o=>o.value===tts.voice))$("voiceSelect").add(new Option(tts.voice,tts.voice));$("voiceSelect").value=tts.voice}
    for(const [id,value,suffix] of [["rate",tts.rate??10,"%"],["vol",tts.volume??0,"%"],["pitch",tts.pitch??0,"Hz"]]){
        $(id+"Slider").value=parseInt(value,10);updateSliderLabel(id,$(id+"Slider").value,suffix);
    }
    generate.checked=audio.generate_voiceover??true;muteSource.checked=audio.mute_original??false;musicVolume=audio.background_volume??.2;
    duck=!!studio.duck;backdrop.checked=studio.backdrop??true;burn.checked=style.burn??true;
    fontSize.value=style.size??42;noteSize.value=style.annotation_size??30;position=style.position||[.5,.92];
    subtitlePlacement();updateSubtitleFontSize(fontSize.value);$("noteSizeVal").textContent=noteSize.value+" px";
    $("liveSubtitleText").classList.toggle("bg-black/65",backdrop.checked);
    setAlignMode(document.querySelectorAll(".align-btn")[studio.natural?1:0]);
    if(snapEnabled!==(studio.snap??true))toggleSnap();
    zoomLevel=studio.zoom||100;$("zoomLabel").textContent=zoomLevel+"%";
    resolution.value=studio.resolution||"1080p";container.value=studio.container||"MP4";
}
function renderLibrary(){
    const list=$("mediaList");list.replaceChildren();$("mediaCount").textContent=entries.size+" 项";
    for(const item of entries.values()){
        const card=template.cloneNode(true), labels=card.querySelector("[data-media-labels]").children;
        labels[0].textContent=item.name;labels[1].textContent=item.details||(item.hasAudio?"包含原声":"无声视频");
        if(item.poster){card.firstElementChild.style.backgroundImage="url("+item.poster+")";card.firstElementChild.style.backgroundSize="cover"}
        card.querySelector("span").textContent=formatShortTime(item.duration);
        card.classList.toggle("border-blue-500/35",item===activeMedia);
        card.onclick=()=>activate(item);
        const remove=card.querySelector("[data-remove-media]");
        remove.setAttribute("aria-label","移除 "+item.name);
        remove.onclick=event=>{
            event.stopPropagation();
            removeMedia(item);
        };
        list.append(card);
    }
    lucide.createIcons();
}
function removeMedia(item){
    if(!entries.has(item.id))return;
    const current=item===activeMedia;
    const cues=current?subtitles:item.cues;
    if(cues?.length&&!confirm("移除「"+item.name+"」及其 "+cues.length+" 条脚本？磁盘上的视频文件会保留。"))return;
    const items=Array.from(entries.values()), index=items.indexOf(item);
    entries.delete(item.id);
    if(current){
        activate(items[index+1]||items[index-1]||null);
    }else{
        markDirty();
        renderLibrary();
    }
    showToast("已从项目中移除「"+item.name+"」");
}
function activate(item){
    for(const kind of ["captions","polish","translate","track","preview","strip","separate","proxy","music_proxy","export"])clearFeedback(kind);
    if(activeMedia)activeMedia.cues=subtitles;
    player.pause();audition.pause();multiSelection.clear();changed();activeMedia=item;undoStack=[];redoStack=[];updateUndoRedoUI();
    subtitles=item?.cues||[];TOTAL_DURATION=item?.duration||0;currentTime=0;noteEl.textContent="";activeSubId=subtitles[0]?.id||0;
    bgm=item?.bgm||null;separation.checked=!!item?.separated;setMusic();
    if(item){player.src=item.proxy||item.url}else{player.removeAttribute("src");player.load()}
    $("emptyStage").classList.toggle("hidden",!!item);
    $("endTime").textContent=formatTimecode(TOTAL_DURATION);
    renderLibrary();refreshCues();updateRuler();syncPlaybackUI();taskStatus();
}
function refreshCues(){
    isBilingual=subtitles.some(s=>s.en);
    $("bilingualBadge").classList.toggle("hidden",!isBilingual);renderSubtitles();
}
function addMedia(items){
    for(const item of items){item.cues=normalize(item.cues||[]);entries.set(item.id,item)}
    if(items.length)activate(items.find(m=>m.active)||items[0]);
}
function projectData(){
    if(activeMedia)activeMedia.cues=subtitles;
    return {...settings(),active:activeMedia?.id,bgm:bgm?.id,
        musicByMedia:Object.fromEntries(Array.from(entries,([id,m])=>[id,{bgm:m.bgm?.id,separated:!!m.separated}])),
        media:Object.fromEntries(Array.from(entries,([id,m])=>[id,serialize(m.cues)]))};
}
async function saveProject(draft){
    const data=projectData(), signature=JSON.stringify(data);
    if(draft&&(draftInFlight||(!entries.size&&!dirty)||lastDraft===signature))return;
    let name;
    if(draft)draftInFlight=true;
    try{name=await api().save_project(data,draft);clearFeedback("save")}catch(error){showToast(error.message||String(error),"warn","save",()=>saveProject(draft));return}finally{if(draft)draftInFlight=false}
    if(name){if(draft){lastDraft=signature;markSaved("草稿已保存")}else{markSaved("项目已保存");$("projectTitle").textContent=name;dirty=false;savedIndicator()}}
}
function reset(){
    epoch++;activate(null);entries.clear();renderLibrary();restoreOptions(defaultSettings);lastDraft="";dirty=false;
    outputDir="";$("projectTitle").textContent="未命名项目";markSaved("新项目");
}
function newProject(){if(!dirty||confirm("放弃当前未保存的更改，新建项目？"))reset()}
async function openProject(draft){
    if(dirty&&!confirm("打开项目将替换当前工作区，是否继续？"))return;
    await job("open",token=>api().open_project(token,draft),result=>{
        reset();restoreOptions(result.project);addMedia(result.media);bgm=result.bgm;
        if(activeMedia)activeMedia.bgm=bgm;setMusic();outputDir=result.project.output_directory||"";
        $("projectTitle").textContent=result.name;dirty=false;
    },false);
}
// Feedback stays in the layout so it never covers transport or synthesis controls.
const feedbackSlots = new Map();
function slotFor(kind){
    const locations={
        voices:["button[onclick*=\"runAction('voices')\"]",1],strip:["button[onclick*=\"runAction('strip')\"]",1],
        test:["button[onclick*=\"runAction('test')\"]",1],track:["#batchSynthBtn",0],
        preview:["#previewVoiceBtn",1],separate:["#separate",2],clone:["#cloneVoiceName",1],
        import:["#dropZone",0],export:["#exportProgressWrap",0],
    };
    if(!locations[kind])return $("scriptFeedback");
    if(!feedbackSlots.has(kind)){
        const [selector,levels]=locations[kind];let anchor=document.querySelector(selector);
        if(!anchor)return $("scriptFeedback");
        for(let i=0;i<levels;i++)anchor=anchor.parentElement;
        const slot=document.createElement("div");slot.className="inline-feedback";slot.setAttribute("aria-live","polite");
        anchor.after(slot);feedbackSlots.set(kind,slot);
    }
    return feedbackSlots.get(kind);
}
function showToast(message,type="info",kind="general",retry=null){
    const dialog=document.querySelector("dialog[open]");
    let slot=slotFor(kind);
    if(dialog&&kind==="general"){
        slot=dialog.querySelector(".inline-feedback");
        if(!slot){slot=document.createElement("div");slot.className="inline-feedback";slot.setAttribute("aria-live","polite");dialog.append(slot)}
    }
    slot.querySelectorAll("[data-feedback]").forEach(node=>{if(node.dataset.feedback===kind)node.remove()});
    const line=document.createElement("div");line.dataset.feedback=kind;line.className=type;
    line.textContent=(type==="success"?"✓ ":"")+message;
    if(retry){
        const button=document.createElement("button");button.type="button";button.textContent="重试";
        button.onclick=()=>{line.remove();retry()};line.append(button);
    }
    slot.append(line);
    if(type!=="warn")setTimeout(()=>line.remove(),type==="success"?2000:3000);
}
function clearFeedback(kind){
    document.querySelectorAll("[data-feedback]").forEach(n=>{if(n.dataset.feedback===kind)n.remove()});
}
function taskStatus(){
    const jobs=Array.from(pending.values()).filter(ctx=>ctx.epoch===epoch&&(!ctx.guard||ctx.media===activeMedia?.id));
    const ctx=jobs.at(-1),node=$("scriptStatus");
    const message=ctx?"◌ "+ctx.statusText+(ctx.percent==null?"":" · "+Math.round(ctx.percent)+"%"):"";
    node.textContent=message;node.title=jobs.map(job=>job.statusText).join("\n");
}
function job(kind,start,done,guard=true,finish=()=>{},retry=null){
    const token=crypto.randomUUID();
    const ctx={kind,epoch,revision,media:activeMedia?.id,done,guard,finish,retry,statusText:taskLabels[kind]||({import:"导入视频",open:"打开项目"})[kind]||kind};
    pending.set(token,ctx);clearFeedback(kind);taskStatus();
    return Promise.resolve().then(()=>start(token)).then(result=>{
        if(!result){pending.delete(token);finish();taskStatus()}
        return result;
    }).catch(error=>{pending.delete(token);finish();taskStatus();showToast(error.message||String(error),"warn",kind,retry)});
}
window.studioEvent=e=>{
    if(e.kind==="drop"&&e.status==="done"){onImport(e.result);return}
    if(e.kind==="drop"&&e.status==="error"){showToast(e.message,"warn","import",importVideos);return}
    const ctx=pending.get(e.job);if(!ctx)return;
    if(e.status==="progress"){
        if(e.message)ctx.statusText=e.message;
        if(e.percent!=null)ctx.percent=e.percent;
        taskStatus();
        if(e.kind==="export"){
            if(e.percent!=null){const p=Math.round(e.percent);$("exportPercent").textContent=p+"%";$("exportBar").style.width=p+"%"}
            if(e.message)$("exportProgressWrap").firstElementChild.firstElementChild.textContent=e.message;
        }
        return;
    }
    pending.delete(e.job);ctx.finish();taskStatus();
    if(ctx.epoch!==epoch || (ctx.kind==="proxy"&&ctx.media!==activeMedia?.id) || (ctx.guard&&(ctx.media!==activeMedia?.id||ctx.revision!==revision))){return}
    if(e.status!=="done"){
        if(ctx.kind==="proxy"&&activeMedia)activeMedia.converting=false;
        showToast(e.message||"任务失败",e.status==="cancelled"?"info":"warn",ctx.kind,e.status==="cancelled"?null:ctx.retry);
        return;
    }
    try{ctx.done(e.result)}catch(error){showToast(error.message,"warn",ctx.kind,ctx.retry)}
};
async function importVideos(){
    await job("import",token=>api().import_videos(token),onImport,false,()=>{},importVideos);
}
function onImport(items){
        addMedia(items);
        if(items.length&&visionSelect.value!=="本地离线"&&(savedKeys.has(visionSelect.value)||visionKey.value||visionSelect.value==="本地视觉模型"))aiGenerateSubtitles();
}
async function importSubs(){
    if(!activeMedia)return showToast("请先导入视频","warn");
    const rows=await api().subtitles("import");
    if(rows){saveHistory();subtitles=normalize(rows);refreshCues()}
}
async function exportSRT(){const path=await api().subtitles("export",serialize());if(path)showToast("字幕已保存："+path,"success")}
const taskLabels={test:"测试视觉服务",voices:"刷新在线音色",captions:"分析视频画面",polish:"润色脚本",translate:"翻译脚本",preview:"生成试听",track:"合成全片配音",export:"导出视频",separate:"提取原片伴奏",clone:"克隆音色",proxy:"转换预览格式",music_proxy:"转换配乐预览格式",strip:"移除内封字幕"};
async function runAction(kind,extra={}){
    if(!activeMedia&&!["test","voices","clone","preview"].includes(kind))return showToast("请先导入视频","warn",kind);
    if(Array.from(pending.values()).some(x=>x.kind===kind))return showToast("该任务正在执行");
    if(["track","export","translate","polish"].includes(kind)&&!subtitles.length)return showToast("请先添加脚本","warn",kind);
    try{await keyWrites}catch(error){showToast(error.message||String(error),"warn",kind,()=>runAction(kind,extra));return}
    const data={...settings(),mediaId:activeMedia?.id,rows:serialize(),bgm:bgm?.id,...extra};
    if(["captions","test","voices","proxy","music_proxy","separate","strip","clone"].includes(kind))data.rows=[];
    const btn={track:$("batchSynthBtn"),preview:$("previewVoiceBtn"),captions:$("aiMenuBtn"),export:$("startExportBtn")}[kind];
    if(btn)btn.disabled=true;
    if(kind==="export")$("exportProgressWrap").classList.remove("hidden");
    const retry=()=>runAction(kind,extra);
    return job(kind,token=>{
        if(kind==="export")exportJob=token;
        return api().task(kind,token,data);
    },result=>{
        if(["translate","polish","captions"].includes(kind)){saveHistory();subtitles=normalize(result);refreshCues();showToast(({captions:"字幕已生成",polish:"脚本已润色",translate:"翻译已完成"})[kind],"success",kind)}
        if(kind==="preview"){audition.src=result.url;audition.play()}
        if(kind==="track"){track=result;narration.src=result.url;drawPeaks();syncSound();showToast("配音已就绪，可播放试听","success","track")}
        if(kind==="test")showToast(result,"success","test");
        if(kind==="proxy"){activeMedia.proxy=result;player.src=result}
        if(kind==="music_proxy"&&bgm?.id===data.bgm){bgm.proxy=result;music.src=result;syncSound(true)}
        if(kind==="voices"){config.voices[config.tts[1]]={...config.voices[config.tts[1]],...result};voiceOptions();showToast("已刷新","success","voices")}
        if(kind==="export"){closeExportModal();showToast("已导出："+result,"success")}
        if(kind==="separate"){bgm=result;activeMedia.bgm=result;activeMedia.separated=true;separation.checked=true;muteSource.checked=true;setMusic()}
        if(kind==="strip")addMedia([result]);
        if(kind==="clone"){config.voices[config.tts[2]][result.name]=result.voice;ttsSelect.value=config.tts[2];voiceOptions();$("voiceSelect").value=result.voice;closeCloneModal();showToast("克隆音色已保存","success")}
    },!["export","test","voices","clone","proxy"].includes(kind),()=>{
        if(btn)btn.disabled=false;
        if(kind==="export")exportJob=null;
        if(kind==="separate")separation.checked=!!activeMedia?.separated;
    },retry);
}
function aiGenerateSubtitles(){if(!subtitles.length||confirm("重新生成会替换当前视频的字幕，继续？"))runAction("captions")}
function aiTranslateSubtitles(){runAction("translate")}
function aiPolishSubtitles(){runAction("polish")}
function previewVoiceSound(id){
    const row=subtitles.find(s=>s.id===(id||activeSubId))||subtitles[0];
    runAction("preview",{rows:row?serialize([row]):[{start:0,end:60,text:"你好，这是一段配音试听。"}]});
}
function batchSynthesizeAll(){runAction("track")}
function startExport(){runAction("export")}
async function selectSample(){reference=await api().choose_audio("sample");if(reference)showToast(reference.name,"success","clone")}
function startVoiceClone(){
    if(!reference)return showToast("请选择要上传的参考人声","warn","clone");
    runAction("clone",{sampleId:reference.id,name:$("cloneVoiceName").value||"专属音色"});
}
function separateMusic(box){
    if(box.checked){box.checked=false;runAction("separate")}
    else if(activeMedia?.separated){activeMedia.separated=false;activeMedia.bgm=null;bgm=null;setMusic()}
}
function setMusic(){music.pause();if(bgm)music.src=bgm.proxy||bgm.url;else{music.removeAttribute("src");music.load()}music.loop=true;syncSound()}
function drawPeaks(){
    const svg=$("audioWaveformSvg");svg.replaceChildren();
    if(!track?.peaks?.length)return;
    const path=document.createElementNS("http://www.w3.org/2000/svg","path");
    path.setAttribute("d",track.peaks.map((p,i)=>"M"+(400*i/track.peaks.length)+" "+(20-p*20)+"v"+(40*p)).join(" "));
    path.setAttribute("stroke","currentColor");svg.append(path);
}
function syncSound(force=false){
    player.muted=isAiAudioMode&&(solo||muteSource.checked);
    player.volume=isAiAudioMode&&(track||bgm) ? .18:1;
    music.volume=musicVolume;
    for(const [audio,enabled,loop] of [[narration,track&&!voiceMuted&&isAiAudioMode,false],[music,bgm&&!solo&&isAiAudioMode,true]]){
        if(!enabled||player.paused){audio.pause();continue}
        const t=loop&&Number.isFinite(audio.duration)?player.currentTime%audio.duration:player.currentTime;
        if(Number.isFinite(t)&&(force||Math.abs(audio.currentTime-t)>.28))audio.currentTime=t;
        if(audio.paused)audio.play().catch(()=>{});
    }
    if(duck&&track?.peaks?.length&&!voiceMuted&&isAiAudioMode){
        const i=Math.min(track.peaks.length-1,Math.floor(player.currentTime/Math.max(.01,TOTAL_DURATION)*track.peaks.length));
        if(track.peaks[i]>.025)music.volume=musicVolume*.25;
    }
}
function togglePlay(){if(!activeMedia)return showToast("请先导入视频");if(player.paused)player.play().catch(e=>showToast(e.message,"warn"));else player.pause()}
function seekTime(sec){if(activeMedia){player.currentTime=Math.max(0,Math.min(TOTAL_DURATION,sec));currentTime=player.currentTime;syncPlaybackUI();syncSound(true)}}
function viewSpan(){return Math.max(.001,TOTAL_DURATION*100/zoomLevel)}
function viewStart(){const span=viewSpan();return Math.max(0,Math.min(TOTAL_DURATION-span,Math.floor(currentTime/span)*span))}
function updateRuler(){const marks=$("timelineRuler").querySelectorAll("span");marks.forEach((m,i)=>m.textContent=formatShortTime(viewStart()+viewSpan()*i/Math.max(1,marks.length-1)))}
function zoomTimeline(delta){zoomLevel=Math.max(100,Math.min(400,zoomLevel+delta));$("zoomLabel").textContent=zoomLevel+"%";updateRuler();refreshCues();updatePlayheadUI()}
function handleTimelineClick(e){
    const rect=e.currentTarget.getBoundingClientRect();
    let t=viewStart()+(e.clientX-rect.left)/rect.width*viewSpan();
    if(snapEnabled)for(const s of subtitles){for(const p of [s.start,s.end])if(Math.abs(p-t)<6*viewSpan()/rect.width)t=p}
    seekTime(t);
}
function toggleTrackMute(btn,name){
    if(name==="字幕轨"){hideSubs=!hideSubs;$("videoSubtitleOverlay").classList.toggle("hidden",hideSubs||!burn.checked)}
    else voiceMuted=!voiceMuted;
    btn.classList.toggle("text-rose-300",name==="字幕轨"?hideSubs:voiceMuted);syncSound();
}
function toggleTrackSolo(btn){solo=!solo;btn.classList.toggle("text-amber-300",solo);syncSound()}
function fullscreenVideo(){if(document.fullscreenElement)document.exitFullscreen();else $("videoPlayerFrame").requestFullscreen()}
function insertPause(id){
    const s=subtitles.find(x=>x.id===id);saveHistory();s.spoken=(s.spoken||s.text)+"[停顿]";editCue(id);
}
function insertPronunciation(id){editCue(id)}
function panel(title){
    const d=document.createElement("dialog");d.className="p-5 bg-studio-900 text-zinc-200 border border-white/10 rounded-xl shadow-2xl w-96 space-y-3";
    const h=document.createElement("h2");h.className="text-sm font-semibold";h.textContent=title;d.append(h);
    const field=(label,value,type="text")=>{
        const l=document.createElement("label");l.className="block text-xs text-zinc-400";l.textContent=label;
        const input=document.createElement("input");input.type=type;input.value=value;input.className=modelField.className;l.append(input);d.append(l);return input;
    };
    const button=(name,fn)=>{const b=document.createElement("button");b.textContent=name;b.type="button";b.className="px-3 py-1.5 rounded-lg bg-studio-800 text-xs hover:bg-blue-600";b.onclick=fn;d.append(b);return b};
    document.body.append(d);d.onclose=()=>d.remove();d.showModal();return {d,field,button};
}
function editCue(id){
    const s=subtitles.find(x=>x.id===id);if(!s)return;
    const {d,field,button}=panel("编辑脚本片段");
    const start=field("开始（秒）",s.start,"number"),end=field("结束（秒）",s.end,"number");
    const spoken=field("发音文本 · [停顿] 表示半秒",s.spoken||s.text),note=field("画面注释",s.note||"");
    const translation=field("英文字幕",s.en||"");
    const select=$("voiceSelect").cloneNode(true);select.removeAttribute("id");select.removeAttribute("onchange");select.prepend(new Option("跟随全局音色",""));select.value=s.voice||"";d.append(select);
    button("保存",()=>{if(!(+start.value>=0&&+end.value>+start.value&&+end.value<=TOTAL_DURATION+.1))return showToast("请检查时间范围","warn");
        saveHistory();Object.assign(s,{start:+start.value,end:+end.value,spoken:spoken.value===s.text?"":spoken.value,note:note.value,en:translation.value,voice:select.value,voice_provider:ttsSelect.value===config.tts[0]?config.tts[1]:ttsSelect.value});subtitles.sort((a,b)=>a.start-b.start);refreshCues();d.close()});
    button("取消",()=>d.close());
}
function musicDialog(){
    const {d,field,button}=panel("背景音乐");
    const gain=field("音量（0–100）",Math.round(musicVolume*100),"number");gain.oninput=()=>{musicVolume=Math.max(0,Math.min(1,+gain.value/100));syncSound()};
    const duckControl=field("旁白出现时压低背景音乐","","checkbox");duckControl.checked=duck;duckControl.onchange=()=>{duck=duckControl.checked;syncSound()};
    button("选择音乐",async()=>{const item=await api().choose_audio("bgm");if(item){bgm=item;if(activeMedia)activeMedia.bgm=item;setMusic();showToast(item.name);d.close()}});
    button("清除音乐",()=>{bgm=null;if(activeMedia)activeMedia.bgm=null;setMusic();d.close()});button("完成",()=>d.close());
}
function playIcon(){const b=$("playPauseBtn");b.replaceChildren();const i=document.createElement("i");i.dataset.lucide=player.paused?"play":"pause";i.className="w-4 h-4 fill-current";b.append(i);lucide.createIcons();syncSound(true)}
player.addEventListener("play",playIcon);player.addEventListener("pause",playIcon);
player.addEventListener("seeked",()=>syncSound(true));
player.addEventListener("timeupdate",()=>{currentTime=player.currentTime;syncPlaybackUI();syncSound();
    if(lastView!==viewStart()){lastView=viewStart();refreshCues();updateRuler()}
    $("liveNote").textContent=subtitles.find(s=>currentTime>=s.start&&currentTime<s.end)?.note||"";
});
player.addEventListener("error",()=>{if(!activeMedia)return;if(!activeMedia.proxy&&!activeMedia.converting){activeMedia.converting=true;runAction("proxy")}else showToast("该素材的预览解码失败","warn")});
const noteEl=document.createElement("span");noteEl.id="liveNote";noteEl.className="absolute top-10 left-3 text-xs text-white z-20";$("videoPlayerFrame").append(noteEl);
noteSize.addEventListener("input",()=>noteEl.style.fontSize=Math.max(10,+noteSize.value*.36)+"px");
function bindControlSettings(){
    for(const [select,field,callback] of [[visionSelect,visionKey,providerChanged],[ttsSelect,ttsKey,voiceOptions]]){
        select.onchange=()=>{callback();changed()};
        field.onchange=()=>{if(field.value.trim())writeKey(select,field,field.value.trim())};
        field.onkeydown=e=>{if(e.key==="Enter")field.blur()};
        $(field===visionKey?"clearVisionKey":"clearTtsKey").onclick=()=>{field.value="";writeKey(select,field,"")};
    }
    document.querySelectorAll("#tabPanel-voice input,#voiceSelect").forEach(el=>el.addEventListener("change",()=>{
        if(![generate,muteSource,separation].includes(el))changed();else syncSound();
    }));
    for(const el of [modelField,endpoint,container,resolution,burn,backdrop,fontSize,noteSize])el.addEventListener("change",()=>dirty=true);
}
window.addEventListener("pywebviewready",async()=>{
    config=await api().bootstrap();config.savedKeys.forEach(p=>savedKeys.add(p));opts(visionSelect,Object.fromEntries(Object.keys(config.vision).map(x=>[x,x])));
    opts(ttsSelect,Object.fromEntries(config.tts.map(x=>[x,x])));providerChanged();voiceOptions();
    for(const [i,v] of ["1080p","2160p","720p"].entries())resolution.options[i].value=v;
    resolution.add(new Option("原始分辨率","原始"));container.options[0].value="MP4";container.options[1].value="MOV";
    bindControlSettings();defaultSettings=settings();renderLibrary();drawPeaks();updateRuler();refreshCues();
    const dirButton=document.createElement("button");dirButton.className="text-xs text-blue-400";dirButton.textContent="选择导出目录";dirButton.onclick=async()=>{outputDir=await api().choose_directory();dirButton.title=outputDir};$("exportProgressWrap").before(dirButton);
    
    $("startExportBtn").previousElementSibling.onclick=()=>{if(exportJob)api().cancel_job(exportJob);else closeExportModal()};
    $("projectTitle").parentElement.title="恢复自动保存的草稿";
    setInterval(()=>saveProject(true).catch(e=>showToast(e.message,"warn")),20000);
    document.addEventListener("change",e=>{if(activeMedia&&e.target.matches("input:not([type=password]),select"))markDirty()});
    wireScrubbing();document.body.dataset.ready="true";
});


function subtitlePlacement(){
    const overlay=$("videoSubtitleOverlay");
    overlay.style.left=position[0]*100+"%";
    overlay.style.top=position[1]*100+"%";
    overlay.style.bottom="auto";overlay.style.right="auto";
    overlay.style.width="max-content";overlay.style.maxWidth="96%";
    overlay.style.transform="translate(-50%,-100%)";
}
const overlay=$("videoSubtitleOverlay");
overlay.addEventListener("pointerdown",e=>{if(activeMedia)overlay.setPointerCapture(e.pointerId)});
overlay.addEventListener("pointermove",e=>{
    if(!overlay.hasPointerCapture(e.pointerId))return;
    const r=$("videoPlayerFrame").getBoundingClientRect();
    position=[Math.max(.04,Math.min(.96,(e.clientX-r.left)/r.width)),Math.max(.1,Math.min(.96,(e.clientY-r.top)/r.height))];
    dirty=true;subtitlePlacement();
});
overlay.addEventListener("pointerup",e=>{if(overlay.hasPointerCapture(e.pointerId))overlay.releasePointerCapture(e.pointerId)});
for(const el of [$("voiceSelect"),$("pitchSlider"),$("rateSlider"),$("volSlider")])el.addEventListener("change",()=>dirty=true);

function wireScrubbing(){
    for(const surface of [$("timelineRuler"),$("timelineSubtitleTrack"),$("audioWaveContainer").parentElement]){
        let dragging=false, start=0;
        surface.addEventListener("pointerdown",e=>{start=e.clientX;dragging=false});
        surface.addEventListener("pointermove",e=>{
            if(!(e.buttons&1)||(!dragging&&Math.abs(e.clientX-start)<3))return;
            if(!dragging){surface.setPointerCapture(e.pointerId);dragging=true}
            handleTimelineClick(e);
        });
        surface.addEventListener("pointerup",e=>{
            if(surface.hasPointerCapture(e.pointerId))surface.releasePointerCapture(e.pointerId);
            if(dragging)surface.addEventListener("click",ev=>{ev.preventDefault();ev.stopImmediatePropagation()},{once:true,capture:true});
        });
    }
}

document.addEventListener("keydown",e=>{
    if(e.key!=="Delete"||!multiSelection.size||e.target.matches("input,textarea,select"))return;
    if(!confirm("删除选中的 "+multiSelection.size+" 条字幕？"))return;
    saveHistory();subtitles=subtitles.filter(s=>!multiSelection.has(s.id));multiSelection.clear();refreshCues();
});

music.addEventListener("error",()=>{
    if(!bgm||bgm.converting||bgm.proxy)return;
    bgm.converting=true;runAction("music_proxy");
});

window.setMaximizeButton = maximized => {
    const button = $("maximizeWindow");
    button.title = maximized ? "还原" : "最大化";
    button.setAttribute("aria-label", button.title);
    const icon = document.createElement("i");
    icon.dataset.lucide = maximized ? "copy" : "square";
    icon.className = "w-3.5 h-3.5";
    button.replaceChildren(icon);
    lucide.createIcons();
};
