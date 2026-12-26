#!/usr/bin/env python3
"""Rip a stack of Blu-ray / UHD discs with MakeMKV, one after another.

Put in a disc. The main movie is ripped to a folder in --work-dir, the disc is
ejected, and a Pushover message says it's time to swap. The rip stays there. 4K
movies are also copied into the Plex folder in the background, then read back
and compared, while the next disc is being ripped.

  rip-discs.py /path/to/4k-Movies --work-dir /path/to/rips   # until Ctrl-C
  rip-discs.py /path/to/4k-Movies --once         # one disc, then stop
  rip-discs.py --list                            # show the disc's titles, rip nothing
  rip-discs.py /path/to/4k-Movies --once --title 3    # choose the title yourself
  rip-discs.py /path/to/4k-Movies --once --name "Title (Year)"   # name it yourself
  rip-discs.py --test-notify                     # check that Pushover works

The movie is looked up on TMDB by the disc's title and running time, and the
folder, the file and the Plex copy are named "Title (Year)" from that. If there
is no clear match it is still ripped, under the disc's own title, but not copied
to Plex. --name overrides the lookup. If the movie is already in the Plex folder
or a subfolder, only the copy is skipped.

The exception is files listed in ~/.rip-discs-replace.tsv, as size in bytes,
length in minutes, file name and "Title (Year)", separated by tabs. Once the new
copy has been checked, the old file is DELETED. That only happens if its size
still matches and the disc is the same length. Nothing else is ever overwritten
or deleted.

Some discs hold the same movie several times with the on-screen text in different
languages. It takes the lowest playlist number, usually English, and says to check.
Otherwise, when it can't tell which title is the movie it doesn't guess: it tells you and
ejects the disc. Close the MakeMKV app first; both can't use the drive at once.

Pushover keys go in ~/.pushover-api-keys (chmod 600), never in this file:
  apitoken=...
  usertoken=...
The TMDB API key goes in ~/.tmdb-api-key (chmod 600), on a line by itself.

Linux only. Needs Python 3.8+ and MakeMKV, either installed normally or as the
Flathub flatpak com.makemkv.MakeMKV.
"""
import argparse
import csv
import fcntl
import hashlib
import json
import mmap
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

KEY_FILE = os.path.expanduser("~/.pushover-api-keys")
TMDB_KEY_FILE = os.path.expanduser("~/.tmdb-api-key")
REPLACE_FILE = os.path.expanduser("~/.rip-discs-replace.tsv")
CDROM_DRIVE_STATUS, DISC_READY = 0x5326, 4
CDROM_LOCKDOOR, CDROMEJECT = 0x5329, 0x5309
FLATPAK_APP = "com.makemkv.MakeMKV"
MIN_SECONDS = 45 * 60       # shorter titles are extras
SAME_LENGTH = 0.02          # titles this close in length could each be the movie
MAX_LONG_TITLES = 10        # more unmarked titles than this that are movie-length: likely fake playlists
SPARE_BYTES = 10 * 10**9
VIDEO_TYPES = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts")
CHUNK = 8 * 1024 * 1024


def say(text):
    print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)


def notify(message, quiet=False):
    """Send a Pushover message. A failure here must never stop a rip."""
    say(message)
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            keys = dict(re.findall(r"^\s*(?:export\s+)?(\w+)=[\"']?([^\"'\s]+)", f.read(), re.M))
        data = urllib.parse.urlencode({
            "token": keys["apitoken"], "user": keys["usertoken"], "title": "Disc ripper",
            "message": message, "priority": -1 if quiet else 0}).encode()
        urllib.request.urlopen("https://api.pushover.net/1/messages.json", data, timeout=15).close()
        return True
    except (OSError, KeyError) as e:
        # Only the kind of error: the details could include the keys.
        say(f"(no Pushover message sent: {type(e).__name__}; check {KEY_FILE})")
        return False


def disc_ready(device):
    fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    try:
        return fcntl.ioctl(fd, CDROM_DRIVE_STATUS, 0) == DISC_READY
    finally:
        os.close(fd)


