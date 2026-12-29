### How the download + yt-dlp integration works1. 

## 
What yt-dlp actually doesyt-dlp is a command-line tool (and Python library) that:
Takes a video page URL (YouTube, X/Twitter, Facebook, Instagram, TikTok, etc.).
Extracts the real media URLs, title, available formats/qualities, and metadata.
Downloads the video (and optionally audio, subtitles, thumbnails) in the quality you choose.
Handles a lot of site-specific quirks, authentication, age gates, and format selection automatically.
It is far more reliable than writing custom scrapers for every site.2. High-level flow in a web app like downldrTextUser pastes URL in browser
        ↓
Frontend sends the URL to your backend API
        ↓
Backend validates the URL + applies rate limits / safety checks
        ↓
Backend calls yt-dlp (either via Python API or subprocess)
        ↓
yt-dlp downloads the video to a temporary location on the server
        ↓
Backend either:
  - Streams the file directly to the user, or
  - Gives the user a temporary download link
        ↓
Temporary files are cleaned up after a short time3. Two common ways to call yt-dlp from PythonOption A – Python API (recommended for most cases)

yt-dlp can be imported and used as a library. You create a YoutubeDL object, pass options (format, output path, etc.), and call .download([url]). This gives you good control and error handling inside Python.Option B – Subprocess (CLI)

You run the yt-dlp command as a shell process and capture its output. This is sometimes simpler when you want the exact same behavior as the command line, but you must be careful with argument escaping for security.
