"""WebView2 desktop entry point and the bridge used by the studio page."""
import asyncio
import base64
import json
import math
import os
import re
import subprocess
import shutil
import sqlite3
from contextlib import closing
import tempfile
import threading
import uuid
import urllib.request
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

import webview
import app as core
from media_server import StudioServer

FF = core.imageio_ffmpeg.get_ffmpeg_exe()
VIDEO = ("视频 (*.mp4;*.mov;*.mkv;*.avi;*.webm;*.m4v)",)
AUDIO = ("音频 (*.wav;*.mp3;*.m4a;*.aac;*.flac;*.ogg;*.wma)",)
PROJECT = ("声画项目 (*.json)",)
VOICE = {"云希 · 男声":core.MALE_VOICE, "晓晓 · 女声":core.FEMALE_VOICE,
         "云扬 · 男声":"zh-CN-YunyangNeural", "晓伊 · 女声":"zh-CN-XiaoyiNeural"}


def atomic_json(path, data):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        except Exception:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp,path)
    finally:
        temp.unlink(missing_ok=True)


def cues_from(rows):
    cues = []
    for row in rows:
        cue = core.Cue(float(row["start"]),float(row["end"]),str(row["text"]).strip(),
                       row.get("translation",""),row.get("spoken",""),row.get("role","自然"),
                       row.get("voice",""),row.get("voice_provider",""))
        if not all(map(math.isfinite,(cue.start,cue.end))) or cue.start<0 or cue.end<=cue.start or not cue.text:
            raise ValueError("请检查片段的起止时间和台词。")
        cues.append(cue)
    return cues


