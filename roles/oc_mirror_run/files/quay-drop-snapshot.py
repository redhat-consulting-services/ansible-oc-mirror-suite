#!/usr/bin/env python3
"""Delete one monthly snapshot (every repository under a prefix) from a Quay org.

Ships in oc-mirror/tools/. Snapshots live as nested repository paths in one
org (quay.internal/openshift/mirror-2026-11/...), so dropping one means
deleting every repository whose name starts with `mirror-2026-11/` — often
hundreds; the Quay UI has no bulk delete by prefix.

    export QUAY_TOKEN=...          # OAuth token: org application with
                                   # "Administer Repositories" (robots can't use the API)
    tools/quay-drop-snapshot.py --quay https://quay.internal --org openshift \\
        --prefix mirror-2026-11 --keep mirror-2026-12 --check-cluster
    # review the list, then the same command with --yes

Dry run unless --yes. Refuses when:
  - --prefix overlaps --keep (the snapshot you are keeping)
  - --check-cluster finds an IDMS/ITMS mirror or CatalogSource image still
    pointing into the prefix on the cluster `oc` is logged in to (run it
    against every cluster that uses this Quay)

Storage comes back after the org's Time Machine window, once Quay's garbage
collection has run — keep that window short on the snapshot org.

Exit: 0 done / nothing to do · 1 refused or some deletes failed · 2 usage.
"""
import argparse
import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request


def die(msg, rc=1):
    print(f"drop: {msg}", file=sys.stderr)
    sys.exit(rc)


class Quay:
    def __init__(self, base, token, ctx):
        self.base, self.token, self.ctx = base.rstrip("/"), token, ctx

    def call(self, method, path, query=None):
        url = f"{self.base}/api/v1/{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, method=method,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=60) as r:
                body = r.read()
                return r.status, (json.loads(body) if body else None)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            return e.code, {"error": detail}
        except urllib.error.URLError as e:
            die(f"cannot reach {self.base}: {e.reason}")

    def repositories(self, org):
        """Every repository name in org (nested names included), all pages."""
        names, page = [], None
        while True:
            q = {"namespace": org}
            if page:
                q["next_page"] = page
            st, body = self.call("GET", "repository", q)
            if st != 200:
                die(f"listing repositories in {org} failed: HTTP {st} {body}")
            names += [r["name"] for r in body.get("repositories", [])]
            page = body.get("next_page")
            if not page:
                return names

    def delete(self, org, name):
        # Nested names keep their slashes: Quay routes repository paths with
        # FEATURE_EXTENDED_REPOSITORY_NAMES.
        path = "repository/" + urllib.parse.quote(f"{org}/{name}", safe="/")
        return self.call("DELETE", path)


