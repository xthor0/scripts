#!/usr/bin/env python3
"""Benchmark HandBrake on real chapters of a 4K HDR / Dolby Vision movie.

Encodes the chosen chapters one at a time with the settings used for the real
encodes (10-bit H.265, Dolby Vision kept, original audio copied), then adds the
speed and size of each to a CSV file, so several machines can be compared.

  handbrake-benchmark.py movie.mkv                      # x265, chapter 3
  handbrake-benchmark.py movie.mkv --chapters 3,14
  handbrake-benchmark.py movie.mkv --encoder x265,qsv   # qsv = Intel, vt = Apple
  handbrake-benchmark.py movie.mkv --dry-run            # show the plan, encode nothing
  handbrake-benchmark.py movie.mkv --output-dir /mnt/nas/benchmarks   # share results
  handbrake-benchmark.py --show                         # print the results so far

Only compare machines that ran the same movie, chapters, encoder and settings.
The movie may be a partial copy, as long as the chapters you pick are in it.

Needs Python 3.8+ and HandBrake, nothing else. Use HandBrake's official build
(https://handbrake.fr, or Flathub on Linux): the Homebrew and Debian packages
are built without libdovi and silently drop Dolby Vision.
"""
import argparse
import csv
import datetime
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time

FLATPAK_ID = "fr.handbrake.ghb"

# name: (HandBrake encoder, default quality, default preset, can keep Dolby Vision)
# The quality scales differ: lower is better for x265 and qsv, higher is better for vt.
ENCODERS = {
    "x265": ("x265_10bit", 18, "slow", True),
    "vt": ("vt_h265_10bit", 60, None, True),
    "qsv": ("qsv_h265_10bit", 28, None, False),
}

FIELDS = ["date", "host", "cpu", "threads", "handbrake", "source", "chapter", "encoder",
          "quality", "preset", "seconds", "fps", "frames", "size_mb", "dolby_vision"]


