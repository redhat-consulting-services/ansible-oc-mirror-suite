#!/usr/bin/env python3
"""Merge oc-mirror v2 cluster resources from several workspaces into one set.

Ships in oc-mirror/tools/. Run on the disconnected side after d2m (push-all.sh
calls it):

    tools/merge-cluster-resources.py --out /mirror/cluster-resources \\
        /mirror/oc-mirror/additional-tools /mirror/oc-mirror/redhat ...

Why: d2m writes working-dir/cluster-resources/ per workspace, and every set
names its objects the same way (idms-generic-0, idms-operator-0,
itms-generic-0, ...). Applying them one set after another overwrites the
earlier sets' mirrors. This writes:

    idms-oc-mirror.yaml   one ImageDigestMirrorSet, all sets' entries
    itms-oc-mirror.yaml   one ImageTagMirrorSet, all sets' entries
    + every other *.yaml there (CatalogSource, ClusterCatalog, signature
      ConfigMap, UpdateService), copied as-is

Entries are merged by `source`; mirror lists are unioned in order and the
result is sorted by source, so the output is stable across runs. Two sets
asking for different mirrorSourcePolicy for the same source is an error.
The output directory is replaced as a whole, so it never holds stale files.

Monthly snapshots (one registry path per sync, e.g. quay/mirror-2026-12):
--previous DIR adds the previous snapshot's merged IDMS/ITMS as the second
mirror for every source (new path first). CRI-O tries mirrors in order, so
what clusters still run from last month (release, installed operators) keeps
resolving after the switch. Only mirrors under the previous snapshot's own
path are taken (its mirrorPath annotation), so fallbacks never chain back
further than one month. Re-merge without --previous once clusters are on the
new snapshot, then delete the old path.

Exit: 0 written · 1 conflict / bad input · 2 usage.
Needs PyYAML (python3-pyyaml, RHEL BaseOS).
"""
import argparse
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone

try:
    import yaml
except ImportError:
    sys.exit("merge: PyYAML missing — dnf install python3-pyyaml")

KINDS = {
    # kind: (spec list key, output file, metadata.name)
    "ImageDigestMirrorSet": ("imageDigestMirrors", "idms-oc-mirror.yaml", "idms-oc-mirror"),
    "ImageTagMirrorSet": ("imageTagMirrors", "itms-oc-mirror.yaml", "itms-oc-mirror"),
}