def unmount(device):
    """Unmount the disc if the desktop auto-mounted it; a mounted disc can't be ejected."""
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            if os.path.realpath(device) not in [line.split()[0] for line in f]:
                return
        result = subprocess.run(["udisksctl", "unmount", "--no-user-interaction", "-b", device], timeout=30,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if result.returncode:
            say("Couldn't unmount the disc: " + result.stdout.decode("utf-8", "replace").strip())
    except (OSError, subprocess.TimeoutExpired) as e:
        say(f"Couldn't unmount the disc: {e}")


def eject(device):
    unmount(device)
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, CDROM_LOCKDOOR, 0)
            fcntl.ioctl(fd, CDROMEJECT, 0)
        finally:
            os.close(fd)
    except OSError as e:
        say(f"Couldn't eject the disc ({e.strerror}); take it out by hand")


def makemkv_command(args):
    """How to start makemkvcon: --makemkvcon, else the one on PATH, else the flatpak."""
    if args.makemkvcon:
        return [args.makemkvcon]
    if shutil.which("makemkvcon"):
        return ["makemkvcon"]
    # The sandbox can't see the work folder unless it is let in.
    return ["flatpak", "run", f"--filesystem={args.work_dir}", "--command=makemkvcon", FLATPAK_APP]


def fields(line):
    return next(csv.reader([line.split(":", 1)[1]], escapechar="\\"), [])


def seconds(text):
    total = 0
    for part in text.split(":"):
        total = total * 60 + int(part)
    return total


class Scan:
    """What makemkvcon info said about the disc."""
    def __init__(self, name, titles, label="", messages=(), skipped=(), code=0, minimum=0, log=""):
        self.name, self.titles, self.label, self.code = name, titles, label, code
        self.messages, self.skipped, self.minimum, self.log = list(messages), list(skipped), minimum, log

    def why_empty(self):
        """Explain a scan that found no titles, in a few words."""
        if self.skipped:
            longest = max(self.skipped)
            return (f"MakeMKV skipped all {len(self.skipped)} titles as shorter than {self.minimum // 60} min; "
                    f"the longest is {longest // 60} min {longest % 60} s. Is this a bonus disc?")
        for message in self.messages:
            if "key is unknown" in message:     # the useful one; "Failed to open disc" comes after it
                return f"MakeMKV can't decrypt it yet: {message}"
        last = self.messages[-1] if self.messages else f"no output, exit code {self.code}"
        return f"MakeMKV found no titles: {last}"


def parse_info(text, device=""):
    """Turn makemkvcon's robot output into a Scan."""
    names, titles, label, messages, skipped, floor = {}, {}, "", [], [], 0
    wanted = {8: "chapters", 9: "length", 11: "bytes", 16: "source", 26: "segments", 27: "file"}
    for line in text.splitlines():
        if line.startswith("DRV:"):
            drive = fields(line)
            if len(drive) > 6 and drive[5] and (drive[6] == device or not label):
                label = drive[5]
        elif line.startswith("MSG:"):
            message = fields(line)
            if message[:1] == ["3025"]:   # "title N is shorter than the minimum and was skipped"
                try:
                    skipped.append(int(message[-2]))
                    floor = int(message[-1])
                except (IndexError, ValueError):
                    pass
            elif len(message) > 3:
                messages.append(message[3])
        elif line.startswith("CINFO:"):
            code, _, value = fields(line)[:3]
            names[int(code)] = value
        elif line.startswith("TINFO:"):
            number, code, _, value = fields(line)[:4]
            title = titles.setdefault(int(number), {"chapters": 0, "length": 0, "bytes": 0, "source": "",
                                                    "file": "", "size": "", "text": "", "segments": "", "tracks": []})
            title["text"] += value + "\n"     # every field, to look for the main-feature marker in
            key = wanted.get(int(code))
            if key:
                title[key] = seconds(value) if key == "length" else int(value) if key in ("chapters", "bytes") else value
        elif line.startswith("SINFO:"):
            number, _, code, _, value = fields(line)[:5]
            if int(code) in (1, 3, 4, 5) and int(number) in titles:   # type, language, channels, codec
                titles[int(number)]["tracks"].append(value)
            if int(code) == 19 and int(number) in titles and not titles[int(number)]["size"]:
                titles[int(number)]["size"] = value
    name = names.get(2) or names.get(30) or names.get(32) or label or "Unknown disc"
    return Scan(name, titles, label, messages, skipped, minimum=floor)


