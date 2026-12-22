#!/usr/bin/env python3
"""Rip a stack of Blu-ray / UHD discs with MakeMKV, one after another.

Put in a disc. The main movie is ripped to local disk, the disc is ejected, and
a Pushover message says it's time to swap. Finished rips are copied to the
destination in the background and checked, while the next disc is being ripped.

  rip-discs.py /path/to/nas/rips              # keep going until Ctrl-C
  rip-discs.py /path/to/nas/rips --once       # one disc, then stop
  rip-discs.py --list                         # show the disc's titles, rip nothing
  rip-discs.py /path/to/nas/rips --once --title 3    # choose the title yourself
  rip-discs.py --test-notify                  # check that Pushover works

When it can't tell which title is the movie it doesn't guess: it tells you and
ejects the disc. Close the MakeMKV app first; both can't use the drive at once.

Pushover keys go in ~/.pushover-api-keys (chmod 600), never in this file:
  apitoken=...
  usertoken=...

Linux only. Needs Python 3.8+, MakeMKV and eject.
"""
import argparse
import csv
import fcntl
import hashlib
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

KEY_FILE = os.path.expanduser("~/.pushover-api-keys")
CDROM_DRIVE_STATUS, DISC_READY = 0x5326, 4
MIN_SECONDS = 45 * 60       # shorter titles are extras
SAME_LENGTH = 0.02          # titles this close in length could each be the movie
MAX_LONG_TITLES = 10        # more unmarked titles than this that are movie-length: likely fake playlists
SPARE_BYTES = 10 * 10**9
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


def eject(device):
    if subprocess.run(["eject", device], stderr=subprocess.DEVNULL).returncode:
        say("Couldn't eject the disc; take it out by hand")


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
        last = self.messages[-1] if self.messages else f"no output, exit code {self.code}"
        return f"MakeMKV found no titles: {last}"


def parse_info(text, device=""):
    """Turn makemkvcon's robot output into a Scan."""
    names, titles, label, messages, skipped, floor = {}, {}, "", [], [], 0
    wanted = {8: "chapters", 9: "length", 11: "bytes", 16: "source", 27: "file"}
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
                                                    "file": "", "size": "", "text": ""})
            title["text"] += value + "\n"     # every field, to look for the main-feature marker in
            key = wanted.get(int(code))
            if key:
                title[key] = seconds(value) if key == "length" else int(value) if key in ("chapters", "bytes") else value
        elif line.startswith("SINFO:"):
            number, _, code, _, value = fields(line)[:5]
            if int(code) == 19 and int(number) in titles and not titles[int(number)]["size"]:
                titles[int(number)]["size"] = value
    name = names.get(2) or names.get(30) or names.get(32) or label or "Unknown disc"
    return Scan(name, titles, label, messages, skipped, minimum=floor)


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
    result = subprocess.run([args.makemkvcon, "-r", f"--minlength={minimum}", "info", f"dev:{args.device}"],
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
    cmd = [args.makemkvcon, "-r", "--progress=-same", f"--minlength={minimum}", "mkv", f"dev:{args.device}",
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


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def deliver(source, destination):
    """Copy a finished rip to the destination, read it back, then remove the local copy."""
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    if os.path.exists(destination):
        raise OSError(f"{destination} already exists")
    partial, digest = destination + ".part", hashlib.sha256()
    with open(source, "rb") as src, open(partial, "wb") as dst:
        for block in iter(lambda: src.read(CHUNK), b""):
            digest.update(block)
            dst.write(block)
    if file_hash(partial) != digest.hexdigest():
        raise OSError("the copy doesn't match the original")
    os.rename(partial, destination)
    os.remove(source)
    os.rmdir(os.path.dirname(source))


def copier(jobs, failures):
    while True:
        job = jobs.get()
        try:
            if job is None:
                return
            source, destination = job
            say(f"Copying {os.path.basename(destination)} to the destination in the background")
            deliver(source, destination)
            notify(f"Copied and checked: {os.path.basename(os.path.dirname(destination))}", quiet=True)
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
    if shutil.disk_usage(args.work_dir).free < title["bytes"] + SPARE_BYTES and jobs.unfinished_tasks:
        say("Waiting for earlier copies to finish, to free up disk space")
        jobs.join()
    if shutil.disk_usage(args.work_dir).free < title["bytes"] + SPARE_BYTES:
        notify(f"{disc}: not ripped, {args.work_dir} is too full.")
        return False
    name = unused(folder_name(disc, title), args.work_dir, args.destination)
    started = time.monotonic()
    path, problem = rip(args, minimum, number, title, os.path.join(args.work_dir, name))
    if not path:
        notify(f"{name}: RIP FAILED. {problem}")
        return False
    took = int((time.monotonic() - started) / 60)
    jobs.put((path, os.path.join(args.destination, name, os.path.basename(path))))
    warning = f" But check it: {problem}." if problem else ""
    notify(f"{name} is ripped ({os.path.getsize(path) / 1e9:.0f} GB, {took} min).{warning} Ready for the next disc.")
    return True


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("destination", nargs="?", help="folder for finished rips, such as a mounted NAS share")
    parser.add_argument("--work-dir", default="~/Videos/ripping", help="local disk space to rip to (default: %(default)s)")
    parser.add_argument("--device", default="/dev/sr0", help="disc drive (default: %(default)s)")
    parser.add_argument("--title", type=int, metavar="N", help="rip this title number; only with --once")
    parser.add_argument("--once", action="store_true", help="stop after one disc")
    parser.add_argument("--no-eject", action="store_true", help="leave the disc in; only with --once")
    parser.add_argument("--list", action="store_true", help="show the disc's titles, then exit")
    parser.add_argument("--test-notify", action="store_true", help="send a test message, then exit")
    parser.add_argument("--makemkvcon", default="makemkvcon", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not (args.list or args.test_notify):
        if not args.destination or not os.path.isdir(args.destination):
            parser.error("give an existing destination folder; is the NAS mounted?")
        if (args.title is not None or args.no_eject) and not args.once:
            parser.error("--title and --no-eject only work with --once")
        args.destination = os.path.abspath(args.destination)
    args.work_dir = os.path.abspath(os.path.expanduser(args.work_dir))
    return args


def main():
    args = parse_args()
    if args.test_notify:
        sys.exit(0 if notify("Test message: Pushover is working.") else 1)
    if subprocess.run(["pgrep", "-x", "makemkv|makemkvcon"], stdout=subprocess.DEVNULL).returncode == 0:
        sys.exit("MakeMKV is already running. Let it finish and close it first.")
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
        return

    os.makedirs(args.work_dir, exist_ok=True)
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
        say("Waiting for copies to finish (Ctrl-C to leave them on local disk)")
    try:
        jobs.put(None)
        worker.join()
    except KeyboardInterrupt:
        sys.exit("\nStopped. Rips that weren't copied are in " + args.work_dir)
    sys.exit(0 if ok and not failures else 1)


if __name__ == "__main__":
    main()
