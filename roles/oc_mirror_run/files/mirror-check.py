#!/usr/bin/env python3
"""Image-level checks around oc-mirror runs. Stdlib only; shells out to skopeo.

Subcommands:

  images   <mapping.txt>   Preflight: inspect every source image of an
                           oc-mirror --dry-run mapping before any layer is
                           pulled. Catches deleted tags, missing related
                           images, auth gaps and lists without the wanted
                           platform in minutes instead of hours in.
  errors   <file>...       Classify failed images from oc-mirror's
                           working-dir/logs/mirroring_errors_*.txt (or an
                           attempt log). Deterministic failures mean a retry
                           is pointless; for preserve-digests failures, print
                           the amd64 child pin ready to paste into the ISC.
  relpaths <mapping.txt>   Turn a d2m mapping into registry-relative refs
                           (IMAGES.txt), by stripping the destination prefix.
  verify   <IMAGES.txt>    Check every ref in IMAGES.txt exists under a
                           registry/namespace (rehearsal registry or Quay).

Exit codes: 0 clean (errors: retry may help) · 1 deterministic problems /
missing images · 2 bad input.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

# ---- Classification tables ---------------------------------------------------
# Order matters: first match wins. Patterns are matched case-insensitively
# against skopeo / oc-mirror error text.
DETERMINISTIC = [
    ("preserve-digests", r"instructed to preserve digests|must be converted to type"),
    ("no-platform-match", r"no instances? found for platform|no image found in (?:image index|manifest list) for architecture"),
    ("default-channel", r"default channel .* (?:was filtered out|does not exist)"),
    ("not-found", r"manifest unknown|name unknown|not found|does not exist|no such image"),
    ("unauthorized", r"unauthorized|authentication required|denied|forbidden|invalid username/password"),
    ("signature", r"reading signatures|signature .* (?:invalid|rejected)"),
]
TRANSIENT = [
    ("rate-limited", r"toomanyrequests|too many requests|\b429\b|rate limit"),
    ("timeout", r"timeout|timed out|deadline exceeded"),
    ("network", r"connection reset|connection refused|broken pipe|\beof\b|tls handshake|no such host|i/o timeout|temporary failure"),
    ("server-error", r"\b50[0234]\b|bad gateway|service unavailable|internal server error"),
]
_DET = [(k, re.compile(p, re.I)) for k, p in DETERMINISTIC]
_TRA = [(k, re.compile(p, re.I)) for k, p in TRANSIENT]


def classify(text):
    """Return (kind, deterministic: bool). Transient wins over deterministic
    when both appear (e.g. 'timeout ... not found' from a retry wrapper)."""
    for kind, rx in _TRA:
        if rx.search(text):
            return kind, False
    for kind, rx in _DET:
        if rx.search(text):
            return kind, True
    return "unknown", False


# ---- skopeo ------------------------------------------------------------------
def skopeo_raw(ref, authfile=None, tls_verify=True, timeout=120):
    cmd = ["skopeo", "inspect", "--raw", "--retry-times", "2"]
    if authfile:
        cmd.append(f"--authfile={authfile}")
    if not tls_verify:
        cmd.append("--tls-verify=false")
    cmd.append(f"docker://{ref}")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout: skopeo inspect exceeded %ss" % timeout
    if res.returncode != 0:
        return None, (res.stderr or res.stdout or f"skopeo exited {res.returncode}").strip()
    return res.stdout, None


def inspect_with_retry(ref, authfile, tls_verify=True, attempts=3):
    """skopeo already retries internally; this adds backoff for transient
    classes (rate limits mostly)."""
    err = None
    for i in range(attempts):
        raw, err = skopeo_raw(ref, authfile, tls_verify)
        if raw is not None:
            return raw, None
        _, det = classify(err)
        if det:
            break
        time.sleep(5 * (i + 1))
    return None, err


def platform_children(manifest):
    return [
        m for m in manifest.get("manifests") or []
        if isinstance(m.get("platform"), dict)
    ]


def amd64_child(ref, authfile):
    raw, err = skopeo_raw(ref, authfile)
    if raw is None:
        return None, err
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"unparseable manifest: {exc}"
    for m in platform_children(doc):
        p = m["platform"]
        if p.get("os") == "linux" and p.get("architecture") == "amd64":
            return m.get("digest"), None
    return None, "no linux/amd64 child in the list"


# ---- mapping parsing ---------------------------------------------------------
def read_mapping(path):
    """oc-mirror v2 mapping.txt: one 'docker://src=docker://dst' per line."""
    pairs = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            src, dst = line.split("=", 1)
            pairs.append((src.strip(), dst.strip()))
    return pairs


def strip_transport(ref):
    for t in ("docker://", "oci://", "file://"):
        if ref.startswith(t):
            return t, ref[len(t):]
    return "", ref


# ---- images ------------------------------------------------------------------
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


def is_local_registry(ref):
    """True when ref's registry host is this machine (any port)."""
    host = ref.split("/", 1)[0]
    if host.startswith("["):  # [::1]:port
        host = host.split("]", 1)[0] + "]"
    else:
        host = host.rsplit(":", 1)[0]
    return host in LOCAL_HOSTS