def language_versions(titles, number):
    """The titles that differ from this one only in some video segments, itself included."""
    first = titles[number]
    if not first["tracks"] or not re.fullmatch(r"\d+\.mpls", first["source"]):
        return [number]
    same = [n for n, t in titles.items() if n == number or (
        abs(t["length"] - first["length"]) <= 2 and t["chapters"] == first["chapters"]
        and t["tracks"] == first["tracks"] and abs(t["bytes"] - first["bytes"]) <= first["bytes"] * 0.01
        and re.fullmatch(r"\d+\.mpls", t["source"]))]
    # The same segments in another order is how fake playlists look, so that isn't a language version.
    if len({tuple(sorted(titles[n]["segments"].split(","))) for n in same}) < len(same):
        return [number]
    return same


def choose(titles):
    """Return (title number, reason). The number is None when it isn't clear."""
    # MakeMKV marks the main feature when Java can run the disc's menus.
    marked = [n for n, t in titles.items() if "FPL_MainFeature" in t["text"]]
    if len(marked) == 1:
        return marked[0], "MakeMKV marked it as the main feature"
    if marked:
        return None, f"titles {', '.join(map(str, sorted(marked)))} are all marked as the main feature"
    movies = {n: t for n, t in titles.items() if t["length"] >= MIN_SECONDS}
    if not movies:
        return None, "no title is long enough to be a movie"
    # Discs like John Wick hide the movie among hundreds of fake playlists; length can't tell them apart.
    if len(movies) > MAX_LONG_TITLES:
        return None, (f"{len(movies)} titles are long enough to be the movie and none is marked as the main "
                      "feature, so the disc may hide it among fake playlists. Look up the right playlist")
    # Discs often hold a second copy of the movie with no chapters.
    movies = {n: t for n, t in movies.items() if t["chapters"] > 1} or movies
    best = max(movies, key=lambda n: movies[n]["length"])
    rivals = [n for n, t in movies.items() if n != best and t["length"] >= movies[best]["length"] * (1 - SAME_LENGTH)]
    if rivals and set(rivals) | {best} <= set(language_versions(titles, best)):
        pick = min(rivals + [best], key=lambda n: int(titles[n]["source"].split(".")[0]))
        return pick, f"first of {len(rivals) + 1} nearly identical versions, probably in different languages"
    if rivals:
        return None, f"titles {', '.join(map(str, sorted([best] + rivals)))} are about the same length"
    return best, "longest title with chapters" if movies[best]["chapters"] > 1 else "longest title"


def describe(number, title):
    length = time.strftime("%-H:%M:%S", time.gmtime(title["length"]))
    return (f"title {number}: {length}, {title['chapters']} chapters, {title['bytes'] / 1e9:.1f} GB, "
            f"{title['size'] or 'unknown size'}, {title['source']}")


