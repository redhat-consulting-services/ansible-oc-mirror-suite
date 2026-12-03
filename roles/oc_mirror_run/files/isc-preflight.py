#!/usr/bin/env python3
"""Pre-flight check for operator catalogs in an oc-mirror ImageSetConfiguration.

Catches collection errors that otherwise abort a multi-hour run:

  1. Selected channel does not exist.
  2. Package default channel filtered out (no defaultChannel override).
  3. Package missing from the index (rename / removed).

Reads the file-based catalog as JSON and/or YAML (both appear in RH indexes —
e.g. most packages use *.json, rhods-operator ships catalog.yaml).

By default, (2) is auto-fixed: defaultChannel is written into the ISC on disk
and the check continues. Missing packages and missing channels still fail
unless --skip-missing is set.

Exit 0: clean (or auto-fixed). Exit 1: unfixed problems. Exit 2: cannot read catalog.
"""
import argparse
import json
import os
import re
import subprocess
import sys

import yaml

_POLICY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "policy.json")
_FALLBACK_POLICY = os.path.expanduser("~/.config/containers/policy.json")
_GENERIC_TOKENS = {
    "operator", "operators", "certified", "redhat", "product", "plugin", "driver",
}


def policy_path():
    for p in (_POLICY, _FALLBACK_POLICY):
        if os.path.isfile(p):
            return p
    return None


def json_stream(text):
    decoder, i, n, out = json.JSONDecoder(), 0, len(text), []
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        obj, i = decoder.raw_decode(text, i)
        out.append(obj)
    return out


def yaml_stream(text):
    """Parse multi-doc YAML FBC (e.g. rhods-operator/catalog.yaml)."""
    out = []
    if not text or not text.strip():
        return out
    for doc in yaml.safe_load_all(text):
        if doc is None:
            continue
        if isinstance(doc, list):
            out.extend(d for d in doc if isinstance(d, dict))
        elif isinstance(doc, dict):
            out.append(doc)
    return out


def pull_catalog(catalog, authfile):
    pol = policy_path()
    cmd = ["skopeo", "copy"]
    if pol:
        cmd.append(f"--policy={pol}")
    cmd += [
        f"--authfile={authfile}",
        "--override-os=linux",
        "--override-arch=amd64",
        f"docker://{catalog}",
        f"containers-storage:{catalog}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"skopeo exited {res.returncode}").strip()
        raise RuntimeError(f"skopeo copy failed: {err}")


def podman_run(catalog, authfile, script, extra_args=None):
    cmd = [
        "podman", "run", "--rm", "--pull=never",
        f"--authfile={authfile}",
        "--entrypoint", "sh",
        catalog, "-c", script, "sh",
    ]
    if extra_args:
        cmd += list(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True)


_SEP = "---FBC_YAML---"


def read_packages(catalog, packages, authfile):
    pull_catalog(catalog, authfile)
    # JSON (most RH packages) and YAML (e.g. rhods-operator/catalog.yaml).
    script = (
        'for p in "$@"; do '
        '  find "/configs/$p" -type f -name "*.json" -exec cat {} + 2>/dev/null; '
        'done; '
        f'echo {_SEP}; '
        'for p in "$@"; do '
        '  find "/configs/$p" -type f \\( -name "*.yaml" -o -name "*.yml" \\) '
        '    -exec cat {} + 2>/dev/null; '
        'done'
    )
    res = podman_run(catalog, authfile, script, packages)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"podman exited {res.returncode}").strip()
        raise RuntimeError(err)
    text = res.stdout or ""
    if _SEP in text:
        json_part, yaml_part = text.split(_SEP, 1)
    else:
        json_part, yaml_part = text, ""
    return json_stream(json_part) + yaml_stream(yaml_part)


def read_one_package(catalog, authfile, name):
    """Re-read a single package dir; list files and parse JSON + YAML."""
    script = (
        f'echo "FILES:"; find "/configs/{name}" -type f 2>/dev/null | sort; '
        f'echo "JSON:"; find "/configs/{name}" -type f -name "*.json" '
        f'-exec cat {{}} + 2>/dev/null; '
        f'echo {_SEP}; '
        f'find "/configs/{name}" -type f \\( -name "*.yaml" -o -name "*.yml" \\) '
        f'-exec cat {{}} + 2>/dev/null'
    )
    res = podman_run(catalog, authfile, script)
    if res.returncode != 0:
        return [], res.stdout or res.stderr or ""
    text = res.stdout or ""
    files_marker, json_marker = "FILES:\n", "JSON:\n"
    fi = text.find(files_marker)
    ji = text.find(json_marker)
    listing = text[fi:ji] if fi >= 0 and ji >= 0 else text
    rest = text[ji + len(json_marker):] if ji >= 0 else ""
    if _SEP in rest:
        json_part, yaml_part = rest.split(_SEP, 1)
    else:
        json_part, yaml_part = rest, ""
    try:
        objs = json_stream(json_part) + yaml_stream(yaml_part)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        return [], f"{listing}\nparse error: {exc}"
    return objs, listing