def check_image(ref, authfile, platforms):
    raw, err = inspect_with_retry(ref, authfile)
    if raw is None:
        kind, det = classify(err)
        return ref, kind, det, err.splitlines()[-1] if err else ""
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        return ref, "ok", False, "non-JSON manifest (not checked further)"
    if doc.get("schemaVersion") == 1:
        return ref, "schema1", False, "Docker schema1 manifest — may fail; re-tag upstream if it does"
    children = platform_children(doc)
    if platforms and children:
        have = {
            f"{c['platform'].get('os')}/{c['platform'].get('architecture')}" for c in children
        }
        lacking = [p for p in platforms if p not in have]
        if lacking:
            return ref, "no-platform-match", True, f"list has {sorted(have)}, no {lacking}"
    return ref, "ok", False, ""


def cmd_images(args):
    pairs = read_mapping(args.mapping)
    srcs = []
    seen = set()
    local = []
    for src, _ in pairs:
        transport, ref = strip_transport(src)
        if transport != "docker://" or ref in seen:
            continue
        seen.add(ref)
        if any(ref.startswith(r.rstrip("/") + "/") for r in args.skip_registry):
            continue
        # oc-mirror's own build outputs (e.g. the graph image) are listed with
        # its local cache registry (localhost:55000) as source. That registry
        # only exists while oc-mirror runs, so inspecting them always fails.
        if is_local_registry(ref):
            local.append(ref)
            continue
        srcs.append(ref)
    for ref in local:
        print(f"imagecheck: skip  built by oc-mirror  {ref}", flush=True)
    if not srcs:
        if local:
            print("imagecheck: only oc-mirror-built sources; nothing to inspect", flush=True)
            return 0
        print(f"imagecheck: no docker:// sources in {args.mapping}", flush=True)
        return 2

    print(f"imagecheck: inspecting {len(srcs)} source images ({args.workers} workers)", flush=True)
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for n, r in enumerate(pool.map(lambda s: check_image(s, args.authfile, args.platform), srcs), 1):
            results.append(r)
            if n % 200 == 0:
                print(f"imagecheck: {n}/{len(srcs)}", flush=True)

    if args.report:
        with open(args.report, "w") as fh:
            fh.write("status\tkind\timage\tdetail\n")
            for ref, kind, det, detail in sorted(results, key=lambda r: (r[1] == "ok", r[1], r[0])):
                status = "FAIL" if det else ("OK" if kind == "ok" else "WARN")
                fh.write(f"{status}\t{kind}\t{ref}\t{detail}\n")

    fails = [r for r in results if r[2]]
    warns = [r for r in results if not r[2] and r[1] != "ok"]
    for ref, kind, _, detail in warns:
        print(f"imagecheck: WARN {kind:18} {ref}  {detail}", flush=True)
    for ref, kind, _, detail in fails:
        print(f"imagecheck: FAIL {kind:18} {ref}  {detail}", flush=True)
    print(
        f"imagecheck: {len(results) - len(fails) - len(warns)} ok, "
        f"{len(warns)} warn, {len(fails)} fail"
        + (f" — report {args.report}" if args.report else ""),
        flush=True,
    )
    return 1 if fails else 0


# ---- errors ------------------------------------------------------------------
_IMG = re.compile(r"docker://(\S+?)(?=[\s,;)\]]|$)")


def parse_error_lines(paths):
    """Yield (image or None, message) from errors files / attempt logs."""
    for p in paths:
        if not os.path.isfile(p):
            continue
        is_log = not os.path.basename(p).startswith("mirroring_errors")
        with open(p, errors="replace") as fh:
            for line in fh:
                line = line.rstrip()
                if not line:
                    continue
                if is_log and "[ERROR]" not in line:
                    continue
                m = _IMG.search(line)
                yield (m.group(1) if m else None), line