def cluster_references(prefix_path):
    """IDMS/ITMS mirrors and CatalogSource images that point into prefix_path."""
    refs = []
    try:
        out = subprocess.run(
            ["oc", "get", "imagedigestmirrorsets,imagetagmirrorsets", "-o", "json"],
            check=True, capture_output=True, text=True).stdout
        cs = subprocess.run(
            ["oc", "get", "catalogsources.operators.coreos.com", "-A", "-o", "json"],
            check=True, capture_output=True, text=True).stdout
        api = subprocess.run(["oc", "whoami", "--show-server"],
                             capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        die("--check-cluster needs oc on PATH")
    except subprocess.CalledProcessError as e:
        die(f"--check-cluster: oc failed: {e.stderr.strip()}")
    for item in json.loads(out).get("items", []):
        kind, name = item.get("kind"), item["metadata"]["name"]
        spec = item.get("spec") or {}
        for e in spec.get("imageDigestMirrors", []) + spec.get("imageTagMirrors", []):
            for m in e.get("mirrors") or []:
                if m == prefix_path or m.startswith(prefix_path + "/"):
                    refs.append(f"{kind}/{name}: {e.get('source')} → {m}")
    for item in json.loads(cs).get("items", []):
        img = (item.get("spec") or {}).get("image", "")
        if img.startswith(prefix_path + "/") or img.startswith(prefix_path + ":"):
            md = item["metadata"]
            refs.append(f"CatalogSource {md.get('namespace')}/{md['name']}: {img}")
    return api, refs


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--quay", required=True, help="Quay base URL, e.g. https://quay.internal")
    p.add_argument("--org", required=True, help="organisation holding the snapshots")
    p.add_argument("--prefix", required=True, help="snapshot to drop, e.g. mirror-2026-11")
    p.add_argument("--keep", help="snapshot being kept (refuse on overlap), e.g. mirror-2026-12")
    p.add_argument("--check-cluster", action="store_true",
                   help="refuse if the logged-in cluster still references the prefix")
    p.add_argument("--yes", action="store_true", help="delete (default: dry run)")
    p.add_argument("--token-file", help="file holding the OAuth token (default: $QUAY_TOKEN)")
    p.add_argument("--ca-file", help="CA bundle for Quay's TLS certificate")
    p.add_argument("--insecure", action="store_true", help="do not verify Quay's TLS certificate")
    args = p.parse_args()

    prefix = args.prefix.strip("/")
    if not prefix:
        die("--prefix must name a snapshot, e.g. mirror-2026-11", 2)
    keep = (args.keep or "").strip("/")
    if keep and (keep == prefix or keep.startswith(prefix + "/") or prefix.startswith(keep + "/")):
        die(f"--prefix {prefix} overlaps --keep {keep}")

    token = (open(args.token_file).read().strip() if args.token_file
             else os.environ.get("QUAY_TOKEN", "").strip())
    if not token:
        die("no token: set QUAY_TOKEN or --token-file (OAuth token, 'Administer Repositories')", 2)
    if args.insecure:
        ctx = ssl._create_unverified_context()
    else:
        ctx = ssl.create_default_context(cafile=args.ca_file)

    host = urllib.parse.urlparse(args.quay).netloc or args.quay
    prefix_path = f"{host}/{args.org}/{prefix}"

    if args.check_cluster:
        api, refs = cluster_references(prefix_path)
        if refs:
            print(f"drop: cluster {api} still uses {prefix_path}:", file=sys.stderr)
            for r in refs:
                print(f"  {r}", file=sys.stderr)
            die("refused — apply the new snapshot's merged output (without --previous) first")
        print(f"drop: cluster {api}: nothing references {prefix_path}")

    quay = Quay(args.quay, token, ctx)
    names = sorted(quay.repositories(args.org))
    doomed = [n for n in names if n == prefix or n.startswith(prefix + "/")]
    if keep:
        kept = [n for n in names if n == keep or n.startswith(keep + "/")]
        print(f"drop: {args.org}: {len(names)} repositories — {len(doomed)} under {prefix}/, "
              f"{len(kept)} under {keep}/ (kept)")
        if not kept:
            print(f"drop: WARN nothing under {keep}/ — is that the right snapshot name?")
    else:
        print(f"drop: {args.org}: {len(names)} repositories — {len(doomed)} under {prefix}/")
    if not doomed:
        print("drop: nothing to delete")
        return 0
    for n in doomed[:15]:
        print(f"  {args.org}/{n}")
    if len(doomed) > 15:
        print(f"  … and {len(doomed) - 15} more")

    if not args.yes:
        print(f"drop: DRY RUN — re-run with --yes to delete these {len(doomed)} repositories")
        return 0

    failed = 0
    for i, n in enumerate(doomed, 1):
        st, body = quay.delete(args.org, n)
        if st in (200, 202, 204):
            print(f"drop: [{i}/{len(doomed)}] deleted {args.org}/{n}")
        elif st == 404:
            print(f"drop: [{i}/{len(doomed)}] already gone {args.org}/{n}")
        else:
            failed += 1
            print(f"drop: [{i}/{len(doomed)}] FAILED {args.org}/{n}: HTTP {st} {body}", file=sys.stderr)
            if st in (401, 403) and i == 1:
                die("token lacks 'Administer Repositories' on this org — stopping")
    print(f"drop: {len(doomed) - failed} deleted, {failed} failed. Storage is reclaimed after the "
          f"org's Time Machine window, once garbage collection runs.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