def list_catalog_packages(catalog, authfile):
    res = podman_run(catalog, authfile, 'ls -1 /configs 2>/dev/null')
    if res.returncode != 0:
        return []
    return sorted(p for p in res.stdout.split() if p)


def suggest_names(wanted, available):
    tokens = {
        t for t in wanted.replace("_", "-").lower().split("-")
        if len(t) > 3 and t not in _GENERIC_TOKENS
    }
    if not tokens:
        tokens = {wanted.lower()}
    hits = [
        n for n in available
        if n != wanted and any(t in n.lower() for t in tokens)
    ]
    stem = re.sub(r"-?operator$", "", wanted.lower())
    if len(stem) > 3:
        hits += [n for n in available if n != wanted and stem in n.lower() and n not in hits]
    return hits[:15]


def check(pkg_cfg, objs, catalog_packages, catalog=None, authfile=None):
    """Return list of dicts: {kind, package, message, fix_default?}."""
    name = pkg_cfg["name"]
    pkg = [o for o in objs if o.get("schema") == "olm.package" and o.get("name") == name]
    channels = [
        o for o in objs
        if o.get("schema") == "olm.channel" and o.get("package") == name
    ]
    available = sorted({c["name"] for c in channels})
    selected = [c["name"] for c in pkg_cfg.get("channels", [])]
    override = pkg_cfg.get("defaultChannel")
    default = pkg[0].get("defaultChannel") if pkg else None

    # Directory present and/or channels present ⇒ package exists. Some FBC
    # layouts (seen with rhods-operator) omit a readable olm.package blob while
    # still shipping channel files under /configs/<name>/.
    if not pkg and not channels:
        if name in catalog_packages:
            # Isolated re-read — batch cat of 27 packages can miss awkward layouts.
            if catalog and authfile:
                more, listing = read_one_package(catalog, authfile, name)
                pkg = [o for o in more if o.get("schema") == "olm.package" and o.get("name") == name]
                channels = [
                    o for o in more
                    if o.get("schema") == "olm.channel" and o.get("package") == name
                ]
                available = sorted({c["name"] for c in channels})
                default = pkg[0].get("defaultChannel") if pkg else None
                if pkg or channels:
                    print(
                        f"preflight: note — {name} readable on isolated re-read "
                        f"({len(pkg)} package, {len(channels)} channel records)",
                        flush=True,
                    )
                else:
                    # Present in the index but our FBC reader cannot parse it.
                    # Do not block the run — oc-mirror uses its own catalog code.
                    print(
                        f"preflight: WARN — {name} is in the catalog "
                        f"(/configs/{name}) but no olm.package/olm.channel "
                        f"records were parseable from JSON/YAML; continuing "
                        f"and leaving validation to oc-mirror.\n{listing.strip()}",
                        flush=True,
                    )
                    return []
            else:
                print(
                    f"preflight: WARN — {name} is in the catalog but metadata "
                    f"was not readable; continuing (oc-mirror will validate).",
                    flush=True,
                )
                return []
        else:
            hint = suggest_names(name, catalog_packages)
            msg = f"{name}: package not found in catalog"
            if hint:
                msg += f" (similar: {', '.join(hint)})"
            return [{"kind": "missing_package", "package": name, "message": msg}]

    if not pkg and channels:
        print(
            f"preflight: note — {name} has channels but no olm.package blob; "
            f"validating channels only",
            flush=True,
        )

    if not selected:
        return []

    # Channels unknown after WARN-continue path already returned [].
    if not available and name in catalog_packages:
        return []

    missing = [c for c in selected if c not in available]
    if missing:
        return [{
            "kind": "missing_channel",
            "package": name,
            "message": f"{name}: channel(s) {missing} do not exist. Available: {available}",
        }]

    if override:
        if override not in selected:
            return [{
                "kind": "bad_default",
                "package": name,
                "message": f"{name}: defaultChannel {override!r} must be one of {selected}",
            }]
        return []

    # Without olm.package we cannot know the catalog default — do not invent a
    # need_default failure; selected channels already validated above.
    if default is None:
        return []

    if default not in selected:
        return [{
            "kind": "need_default",
            "package": name,
            "message": (
                f"{name}: package default {default!r} is filtered out by {selected}; "
                f"will set defaultChannel: {selected[0]}"
            ),
            "fix_default": selected[0],
        }]
    return []