def read_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def output_of(cmd):
    try:
        result = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=30)
        return result.stdout.decode("utf-8", "replace").strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def cpu_name():
    if platform.system() == "Darwin":
        return output_of(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.machine()
    match = re.search(r"^model name\s*:\s*(.+)$", read_file("/proc/cpuinfo"), re.M)
    return match.group(1).strip() if match else platform.machine()


def find_handbrake(override):
    """Return the command to run HandBrakeCLI, preferring builds that keep Dolby Vision."""
    if override:
        return shlex.split(override)
    local = os.path.expanduser("~/.local/bin/HandBrakeCLI")
    if os.access(local, os.X_OK):
        return [local]
    if shutil.which("flatpak") and output_of(["flatpak", "info", "--show-ref", FLATPAK_ID]):
        return ["flatpak", "run", "--command=HandBrakeCLI", FLATPAK_ID]
    found = shutil.which("HandBrakeCLI")
    if found:
        return [found]
    sys.exit("HandBrakeCLI not found. Install the official build, or on Linux:\n"
             f"  flatpak install flathub {FLATPAK_ID}")


def machine_notes():
    """Things that could slow the encode down or stop it partway."""
    notes = []
    cores = os.cpu_count() or 1
    load = os.getloadavg()[0]
    if load > cores * 0.25:
        notes.append(f"WARNING: load average is {load:.1f}; something else may be running")
    rapl = "/sys/class/powercap/intel-rapl:0"
    limits = [read_file(f"{rapl}/constraint_{n}_power_limit_uw") for n in (0, 1)]
    if all(limit.isdigit() for limit in limits):
        notes.append("CPU power limits: {} W sustained, {} W burst".format(*(int(l) // 1000000 for l in limits)))
    supplies = "/sys/class/power_supply"
    if os.path.isdir(supplies):
        for name in os.listdir(supplies):
            if (read_file(f"{supplies}/{name}/type") == "Battery"
                    and read_file(f"{supplies}/{name}/scope") != "Device"
                    and read_file(f"{supplies}/{name}/status") == "Discharging"):
                notes.append("WARNING: running on battery")
    return notes


def keep_awake():
    """Command prefix that stops the machine sleeping during an encode, if one works here."""
    if shutil.which("caffeinate"):
        return ["caffeinate", "-i"]
    inhibit = ["systemd-inhibit", "--what=sleep:idle", "--who=handbrake-benchmark", "--why=Benchmark running"]
    if shutil.which("systemd-inhibit"):
        try:
            if subprocess.run(inhibit + ["true"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=15).returncode == 0:
                return inhibit
        except (OSError, subprocess.TimeoutExpired):
            pass
    return []


def encode_command(handbrake, source, output, name, quality, preset, dolby_vision):
    cmd = handbrake + ["-i", source, "-o", output, "-f", "av_mkv", "-e", ENCODERS[name][0], "-q", f"{quality:g}"]
    if preset:
        cmd += ["--encoder-preset", preset]
    cmd += ["-a", "1,2", "-E", "copy", "-s", "none"]
    if dolby_vision:
        cmd += ["--hdr-dynamic-metadata", "dolbyvision"]
    return cmd


def parse_log(text):
    """Pull the results out of HandBrake's log."""
    def last(pattern):
        found = re.findall(pattern, text)
        return found[-1] if found else None

    frames = last(r"vfr: (\d+) frames output")
    fps = last(r"average encoding speed for job is ([\d.]+) fps")
    synced = re.findall(r"sync: got (\d+) frames, (\d+) expected", text)
    return {
        # A partial copy that ends mid-chapter still "succeeds", just with too few frames.
        "complete": bool(synced) and int(synced[-1][0]) >= int(synced[-1][1]) * 0.97,
        "handbrake": last(r"(?m)^HandBrake (\S+) \("),
        "frames": int(frames) if frames else 0,
        "fps": float(fps) if fps else 0.0,
        # The job plan (leading +) lists a profile 8 record only if Dolby Vision will be written.
        # The scan line describes the source, so it proves nothing.
        "dolby_vision": bool(last(r"\+ dolby vision configuration record: .*?profile: ([58]),")),
        "source_dolby_vision": bool(last(r"scan: dolby vision configuration record: .*?profile: (\d+)")),
    }


def run_encode(cmd, output, log_path):
    """Run one encode. HandBrake's log goes to log_path; its progress stays on screen."""
    started = time.monotonic()
    with open(log_path, "wb") as log:
        code = subprocess.run(cmd, stdin=subprocess.DEVNULL, stderr=log).returncode
    seconds = time.monotonic() - started
    print()
    result = parse_log(read_file(log_path))
    result["seconds"] = seconds
    result["size"] = os.path.getsize(output) if os.path.exists(output) else 0
    result["ok"] = code == 0 and result["size"] > 0 and result["frames"] > 0
    return result


def load_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_row(path, row):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def clock(seconds):
    minutes, seconds = divmod(int(round(float(seconds))), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def show(rows):
    """Print results grouped by identical test, fastest first."""
    groups = {}
    for row in rows:
        key = tuple(row[k] for k in ("source", "chapter", "encoder", "quality", "preset"))
        groups.setdefault(key, []).append(row)
    for (source, chapter, encoder, quality, preset), group in sorted(groups.items()):
        print(f"\nChapter {chapter}, {encoder} q{quality}{' ' + preset if preset else ''}  ({source})")
        group.sort(key=lambda r: float(r["seconds"]))
        best = max(float(group[0]["seconds"]), 1)
        for r in group:
            print(f"  {r['host'][:18]:<18} {r['cpu'][:38]:<38} {clock(r['seconds']):>8} {float(r['fps']):6.1f} fps"
                  f" {float(r['seconds']) / best:5.2f}x time {float(r['size_mb']):7.0f} MB  DV {r['dolby_vision']}")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", nargs="?", help="the movie, as an .mkv file")
    parser.add_argument("--chapters", default="3", metavar="N[,N]", help="chapters to encode (default: 3)")
    parser.add_argument("--encoder", default="x265", metavar="NAME[,NAME]",
                        help=f"any of {', '.join(ENCODERS)} (default: x265)")
    parser.add_argument("--quality", type=float, help="override the encoder's default quality")
    parser.add_argument("--preset", help="override the encoder's default speed preset")
    parser.add_argument("--output-dir", default="results", metavar="DIR",
                        help="where results and logs go; can be a shared folder (default: results)")
    parser.add_argument("--work-dir", default="~/.cache/handbrake-benchmark", metavar="DIR",
                        help="local disk space for the encodes while they run (default: %(default)s)")
    parser.add_argument("--keep", action="store_true", help="move the encodes to the output folder instead of deleting them")
    parser.add_argument("--no-dolby-vision", action="store_true", help="for sources without Dolby Vision")
    parser.add_argument("--handbrake", metavar="CMD", help="HandBrakeCLI command to use")
    parser.add_argument("--dry-run", action="store_true", help="show what would run, then exit")
    parser.add_argument("--show", action="store_true", help="print saved results, then exit")
    args = parser.parse_args()
    if args.show:
        return args
    if not args.source:
        parser.error("give the movie to encode, or --show")
    if not os.path.isfile(args.source):
        parser.error(f"no such file: {args.source}")
    args.encoders = args.encoder.split(",")
    unknown = [e for e in args.encoders if e not in ENCODERS]
    if unknown:
        parser.error(f"unknown encoder: {', '.join(unknown)}")
    if len(args.encoders) > 1 and (args.quality is not None or args.preset):
        parser.error("--quality and --preset mean different things per encoder; use them with one encoder")
    try:
        args.chapter_list = [int(c) for c in args.chapters.split(",")]
    except ValueError:
        parser.error("--chapters takes numbers, such as 3 or 3,14")
    if min(args.chapter_list) < 1:
        parser.error("chapters start at 1")
    return args


def main():
    args = parse_args()
    sys.stdout.reconfigure(line_buffering=True)  # keep messages in order when output goes to a file
    out = os.path.abspath(os.path.expanduser(args.output_dir))
    # Not /tmp: Flatpak apps can't see the real one, and on many systems it is kept in memory.
    work_root = os.path.abspath(os.path.expanduser(args.work_dir))
    csv_path = os.path.join(out, "handbrake-benchmark.csv")
    if args.show:
        rows = load_rows(csv_path)
        if not rows:
            sys.exit(f"no results in {csv_path}")
        show(rows)
        return

    source = os.path.abspath(args.source)
    handbrake = find_handbrake(args.handbrake)
    host = socket.gethostname().split(".")[0]
    cpu = cpu_name()

    print(f"{host}: {cpu}, {os.cpu_count()} threads")
    print(f"HandBrake: {shlex.join(handbrake)}")
    for note in machine_notes():
        print(note)

    # Same low priority everywhere, so other work on the machine comes first.
    prefix = ["nice", "-n", "19"]
    if not args.dry_run:
        awake = keep_awake()
        if not awake:
            print("WARNING: can't block sleep from here; make sure automatic suspend is off")
        prefix = awake + prefix

    jobs = []
    for name in args.encoders:
        _, quality, preset, can_dv = ENCODERS[name]
        quality = quality if args.quality is None else args.quality
        preset = args.preset or preset
        if not can_dv and not args.no_dolby_vision:
            print(f"Note: HandBrake's {name} encoder doesn't keep Dolby Vision; it will be HDR10 only")
        jobs += [(name, quality, preset, can_dv and not args.no_dolby_vision, c) for c in args.chapter_list]

    if args.dry_run:
        for name, quality, preset, dv, chapter in jobs:
            output = os.path.join(work_root, f"{name}-c{chapter}.mkv")
            cmd = encode_command(handbrake, source, output, name, quality, preset, dv) + ["-c", str(chapter)]
            print("\n" + shlex.join(prefix + cmd))
        return

    os.makedirs(out, exist_ok=True)
    os.makedirs(work_root, exist_ok=True)
    work = tempfile.mkdtemp(prefix="encode-", dir=work_root)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    failed = 0
    try:
        # Two seconds first, so a build that drops Dolby Vision fails now and not in an hour.
        for name, quality, preset, dv, _ in {job[0]: job for job in jobs}.values():
            print(f"\nChecking {name} with a two-second encode...")
            output = os.path.join(work, f"check-{name}.mkv")
            log_path = os.path.join(out, f"{stamp}-{host}-check-{name}.log")
            cmd = encode_command(handbrake, source, output, name, quality, preset, dv)
            check = run_encode(prefix + cmd + ["--start-at", "seconds:60", "--stop-at", "seconds:2"], output, log_path)
            if not check["ok"]:
                sys.exit(f"The {name} check failed. See {log_path}")
            if dv and not check["source_dolby_vision"]:
                sys.exit("The source has no Dolby Vision. Use --no-dolby-vision to benchmark it anyway.")
            if dv and not check["dolby_vision"]:
                sys.exit("This HandBrake drops Dolby Vision, so it was probably built without libdovi.\n"
                         "Use the official build (Homebrew and Debian packages don't work).")
            os.remove(log_path)
            os.remove(output)

        for number, (name, quality, preset, dv, chapter) in enumerate(jobs, 1):
            print(f"\n[{number}/{len(jobs)}] {name} q{quality:g} {preset or ''} chapter {chapter}")
            output = os.path.join(work, f"{name}-c{chapter}.mkv")
            log_path = os.path.join(out, f"{stamp}-{host}-{name}-c{chapter}.log")
            cmd = encode_command(handbrake, source, output, name, quality, preset, dv) + ["-c", str(chapter)]
            result = run_encode(prefix + cmd, output, log_path)
            if not result["ok"]:
                failed += 1
                print(f"FAILED, nothing recorded. See {log_path}")
                continue
            if not result["complete"]:
                failed += 1
                print(f"INCOMPLETE, nothing recorded: the movie seems to end before chapter {chapter} does. "
                      f"See {log_path}")
                continue
            save_row(csv_path, {
                "date": datetime.datetime.now().isoformat(timespec="seconds"), "host": host, "cpu": cpu,
                "threads": os.cpu_count(), "handbrake": result["handbrake"], "source": os.path.basename(source),
                "chapter": chapter, "encoder": name, "quality": f"{quality:g}", "preset": preset or "",
                "seconds": round(result["seconds"]), "fps": round(result["fps"], 3), "frames": result["frames"],
                "size_mb": round(result["size"] / 1e6, 1), "dolby_vision": "yes" if result["dolby_vision"] else "no"})
            print(f"{clock(result['seconds'])}, {result['fps']:.2f} fps, {result['size'] / 1e6:.0f} MB")
            if args.keep:
                kept = os.path.join(out, f"{stamp}-{host}-{name}-c{chapter}.mkv")
                shutil.move(output, kept)
                print(f"kept {kept}")
            else:
                os.remove(output)
    except KeyboardInterrupt:
        sys.exit("\nStopped. Finished encodes are already saved.")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    rows = load_rows(csv_path)
    if rows:
        show(rows)
        print(f"\nResults: {csv_path}")
    if failed:
        sys.exit(f"{failed} of {len(jobs)} encodes failed")


if __name__ == "__main__":
    main()