def cmd_errors(args):
    entries = {}
    generic = []
    soft = set(args.treat_transient)
    for img, msg in parse_error_lines(args.files):
        if img:
            # Keep the most specific message per image (deterministic wins).
            kind, det = classify(msg)
            if kind in soft:
                det = False
            prev = entries.get(img)
            if prev is None or (det and not prev[1]):
                entries[img] = (kind, det, msg)
        else:
            generic.append(msg)

    det = {i: e for i, e in entries.items() if e[1]}
    tra = {i: e for i, e in entries.items() if not e[1]}

    out = []
    if det:
        out.append(f"# {len(det)} image(s) failed deterministically — a retry will not fix these")
        for img, (kind, _, msg) in sorted(det.items()):
            out.append(f"{kind}\t{img}\t{msg.strip()[-300:]}")
            if args.suggest_pins and kind == "preserve-digests":
                name = re.sub(r"@sha256:[0-9a-f]+$", "", img)
                tag = name.rsplit(":", 1)[1] if ":" in name.rsplit("/", 1)[-1] else "?"
                repo = name.rsplit(":", 1)[0] if tag != "?" else name
                digest, err = amd64_child(img, args.authfile)
                if digest:
                    out.append(f"  pin:    - name: {repo}@{digest}  # amd64 child of {tag}")
                else:
                    out.append(f"  pin:    (could not resolve amd64 child: {err})")
    if tra:
        out.append(f"# {len(tra)} image(s) failed transiently — retry may help")
        for img, (kind, _, msg) in sorted(tra.items()):
            out.append(f"{kind}\t{img}\t{msg.strip()[-300:]}")
    if not entries and generic:
        out.append("# no per-image errors found; last generic error lines:")
        out.extend(generic[-10:])
        kind, d = classify("\n".join(generic[-10:]))
        if d and kind not in soft:
            det["(generic)"] = (kind, True, "")

    text = "\n".join(out) + ("\n" if out else "")
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text)
    sys.stdout.write(text)
    print(
        f"errors: {len(det)} deterministic, {len(tra)} transient"
        + (", generic only" if not entries and generic else ""),
        flush=True,
    )
    return 1 if det else 0


# ---- relpaths ----------------------------------------------------------------
def cmd_relpaths(args):
    if not args.strip_prefix and not args.strip_host:
        print("relpaths: need --strip-prefix or --strip-host", file=sys.stderr)
        return 2
    prefix = (args.strip_prefix or "").rstrip("/") + "/"
    refs = set()
    for _, dst in read_mapping(args.mapping):
        _, ref = strip_transport(dst)
        if args.strip_host:
            # m2d mapping: dst is the local cache (localhost:<port>/<path>) —
            # the path below the host is what d2m recreates under the target.
            refs.add(ref.split("/", 1)[1] if "/" in ref else ref)
            continue
        if not ref.startswith(prefix):
            print(f"relpaths: destination outside prefix, skipped: {ref}", file=sys.stderr)
            continue
        refs.add(ref[len(prefix):])
    if not refs:
        print(f"relpaths: no usable destinations in {args.mapping}", file=sys.stderr)
        return 2
    text = "\n".join(sorted(refs)) + "\n"
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    print(f"relpaths: {len(refs)} refs", file=sys.stderr)
    return 0


# ---- verify ------------------------------------------------------------------
def cmd_verify(args):
    with open(args.images) as fh:
        refs = [l.strip() for l in fh if l.strip() and not l.startswith("#")]
    if not refs:
        print(f"verify: {args.images} is empty", flush=True)
        return 2
    base = args.registry.rstrip("/")
    tls = args.tls_verify.lower() not in ("false", "0", "no")
    print(f"verify: {len(refs)} images under {base}", flush=True)

    def one(r):
        raw, err = inspect_with_retry(f"{base}/{r}", args.authfile, tls_verify=tls)
        return r, raw is not None, err

    missing = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for r, ok, err in pool.map(one, refs):
            if not ok:
                missing.append((r, (err or "").splitlines()[-1:] or [""]))
    if args.out:
        with open(args.out, "w") as fh:
            for r, e in missing:
                fh.write(f"{base}/{r}\t{e[0]}\n")
    for r, e in missing:
        print(f"verify: MISSING {base}/{r}  {e[0]}", flush=True)
    print(f"verify: {len(refs) - len(missing)}/{len(refs)} present", flush=True)
    return 1 if missing else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("images", help="preflight every source image in a dry-run mapping")
    p.add_argument("mapping")
    p.add_argument("--authfile")
    p.add_argument("--platform", action="append", default=[],
                   help="os/arch every list must contain, e.g. linux/amd64 (repeatable)")
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--report", help="TSV report path")
    p.add_argument("--skip-registry", action="append", default=[],
                   help="registry host to skip (repeatable), e.g. docker.io for pull-limit budgets")
    p.set_defaults(fn=cmd_images)

    p = sub.add_parser("errors", help="classify failed images from oc-mirror errors/logs")
    p.add_argument("files", nargs="+")
    p.add_argument("--authfile")
    p.add_argument("--suggest-pins", action="store_true")
    p.add_argument("--treat-transient", action="append", default=[], metavar="KIND",
                   help="count this kind as transient (repeatable), e.g. unauthorized "
                        "when preflight already proved auth and a token may have expired")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_errors)

    p = sub.add_parser("relpaths", help="d2m mapping → registry-relative IMAGES.txt")
    p.add_argument("mapping")
    p.add_argument("--strip-prefix", help="e.g. localhost:5000/mirror (d2m mapping)")
    p.add_argument("--strip-host", action="store_true",
                   help="drop only the registry host (m2d mapping fallback)")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_relpaths)

    p = sub.add_parser("verify", help="check IMAGES.txt refs exist under a registry/namespace")
    p.add_argument("images")
    p.add_argument("--registry", required=True, help="e.g. quay.lab.example.com/mirror")
    p.add_argument("--authfile")
    p.add_argument("--tls-verify", default="true")
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--out", help="write missing refs here")
    p.set_defaults(fn=cmd_verify)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