def apply_default_channel_fixes(isc, fixes):
    """Mutate isc in place; fixes is {package_name: channel}."""
    changed = []
    for cat in (isc.get("mirror") or {}).get("operators") or []:
        for pkg in cat.get("packages") or []:
            name = pkg.get("name")
            if name in fixes:
                pkg["defaultChannel"] = fixes[name]
                changed.append(f"{name} → defaultChannel: {fixes[name]}")
    return changed


def drop_packages(isc, names):
    dropped = []
    for cat in (isc.get("mirror") or {}).get("operators") or []:
        before = cat.get("packages") or []
        keep = [p for p in before if p.get("name") not in names]
        if len(keep) != len(before):
            dropped.extend(p.get("name") for p in before if p.get("name") in names)
            cat["packages"] = keep
    return dropped


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("isc", help="ImageSetConfiguration file (updated in place when fixing)")
    ap.add_argument("--authfile", required=True)
    ap.add_argument(
        "--no-fix", action="store_true",
        help="Do not auto-write defaultChannel overrides into the ISC",
    )
    ap.add_argument(
        "--skip-missing", action="store_true",
        help="Drop packages missing from the catalog and continue (logged as WARN)",
    )
    args = ap.parse_args()

    with open(args.isc) as fh:
        isc = yaml.safe_load(fh)

    catalogs = (isc.get("mirror") or {}).get("operators") or []
    if not catalogs:
        print(f"preflight: {args.isc} has no operator catalogs, nothing to check")
        return 0

    if not policy_path():
        print(
            "preflight: WARNING — no policy.json beside this script or in "
            "~/.config/containers/; RH catalog pulls may fail signature checks",
            flush=True,
        )

    issues, checked = [], 0
    for cat in catalogs:
        pkgs = cat.get("packages") or []
        if not pkgs:
            continue
        print(f"preflight: {cat['catalog']} ({len(pkgs)} packages)", flush=True)
        try:
            objs = read_packages(cat["catalog"], [p["name"] for p in pkgs], args.authfile)
        except RuntimeError as err:
            print(f"preflight: cannot read {cat['catalog']}: {err}", flush=True)
            return 2
        catalog_packages = list_catalog_packages(cat["catalog"], args.authfile)
        for p in pkgs:
            issues += check(
                p, objs, catalog_packages,
                catalog=cat["catalog"], authfile=args.authfile,
            )
            checked += 1

    fixable = {i["package"]: i["fix_default"] for i in issues if i["kind"] == "need_default"}
    missing = [i for i in issues if i["kind"] == "missing_package"]
    fatal = [i for i in issues if i["kind"] not in ("need_default", "missing_package")]

    if fixable and not args.no_fix:
        changed = apply_default_channel_fixes(isc, fixable)
        with open(args.isc, "w") as fh:
            yaml.safe_dump(isc, fh, default_flow_style=False, sort_keys=False)
        print("preflight: auto-fixed defaultChannel (catalog default drifted):", flush=True)
        for line in changed:
            print(f"  - {line}", flush=True)
        issues = [i for i in issues if i["kind"] != "need_default"]

    if missing and args.skip_missing:
        names = {i["package"] for i in missing}
        dropped = drop_packages(isc, names)
        with open(args.isc, "w") as fh:
            yaml.safe_dump(isc, fh, default_flow_style=False, sort_keys=False)
        print("preflight: WARN — dropped packages missing from catalog:", flush=True)
        for n in dropped:
            print(f"  - {n}", flush=True)
        issues = [i for i in issues if i["kind"] != "missing_package"]

    # remaining need_default (if --no-fix), missing (if not skip), and fatal
    remaining = issues
    if remaining:
        print(f"preflight: FAILED — {len(remaining)} problem(s) in {checked} packages:")
        for i in remaining:
            print(f"  - {i['message']}")
        if any(i["kind"] == "need_default" for i in remaining):
            print("  (re-run without --no-fix to auto-write defaultChannel)")
        if any(i["kind"] == "missing_package" for i in remaining):
            print("  (pass --skip-missing to drop absent packages and continue)")
        return 1

    print(f"preflight: OK — {checked} packages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
