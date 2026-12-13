# Server mode

Server mode turns HuaEPUB into a small web app you open in a browser: on your phone, on another
computer, or on this PC. It's the same app, library, cache and reading position, with a layout
built for touch. It can run beside the desktop window or **headless** on a machine with no
screen, such as a Raspberry Pi.

Click **SERVE** at the right end of the tab bar (or **File → Server mode…**) and choose where to
serve:

| | This network | Anywhere |
|---|---|---|
| Who can reach it | Devices on your home or office network only | Any device on the internet (your router must forward the port to this PC) |
| Connection | HTTP | HTTPS only |
| Sign-in | An 8-character access code, or scan the QR code | A password you set (at least 10 characters) |
| Session length | 30 days | 7 days |

While serving, the desktop window shows the addresses, the code or password status, a QR code,
what the browser is doing right now, **Open in browser** (signs this PC's browser in with a
one-time link) and **Stop serving**. The desktop tabs are paused so the browser and the window
never run jobs on the same library at once; on this PC you use the browser too.

HuaEPUB remembers that server mode was on and starts serving again the next time it opens. If the
port is taken it says so and opens the desktop app instead.

## The browser app

### Library

The home page. Each book is a card like a cartridge: a short number from its source link, the English
and Chinese titles, the author, the chapter count, the chapter you're on, and an orange **+N new**
label after **Check for updates**.