def scan(args):
    say("Reading the disc...")
    # Exact minimum so extras aren't scanned in depth; --list shows shorter titles too.
    minimum = 120 if args.list else MIN_SECONDS
    if args.title is not None:
        minimum = 120
    result = subprocess.run(makemkv_command(args) + ["-r", f"--minlength={minimum}", "info", f"dev:{args.device}"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    text = result.stdout.decode("utf-8", "replace")
    found = parse_info(text, args.device)
    found.code, found.requested = result.returncode, minimum
    found.minimum = found.minimum or minimum     # the minimum MakeMKV says it used
    # Keep every scan whole, so the choice of title can be checked afterwards. The minimum length goes
    # in the header because title numbers depend on it.
    try:
        folder = os.path.join(args.work_dir, "scans")
        os.makedirs(folder, exist_ok=True)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", found.name)
        found.log = os.path.join(folder, f"{time.strftime('%Y-%m-%d %H%M%S')} {name}.txt")
        with open(found.log, "w", encoding="utf-8") as f:
            f.write(f"# makemkvcon -r --minlength={minimum} info dev:{args.device}  (exit code {result.returncode})\n")
            f.write(text)
    except OSError:
        found.log = ""
    return found


def show_messages(found):
    """Print what MakeMKV said, for when a scan didn't give a usable title."""
    say(f"MakeMKV's messages (disc label {found.label or 'unknown'}, exit code {found.code}):")
    for message in found.messages:
        say("  " + message)
    if found.skipped:
        say(f"  ...and {len(found.skipped)} titles skipped as shorter than {found.minimum} s "
            f"(longest {max(found.skipped)} s)")
    if found.log:
        say(f"Full output: {found.log}")


def folder_name(disc, title):
    kind = {"3840": "4K", "1920": "1080p"}.get(title["size"].split("x")[0], "")
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", disc)
    return re.sub(r"\s+", " ", f"{clean} {kind}").strip(" .") or "Unknown disc"


def rip(args, minimum, number, title, folder):
    """Rip one title into folder. Returns (path or None, what went wrong or '')."""
    os.makedirs(folder)
    log_path = folder + ".log"
    cmd = makemkv_command(args) + ["-r", "--progress=-same", f"--minlength={minimum}", "mkv", f"dev:{args.device}",
                                   str(number), folder]
    started, shown, errors, last = time.monotonic(), 0, 0, ""
    with open(log_path, "w", encoding="utf-8") as log:
        process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   encoding="utf-8", errors="replace")
        for line in process.stdout:
            if line.startswith("PRGV:"):
                minutes = int((time.monotonic() - started) / 60)
                if minutes >= shown + 5:
                    shown = minutes
                    done = sum(os.path.getsize(os.path.join(folder, f)) for f in os.listdir(folder))
                    say(f"  {done / 1e9:.1f} of about {title['bytes'] / 1e9:.1f} GB after {minutes} min")
                continue
            log.write(line)
            if line.startswith("MSG:"):
                last = (fields(line) + [""] * 4)[3]
                errors += bool(re.search(r"\berror\b|corrupt|\bfailed\b", last, re.I))
        code = process.wait()
    files = [os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".mkv")]
    if code or len(files) != 1:
        return None, f"MakeMKV stopped: {last or f'exit code {code}'}"
    # MakeMKV can exit normally after giving up partway.
    if os.path.getsize(files[0]) < title["bytes"] * 0.9:
        return None, f"the file is only {os.path.getsize(files[0]) / 1e9:.1f} of {title['bytes'] / 1e9:.1f} GB"
    return files[0], f"{errors} error message(s), see {log_path}" if errors else ""


def words(name):
    """The words of a movie name, without case, accents, punctuation, year or 4K, for comparing names."""
    name = unicodedata.normalize("NFKD", name.replace("_", " ").replace("&", " and "))
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = re.sub(r"\s*\(\d{4}\)\s*$", "", name)
    name = re.sub(r"\b(4k|uhd|ultra hd|blu-?ray|dis[ck] ?\d+)\b", " ", name, flags=re.I)
    return re.findall(r"\w+", re.sub(r"['\u2019\u00b7]", "", name).lower())


def tmdb(path, **query):
    """Ask TMDB for something. Raises OSError, ValueError or KeyError."""
    with open(TMDB_KEY_FILE, encoding="utf-8") as f:
        key = f.read().strip()
    headers = {"Accept": "application/json"}
    if key.startswith("eyJ"):       # a read access token rather than an API key
        headers["Authorization"] = "Bearer " + key
    else:
        query["api_key"] = key
    url = f"https://api.themoviedb.org/3/{path}?{urllib.parse.urlencode(query)}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as reply:
        return json.load(reply)


def best_known(movies):
    """The only movie, or the one far better known than the rest, else None."""
    ranked = sorted(movies, key=lambda m: m["votes"], reverse=True)
    if len(ranked) > 1 and ranked[0]["votes"] < 10 * max(ranked[1]["votes"], 5):
        return None
    return ranked[0] if ranked else None


def pick_movie(wanted, length, movies):
    """Choose the movie that fits the disc's title words and length in seconds, or None."""
    def off(movie):
        return length - movie["runtime"] * 60
    same = [m for m in movies if "".join(wanted) in ["".join(words(t)) for t in m["titles"]]]
    fits = [m for m in same if abs(off(m)) <= 180]
    if fits:
        return best_known(fits)
    # A longer cut: only if no other well-known movie has the same title.
    known = [m for m in same if m["votes"] >= 50]
    if len(known) == 1 and 0 < off(known[0]) <= known[0]["runtime"] * 60 * 0.35:
        return known[0]
    # Discs may add or drop words, like "Marvel's The Avengers". The length has to fit closely.
    if not same:
        return best_known([m for m in movies if m["votes"] >= 50 and abs(off(m)) <= 120 and any(
            set(wanted) <= set(words(t)) or set(words(t)) <= set(wanted) for t in m["titles"] if words(t))])
    return None


