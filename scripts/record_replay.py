"""Render a finished session's replay.html to MP4 (or single PNG stills) with headless Edge/Chrome.

    python scripts/record_replay.py results/runs/live_X/replay.html --out demo.mp4
    python scripts/record_replay.py results/runs/live_X/replay.html --stills 3 end --out shots

The video is a recording of a replay; it says so in the page itself. Needs aiohttp
and, for MP4, ffmpeg on PATH.
"""
import argparse
import asyncio
import base64
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import aiohttp

BROWSERS = (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "msedge", "chrome", "chromium", "google-chrome")


def find_browser():
    for candidate in BROWSERS:
        found = shutil.which(candidate) or (candidate if Path(candidate).is_file() else None)
        if found:
            return found
    raise SystemExit("Edge or Chrome not found")


class Page:
    def __init__(self, socket):
        self.socket, self.counter = socket, 0

    async def call(self, method, **params):
        self.counter += 1
        await self.socket.send_json(dict(id=self.counter, method=method, params=params))
        while True:
            message = json.loads((await self.socket.receive()).data)
            if message.get("id") == self.counter:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message["result"]

    async def evaluate(self, expression):
        result = await self.call("Runtime.evaluate", expression=expression,
                                 awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"].get("exception", {}).get("description", "page error"))
        return result["result"].get("value")

    async def shot(self, seconds, yaw=None):
        turn = "" if yaw is None else f"camera.yaw={yaw};"
        await self.evaluate(
            f"{turn}seekTo({seconds});Promise.all([...document.images].filter(i=>i.src)"
            ".map(i=>i.decode().catch(()=>{})))"
            ".then(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(true)))))")
        data = await self.call("Page.captureScreenshot", format="png")
        return base64.b64decode(data["data"])


async def render(args, profile):
    browser = subprocess.Popen(
        [find_browser(), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
         "--no-first-run", "--enable-unsafe-swiftshader", "--hide-scrollbars",
         f"--window-size={args.width},{args.height}", args.replay.resolve().as_uri()],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = Path(profile) / "DevToolsActivePort"
        async with aiohttp.ClientSession() as session:
            for _ in range(200):
                await asyncio.sleep(0.1)
                if port_file.is_file() and port_file.read_text().strip():
                    port = port_file.read_text().split()[0]
                    async with session.get(f"http://127.0.0.1:{port}/json/list") as response:
                        pages = [p for p in await response.json(content_type=None)
                                 if p["type"] == "page" and p["url"].startswith("file:")]
                    if pages:
                        break
            else:
                raise SystemExit("browser did not start")
            async with session.ws_connect(pages[0]["webSocketDebuggerUrl"], max_msg_size=0) as socket:
                page = Page(socket)
                await page.call("Emulation.setDeviceMetricsOverride", width=args.width,
                                height=args.height, deviceScaleFactor=1, mobile=False)
                for _ in range(100):
                    if await page.evaluate("typeof window.seekTo === 'function'"):
                        break
                    await asyncio.sleep(0.1)
                duration = await page.evaluate("seekTo(0)")
                if args.stills:
                    args.out.mkdir(parents=True, exist_ok=True)
                    for label in args.stills:
                        seconds = duration if label == "end" else float(label)
                        target = args.out / f"{args.replay.parent.name}_{label}.png"
                        target.write_bytes(await page.shot(seconds))
                        print(target)
                else:
                    await video(args, page, duration)
    finally:
        browser.terminate()
        browser.wait(timeout=20)


async def video(args, page, duration):
    """Session at recorded speed, then a slow orbit around the finished map."""
    encoder = subprocess.Popen(
        ["ffmpeg", "-loglevel", "error", "-n", "-f", "image2pipe", "-framerate", str(args.fps), "-i", "-",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "22", "-preset", "medium", str(args.out)],
        stdin=subprocess.PIPE)
    try:
        for n in range(int(duration * args.fps) + 1):
            encoder.stdin.write(await page.shot(n / args.fps))
        yaw = await page.evaluate("camera.yaw")
        total = int(args.orbit * args.fps)
        for n in range(total):
            import math
            encoder.stdin.write(await page.shot(duration, yaw + 0.9 * math.sin(2 * math.pi * n / total)))
    finally:
        encoder.stdin.close()
        if encoder.wait() != 0:
            raise SystemExit("ffmpeg failed (does the output file already exist?)")
    print(args.out)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("replay", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="MP4 file, or folder with --stills")
    parser.add_argument("--stills", nargs="+", help="times in seconds, or 'end'")
    parser.add_argument("--fps", type=int, default=15)
    parser.add_argument("--orbit", type=float, default=8, help="seconds of orbit after the session")
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    args = parser.parse_args()
    if not args.replay.is_file():
        parser.error(f"no such file: {args.replay}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        asyncio.run(render(args, profile))


if __name__ == "__main__":
    main()