- **Continue reading** at the top reopens the book you read last, where you left off.
- **Search** by title (English or Chinese), author or site; press **/** to jump to the box.
- **Sort** by Recent, Title, Author, Most left to read or Longest, and **show** All, Reading,
  Not started or New chapters. Your sort and list are remembered in that browser.
- Tap a card for its synopsis, chapter list (opened at your chapter, with a finder for long books)
  and actions: Read, Update, Download EPUB, Open link, Shelve, Remove. Tick cards to update, download
  or remove several at once.
- **Shelve** is for a book you gave up on. It leaves the main list but stays in the Library with its
  files kept, and is never checked for updates. Find it under the **Shelved** filter next to
  *New chapters*, which appears as soon as something is shelved. Looking it up again on **Add a book** or
  **Add several** says you shelved it, either by its link or by the same Chinese title on another
  site; Add several leaves it out of the build. **Put back** returns it.

### Add a book and Add several

The Single and Multi downloads. Paste a link, look it up, pick the chapter range, build. A lookup
translates only the book's title, author and the first and last chapter titles, so it stays quick
on a 3,000-chapter book; type any other chapter number and its English title appears a moment later.

### Read

Opened from a book's **Read** action in the Library (there's no separate Read page in the nav).
The same position (`reading.json`) as the desktop reader.

- **Pages** mode turns pages like Play Books: the page follows your finger and slides on, and taps
  on the edges, the arrow keys and the mouse wheel turn pages too. **Scroll** mode is one long
  column.
- **Display** sets the theme, text size, typeface, line spacing, alignment, flow, **Pages on
  screen** (Auto, One page, Two pages) and margins. They're saved per device, so a phone and a
  monitor can differ. **Pages on screen** only applies in Pages mode, so it's greyed out in Scroll;
  **Two pages** on a screen too narrow for two shows one page and says why.
- The bottom bar has **Contents** on the left, then the page you are on ("Page 3/12") and your
  chapter, then **Aa** and **Bookmark**; with the bar hidden, the bottom margin reads "Page 3 of 12 ·
  9 pages left". **Contents** opens at the current chapter, which is highlighted, and lists your
  bookmarks; a jump shows **Back to N** until you use it. **Full screen** is there too, and the
  screen stays awake while you read (on HTTPS or this PC).
- **Notes** (top bar) keeps passages you want to find again, such as a list of cultivation realms or
  who a character is, so you don't need a screenshot. Select words in the text and tap **Save
  note**; they appear under **Notes** with their chapter. Give a note a label, search the list
  (it appears once you have a few notes), **Go to** the page it came from, or type a note of your
  own. Notes are stored per book on the PC, so every device sees them, and they stay if the book
  leaves the Library. The desktop Read tab doesn't have Notes yet.
- While a download runs, a progress button in the top bar ("Translating 38%") opens a card with the
  whole job (steps, counts, notes, files) and **Pause / Cancel / Hide**. It never covers the text on
  its own. A finished job stays until you dismiss it, and dismissing it hides it on every device.

### Stats

A "wrapped"-style summary of the Library and your reading: books tracked, chapters and
characters downloaded, your reading streak, notes and bookmarks saved, names and terms your
translator has learned, books still waiting for you to start, your longest book and the site you
use most - plus what you've actually read: how far into your current book you are, your
most-read book, your favorite author by chapters read, and your average completion across the
books you've started. It's built from data already on the PC (no new tracking) and recomputes
each time you open the page. Characters, translated words and characters read are estimates from
what's cached right now, not a lifetime total.

### Settings

Translate, clean, cache, translator, glossary, workers, Polish and the books folder, plus
installing Polish, Offline NMT or an Ollama model (Ollama itself must already be installed).

### Header and look

The five keys under the logo switch pages. The **Look** menu on the right of the header picks Auto
(follow the device), Light or Dark; it is remembered per browser, so a phone and a PC can differ.


Next to the version, the header shows how much **disk space** is left on the tightest disk the
server writes to, and how much **memory** is available, so a Pi doesn't fill up unnoticed. It turns
red when space or memory runs low. Only sizes are shown, never paths.

Finished EPUBs are saved in the books folder on the computer that's serving and added to the
Library; the browser can also save a copy to the device's Downloads folder. You can keep reading a
cached chapter while a download runs. A missing chapter from the same site waits until that download
finishes. One download runs at a time, and an unfinished download shows a **Resume** banner just
like on the desktop.

## Running without a window

On a machine with no desktop (a Raspberry Pi over SSH, for instance):

```bash
pip install -r requirements.txt
python3 app.py --headless
```

It prints the address and the access code. Under a service the code is not printed; it's in
`~/.huaepub/server/secret.json`.

### Picking a download back up after a restart

With no window there's nobody to press **Resume**, so a headless server that starts with an
unfinished download (after a reboot, a crash, an app update or a power cut) carries on with it by
itself. A download you **paused** stays paused until you resume it from the browser. If the server
was restarted three times in a row without the download getting any further (no new chapter cached,
no book finished), it stops trying and leaves the **Resume** banner for you, so a book that keeps
crashing the server can't keep it in a restart loop. Pressing **Resume** yourself starts that count
over.

### Staying up to date

About 20 seconds after it starts, and then every six hours, a headless server checks GitHub for a
newer release. A verified update is installed and the process restarts, unless someone has a book
open or a download is running, in which case it waits and tries again. The desktop app still asks
first. In the desktop app, **Help → Auto-check updates on startup** turns the automatic check off.

### As a service

The browser's Settings can install a systemd **user** service when none is installed, and
`python3 app.py --install-service` does the same and exits. An existing `huaepub.service` or
`noveldownloader.service` is left as it is. Under the service (`Restart=on-failure`) an update makes
the process exit with a failure status on purpose, and systemd starts it again on the new version, so
`--headless` stays.

The unit also caps HuaEPUB at 85% of the machine's RAM (`MemoryMax=85%`). If it ever goes past that,
the kernel stops HuaEPUB alone rather than whatever else is running, and systemd starts it again,
which then picks the download back up as described above. A unit you installed before this version
doesn't have the cap; add `MemoryMax=85%` and `OOMPolicy=stop` under `[Service]` yourself, or run
`systemctl --user edit huaepub.service`.

## Security

Everything is built in; there's no account and no outside service.

- **This network:** only loopback and private-network addresses are answered, and the `Host` header
  must be an IP address or `localhost` (which stops DNS-rebinding tricks). **New code** signs every
  device out.
- **Anywhere:** HTTPS with a certificate HuaEPUB makes for you (browsers warn the first time;
  compare the SHA-256 fingerprint shown on the PC) or your own certificate and key. The password is
  stored as a salted scrypt hash, and changing it signs every device out.
- **Sessions** are signed cookies (HttpOnly, SameSite=Strict, Secure over HTTPS). Every change needs
  a same-origin request with a custom header. After five wrong codes or passwords one address waits
  up to 15 minutes, and 30 failures from anywhere within 10 minutes pause all sign-ins for 10 minutes.
- **Files:** the server hands out EPUBs only from your books folders.
- **Find my public address** in the dialog asks `api.ipify.org` once, and only when you click it.
- The access code, password, cookies and one-time links are never written to the log.