def find_movie(names, length):
    """Look a disc up on TMDB. Returns ("Title (Year)" or None, why not)."""
    tried = []
    try:
        for name in names:
            wanted = words(name)
            if not wanted or wanted in tried:
                continue
            tried.append(wanted)
            movies = []
            for hit in tmdb("search/movie", query=" ".join(wanted), include_adult="false")["results"]:
                if re.match(r"\d{4}", hit.get("release_date") or ""):
                    movies.append({"titles": [hit["title"], hit["original_title"]], "votes": hit["vote_count"],
                                   "year": hit["release_date"][:4],
                                   "runtime": tmdb(f"movie/{hit['id']}").get("runtime") or 0})
            movie = pick_movie(wanted, length, [m for m in movies if m["runtime"]])
            if movie:
                title = re.sub(r"\s*:\s+", " - ", movie["titles"][0])
                title = re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title)).strip(" .")
                if title:
                    return f"{title} ({movie['year']})", ""
    except urllib.error.HTTPError as e:
        return None, f"TMDB answered with error {e.code}"
    except (OSError, ValueError, KeyError) as e:
        # Only the kind of error: the details could include the key.
        return None, f"the TMDB lookup failed ({type(e).__name__})"
    return None, "TMDB has no clear match for its title and length"


def server_hash(path):
    """Hash a file as the server has it: O_DIRECT skips this machine's cache."""
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_DIRECT)
    try:
        with mmap.mmap(-1, CHUNK) as buffer, memoryview(buffer) as view:
            while True:
                count = os.readv(fd, [view])
                if not count:
                    return digest.hexdigest()
                with view[:count] as part:
                    digest.update(part)
    finally:
        os.close(fd)


def partial_path(destination):
    return os.path.join(os.path.dirname(destination), f".{os.path.basename(destination)}.part")


def taken(destination):
    """The file that is in the way of a copy, or ''."""
    return next((p for p in (destination, partial_path(destination)) if os.path.lexists(p)), "")


def same_movie(name, movie):
    """Whether two "Title (Year)" names are the same movie, however they're punctuated."""
    name = re.sub(r"\s*\{[^}]*\}", "", name).strip()     # without Plex tags like {edition-IMAX}
    return name[-6:] == movie[-6:] and "".join(words(name)) == "".join(words(movie))


def to_replace(folder, movie, length):
    """The listed old file this movie may replace. Returns ((path, size) or None, why not or '')."""
    try:
        with open(REPLACE_FILE, encoding="utf-8") as f:
            rows = [line.rstrip("\n").split("\t") for line in f if line.strip() and not line.startswith("#")]
        listed = [(int(size), float(minutes), name, title) for size, minutes, name, title in rows]
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError) as e:
        return None, f"{REPLACE_FILE} can't be read ({type(e).__name__})"
    found = []
    for size, minutes, name, title in listed:
        path = os.path.join(folder, name)
        if not (same_movie(os.path.splitext(name)[0], movie) or same_movie(title, movie)):
            continue
        if os.path.basename(name) == name and unchanged(path, size):
            found.append((path, size, minutes))
    if len(found) > 1:
        return None, "more than one listed file could be the old copy"
    if found and abs(found[0][2] * 60 - length) > 180:
        return None, (f"the old copy is a different cut ({found[0][2]:.0f} min, this one is {length / 60:.0f}): "
                      f"{found[0][0]}")
    return (found[0][:2], "") if found else (None, "")


def unchanged(path, size):
    return os.path.isfile(path) and not os.path.islink(path) and os.path.getsize(path) == size


def in_subfolder(folder, movie):
    """The video of this "Title (Year)" in a subfolder of folder, or ''."""
    for sub in sorted(os.listdir(folder)):
        path = os.path.join(folder, sub)
        if sub.startswith(".") or not os.path.isdir(path):
            continue
        try:
            files = sorted(os.listdir(path))
        except OSError:
            continue
        for stem, ext in map(os.path.splitext, files):
            if ext.lower() in VIDEO_TYPES and not stem.startswith(".") and (
                    same_movie(sub, movie) or same_movie(stem, movie)):
                return os.path.join(path, stem + ext)
    return ""


