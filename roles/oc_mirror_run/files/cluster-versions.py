#!/usr/bin/env python3
"""Report what a cluster runs, in the form the next monthly snapshot needs.

Ships in oc-mirror/tools/. Run on the disconnected side, logged in to the
cluster with `oc` (read access to clusterversion, subscriptions and CSVs):

    tools/cluster-versions.py              # human-readable report
    tools/cluster-versions.py --yaml       # same, as YAML to carry back

It prints:
  - ocp_upgrade_from: the release the cluster runs (set it in main.yml so the
    next snapshot holds the upgrade path from it)
  - per operator Subscription: catalog, package, channel, approval, installed
    version — the installed version is the minVersion for that package in
    isc/*.yaml, so the snapshot keeps it plus every step up to the head
  - warnings: Automatic approval (upgrades as soon as a new catalog is
    applied), a channel with no installed CSV, and ClusterVersion
    Upgradeable=False (e.g. an operator's maxOpenShiftVersion blocks a minor
    upgrade)

Several clusters: run it against each and use the lowest version per package.
Exit: 0 report written · 1 oc failed.
"""
import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone


def oc_json(*args):
    try:
        out = subprocess.run(["oc", *args, "-o", "json"], check=True,
                             capture_output=True, text=True).stdout
    except FileNotFoundError:
        sys.exit("cluster-versions: oc not found on PATH")
    except subprocess.CalledProcessError as e:
        sys.exit(f"cluster-versions: oc {' '.join(args)} failed: {e.stderr.strip()}")
    return json.loads(out)


def condition(obj, ctype):
    for c in (obj.get("status") or {}).get("conditions") or []:
        if c.get("type") == ctype:
            return c
    return {}


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--yaml", action="store_true", help="emit YAML instead of a table")
    args = p.parse_args()

    cv = oc_json("get", "clusterversion", "version")
    st = cv.get("status") or {}
    running = (st.get("desired") or {}).get("version", "?")
    history = st.get("history") or []
    in_progress = bool(history) and history[0].get("state") != "Completed"
    channel = (cv.get("spec") or {}).get("channel", "")
    upg = condition(cv, "Upgradeable")
    try:
        api = subprocess.run(["oc", "whoami", "--show-server"], capture_output=True,
                             text=True).stdout.strip()
    except FileNotFoundError:
        api = "?"

    subs = oc_json("get", "subscriptions.operators.coreos.com", "-A").get("items", [])
    csvs = {}
    for c in oc_json("get", "clusterserviceversions.operators.coreos.com", "-A").get("items", []):
        md = c.get("metadata", {})
        csvs[(md.get("namespace"), md.get("name"))] = c

    rows, warnings = [], []
    for s in subs:
        md, spec, sst = s.get("metadata", {}), s.get("spec", {}), s.get("status") or {}
        ns = md.get("namespace")
        installed = sst.get("installedCSV")
        csv = csvs.get((ns, installed)) if installed else None
        version = ((csv or {}).get("spec") or {}).get("version", "")
        row = {
            "namespace": ns,
            "package": spec.get("name"),
            "catalog": spec.get("source"),
            "channel": spec.get("channel", ""),
            "approval": spec.get("installPlanApproval", "Automatic"),
            "installedCSV": installed or "",
            "version": version,
        }
        rows.append(row)
        if row["approval"] == "Automatic":
            warnings.append(f"{row['package']} ({ns}): Automatic approval — upgrades as soon as a "
                            f"new catalog is applied. Set installPlanApproval: Manual.")
        if not installed:
            warnings.append(f"{row['package']} ({ns}): no installed CSV "
                            f"(state {sst.get('state', '?')})")
        pending = sst.get("installPlanRef") and sst.get("state") == "UpgradePending"
        if pending:
            warnings.append(f"{row['package']} ({ns}): upgrade pending approval "
                            f"({sst.get('currentCSV')})")
    if in_progress:
        warnings.append(f"cluster upgrade in progress ({history[0].get('version')}, "
                        f"{history[0].get('state')}) — report again when it has completed")
    if upg.get("status") == "False":
        warnings.append(f"ClusterVersion Upgradeable=False: {upg.get('message', '').strip()}")
    rows.sort(key=lambda r: (r["catalog"] or "", r["package"] or ""))

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.yaml:
        print(f"# cluster-versions {now} — {api}")
        print(f'ocp_upgrade_from: "{running}"   # cluster channel: {channel}')
        print("operators:")
        for r in rows:
            print(f"  - {{catalog: {r['catalog']}, package: {r['package']}, channel: {r['channel']}, "
                  f"approval: {r['approval']}, minVersion: \"{r['version']}\"}}")
        if warnings:
            print("warnings:")
            for w in warnings:
                print(f"  - {json.dumps(w)}")
        return 0

    print(f"cluster   {api}   ({now})")
    print(f"release   {running}   channel {channel or '-'}")
    print(f"          → main.yml: ocp_upgrade_from: \"{running}\"")
    print()
    print("operators → in isc/*.yaml set each package's minVersion to the installed version")
    w = {k: max([len(k)] + [len(str(r[k])) for r in rows]) for k in
         ("catalog", "package", "channel", "approval", "version")}
    head = "  ".join(k.ljust(w[k]) for k in w)
    print("  " + head)
    for r in rows:
        print("  " + "  ".join(str(r[k]).ljust(w[k]) for k in w))
    if warnings:
        print()
        for x in warnings:
            print(f"WARN  {x}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
