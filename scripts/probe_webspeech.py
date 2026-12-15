"""Probe whether a Chromium-family browser can run Web Speech recognition.

Usage: python -I scripts/probe_webspeech.py <browser.exe> <wav> [seconds] [--local]

Serves a tiny localhost page, launches the browser with an isolated profile
under data/webspeech-test/profile-<name>, a fake mic fed from <wav>, and
prints every event the page reports. --local asks for on-device recognition
(processLocally / available() / install()).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent

PAGE = r"""<!doctype html><meta charset=utf-8><title>probe</title><body><script>
const LOCAL = %LOCAL%; const TRACK = %TRACK%; const PHRASES = %PHRASES%;
const post = (o) => fetch('/ev', {method:'POST', body: JSON.stringify(o)});
(async () => {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  post({ev:'info', ua:navigator.userAgent, hasSR:!!SR,
        hasAvailable: !!(SR && SR.available), hasInstall: !!(SR && SR.install), hasPhrase: typeof SpeechRecognitionPhrase, phrasesProp: SR ? ('phrases' in SR.prototype) : null});
  if (!SR) return;
  if (LOCAL) {
    try {
      const opts = {langs:['en-US'], processLocally:true};
      let a = await SR.available(opts); post({ev:'available', a});
      if (a !== 'available') { const ok = await SR.install(opts); post({ev:'install', ok});
        a = await SR.available(opts); post({ev:'available2', a}); }
    } catch (e) { post({ev:'local-exc', e:String(e)}); }
  }
  try { const s = await navigator.mediaDevices.getUserMedia({audio:true});
        post({ev:'gum', tracks:s.getAudioTracks().map(t=>t.label)});
        const ac = new AudioContext(); const an = ac.createAnalyser();
        ac.createMediaStreamSource(s).connect(an); const buf = new Float32Array(2048); let peak = 0;
        for (let k=0;k<30;k++){ await new Promise(r=>setTimeout(r,100)); an.getFloatTimeDomainData(buf);
          for (const v of buf) peak = Math.max(peak, Math.abs(v)); }
        post({ev:'level', peak}); ac.close();
        s.getTracks().forEach(t=>t.stop()); } catch(e) { post({ev:'gum-err', e:String(e)}); }
  const r = new SR(); r.lang='en-US'; r.continuous=true; r.interimResults=true; r.maxAlternatives=3;
  if (LOCAL) { try { r.processLocally = true; } catch(e) { post({ev:'pl-err', e:String(e)}); } }
  if (PHRASES) { try { r.phrases = [new SpeechRecognitionPhrase('lazy dog', 5.0)]; post({ev:'phrases-set'}); } catch(e) { post({ev:'phrases-err', e:String(e)}); } }
  r.onstart = () => post({ev:'start'});
  r.onaudiostart = () => post({ev:'audiostart'});
  r.onspeechstart = () => post({ev:'speechstart'});
  r.onresult = (e) => { for (let i=e.resultIndex;i<e.results.length;i++){ const res=e.results[i];
     post({ev:'result', final:res.isFinal, alts:Array.from(res).map(a=>[a.transcript,a.confidence])}); } };
  r.onerror = (e) => post({ev:'error', error:e.error, message:e.message});
  r.onend = () => post({ev:'end'});
  if (TRACK) {
    const s = await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false, noiseSuppression:false, autoGainControl:false}});
    try { r.start(s.getAudioTracks()[0]); post({ev:'start-track'}); }
    catch (e) { post({ev:'start-track-err', e:String(e)}); r.start(); }
  } else r.start();
})();
</script>"""


async def main() -> None:
    exe = Path(sys.argv[1])
    wav = Path(sys.argv[2]).resolve()
    secs = float(sys.argv[3]) if len(sys.argv) > 3 and not sys.argv[3].startswith("--") else 25
    local = "--local" in sys.argv
    events: list = []
    t0 = time.monotonic()

    async def page(_):
        return web.Response(text=PAGE.replace("%LOCAL%", "true" if local else "false")
                            .replace("%PHRASES%", "true" if "--phrases" in sys.argv else "false").replace("%TRACK%", "true" if "--track" in sys.argv else "false"),
                            content_type="text/html")

    async def ev(req):
        o = json.loads(await req.text())
        o["t"] = round(time.monotonic() - t0, 1)
        print(json.dumps(o), flush=True)
        events.append(o)
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", page)
    app.router.add_post("/ev", ev)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    prof = ROOT / "data" / "webspeech-test" / f"profile-{exe.parent.name}-{int(time.time())}"
    args = [str(exe), f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-sync",
            "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
            f"--use-file-for-fake-audio-capture={wav}",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--window-position=-32000,-32000", "--window-size=200,200",
            f"--app=http://127.0.0.1:{port}/"]
    if "--headless" in sys.argv:
        args.insert(1, "--headless")
    if not local:
        args.insert(1, "--disable-background-networking")
    log = None
    if "--log" in sys.argv:
        args[1:1] = [f"--log-net-log={ROOT / 'data' / 'webspeech-test' / 'net.json'}", "--net-log-capture-mode=Everything", "--enable-logging=stderr", "--vmodule=*speech*=3,*google_one_shot*=3,*network_speech*=3"]
        log = open(ROOT / "data" / "webspeech-test" / "browser.log", "w")
    proc = subprocess.Popen(args, stderr=log)
    try:
        await asyncio.sleep(secs)
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except Exception:
            proc.kill()
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        await runner.cleanup()
        time.sleep(1)
        shutil.rmtree(prof, ignore_errors=True)
    finals = [e["alts"][0][0] for e in events if e.get("ev") == "result" and e.get("final")]
    print("FINALS:", finals)


if __name__ == "__main__":
    asyncio.run(main())
