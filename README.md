# MOVIE MAX music server

Turns YouTube music videos into real MP4 and MP3 files for the music play page.
It needs a host that runs Docker (Render, Railway, Fly.io or any VPS). Netlify,
Vercel and Cloudflare can't run it: they have no ffmpeg and no disk.

## 1. Put it online

### Render (free, no card)

1. Unzip `music-server.zip` and upload the files to a new, private GitHub repository.
2. render.com → **New → Blueprint** → choose that repository. `render.yaml` fills in the rest.
3. Type a long `ADMIN_PASSWORD` when asked, then **Apply**. The first build takes about 10 minutes.
4. Copy the address ending in `.onrender.com`.
5. The free plan has no disk and forgets everything when it sleeps, so the YouTube login must be
   stored by Render: after step 2 below gives you `cookies.txt`, open the service →
   **Environment → Secret Files → Add Secret File**, name it `cookies.txt`, paste the file's text, save.

Free plan limits: it sleeps after 15 quiet minutes (the next song waits about a minute), it has
512 MB of memory, and finished files are fetched again after each sleep.

### Railway

1. Unzip `music-server.zip` and upload the files to a new, private GitHub repository.
2. Railway → **New Project → Deploy from GitHub repo** → choose it. The Dockerfile is found by itself.
3. **Variables** → add:
   - `ADMIN_PASSWORD`: a long password you choose (needed on the login page).
   - `ALLOWED_SITES`: your website addresses, for example
     `movie-max.site,*.movie-max.site,*.lovable.app`. Those three are already the default;
     set it only when your site runs on another address.
4. **Add a volume** mounted at `/data`, so the YouTube login survives restarts.
5. **Settings → Networking → Generate Domain**. Copy the address.

On a VPS instead: `docker build -t music . && docker run -d --restart unless-stopped -p 8080:8080 -v music:/data -e ADMIN_PASSWORD='your password' music`,
then put it behind an **https** address. The site can't use a plain http one.

## 2. Add the YouTube login

Use a **spare** Google account, never your main one. YouTube's terms don't allow
downloading, and it can close accounts used this way.

1. On a computer, open a private (incognito) window and sign in to YouTube with the spare account.
2. In the same window open `youtube.com/robots.txt` and export the cookies with the
   browser extension "Get cookies.txt LOCALLY" (allow it in private windows first).
3. Close the private window at once.
4. Open your server's address, type `ADMIN_PASSWORD`, choose the file and press **Save and test**.
   It must say "It works".

Never send the cookies file to anyone: it opens that account.

## 3. Connect the website

MOVIE MAX dashboard → **Settings → Music server** → paste the address → **Test & save**.

## When songs stop

- "The music server needs a fresh YouTube login": repeat step 2. YouTube ends logins from time to time.
- A fresh login is refused at once: YouTube is blocking that host's address. Try another host or
  region, or set `YTDLP_PROXY` to a home (residential) proxy, e.g. `http://user:pass@host:port`.
- yt-dlp updates itself at every start and once a day, so restart the server first when YouTube changes something.

## Optional settings

| Name | Default | Meaning |
| --- | --- | --- |
| `MAX_CACHE_GB` | 4 | Disk space for finished files; the oldest are removed first |
| `MAX_JOBS` | 2 | Files fetched at the same time |
| `MAX_MINUTES` | 30 | Longest video accepted |
| `YOUTUBE_COOKIES` | none | The cookies file's text, for hosts without a volume |
| `YOUTUBE_COOKIES_FILE` | `/etc/secrets/cookies.txt` | A cookies file the host provides, for hosts without a volume |
