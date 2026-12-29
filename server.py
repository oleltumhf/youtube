"""MOVIE MAX music server.

Turns a YouTube video id into a real MP4 (video + sound) or MP3 file, keeps it on disk for a
while and serves it with seeking support. YouTube only answers hosting companies when a login
is attached, so the owner uploads the cookies of a spare account on the setup page ("/").

  GET  /                     setup page (login file, password protected)
  POST /setup                saves the login file and tries one real video
  GET  /health               {"service": "moviemax-music", ...}
  GET  /prepare?id=&format=  starts (or reports) a file; poll until "ready"
  GET  /file/<name>?...      the file itself, through a signed link that expires
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import web

SERVICE = "moviemax-music"
BUILD = 2
HERE = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR", "/data"))
FILES = DATA / "files"
COOKIES = DATA / "cookies.txt"
PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SITES = [
    s.strip().lower()
    for s in os.environ.get(
        "ALLOWED_SITES", "movie-max.site,*.movie-max.site,*.lovable.app,*.lovableproject.com,localhost"
    ).split(",")
    if s.strip()
]
MAX_JOBS = int(os.environ.get("MAX_JOBS", "2"))
MAX_WAITING = 40
MAX_CACHE = float(os.environ.get("MAX_CACHE_GB", "4")) * 1024**3
MAX_MINUTES = int(os.environ.get("MAX_MINUTES", "30"))
PROXY = os.environ.get("YTDLP_PROXY", "")
# yt-dlp runs through this same file (see run_ytdlp), so a missing player address can be repaired.
YTDLP = os.environ.get("YTDLP_CMD", f"{sys.executable} {Path(__file__).resolve()} --ytdlp").split()
LINK_SECONDS = 12 * 3600
NEW_PER_HOUR = 40
TEST_VIDEO = "jNQXAC9IVRw"  # the first YouTube video: 19 seconds

# Ways of asking YouTube, tried in this order until one gives the file: (name, use the login, YouTube apps).
# An empty app list leaves the choice to yt-dlp.
WAYS = (
    ("login", True, ""),
    ("login-web", True, "web_embedded,mweb,web_safari"),
    ("login-tv", True, "tv,web_music"),
    ("open", False, ""),
    ("open-app", False, "visionos,ios_producer,web_embedded"),
)

HEIGHTS = (360, 480, 720, 1080)
FORMATS = {**{str(h): "mp4" for h in HEIGHTS}, "mp3": "mp3"}
VIDEO_ID = re.compile(r"^[\w-]{11}$")

MESSAGES = {
    "login": "The music server needs a fresh YouTube login.",
    "unavailable": "YouTube doesn't allow this video to be opened.",
    "too_long": f"This video is live or longer than {MAX_MINUTES} minutes.",
    "busy": "The music server is busy. Please try again in a minute.",
    "limit": "Too many songs in a short time. Please try again later.",
    "failed": "This video could not be fetched. Please try again.",
}

jobs: dict[str, dict] = {}
slots = asyncio.Semaphore(MAX_JOBS)
recent: dict[str, deque] = defaultdict(deque)
bad_passwords: deque = deque()
state = {"login_ok": None, "version": "", "way": WAYS[0][0]}
problems: deque = deque(maxlen=12)  # short reasons for /health, never addresses or login data
tasks: set[asyncio.Task] = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def signing_key() -> bytes:
    path = DATA / "link.key"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip().encode()


# ---------- YouTube login ----------


def clean_cookies(text: str) -> str:
    """Keeps only YouTube/Google lines of a Netscape cookies file; raises when it is not a login."""
    rows, names = [], set()
    for line in text.replace("\r", "").split("\n"):
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        host = parts[0].removeprefix("#HttpOnly_").lstrip(".").lower()
        if host in ("youtube.com", "google.com") or host.endswith((".youtube.com", ".google.com")):
            rows.append(line)
            if host.endswith("youtube.com"):
                names.add(parts[5])
    if not rows:
        raise ValueError("That is not a cookies.txt file with YouTube in it. Export it while youtube.com is open.")
    if not names & {"SAPISID", "__Secure-3PSID", "__Secure-3PAPISID", "LOGIN_INFO"}:
        raise ValueError("That file has no login in it. Sign in to YouTube first, then export the file again.")
    return "# Netscape HTTP Cookie File\n" + "\n".join(rows) + "\n"


def write_private(path: Path, text: str):
    part = path.with_suffix(".part")
    part.touch(mode=0o600)
    part.write_text(text)
    part.replace(path)


# ---------- files on disk ----------


def file_path(key: str) -> Path:
    return FILES / f"{key}.{FORMATS[key.split('.')[1]]}"


def read_meta(key: str) -> dict | None:
    path = file_path(key)
    try:
        meta = json.loads((FILES / f"{key}.json").read_text())
        os.utime(path)  # recently used files are cleaned up last
        return {**meta, "size": path.stat().st_size}
    except (OSError, ValueError):
        return None


def make_room():
    files = sorted((p for p in FILES.iterdir() if p.suffix in (".mp4", ".mp3")), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    for path in files:
        if total <= MAX_CACHE:
            break
        total -= path.stat().st_size
        path.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)


# ---------- fetching ----------


def why(log: str) -> str:
    low = log.lower()
    if "not a bot" in low or "cookies are no longer valid" in low or "login_required" in low:
        return "login"
    if "does not pass filter" in low:
        return "too_long"
    for sign in ("video unavailable", "private video", "has been removed", "not available", "members-only", "confirm your age"):
        if sign in low:
            return "unavailable"
    if "sign in" in low:
        return "login"
    return "failed"


def reason(log: str) -> str:
    """The error line of a yt-dlp log, short and without links or network addresses."""
    lines = [line for line in log.split("\n") if line.startswith("ERROR")] or log.split("\n")[-1:]
    text = re.sub(r"https?://\S+", "", lines[-1])
    text = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b|\b(?:[0-9a-fA-F]{0,4}:){3,}[0-9a-fA-F]{0,4}", "(address)", text)
    return text.split("; please report")[0].strip()[:200]


def ways(has_login: bool) -> list[tuple[str, bool, str]]:
    """The way that worked last goes first."""
    usable = [w for w in WAYS if has_login or not w[1]]
    return sorted(usable, key=lambda w: w[0] != state["way"])


def command(video: str, fmt: str, folder: str, cookies: str | None, apps: str = "") -> list[str]:
    cmd = [
        *YTDLP, "--ignore-config", "--no-playlist", "--no-warnings", "--newline", "--progress", "--no-simulate",
        "--retries", "5", "--fragment-retries", "5", "--concurrent-fragments", "4", "--no-mtime",
        "--match-filters", f"!is_live & duration <=? {MAX_MINUTES * 60}",
        "--progress-template", "download:PCT %(progress._percent_str)s",
        "--print", "video:META %(.{title,duration,uploader})j",
        "--print", "video:SIZES %(formats.:.{height,width,vcodec})j",
        "-o", f"{folder}/out.%(ext)s",
    ]
    if fmt == "mp3":
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "192K", "--embed-metadata"]
    else:
        # H.264 + AAC first: every phone and browser plays it, and nothing has to be re-encoded.
        cmd += [
            "-f", "bv*+ba/b", "-S", f"res:{fmt},vcodec:h264,acodec:aac,ext:mp4:m4a",
            "--merge-output-format", "mp4", "--remux-video", "mp4",
        ]
    if apps:
        cmd += ["--extractor-args", f"youtube:player_client={apps}"]
    if cookies:
        cmd += ["--cookies", cookies]
    if PROXY:
        cmd += ["--proxy", PROXY]
    return [*cmd, "--", f"https://www.youtube.com/watch?v={video}"]


def heights(rows) -> list[int]:
    """Qualities this video really has (the short side, so upright videos count correctly)."""
    best = 0
    for r in rows or []:
        if r.get("vcodec") not in (None, "none") and r.get("height"):
            best = max(best, min(r["height"], r.get("width") or r["height"]))
    # Wide films are 1920x800 and the like: allow the usual name for them.
    return [h for h in HEIGHTS if h <= best * 1.35] or [HEIGHTS[0]]


async def index_first(made: Path) -> Path:
    """Moves the MP4's index to the front, so it starts playing before it has fully arrived."""
    ready = made.with_name("ready.mp4")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y", "-i", str(made), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
        "-movflags", "+faststart", str(ready),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return ready if await proc.wait() == 0 and ready.exists() else made