def cluster_resources_dir(path):
    """Accept a workspace or a cluster-resources directory."""
    for cand in (os.path.join(path, "working-dir", "cluster-resources"), path):
        if os.path.isdir(cand) and any(f.endswith((".yaml", ".yml")) for f in os.listdir(cand)):
            return cand
    return None


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("workspaces", nargs="+", help="workspace or cluster-resources directories")
    p.add_argument("--out", required=True, help="output directory (replaced)")
    p.add_argument("--dest", help="registry path the sets were pushed to "
                   "(recorded as mirrorPath; mirrors outside it are warned about)")
    p.add_argument("--previous", metavar="DIR",
                   help="previous snapshot's merged output: its mirrors become the fallback")
    args = p.parse_args()
    dest = args.dest.rstrip("/") if args.dest else None

    entries = {k: {} for k in KINDS}     # kind → source → {"mirrors": [...], policy, sets}
    others = {}                          # filename → (content, set)
    versions, sets = set(), []
    errors = []

    for ws in args.workspaces:
        name = os.path.basename(os.path.normpath(ws))
        crd = cluster_resources_dir(ws)
        if not crd:
            errors.append(f"{ws}: no cluster-resources (has d2m run for this set?)")
            continue
        sets.append(name)
        n = {k: 0 for k in KINDS}
        for fn in sorted(os.listdir(crd)):
            path = os.path.join(crd, fn)
            if not fn.endswith((".yaml", ".yml")) or not os.path.isfile(path):
                continue  # signature-configmap.json duplicates the .yaml
            with open(path) as fh:
                text = fh.read()
            try:
                docs = [d for d in yaml.safe_load_all(text) if d]
            except yaml.YAMLError as e:
                errors.append(f"{path}: not valid YAML: {e}")
                continue
            mirror_docs = [d for d in docs if d.get("kind") in KINDS]
            if not mirror_docs:
                prev = others.get(fn)
                if prev and prev[0] != text:
                    errors.append(f"{fn}: differs between sets {prev[1]} and {name} — not merged")
                others.setdefault(fn, (text, name))
                continue
            if len(mirror_docs) != len(docs):
                errors.append(f"{path}: mixes mirror sets with other kinds — unexpected")
            for d in mirror_docs:
                kind = d["kind"]
                key = KINDS[kind][0]
                v = (d.get("metadata", {}).get("annotations") or {}).get("oc-mirror_version")
                if v:
                    versions.add(v)
                for e in (d.get("spec") or {}).get(key) or []:
                    src = e.get("source")
                    if not src:
                        errors.append(f"{path}: entry without source: {e}")
                        continue
                    cur = entries[kind].setdefault(
                        src, {"mirrors": [], "policy": e.get("mirrorSourcePolicy"), "sets": []})
                    if e.get("mirrorSourcePolicy") != cur["policy"]:
                        errors.append(
                            f"{kind} {src}: mirrorSourcePolicy {cur['policy']!r} ({', '.join(cur['sets'])}) "
                            f"vs {e.get('mirrorSourcePolicy')!r} ({name})")
                    for m in e.get("mirrors") or []:
                        if m not in cur["mirrors"]:
                            cur["mirrors"].append(m)
                    if name not in cur["sets"]:
                        cur["sets"].append(name)
                    n[kind] += 1
        print(f"merge: {name:20} {n['ImageDigestMirrorSet']:4} IDMS / "
              f"{n['ImageTagMirrorSet']:4} ITMS entries  ({crd})")

    # With all sets pushed to one path, every mirror must be under it.
    if dest:
        for kind, by_src in entries.items():
            for src, e in by_src.items():
                stray = [m for m in e["mirrors"] if not m.startswith(dest + "/")]
                if stray:
                    print(f"merge: WARN {kind} {src}: mirror(s) outside {dest}: {stray}",
                          file=sys.stderr)

    # Previous snapshot as fallback: append, never prepend.
    prev_path = None
    n_fallback = {k: 0 for k in KINDS}
    if args.previous:
        for kind, (key, fn, _) in KINDS.items():
            path = os.path.join(args.previous, fn)
            if not os.path.isfile(path):
                continue
            with open(path) as fh:
                doc = yaml.safe_load(fh) or {}
            pp = ((doc.get("metadata") or {}).get("annotations") or {}).get("mirrorPath")
            if not pp:
                errors.append(f"{path}: no mirrorPath annotation — not a push-all/merge output "
                              f"made with --dest; cannot tell its snapshot path")
                continue
            if dest and pp.rstrip("/") == dest:
                errors.append(f"--previous {args.previous} is the same snapshot path ({dest})")
                continue
            prev_path = pp.rstrip("/")
            for e in (doc.get("spec") or {}).get(key) or []:
                own = [m for m in e.get("mirrors") or [] if m.startswith(prev_path + "/")]
                if not own:
                    continue
                cur = entries[kind].setdefault(
                    e["source"], {"mirrors": [], "policy": e.get("mirrorSourcePolicy"), "sets": []})
                for m in own:
                    if m not in cur["mirrors"]:
                        cur["mirrors"].append(m)
                        n_fallback[kind] += 1
        if prev_path is None:
            if not errors:
                errors.append(f"--previous {args.previous}: no idms/itms-oc-mirror.yaml found")
        else:
            print(f"merge: fallback to previous snapshot {prev_path}: "
                  f"{n_fallback['ImageDigestMirrorSet']} IDMS / "
                  f"{n_fallback['ImageTagMirrorSet']} ITMS mirrors added after the new ones")

    if errors:
        for e in errors:
            print(f"merge: ERROR {e}", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    parent = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(parent, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".cluster-resources-", dir=parent)
    try:
        for kind, (key, fn, objname) in KINDS.items():
            if not entries[kind]:
                continue
            spec = []
            for src in sorted(entries[kind]):
                e = entries[kind][src]
                item = {"mirrors": e["mirrors"], "source": src}
                if e["policy"]:
                    item["mirrorSourcePolicy"] = e["policy"]
                spec.append(item)
            doc = {
                "apiVersion": "config.openshift.io/v1",
                "kind": kind,
                "metadata": {
                    "name": objname,
                    "annotations": {
                        "createdBy": "merge-cluster-resources.py",
                        "createdAt": now,
                        "mergedFrom": ",".join(sets),
                        "oc-mirror_version": ",".join(sorted(versions)),
                    },
                },
                "spec": {key: spec},
            }
            ann = doc["metadata"]["annotations"]
            if dest:
                ann["mirrorPath"] = dest
            if prev_path:
                ann["fallbackMirrorPath"] = prev_path
            with open(os.path.join(tmp, fn), "w") as fh:
                fh.write("---\n")
                yaml.safe_dump(doc, fh, sort_keys=False, default_flow_style=False)
            print(f"merge: wrote {fn}: {len(spec)} sources")
        for fn, (text, name) in sorted(others.items()):
            with open(os.path.join(tmp, fn), "w") as fh:
                fh.write(text)
            print(f"merge: copied {fn} (from {name})")
        os.chmod(tmp, 0o755)
        if os.path.isdir(args.out):
            shutil.rmtree(args.out)
        os.rename(tmp, args.out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    print(f"merge: {len(sets)} set(s) → {args.out}/")
    print("merge: before applying, remove per-set objects applied earlier "
          "(oc get idms,itms) — they would still be in effect next to these.")
    if prev_path:
        print(f"merge: transitional — {prev_path} is the fallback. Once clusters run only "
              f"what this snapshot holds, re-merge without --previous, apply, then delete "
              f"{prev_path}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