class Api:
    def __init__(self, server, temp):
        self._server, self._temp = server, Path(temp)
        self._media, self._jobs = {}, {}
        self._window = self._directory = None
        self._filename=""
        self._lock = threading.RLock()
        self._closing = False
        self._dirty = False
        self._draft = core.tts_cache_root().parent / "自动保存.shenghua.json"
        self._key_db = self._draft.with_name("credentials.sqlite3")
        self._voices = self._draft.with_name("voices.json")
        self._clones = json.loads(self._voices.read_text(encoding="utf8")) if self._voices.exists() else {}

    def minimize_window(self):
        self._window.minimize()

    def toggle_maximize_window(self):
        # Window.maximized is the startup option. Read the current WinForms state.
        if str(self._window.native.WindowState) == "Maximized":
            self._window.restore()
        else:
            self._window.maximize()

    def close_window(self):
        self._window.destroy()

    def _dialog(self, mode, types=(), multiple=False, name=""):
        result = self._window.create_file_dialog(mode,allow_multiple=multiple,file_types=types,
                                                  save_filename=name,directory=str(self._directory or ""))
        if not result:
            return []
        return [Path(x) for x in ([result] if isinstance(result,str) else result)]

    def _asset(self,path,kind):
        path=Path(path).resolve()
        if not path.is_file():
            raise ValueError(f"找不到文件：{path.name}")
        extensions={"video":{".mp4",".mov",".mkv",".avi",".webm",".m4v"},"bgm":{".wav",".mp3",".m4a",".aac",".flac",".ogg",".wma"},"sample":{".wav",".mp3",".m4a",".aac",".flac",".ogg",".wma"},"track":{".mp3"}}
        if path.suffix.lower() not in extensions[kind]:
            raise ValueError("不支持的媒体格式："+path.suffix)
        key=uuid.uuid4().hex
        self._media[key]=(path,kind)
        return dict(id=key,name=path.name,url=self._server.register(path))

    def _path(self,key,kind):
        item=self._media.get(key)
        if not item or item[1]!=kind:
            raise ValueError("请重新选择素材。")
        return item[0]

    def _video(self,path):
        asset=self._asset(path,"video")
        asset.update(duration=core.media_duration(FF,path),hasAudio=core.media_has_audio(FF,path))
        poster=self._target(".jpg")
        probe=subprocess.run([FF,"-hide_banner","-ss","0","-i",str(path),"-frames:v","1","-vf","scale=192:-2","-y",str(poster)],capture_output=True,text=True,encoding="utf8",errors="replace",creationflags=core.NO_CONSOLE)
        line=next((line for line in probe.stderr.splitlines() if "Video:" in line),"")
        dims=re.search(r"\b(\d{2,5})x(\d{2,5})\b",line)
        fps=re.search(r"([\d.]+) fps",line)
        asset["details"]=("×".join(dims.groups()) if dims else "")+(" · "+fps[1]+"fps" if fps else "")
        if poster.is_file():
            asset["poster"]=self._server.register(poster)
        return asset

    def _event(self,event):
        if not self._closing:
            self._window.evaluate_js("window.studioEvent("+json.dumps(event,ensure_ascii=True,allow_nan=False)+")")

    def _job(self,kind,token,fn):
        cancel=threading.Event()
        self._jobs[token]=cancel
        self._window.confirm_close=True
        def notify(status,**data):
            self._event(dict(job=token,kind=kind,status=status,**data))
        def progress(message="",percent=None):
            if cancel.is_set():
                raise core.RenderCancelled("任务已取消")
            notify("progress",message=message,percent=percent)
        def worker():
            try:
                with tempfile.TemporaryDirectory(dir=self._temp) as work:
                    result=fn(Path(work),progress,cancel)
                if cancel.is_set():
                    raise core.RenderCancelled("任务已取消")
                notify("done",result=result)
            except core.RenderCancelled:
                notify("cancelled",message="已取消")
            except Exception as exc:
                notify("error",message=str(exc))
            finally:
                self._jobs.pop(token,None)
                self._window.confirm_close=self._dirty or bool(self._jobs)
        threading.Thread(target=worker,daemon=True).start()
        return token

    def set_dirty(self,dirty):
        self._dirty=bool(dirty)
        self._window.confirm_close=self._dirty or bool(self._jobs)

    def cancel_job(self,token):
        if token in self._jobs:
            self._jobs[token].set()

    def bootstrap(self):
        saved = []
        if self._key_db.exists():
            with closing(sqlite3.connect(self._key_db)) as db:
                saved = [row[0] for row in db.execute("SELECT provider FROM credentials")]
        return dict(savedKeys=saved, vision=core.AI_PROVIDER_DEFAULTS,tts=list(core.TTS_PROVIDER_DEFAULTS),
                    voices={core.TTS_PROVIDER_EDGE:VOICE,core.TTS_PROVIDER_QWEN:{
                        **core.QWEN_TTS_VOICES,**{info["name"]:k for k,info in self._clones.items()}},
                        core.TTS_PROVIDER_OPENAI:core.OPENAI_TTS_VOICES},draft=self._draft.exists())

    def set_key(self,provider,value):
        if provider not in {*core.AI_PROVIDER_DEFAULTS, core.TTS_PROVIDER_QWEN, core.TTS_PROVIDER_OPENAI}:
            raise ValueError("未知的密钥服务")
        value = value.strip()
        protected = self._protect_key(value.encode("utf8")) if value else None
        with self._lock, closing(sqlite3.connect(self._key_db)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS credentials(provider TEXT PRIMARY KEY, secret BLOB NOT NULL)")
            if protected is None:
                db.execute("DELETE FROM credentials WHERE provider = ?", (provider,))
            else:
                db.execute("INSERT OR REPLACE INTO credentials VALUES (?, ?)", (provider, protected))

    @staticmethod
    def _protect_key(data, decrypt=False):
        import clr
        clr.AddReference("System.Security")
        from System import Array, Byte
        from System.Security.Cryptography import ProtectedData, DataProtectionScope
        operation = ProtectedData.Unprotect if decrypt else ProtectedData.Protect
        return bytes(operation(Array[Byte](data), None, DataProtectionScope.CurrentUser))

    def _key(self,provider,defaults):
        alternate={core.TTS_PROVIDER_QWEN:"Qwen API",core.TTS_PROVIDER_OPENAI:"OpenAI API"}.get(provider)
        if self._key_db.exists():
            with self._lock, closing(sqlite3.connect(self._key_db)) as db:
                for name in (provider, alternate):
                    row = db.execute("SELECT secret FROM credentials WHERE provider = ?", (name,)).fetchone()
                    if row:
                        return self._protect_key(row[0], decrypt=True).decode("utf8")
        return os.getenv(defaults["env"],"")

    def _vision(self,s):
        p=s["provider"]
        d=core.AI_PROVIDER_DEFAULTS[p]
        return core.AIProviderConfig(p,self._key(p,d) or ("local" if p=="本地视觉模型" else ""),
                                     s.get("base_url") or d["base_url"],s.get("model") or d["model"])

    def _providers(self,s):
        p=s["provider"]
        auto=p==core.TTS_PROVIDER_AUTO
        configs=[]
        for provider in ([core.TTS_PROVIDER_EDGE,core.TTS_PROVIDER_QWEN,core.TTS_PROVIDER_OPENAI] if auto else [p]):
            defaults=core.TTS_PROVIDER_DEFAULTS[provider]
            key=self._key(provider,defaults)
            if auto and provider!=core.TTS_PROVIDER_EDGE and not key:
                continue
            voice=s["voice"] if not auto or provider==core.TTS_PROVIDER_EDGE else ("Ethan" if provider==core.TTS_PROVIDER_QWEN else "cedar")
            clone=self._clones.get(voice,{})
            configs.append(core.TTSProviderConfig(provider,voice,key,clone.get("base",defaults["base_url"]),clone.get("model",defaults["model"])))
        return configs

    def import_videos(self,token):
        files=self._dialog(webview.FileDialog.OPEN,VIDEO,True)
        return self._job("import",token,lambda *_:[self._video(p) for p in files]) if files else None

    def choose_audio(self,kind):
        if kind not in ("bgm","sample"):
            raise ValueError("不支持的音频类型")
        paths=self._dialog(webview.FileDialog.OPEN,AUDIO)
        return self._asset(paths[0],kind) if paths else None

    def choose_directory(self):
        paths=self._dialog(webview.FileDialog.FOLDER)
        if paths:
            self._directory=paths[0]
        return str(self._directory or "")

    def subtitles(self,mode,rows=None):
        if mode=="import":
            paths=self._dialog(webview.FileDialog.OPEN,("字幕 (*.srt;*.ass)",))
            if not paths:
                return None
            with tempfile.TemporaryDirectory(dir=self._temp) as folder:
                source=paths[0]
                if source.suffix.lower()==".ass":
                    target=Path(folder)/"converted.srt"
                    core.run([FF,"-i",str(source),str(target)])
                    source=target
                return [asdict(c) for c in core.parse_srt(source)]
        paths=self._dialog(webview.FileDialog.SAVE,("字幕 (*.srt)",),name="字幕.srt")
        if paths:
            core.write_srt(cues_from(rows),paths[0])
            return str(paths[0])

    def save_project(self,data,draft=False):
        entries={str(self._path(i,"video")):rows for i,rows in data["media"].items()}
        video=str(self._path(data["active"],"video")) if data.get("active") else ""
        bgm=str(self._path(data["bgm"],"bgm")) if data.get("bgm") else ""
        out=dict(schema_version=core.PROJECT_SCHEMA_VERSION,video=video,media=entries,cues=entries.get(video,[]),
                 background_music=bgm,output_directory=str(self._directory or ""),output_filename=self._filename,
                 **{k:data[k] for k in ("tts","ai","audio","subtitles","studio")})
        out["media_music"]={str(self._path(i,"video")):{"path":str(self._path(m["bgm"],"bgm")),"separated":bool(m.get("separated"))} for i,m in data.get("musicByMedia",{}).items() if m.get("bgm")}
        out["ai"]={k:out["ai"].get(k,"") for k in ("provider","model","base_url")}
        target=self._draft if draft else next(iter(self._dialog(webview.FileDialog.SAVE,PROJECT,name="声画.shenghua.json")),None)
        if target:
            with self._lock:
                atomic_json(target,out)
            return target.name

    def open_project(self,token,draft=False):
        path=self._draft if draft else next(iter(self._dialog(webview.FileDialog.OPEN,PROJECT)),None)
        if not path:
            return None
        def load(*_):
            doc=json.loads(path.read_text(encoding="utf-8-sig"))
            if int(doc.get("schema_version",1))>core.PROJECT_SCHEMA_VERSION:
                raise ValueError("项目版本较新，请升级客户端。")
            entries=dict(doc.get("media",{}))
            if doc.get("video"):
                entries[doc["video"]]=doc.get("cues",[])
            media=[]
            for name,rows in entries.items():
                asset=self._video(Path(name))
                asset.update(cues=rows or [],active=name==doc.get("video"))
                music=doc.get("media_music",{}).get(name,{})
                if music.get("path"):
                    asset.update(bgm=self._asset(music["path"],"bgm"),separated=music.get("separated",False))
                media.append(asset)
            bgm=self._asset(doc["background_music"],"bgm") if doc.get("background_music") else None
            self._filename=Path(str(doc.get("output_filename",""))).name
            self._directory=Path(doc["output_directory"]) if doc.get("output_directory") else None
            return dict(project=doc,media=media,bgm=bgm,name=path.name)
        return self._job("open",token,load)

    def _target(self,suffix):
        return self._temp/(uuid.uuid4().hex+suffix)

    def task(self,kind,token,data):
        def work(folder,progress,cancel):
            video=self._path(data["mediaId"],"video") if data.get("mediaId") else None
            rows=data.get("rows",[])
            cues=cues_from(rows)
            if kind=="music_proxy":
                wav=self._target(".wav")
                core.run([FF,"-i",str(self._path(data["bgm"],"bgm")),"-vn","-ac","2","-ar","48000",str(wav)])
                return self._server.register(wav)
            if kind=="proxy":
                path=self._target(".mp4")
                core.run_with_progress([FF,"-y","-i",str(video),"-map","0:v:0","-map","0:a:0?","-vf","scale=trunc(iw/2)*2:trunc(ih/2)*2","-c:v","libx264","-preset","veryfast","-pix_fmt","yuv420p","-c:a","aac","-movflags","+faststart",str(path)],core.media_duration(FF,video),lambda v:progress("转换预览格式",v*100),cancelled=cancel.is_set)
                return self._server.register(path)
            if kind=="voices":
                return {core.voice_display_name(v):v["ShortName"] for v in asyncio.run(core.edge_tts.list_voices()) if v["Locale"].startswith("zh")}
            if kind in ("test","captions","translate","polish"):
                cfg=self._vision(data["ai"])
                if kind=="test":
                    core.api_chat_completion(cfg,[{"role":"user","content":"回复 OK"}])
                    return "连接成功"
                if kind=="captions":
                    return [asdict(c) for c in core.generate_visual_caption_cues(video,cfg,progress)]
                result=[]
                for start in range(0,len(rows),24):
                    progress("正在处理脚本",100*start/len(rows))
                    batch=rows[start:start+24]
                    instruction="逐句翻译为英语" if kind=="translate" else "根据每段时长润色中文旁白，简洁、自然并保持原意"
                    response=core.api_chat_completion(cfg,[{"role":"system","content":instruction+"。返回 JSON 对象，items 为按原顺序排列的字符串数组。"},{"role":"user","content":json.dumps([{"text":c["text"],"seconds":c["end"]-c["start"]} for c in batch],ensure_ascii=False)}],json_output=True)
                    items=core._parse_json_object(response)["items"]
                    if not isinstance(items,list) or len(items)!=len(batch) or not all(isinstance(x,str) and x.strip() for x in items):
                        raise ValueError("模型返回的句数或内容无效。")
                    for row,line in zip(batch,items):
                        result.append(dict(row,translation=line) if kind=="translate" else dict(row,text=line,spoken="",translation=""))
                return result
            if kind=="strip":
                path=next(iter(self._dialog(webview.FileDialog.SAVE,VIDEO,name=video.stem+"_无内封字幕"+video.suffix)),None)
                if not path or path.resolve()==video.resolve():
                    raise ValueError("请选择新的输出文件。")
                core.strip_subtitle_streams(FF,video,path)
                return self._video(path)
            if kind=="separate":
                executable=shutil.which("demucs")
                if not executable:
                    raise ValueError("人声分离需要可执行的 demucs 命令。")
                if not core.media_has_audio(FF,video):
                    raise ValueError("原视频无音轨，无需分离。")
                wav=folder/"source.wav"
                core.run([FF,"-i",str(video),"-vn","-ac","2","-ar","44100",str(wav)])
                core.run([executable,"--two-stems","vocals","-n","htdemucs","-o",str(folder),str(wav)])
                target=next(iter(self._dialog(webview.FileDialog.SAVE,("音频 (*.wav)",),name=video.stem+"_伴奏.wav")),None)
                if not target:
                    raise core.RenderCancelled()
                shutil.copyfile(folder/"htdemucs/source/no_vocals.wav",target)
                return self._asset(target,"bgm")
            if kind=="clone":
                return self._clone(data,folder)
            tts=data["tts"]
            configs=self._providers(tts)
            args=dict(rate=tts["rate"],volume=tts["volume"],pitch=tts["pitch"])
            if kind in ("preview","track"):
                if not cues:
                    raise ValueError("请先添加脚本。")
                paths=asyncio.run(core.synthesize_cues(cues,tts["voice"],folder,FF,allow_overflow=kind=="preview" or data["studio"]["natural"],providers=configs,progress=progress,cancelled=cancel.is_set,**args))
                target=self._target(".mp3")
                if kind=="preview":
                    shutil.copyfile(paths[0],target)
                else:
                    core.build_tts_audio(FF,core.media_duration(FF,video),cues,paths,target,sequentialize=data["studio"]["natural"])
                asset=self._asset(target,"track")
                if kind=="track":
                    import array,subprocess
                    audio=subprocess.check_output([FF,"-v","error","-i",str(target),"-ac","1","-ar","200","-f","s16le","-"],creationflags=core.NO_CONSOLE)
                    samples=array.array("h",audio)
                    step=max(1,len(samples)//400)
                    asset["peaks"]=[max(map(abs,samples[i:i+step]))/32768 for i in range(0,len(samples),step)]
                return asset
            if kind=="export":
                target=data["_output"]
                options=data["studio"]
                audio,styles=data["audio"],data["subtitles"]
                notes=[core.Cue(c.start,c.end,r["note"]) for c,r in zip(cues,rows) if r.get("note")]
                return str(core.render(video,cues,notes,target,progress,subtitle_size=styles["size"],annotation_size=styles["annotation_size"],subtitle_position=tuple(styles.get("position",[.5,.92])),burn_subtitles=styles["burn"],mute_original_audio=audio["mute_original"],background_music=self._path(data["bgm"],"bgm") if data.get("bgm") else None,background_volume=audio["background_volume"],progress_percent=lambda v:progress("",v*100),voice_id=tts["voice"],tts_rate=args["rate"],tts_volume=args["volume"],tts_pitch=args["pitch"],tts_providers=configs,generate_voiceover=audio["generate_voiceover"],cancelled=cancel.is_set,resolution=options["resolution"],natural=options["natural"],duck=options["duck"],backdrop=options["backdrop"]))
            raise ValueError("未知任务")
        if kind=="export":
            ext=".mov" if data["studio"]["container"]=="MOV" else ".mp4"
            video=self._path(data["mediaId"],"video")
            target=next(iter(self._dialog(webview.FileDialog.SAVE,(f"视频 (*{ext})",),name=Path(self._filename or (video.stem+"_配音")).with_suffix(ext).name)),None)
            if not target:
                return None
            if target.suffix.lower()!=ext:
                final=target.with_suffix(ext)
                if final.exists() and not self._window.create_confirmation_dialog("覆盖视频",f"是否替换 {final}？"):
                    return None
                target=final
            if any(target.resolve()==p.resolve() for p,_ in self._media.values()):
                raise ValueError("请选择与素材不同的输出文件。")
            data["_output"]=target
            self._directory=target.parent
            self._filename=target.name
        return self._job(kind,token,work)

    def _clone(self,data,folder):
        provider=core.TTS_PROVIDER_QWEN
        key=self._key(provider,core.TTS_PROVIDER_DEFAULTS[provider])
        if not key:
            raise ValueError("请配置阿里云 API Key。")
        origin=urlsplit(os.getenv("DASHSCOPE_BASE_URL") or (data["ai"]["base_url"] if data["ai"]["provider"]=="Qwen API" else "") or core.TTS_PROVIDER_DEFAULTS[provider]["base_url"])
        if origin.scheme!="https" or not (origin.hostname or "").endswith((".aliyuncs.com",".aliyun.com")):
            raise ValueError("请使用阿里云工作空间地址。")
        wav=folder/"reference.wav"
        core.run([FF,"-i",str(self._path(data["sampleId"],"sample")),"-t","30","-ac","1","-ar","24000",str(wav)])
        base="https://"+origin.netloc
        model="qwen-audio-3.1-tts-plus"
        payload={"model":"voice-enrollment","input":{"action":"create_voice","target_model":model,"prefix":"shenghua","audio":"data:audio/wav;base64,"+base64.b64encode(wav.read_bytes()).decode()}}
        req=urllib.request.Request(base+"/api/v1/services/audio/tts/customization",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","Authorization":"Bearer "+key})
        with urllib.request.urlopen(req,timeout=120) as res:
            voice=json.load(res)["output"]["voice_id"]
        with self._lock:
            self._clones[voice]={"name":data["name"].strip()+" · "+voice[-6:],"model":model,"base":base}
            atomic_json(self._voices,self._clones)
        return dict(voice=voice,name=self._clones[voice]["name"])


def main():
    with tempfile.TemporaryDirectory(prefix="shenghua-web-",ignore_cleanup_errors=True) as folder:
        server=StudioServer(core.resource_path("."))
        api=Api(server,folder)
        win=webview.create_window("声画 · AI 视频配音工作台",server.base+"index.html",js_api=api,frameless=True,easy_drag=False,width=1480,height=900,min_size=(1080,680),background_color="#09090b")
        api._window=win
        def sync_window_button():
            maximized = str(win.native.WindowState) == "Maximized"
            win.evaluate_js("window.setMaximizeButton?.(" + json.dumps(maximized) + ")")
        win.events.maximized += sync_window_button
        win.events.restored += sync_window_button
        def enable_drop():
            from webview.dom import DOMEventHandler
            zone=win.dom.get_element("#dropZone")
            def dropped(event):
                paths=[Path(f["pywebviewFullPath"]) for f in event["dataTransfer"]["files"] if f.get("pywebviewFullPath")]
                paths=[p for p in paths if p.suffix.lower() in {".mp4",".mkv",".mov",".avi",".m4v",".webm"}]
                if paths:
                    api._job("drop",uuid.uuid4().hex,lambda *_:[api._video(p) for p in paths])
            zone.on("dragover",DOMEventHandler(lambda _:None,prevent_default=True))
            zone.on("drop",DOMEventHandler(dropped,prevent_default=True,stop_propagation=True))
        win.events.loaded += enable_drop
        try:
            webview.start(gui="edgechromium",localization={"global.quitConfirmation":"当前有编辑内容或后台任务，确定退出声画？"})
        finally:
            api._closing=True
            for event in list(api._jobs.values()):
                event.set()
            server.close()


if __name__=="__main__":
    main()