async def run(job: dict, cmd: list[str]) -> tuple[bool, dict, str]:
    """Runs yt-dlp once: whether it finished, what it said about the video, and its log."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=4 * 1024 * 1024,
        start_new_session=True,
    )
    meta: dict = {}
    log: deque = deque(maxlen=40)
    passes, last = 0, 100.0

    async def read():
        nonlocal passes, last
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("PCT "):
                found = re.search(r"[\d.]+", line)
                pct = float(found.group()) if found else 0.0
                if pct < last:  # picture first, then sound
                    passes += 1
                last = pct
                share = pct * 0.85 if passes <= 1 else 85 + pct * 0.12
                job["progress"] = max(job["progress"], round(min(97, share)))
            elif line.startswith("META "):
                meta.update(json.loads(line[5:]))
            elif line.startswith("SIZES "):
                meta["heights"] = heights(json.loads(line[6:]))
            elif line:
                log.append(line)
        await proc.wait()

    try:
        await asyncio.wait_for(read(), 15 * 60)
    except asyncio.TimeoutError:
        os.killpg(proc.pid, 9)
        return False, meta, "took longer than 15 minutes"
    return proc.returncode == 0, meta, "\n".join(log) or f"stopped with {proc.returncode}"


# When every way fails, the visitor sees the most telling answer.
WEIGHT = ("too_long", "login", "unavailable", "failed")


async def fetch(key: str):
    job = jobs[key]
    video, fmt = key.split(".")
    folder = tempfile.mkdtemp(prefix="job-", dir=DATA)
    try:
        async with slots:
            job["status"] = "working"
            codes: list[tuple[bool, str]] = []
            for name, with_login, apps in ways(COOKIES.exists()):
                # Each run gets its own copy: yt-dlp writes renewed cookies back to the file it was given.
                cookies, stamp = None, None
                if with_login:
                    cookies, stamp = f"{folder}/cookies.txt", COOKIES.stat().st_mtime_ns
                    shutil.copyfile(COOKIES, cookies)
                done, meta, log = await run(job, command(video, fmt, folder, cookies, apps))
                made = Path(folder) / f"out.{FORMATS[fmt]}"
                if done and made.exists():
                    break
                code = why(log)
                codes.append((with_login, code))
                problems.append(f"{key} {name}: {reason(log)}")
                print(f"[fetch] {key} {name} {code}: {log[-600:]}", flush=True)
                if code == "too_long":
                    break
                for left in Path(folder).glob("out.*"):
                    left.unlink(missing_ok=True)
            else:
                made = None
            if not made or not made.exists():
                asked = [c for login, c in codes if login]
                if asked and all(c == "login" for c in asked):
                    state["login_ok"] = False
                # Without the login YouTube always asks to sign in; judge by the tries that had one.
                code = min(asked or [c for _, c in codes], key=WEIGHT.index)
                job.update(status="error", code=code, message=MESSAGES[code], at=time.time())
                return
            state["way"] = name
            if fmt != "mp3":
                made = await index_first(made)
            if cookies:
                state["login_ok"] = True
                if COOKIES.exists() and COOKIES.stat().st_mtime_ns == stamp:
                    write_private(COOKIES, Path(cookies).read_text())
            shutil.move(made, file_path(key))
            (FILES / f"{key}.json").write_text(json.dumps(meta))
            make_room()
        jobs.pop(key, None)
    except Exception as error:  # noqa: BLE001 - every failure is reported to the waiting page
        print(f"[fetch] {key} stopped: {error!r}", flush=True)
        problems.append(f"{key} stopped: {type(error).__name__}")
        job.update(status="error", code="failed", message=MESSAGES["failed"], at=time.time())
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def prepare(key: str, ip: str) -> dict:
    """Current state of a file, starting it when nobody asked for it yet."""
    meta = read_meta(key)
    if meta:
        return {"status": "ready", **meta}
    job = jobs.get(key)
    if job and (job["status"] != "error" or time.time() - job["at"] < 4):
        return {k: v for k, v in job.items() if k != "at"}
    if sum(j["status"] != "error" for j in jobs.values()) >= MAX_WAITING:
        return {"status": "error", "code": "busy", "message": MESSAGES["busy"]}
    if ip:
        times = recent[ip]
        while times and times[0] < time.time() - 3600:
            times.popleft()
        if len(times) >= NEW_PER_HOUR:
            return {"status": "error", "code": "limit", "message": MESSAGES["limit"]}
        times.append(time.time())
    for old in [k for k, j in jobs.items() if j["status"] == "error" and time.time() - j["at"] > 600]:
        jobs.pop(old)
    jobs[key] = {"status": "waiting", "progress": 0}
    spawn(fetch(key))
    return dict(jobs[key])


# ---------- web ----------


def site_allowed(origin: str) -> bool:
    try:
        host = (urlsplit(origin).hostname or "").lower()
    except ValueError:
        return False
    return any(host == s or (s.startswith("*.") and host.endswith(s[1:])) for s in SITES)


def cors(request: web.Request) -> dict:
    origin = request.headers.get("Origin", "")
    return {"Vary": "Origin", **({"Access-Control-Allow-Origin": origin} if site_allowed(origin) else {})}


def signature(app, name: str, until: str) -> str:
    return hmac.new(app["key"], f"{name}:{until}".encode(), hashlib.sha256).hexdigest()[:40]


async def prepare_route(request: web.Request):
    headers = {**cors(request), "Cache-Control": "no-store"}
    if "Access-Control-Allow-Origin" not in headers:
        return web.json_response({"status": "error", "code": "site", "message": "This website is not allowed to use this server."}, status=403, headers=headers)
    video, fmt = request.query.get("id", ""), request.query.get("format", "720")
    if not VIDEO_ID.match(video) or fmt not in FORMATS:
        return web.json_response({"status": "error", "code": "failed", "message": "Unknown video."}, status=400, headers=headers)
    # A visitor can fake this header; MAX_WAITING and MAX_JOBS protect the server when they do.
    ip = request.headers.get("X-Forwarded-For", request.remote or "").split(",")[0].strip()
    answer = prepare(f"{video}.{fmt}", ip or "unknown")
    if answer["status"] == "ready":
        name, until = f"{video}.{fmt}.{FORMATS[fmt]}", str(int(time.time()) + LINK_SECONDS)
        scheme = request.headers.get("X-Forwarded-Proto", request.scheme).split(",")[0]
        answer["url"] = f"{scheme}://{request.host}/file/{name}?until={until}&sig={signature(request.app, name, until)}"
    return web.json_response(answer, headers=headers)


async def file_route(request: web.Request):
    name, until = request.match_info["name"], request.query.get("until", "")
    good = until.isdigit() and hmac.compare_digest(signature(request.app, name, until), request.query.get("sig", ""))
    if not good or int(until) < time.time():
        return web.Response(status=403, text="This link has expired.")
    path = FILES / name
    if not path.is_file():
        return web.Response(status=404, text="This file is no longer stored.")
    os.utime(path)
    headers = {
        **cors(request), "Cache-Control": "private, max-age=3600", "Cross-Origin-Resource-Policy": "cross-origin",
        "Content-Type": "audio/mpeg" if path.suffix == ".mp3" else "video/mp4",
    }
    save_as = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", request.query.get("save", "")).strip()[:120]
    if save_as:
        plain = save_as.encode("ascii", "ignore").decode().strip() or "song"
        headers["Content-Disposition"] = (
            f'attachment; filename="{plain}{path.suffix}"; filename*=UTF-8\'\'{quote(save_as + path.suffix)}'
        )
    return web.FileResponse(path, headers=headers)


async def health_route(request: web.Request):
    return web.json_response(
        {
            "service": SERVICE, "login": COOKIES.exists(), "login_ok": state["login_ok"],
            "ytdlp": state["version"], "files": sum(1 for _ in FILES.glob("*.json")),
            "build": BUILD, "way": state["way"], "problems": list(problems),
        },
        headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
    )


def page(message: str = "", good: bool = False, status: int = 200):
    note = f'<p class="note {"good" if good else "bad"}" role="status">{message}</p>' if message else ""
    if COOKIES.exists():
        now = {True: "Working", False: "Refused by YouTube: upload a fresh file", None: "Saved, not used yet"}[state["login_ok"]]
    else:
        now = "Not added yet"
    html = (HERE / "setup.html").read_text().replace("{{NOTE}}", note).replace("{{LOGIN}}", now)
    return web.Response(text=html, content_type="text/html", status=status, headers={"Cache-Control": "no-store"})


async def setup_page(_request: web.Request):
    return page()


async def setup_route(request: web.Request):
    if len(PASSWORD) < 8:
        return page("Set ADMIN_PASSWORD (8 letters or more) in your hosting settings first.", status=503)
    while bad_passwords and bad_passwords[0] < time.time() - 900:
        bad_passwords.popleft()
    if len(bad_passwords) >= 10:
        return page("Too many wrong passwords. Try again in 15 minutes.", status=429)
    form = await request.post()
    if not hmac.compare_digest(str(form.get("password", "")).encode(), PASSWORD.encode()):
        bad_passwords.append(time.time())
        return page("Wrong password.", status=401)
    upload = form.get("cookies")
    if isinstance(upload, web.FileField):
        try:
            write_private(COOKIES, clean_cookies(upload.file.read().decode("utf-8", "replace")))
        except ValueError as error:
            return page(str(error), status=400)
        state["login_ok"] = None
    # Prove it on a real video instead of trusting the file.
    key = f"{TEST_VIDEO}.360"
    file_path(key).unlink(missing_ok=True)
    jobs.pop(key, None)
    answer = prepare(key, "")
    for _ in range(240):
        if answer["status"] in ("ready", "error"):
            break
        await asyncio.sleep(1)
        answer = prepare(key, "")
    if answer["status"] == "ready":
        return page("It works. A real YouTube video was fetched with this login.", True)
    if answer.get("code") == "login":
        return page("YouTube refused this login. Export a fresh file and upload it again.", status=502)
    return page(f"The test video did not arrive: {answer.get('message', 'it took too long')}", status=502)


async def update_ytdlp():
    """YouTube changes often; yt-dlp follows within days, so it updates itself at start and daily."""
    while True:
        if "YTDLP_CMD" not in os.environ:
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "-U", "yt-dlp[default]",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
                proc = await asyncio.create_subprocess_exec(*YTDLP, "--version", stdout=asyncio.subprocess.PIPE)
                state["version"] = (await proc.communicate())[0].decode().strip()
            except OSError as error:
                print(f"[update] {error}", flush=True)
        await asyncio.sleep(24 * 3600)


async def on_start(app: web.Application):
    app["key"] = signing_key()
    spawn(update_ytdlp())


def build() -> web.Application:
    FILES.mkdir(parents=True, exist_ok=True)
    for left in DATA.glob("job-*"):
        shutil.rmtree(left, ignore_errors=True)
    given = os.environ.get("YOUTUBE_COOKIES", "")
    # Hosts without a disk (Render's free plan) hand the login over as a secret file instead.
    secret = Path(os.environ.get("YOUTUBE_COOKIES_FILE", "/etc/secrets/cookies.txt"))
    if not given and secret.is_file():
        given = secret.read_text(errors="replace")
    if given and not COOKIES.exists():
        try:
            write_private(COOKIES, clean_cookies(given))
        except ValueError as error:
            print(f"[login] YOUTUBE_COOKIES ignored: {error}", flush=True)
    app = web.Application(client_max_size=1024 * 1024)
    app.add_routes([
        web.get("/", setup_page), web.post("/setup", setup_route), web.get("/health", health_route),
        web.get("/prepare", prepare_route), web.get("/file/{name}", file_route),
    ])
    app.on_startup.append(on_start)
    return app


def repair_player_address(ie, original):
    """yt-dlp stops with "No player URL available" when YouTube sends a signed-in server pages without
    the address of its player. YouTube's public embed script always names the current player."""
    found: dict[str, str] = {}

    def extract(self, *ytcfgs, **options):
        url = original(self, *ytcfgs, **options)
        if url:
            return url
        if "id" not in found:
            script = self._download_webpage(
                "https://www.youtube.com/iframe_api", None, note="Asking YouTube for its player", fatal=False,
            ) or ""
            match = re.search(r"player\\?/([0-9a-fA-F]{8,})\\?/", script)
            found["id"] = match.group(1) if match else ""
        if not found["id"]:
            return url
        path = f"/s/player/{found['id']}/player_ias.vflset/en_US/base.js"
        return original(self, {"PLAYER_JS_URL": path}, **options)

    ie._extract_player_url = extract


def run_ytdlp(args: list[str]):
    import yt_dlp
    from yt_dlp.extractor.youtube import YoutubeIE

    if hasattr(YoutubeIE, "_extract_player_url"):
        repair_player_address(YoutubeIE, YoutubeIE._extract_player_url)
    yt_dlp.main(args)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--ytdlp"]:
        run_ytdlp(sys.argv[2:])
        sys.exit()
    web.run_app(build(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), access_log=None)