def deliver(source, destination, old=None):
    """Copy a finished rip under a hidden name, read it back, then give it its real name.

    old is the (path, size) of a file to delete once that's done, or None."""
    in_the_way = taken(destination)
    if in_the_way and not (old and in_the_way == old[0]):
        raise OSError(f"{in_the_way} already exists")
    partial, digest = partial_path(destination), hashlib.sha256()
    with open(source, "rb") as src, open(partial, "xb") as dst:
        for block in iter(lambda: src.read(CHUNK), b""):
            digest.update(block)
            dst.write(block)
        dst.flush()
        os.fsync(dst.fileno())
    if server_hash(partial) != digest.hexdigest():
        raise OSError(f"the copy doesn't match the original; the bad copy is {partial}")
    if old and not unchanged(*old):
        raise OSError(f"{old[0]} has changed, so it wasn't replaced; the new copy is {partial}")
    if old and old[0] == destination:
        os.replace(partial, destination)
        return
    os.link(partial, destination)       # unlike rename, this fails if the name is taken
    os.unlink(partial)
    if old:
        os.unlink(old[0])


def copier(jobs, failures):
    while True:
        job = jobs.get()
        try:
            if job is None:
                return
            source, destination, old = job
            say(f"Copying {os.path.basename(destination)} to the Plex folder in the background")
            deliver(source, destination, old)
            replaced = f". Deleted the old copy, {os.path.basename(old[0])} ({old[1] / 1e9:.1f} GB)" if old else ""
            notify(f"Copied and checked: {os.path.basename(destination)}{replaced}", quiet=True)
        except Exception as e:  # keep delivering later rips whatever happens to this one
            failures.append(source)
            notify(f"Copy failed, but the rip is safe in {os.path.dirname(source)}. {e}")
        finally:
            jobs.task_done()


def unused(path, *others):
    """Add a number to a folder name that is already taken in any of the places used."""
    name, n = path, 2
    while any(os.path.exists(os.path.join(place, name)) for place in others):
        name, n = f"{path} ({n})", n + 1
    return name


def process_disc(args, jobs):
    """Rip the disc in the drive. Returns True if a rip was completed."""
    found = scan(args)
    minimum, disc, titles = found.requested, found.name, found.titles
    number, reason = (args.title, "you chose it") if args.title is not None else choose(titles)
    if number not in titles:
        for n in sorted(titles):
            say("  " + describe(n, titles[n]))
        if not titles:
            show_messages(found)
            notify(f"{disc}: not ripped. {found.why_empty()}")
            return False
        why = reason if number is None else f"there is no title {number}"
        notify(f"{disc}: not ripped, {why}. Run --list, then --once --title N.")
        return False
    title = titles[number]
    say(f"{disc}: {describe(number, title)} ({reason})")
    movie, why = (args.name, "") if args.name else find_movie([disc, found.label], title["length"])
    say(f"This is {movie}" if movie else f"Using the disc's own title: {why}")
    destination, old, not_copied = None, None, ""
    if not title["size"].startswith("3840x"):
        say("Not 4K, so it won't be copied to the Plex folder")
    elif movie:
        destination = os.path.join(args.destination, movie + ".mkv")
        old, problem = to_replace(args.destination, movie, title["length"])
        existing = taken(destination)
        if old and existing == old[0]:
            existing = next((p for p in [partial_path(destination)] if os.path.lexists(p)), "")
        existing = existing or in_subfolder(args.destination, movie)
        if problem or existing:
            why, destination, old = problem or f"{existing} already exists", None, None
    if title["size"].startswith("3840x"):
        if destination:
            say(f"Will be copied to {destination}" + (f", replacing {os.path.basename(old[0])}" if old else ""))
        else:
            not_copied = f" Not copied to Plex: {why}."
            say(f"Ripping it anyway.{not_copied}")
    if shutil.disk_usage(args.work_dir).free < title["bytes"] + SPARE_BYTES:
        notify(f"{disc}: not ripped, {args.work_dir} is too full.")
        return False
    name = unused(folder_name(movie or disc, title), args.work_dir)
    started = time.monotonic()
    path, problem = rip(args, minimum, number, title, os.path.join(args.work_dir, name))
    if not path:
        notify(f"{name}: RIP FAILED. {problem}")
        return False
    if movie:
        named = os.path.join(os.path.dirname(path), movie + ".mkv")
        os.rename(path, named)
        path = named
    took = int((time.monotonic() - started) / 60)
    if destination:
        jobs.put((path, destination, old))
    warning = f" But check it: {problem}." if problem else ""
    if args.title is None and len(language_versions(titles, number)) > 1:
        warning += " The disc has several language versions, so check that the on-screen text is in English."
    notify(f"{name} is ripped ({os.path.getsize(path) / 1e9:.0f} GB, {took} min).{warning}{not_copied} Ready for the next disc.")
    return True


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("destination", nargs="?", help="Plex folder that 4K movies are copied into")
    parser.add_argument("--work-dir", default="~/Videos/ripping", help="folder to rip to; rips stay there (default: %(default)s)")
    parser.add_argument("--device", default="/dev/sr0", help="disc drive (default: %(default)s)")
    parser.add_argument("--title", type=int, metavar="N", help="rip this title number; only with --once")
    parser.add_argument("--name", metavar="TITLE", help='name the movie yourself, as "Title (Year)"; only with --once')
    parser.add_argument("--once", action="store_true", help="stop after one disc")
    parser.add_argument("--no-eject", action="store_true", help="leave the disc in; only with --once")
    parser.add_argument("--list", action="store_true", help="show the disc's titles, then exit")
    parser.add_argument("--test-notify", action="store_true", help="send a test message, then exit")
    parser.add_argument("--makemkvcon", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not (args.list or args.test_notify):
        if not args.destination or not os.path.isdir(args.destination):
            parser.error("give an existing destination folder; is the NAS mounted?")
        if (args.title is not None or args.name or args.no_eject) and not args.once:
            parser.error("--title, --name and --no-eject only work with --once")
        if args.name and not re.fullmatch(r"[^./][^/]* \(\d{4}\)", args.name):
            parser.error('--name must look like "Title (Year)"')
        args.destination = os.path.abspath(args.destination)
    args.work_dir = os.path.abspath(os.path.expanduser(args.work_dir))
    return args


def main():
    args = parse_args()
    if args.test_notify:
        sys.exit(0 if notify("Test message: Pushover is working.") else 1)
    if subprocess.run(["pgrep", "-r", "D,R,S,T,t,I", "-x", "makemkv|makemkvcon"], stdout=subprocess.DEVNULL).returncode == 0:
        sys.exit("MakeMKV is already running. Let it finish and close it first.")
    os.makedirs(args.work_dir, exist_ok=True)
    if args.list:
        found = scan(args)
        disc, titles = found.name, found.titles
        print(disc)
        for n in sorted(titles):
            print("  " + describe(n, titles[n]))
        if not titles:
            show_messages(found)
            print(found.why_empty())
            return
        number, reason = choose(titles)
        print(f"Would rip title {number}: {reason}" if number is not None else f"Would not guess: {reason}")
        if number is not None:
            movie, why = find_movie([disc, found.label], titles[number]["length"])
            print(f"Would name it {movie}" if movie else f"Would use the disc's own title: {why}")
        return

    jobs, failures, ok = queue.Queue(), [], True
    worker = threading.Thread(target=copier, args=(jobs, failures), daemon=True)
    worker.start()
    try:
        while True:
            if not disc_ready(args.device):
                say("Waiting for a disc...")
                while not disc_ready(args.device):
                    time.sleep(3)
            try:
                ok = process_disc(args, jobs)
            except Exception as e:  # one bad disc shouldn't end the whole session
                ok = False
                notify(f"Something went wrong with this disc: {type(e).__name__}: {e}")
            if not args.no_eject:
                eject(args.device)
            if args.once:
                break
            while disc_ready(args.device):      # eject failed: wait for it to be taken out
                time.sleep(3)
    except KeyboardInterrupt:
        print()
        say("Stopping. An unfinished rip stays in " + args.work_dir)
    if jobs.unfinished_tasks:
        say("Waiting for copies to finish (Ctrl-C to stop them; the rips are kept)")
    try:
        jobs.put(None)
        worker.join()
    except KeyboardInterrupt:
        sys.exit("\nStopped. An unfinished copy is hidden in the Plex folder as .part; the rips are in " + args.work_dir)
    sys.exit(0 if ok and not failures else 1)


if __name__ == "__main__":
    main()
