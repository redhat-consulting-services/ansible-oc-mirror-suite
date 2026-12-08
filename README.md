# oc-mirror download host (Azure + AWS)

Builds a RHEL 9 VM in **Azure or AWS**, configures it as an oc-mirror download
host, and runs a chosen subset of image sets. One inventory file describes the
environment; `cloud_provider` selects the IaaS path. Which image sets to pull
is a per-run choice.

**Scope:** connected-side mirroring only (`mirrorToDisk` and optional Quay
bootstrap image archives). It does not install or configure Quay — that stays
on the disconnected side.

What it produces on the VM: a 2 TB data disk at `/mirror` holding a per-ISC
oc-mirror cache, one workspace per image set with its archives, `SHA256SUMS`
and `IMAGES.txt`, the matching `oc`, `openshift-install`,
`openshift-install-fips` and `oc-mirror` tarballs, and `tools/d2m-push.sh` —
everything the disconnected side needs, in one tree to rsync.

---

## Cloud provider

Set in `inventory/group_vars/all/main.yml`:

```yaml
cloud_provider: azure   # or aws
```

| | Azure | AWS |
| --- | --- | --- |
| Provision role | `azure_vm` | `aws_vm` |
| Network | RG, VNet, NSG, static PIP | VPC, public subnet, SG, Elastic IP |
| Admin user | `azureuser` (auto) | `ec2-user` (auto) |
| Data disk | Azure LUN symlinks | largest non-root disk (`lsblk`) |
| Confirm destroy | `azure_resource_group` | `aws_stack_name` |
| Keep outer container | `azure_delete_resource_group: false` | `aws_delete_vpc: false` |

Configure, mirror, and status playbooks are the same on both clouds once the
host answers SSH.

---

## Workstation setup

Install Ansible and the cloud SDKs in the **same** venv, then always run
playbooks with that venv active.

### Shared steps (Fedora and macOS)

```bash
python3 -m venv ~/.venvs/azmirror
source ~/.venvs/azmirror/bin/activate
pip install --upgrade pip
pip install ansible-core boto3 botocore
ansible-galaxy collection install -r requirements.yml

# Azure Python SDKs (skip only if you will never use cloud_provider: azure)
pip install -r ~/.ansible/collections/ansible_collections/azure/azcollection/requirements.txt

# Must print ~/.venvs/azmirror/bin/ansible-playbook — not /opt/homebrew/...
which ansible-playbook
```

Re-activate before every session:

```bash
source ~/.venvs/azmirror/bin/activate
```

### Fedora

```bash
sudo dnf install -y python3 python3-pip azure-cli awscli
```

### macOS

```bash
brew install python@3.12 azure-cli awscli
# Prefer Brew's Python for the venv (not /usr/bin/python3):
$(brew --prefix python@3.12)/bin/python3 -m venv ~/.venvs/azmirror
```

Do **not** use `brew install ansible` for this project — Homebrew Ansible has
its own Python and will not see the venv's cloud SDKs. If brew Ansible is
already installed, keep the venv activated so its `bin/` comes first on `PATH`.

`tmux` is optional on the Mac (only for wrapping `ansible-playbook` locally);
mirror runs use tmux on the VM (`brew install tmux` if needed).

### Azure subscription (`cloud_provider: azure`)

The playbooks authenticate with a service principal stored in the vault
(`vault_azure_subscription_id`, `vault_azure_client_id`, `vault_azure_secret`,
`vault_azure_tenant`, see `vault.yml.example`). Every playbook passes it to the
Azure modules (`azure_auth` in `main.yml`, applied as `module_defaults`), so
anyone with the repo and the vault password can run them. No `az login`, no
sourced env file, and the result doesn't depend on whose shell it is:

```bash
python -c "import azure.mgmt.resource; print('azure SDK OK')"
ansible-playbook playbooks/status.yml     # proves auth + SSH end to end
```

Without the `vault_azure_*` entries it falls back to the Azure modules'
`auth_source: auto`: `AZURE_*` env vars, `~/.azure/credentials`, then the
az CLI login (`az login` + `az account set --subscription <id>`).
`azure_resource_group` in `main.yml` must name the RG the VM lives in.

### AWS credentials (`cloud_provider: aws`)

Use a normal AWS CLI profile or SSO — no access keys in vault:

```bash
aws sso login --profile <profile>   # or: aws configure
export AWS_PROFILE=<profile>
export AWS_REGION=eu-north-1        # should match aws_region in main.yml
python -c "import boto3; print('boto3 OK')"
```

### Troubleshooting: `Failed to import ... (azure)`

1. `source ~/.venvs/azmirror/bin/activate`
2. Confirm `which ansible-playbook` → `.../.venvs/azmirror/bin/ansible-playbook`
3. Reinstall SDKs into **that** venv:

   ```bash
   pip install -r ~/.ansible/collections/ansible_collections/azure/azcollection/requirements.txt
   ```

4. Re-run the playbook from the activated shell.

---

## Configure

**Environment** — edit `inventory/group_vars/all/main.yml`.

Pick the cloud, then fill the matching `azure_*` or `aws_*` block. Shared
settings (`vm_name`, SSH keys, `mirror_*`, ISC selection) apply to both.

SSH defaults to `admin_source_cidr: 0.0.0.0/0` so a third party can reach the
host to pull archives. Hardening is on the host (key-only SSH, fail2ban,
firewalld), not by locking the NSG/SG. Narrow the CIDR if only you will connect:

```yaml
admin_source_cidr: 203.0.113.10/32
```

Add partner keys so they can log in without sharing yours — prefer the shared
`download` account (keys in vault) over extra keys on the admin user:

```yaml
# inventory/group_vars/all/vault.yml
vault_download_ssh_public_keys:
  - "ssh-ed25519 AAAA... partner@example"
```

```bash
ssh download@<public-ip>
# archives under /mirror/oc-mirror/  (group fileservice)
```

Admin keys go in the vault too, as strings, not file paths, so the play
behaves the same from any machine:

```yaml
# inventory/group_vars/all/vault.yml
vault_admin_ssh_public_keys:
  - "ssh-ed25519 AAAA... you@laptop"          # first: baked into the VM at creation
  - "ssh-ed25519 AAAA... colleague@laptop"
```

`configure.yml` makes this list the admin user's entire `authorized_keys`. To
add someone, add their key and re-run configure (from a machine that can
already log in). Removing a key and re-running configure revokes it.
`vm_ssh_private_key_path` is empty by default, so ssh picks the key itself
(agent or `~/.ssh/id_*`). Set it only if your key lives somewhere else.
`vm_admin_user` defaults to `azureuser` on Azure and `ec2-user` on AWS.

**Secrets** — the Red Hat pull secret, plus one entry per other registry your
image sets pull from (Docker Hub in the example; NGC and GitLab are shown
commented). Each extra registry also gets a `registry_test_images` line in
`main.yml`, so `configure.yml` proves the credential before a run:

```bash
cp inventory/group_vars/all/vault.yml.example inventory/group_vars/all/vault.yml
$EDITOR inventory/group_vars/all/vault.yml
ansible-vault encrypt inventory/group_vars/all/vault.yml
```

`vault.yml` is gitignored. Supply the vault password with `--ask-vault-pass`, or
export `ANSIBLE_VAULT_PASSWORD_FILE` once per shell.

---

## Run

Full build — provision, configure, start the selected run:

```bash
ansible-playbook playbooks/site.yml --ask-vault-pass
```

`site.yml` returns within minutes. The mirror itself runs detached in tmux on
the VM, because a run takes hours and must survive both your SSH session and
Ansible exiting. Closing the laptop after `mirror.yml` has launched does not
stop the pull.

Provision and configure are short (minutes). If those must also survive a local
disconnect, wrap the control-node call:

```bash
tmux new -s azmirror 'ansible-playbook playbooks/site.yml --ask-vault-pass'
# later: tmux attach -t azmirror
```

Each phase also runs on its own. Every playbook looks the VM up in the cloud
first, so none depends on state left by another:

| Playbook | Does |
| --- | --- |
| `provision.yml` | Azure or AWS network + VM + data disk + public IP/EIP |
| `configure.yml` | Disk, packages, podman storage, clients, `auth.json` + credential check |
| `mirror.yml` | Deploy the selected ISCs, start a run (checks → mirror → rehearsal) |
| `status.yml` | Per-image-set status, disk usage, tail of the current log |
| `destroy.yml` | Tear down mirror resources (outer RG/VPC kept unless opted in) |

`configure.yml` finishes by pulling one image from each authenticated registry
and fails if any is rejected. A missing credential otherwise surfaces hours into
a run.

---

## Choosing image sets per run

Set in `isc_selection`, or override on the command line without editing
anything:

```bash
ansible-playbook playbooks/mirror.yml -e isc_only=redhat
ansible-playbook playbooks/mirror.yml -e isc_only=additional-tools,additional-apps
ansible-playbook playbooks/mirror.yml -e oc_mirror_dry_run=true    # deploy only, don't start
ansible-playbook playbooks/mirror.yml -e oc_mirror_check_only=true  # Phase A only: find bad images in minutes
ansible-playbook playbooks/mirror.yml -e oc_mirror_rehearse_only=true -e isc_only=redhat  # re-rehearse finished archives
```

Run `oc_mirror_check_only=true` before committing to a long run: it resolves
and inspects every image of every selected set without pulling layers, and
never touches existing `STATUS` files.

| Name | Source | Notes |
| --- | --- | --- |
| `bootstrap` | `bootstrap_images` | Quay, Postgres, Redis → `oci-archive` via skopeo. Does **not** install Quay. |
| `additional-tools` | `isc/additional-tools.yaml` | Container tooling + UBI; floating tags next to a digest pin. Run first: floating tags fail soonest |
| `additional-apps` | `isc/additional-apps.yaml` | Application images from Docker Hub, GHCR and Quay, version-pinned |
| `platform` | rendered from `ocp_version` | Channel and min/max follow inventory |
| `certified` | `isc/certified.yaml` | One CatalogSource (`certified-operators`) — example: Elastic ECK |
| `redhat` | `isc/redhat.yaml` | One CatalogSource (`redhat-operators`) — example: Quay, GitOps, Pipelines, cert-manager; usually the largest, run last |
| `combined` | rendered from all of the above | Emergency one-shot. Huge blast radius — prefer splits. |

```bash
ansible-playbook playbooks/mirror.yml -e isc_only=combined
```

Selection always runs in `isc_run_order`: fragile sets first, largest last.

**Operator catalogs stay single-ISC.** `redhat` and `certified` each produce one
CatalogSource. Do not split either index across configs — a second filter
overwrites the mirrored catalog and OLM only sees the last set.
`additionalImages` have no catalog and split freely (blast-radius wins there).

---

## What a run does

**Phase A — check every selected set first** (minutes; no layers pulled):

1. **Catalog preflight** (operator ISCs) — reads the catalog from the index
   image and checks every selected package. Reports a channel that does not
   exist (with the ones that do) and a package whose default channel the
   selection filters out. The latter is **auto-fixed** by writing
   `defaultChannel` into the deployed ISC (`oc_mirror_preflight_auto_fix`,
   default true). Missing packages still fail unless
   `oc_mirror_preflight_skip_missing: true` (drops them and continues).
2. **Dry-run** — `oc-mirror --dry-run` with the exact flags of the real run
   resolves the full image list: release payload, bundles, related images,
   additionalImages. Kept as `logs/<set>-dryrun-mapping.txt` (and
   `-missing.txt`: what is not in the cache yet).
3. **Image preflight** — `tools/mirror-check.py images` inspects every source
   image in parallel. Fails on `not-found`, `unauthorized` and
   `no-platform-match` (a list without linux/amd64, only for sets in
   `oc_mirror_platforms_iscs`, which is empty: oc-mirror 4.20 has no per-image
   `platforms` field); warns on rate limits, timeouts and schema1. Sources on
   `localhost` (oc-mirror's own build outputs, e.g. the graph image) are
   skipped. Warnings never fail a set; `status.yml` lists them. Report:
   `logs/<set>-preflight-images.tsv`.

A set that fails Phase A gets `STATUS FAILED-PREFLIGHT` and
`FAILED-IMAGES.txt`, and is skipped; the other sets still run. Because every
set is checked before any is mirrored, a dead image in `redhat` shows up in
the first minutes, not after the `additional-*` sets.

**Phase B — mirror each set that passed:**

4. **Mirror** — wipe that set's `working-dir/` and prior `mirror_*.tar` (cache
   under `oc_mirror_cache_dir/<isc>/` is kept), then `oc-mirror --v2` into the
   workspace with per-image retries (`oc_mirror_retry_times` /
   `oc_mirror_retry_delay`). An attempt succeeds only on exit 0 *and* no
   `[ERROR]` lines.
5. **Classify failures** — oc-mirror's `mirroring_errors_*.txt` is saved per
   attempt (`logs/<set>-attemptN-errors.txt`) and classified:
   - **deterministic** (preserve-digests, manifest unknown, no platform match)
     → stop immediately, `FAILED-IMAGES.txt` lists every failed image, with a
     ready-to-paste amd64 pin for preserve-digests failures. No pointless
     retries.
   - **transient** (timeouts, 5xx, 429, resets — and `unauthorized`, since
     Phase A already proved auth) → whole-set retry, up to
     `oc_mirror_max_attempts`; layers resume from the cache.
6. **Rehearsal** (`oc_mirror_rehearse`, default true) — d2m the finished
   workspace into a throwaway `registry:2` on 127.0.0.1 (scratch copy of
   `working-dir/`, tars hard-linked, fresh cache), then verify every expected
   image is present. Proves the archive is complete *before* it is shipped.
   Needs ~2.2× the set's archive size free (`oc_mirror_rehearse_free_factor`);
   a set that does not fit is not failed but marked `OK-UNREHEARSED`.
7. **Seal** — only now: `SHA256SUMS`, `IMAGES.txt` (registry-relative refs the
   disconnected side verifies against), and the `SIGNATURES` /
   `OC-MIRROR-VERSION` markers `d2m-push.sh` reads.

| `STATUS` | Meaning |
| --- | --- |
| `OK` | Mirrored, rehearsed, every image verified — ship it |
| `OK-UNREHEARSED` | Mirrored; rehearsal skipped (disk / scratch registry). `IMAGES.txt` derived from the dry-run, marked unverified |
| `FAILED-PREFLIGHT` | Phase A found a problem; nothing was pulled. See `FAILED-IMAGES.txt` / `logs/<set>-preflight-images.tsv` |
| `FAILED` | m2d failed; `FAILED-IMAGES.txt` says which images and whether a retry could help |
| `FAILED-REHEARSAL` | Archive did not d2m cleanly or images are missing. No `SHA256SUMS` — do not ship |

`PREFLIGHT` (OK / FAILED) records the last Phase A result separately, so a
check-only run never overwrites the `STATUS` of a good workspace.

A lock file enforces a single writer for the run script. Each ISC has its own
cache directory (sharing one cache across sets caused cross-ISC issues).
`mirror.yml` refuses to start while a run holds the lock.

Before any run, `mirror.yml` also checks that every operator catalog tag in the
selected ISCs matches `ocp_version`'s minor. Channel names differ between
catalog versions, so a lagging tag is a hard stop.

`archiveSize` is enforced top-level in every deployed ISC (50 GiB default).
A single archive means one corrupt byte re-sends the whole set; chunks let
rsync skip everything already intact.

Follow a run:

```bash
ssh azureuser@<ip> -t tmux attach -t oc-mirror     # Azure; use ec2-user on AWS
ansible-playbook playbooks/status.yml
```

---

## When an image fails

Start with the set's `FAILED-IMAGES.txt` (or `status.yml`, which prints the
first lines). Each line is `kind  image  error`; `kind` tells you whether a
re-run can help. For a preserve-digests failure the file already contains the
replacement line:

```text
preserve-digests  docker.io/example/app:1.4.2  …instructed to preserve digests
  pin:    - name: docker.io/example/app@sha256:afa186…  # amd64 child of 1.4.2
```

Background on that error:

`Manifest list must be converted ... "instructed to preserve digests"` — the
image is a multi-arch list/index that would need editing (platforms filter or
Docker→OCI conversion) while oc-mirror keeps `PreserveDigests=true`. There is
**no** CLI flag to turn that off for additionalImages / related images
(`--continue-on-error` / `--skip-missing` do not apply). Pin to the amd64
child and record the retag:

```bash
skopeo inspect --raw docker://<image>:<tag> \
  | jq -r '.manifests[] | select(.platform.architecture=="amd64" and .platform.os=="linux") | .digest'
```

Replace the entry in the ISC with `<image>@<digest>`, keep the original tag as
a trailing comment, and add the post-upload retag command to the note at the
head of that block. Re-run only that set — it resumes from cache.

No reliable pre-flight predictor for this exists. Being a manifest list is not
sufficient, and neither is carrying attestations; failures are the signal.
What changed is the cost: the failure stops the set at once (no retries), and
every such image in the set is listed together with its pin.

---

## Transfer

What d2m needs per set: the ISC YAML and the `mirror_*.tar` archives. The
archives carry the `working-dir/` content (catalogs, release, signatures) and
d2m rebuilds it from them. Tested: additional images, platform and an operator
catalog all push with no `working-dir/`, with every image verified and the
full cluster resources generated. Also transfer the small marker files
`d2m-push.sh` uses: `STATUS`, `SHA256SUMS`, `IMAGES.txt`, `SIGNATURES`,
`OC-MIRROR-VERSION`. Plus `tools/`. Use the **same** ISC YAML on both sides.
Per-ISC caches stay on the connected host.

Excluding `working-dir/` saves a few GB and thousands of files (most of it
under the operator sets), and removes any question of partial copies.
Every file in the tree is world-readable after a run (oc-mirror's 0600
files are fixed per set), so `download` can read all of it either way.

```bash
# Default (ext4 / xfs destination): size+mtime skip is fine.
rsync -av --partial --info=progress2 --delete --delete-excluded \
  --exclude 'logs/' --exclude 'working-dir/' \
  /mirror/oc-mirror/ <target>:/mirror/oc-mirror/

# USB / FAT / exFAT / WSL drvfs: cannot set mtime/mode/owner, so
# size+mtime resume lies. --checksum skips only when content matches;
# --no-times/--no-perms/--no-owner/--no-group stop the metadata errors;
# --inplace avoids temp+rename quirks on FAT.
rsync -rltDc --no-times --no-perms --no-owner --no-group \
  --partial --inplace --info=progress2 \
  --delete --delete-excluded --exclude 'logs/' --exclude 'working-dir/' \
  /mirror/oc-mirror/ <target>:/mnt/usb/oc-mirror/
```

`-c` re-reads every file on both sides, so the first pass is slower; later
resumes only transfer what still differs. Dry-run first with `-n` —
`--delete` removes anything on the target not present here. Then on the
target, per workspace:

```bash
sha256sum -c SHA256SUMS
```

That separates a transfer fault from an archive fault in seconds.

### From Windows to an external drive

Skip `rsync` under WSL for this. Writing to a Windows drive from WSL goes
through a slow translation layer that can't keep Linux metadata. Pull straight
from the mirror host over SFTP as the `download` user instead:

| Tool | Use it for | Why |
| --- | --- | --- |
| **WinSCP** (recommended) | the monthly sync, GUI or script | free (GPL), signed installer, long track record. Mirrors a tree with delete, resumes interrupted files, keeps timestamps |
| **rclone** | when the link is the bottleneck | free (MIT), one signed binary. Splits one large file over several connections. An interrupted file starts over |
| **robocopy** (built in) | drive → drive, or drive → share | `/MIR /Z /J` mirrors with restartable, unbuffered copies of large files. No SFTP |

Format the drive **exFAT or NTFS**. FAT32 can't hold files over 4 GiB, and the
archives are up to 50 GiB each.

**WinSCP.** Connect once in the GUI as `download` (convert the private key to
`.ppk` with PuTTYgen, under *Tools* in WinSCP), then use *Session → Generate
Session URL/Code → Script* to get the exact `open` line, including the
host-key fingerprint. Save this as `sync-oc-mirror.txt`:

```text
option batch abort
option confirm off
open sftp://download@<mirror-host>/ -privatekey="C:\keys\download.ppk" -hostkey="ssh-ed25519 255 SHA256:<from Generate Session Code>"
synchronize local -mirror -delete -criteria=time,size -filemask="|working-dir/; logs/" E:\oc-mirror /mirror/oc-mirror
exit
```

```bat
"C:\Program Files (x86)\WinSCP\WinSCP.com" /ini=nul /log=E:\winscp-sync.log /script=sync-oc-mirror.txt
```

- `-mirror -criteria=time,size`: copy whenever size or timestamp differ.
  Next month's `mirror_000001.tar` replaces this month's even if it is the
  same size.
- `-delete`: removes what's no longer on the host (last month's extra tar
  chunks). Excluded folders are left alone.
- `-filemask="|working-dir/; logs/"`: d2m only needs the ISC YAML, the
  tars and the marker files (see above).
- Interrupted? Run it again. Large files resume from their `.filepart`.

**rclone** (same result, more parallel):

```bat
rclone sync :sftp:/mirror/oc-mirror E:\oc-mirror --sftp-host <mirror-host> --sftp-user download ^
  --sftp-key-file C:\keys\download_ed25519 --exclude "working-dir/**" --exclude "logs/**" ^
  --transfers 2 --multi-thread-streams 4 --progress
```

**Then verify on the drive**, whichever tool you used, before it leaves:

```bat
powershell -ExecutionPolicy Bypass -File E:\oc-mirror\tools\verify-sha256sums.ps1
```

It checks every set's `SHA256SUMS` (bootstrap included), lists anything
missing or different, and refuses a set whose `STATUS` isn't OK. Exit code 0
means the drive is good to ship. On the disconnected side, `d2m-push.sh`
checks the checksums again before uploading anything.

### Monthly snapshots

Quay has no safe way to prune oc-mirror content in place. Images carry
digest-derived tags, so age- or count-based auto-pruning deletes images still
in use, and `oc-mirror delete` removes digests that other sets in the same
path may share. So each monthly sync goes to **its own path** inside one
Quay org, and cleanup means deleting a whole old path:

| Snapshot | Registry path | Role |
| --- | --- | --- |
| this month | `quay.lab.example.com/openshift/mirror-2026-12` | current |
| last month | `quay.lab.example.com/openshift/mirror-2026-11` | fallback / rollback |
| older | — | deleted |

Every snapshot is complete. The run wipes `working-dir/` (including
oc-mirror's `.history`) each time, so archives are full sets, never deltas.
On the disconnected side, sync the new month over the old files (`rsync
--delete` or WinSCP, as above). The previous snapshot lives on in Quay and in
its merged output under `/mirror/cluster-resources/<snapshot>/`; its files on
disk are not needed any more.

**One-time Quay setup**, for the org (e.g. `openshift`) that holds every
snapshot:

- `FEATURE_EXTENDED_REPOSITORY_NAMES: true` (snapshots are nested paths;
  oc-mirror needs it anyway).
- One **push robot**, in a team with the **Admin** role. Creator can't push
  to repositories that already exist. Its credentials go in the
  `--authfile` on the push host.
- One **read robot** for the clusters' global pull secret. It covers every
  snapshot, including the fallback during a switch.
- **Time Machine** short (e.g. 1 day). Deleted repositories only free
  storage after that window, once Quay's garbage collection runs.
- An **OAuth application** with *Administer Repositories*. Its token
  (`QUAY_TOKEN`) is what `quay-drop-snapshot.py` uses. Robots can't call
  the Quay API.
- Optionally a quota on the org: it shows current + backup together.

**Each month:**

1. Push, with last month as fallback, and apply:

   ```bash
   /mirror/oc-mirror/tools/push-all.sh quay.lab.example.com/openshift/mirror-2026-12 \
     --previous quay.lab.example.com/openshift/mirror-2026-11 --authfile /mirror/auth.json
   oc apply -f /mirror/cluster-resources/mirror-2026-12/
   ```

   The merged IDMS/ITMS list **both** paths for every source, this month
   first. With `ocp_upgrade_from` and operator `minVersion` set (see
   Upgrades), the new path already holds what clusters run. The fallback
   catches anything missed: CRI-O tries mirrors in order and pulls it from
   the old path.
2. Upgrade operators and clusters to what the new snapshot holds (see
   Upgrades).
3. Drop the fallback, then the old snapshot:

   ```bash
   /mirror/oc-mirror/tools/push-all.sh quay.lab.example.com/openshift/mirror-2026-12 --merge-only
   oc apply -f /mirror/cluster-resources/mirror-2026-12/

   export QUAY_TOKEN=...      # OAuth token, Administer Repositories
   /mirror/oc-mirror/tools/quay-drop-snapshot.py --quay https://quay.lab.example.com \
     --org openshift --prefix mirror-2026-11 --keep mirror-2026-12 --check-cluster
   # review the list, then the same command with --yes
   ```

   `quay-drop-snapshot.py` deletes every repository under the prefix
   (hundreds; the Quay UI has no bulk delete). It is a dry run without
   `--yes`. It refuses if the prefix overlaps `--keep`, or if
   `--check-cluster` finds an IDMS/ITMS mirror or CatalogSource on the
   logged-in cluster still pointing into it. Run the check against **every**
   cluster that uses this Quay. Try `--yes` on a small test prefix first:
   how nested repository names reach the delete call can differ between
   Quay versions.

**Rule:** never delete a snapshot while a cluster still runs a release or an
operator version that only that snapshot holds. A node reboot or a new node
would fail to pull.

Rollback during the transition: `oc apply -f /mirror/cluster-resources/mirror-2026-11/`.
The merged objects keep their names (`idms-oc-mirror`, `itms-oc-mirror`, the
CatalogSources), so each apply replaces the previous one in place.

### Push everything — `push-all.sh`

On the disconnected host, push every set to **one** registry path and get one
IDMS and one ITMS back:

```bash
/mirror/oc-mirror/tools/push-all.sh quay.lab.example.com/openshift/mirror-2026-12 \
  --authfile /mirror/auth.json \
  [--previous quay.lab.example.com/openshift/mirror-2026-11]   # last month as fallback
  [--quay-storage /srv/quay/storage]     # when run on the Quay host
  [--only additional-tools]              # prove the Quay side with a small set first
```

It runs `d2m-push.sh` (below) for every workspace next to `tools/` in the
connected side's run order (small sets first, `redhat` last). `bootstrap` is
skipped, since it is the registry. A failed set doesn't stop the others. A set
already pushed to the same destination with the same `SHA256SUMS` is skipped
(`--redo` forces it), so re-running after a failure only does what is left. The
probe push runs once, on the first set. The summary lists every set's result;
the exit code is non-zero if any set is missing.

At the end it runs `merge-cluster-resources.py` over every set pushed so far,
into `/mirror/cluster-resources/<snapshot>/` (outside the synced tree;
`<snapshot>` is the last part of the registry path, e.g. `mirror-2026-12`):

| File | Contents |
| --- | --- |
| `idms-oc-mirror.yaml` | one `ImageDigestMirrorSet` — every set's entries, merged by `source` |
| `itms-oc-mirror.yaml` | one `ImageTagMirrorSet` — same for tag-based images |
| `cs-*.yaml`, `cc-*.yaml` | CatalogSource / ClusterCatalog per operator catalog, as generated |
| `signature-configmap.yaml`, `updateService.yaml` | from the platform set |

Why merge: d2m writes `working-dir/cluster-resources/` per set, and every set
names its objects the same (`idms-generic-0`, `idms-operator-0`,
`itms-generic-0`, …). Applying them one set after another overwrites the
earlier sets' mirrors. Apply the merged directory instead:

```bash
oc get idms,itms            # delete per-set objects applied earlier, if any
oc apply -f /mirror/cluster-resources/mirror-2026-12/
```

Re-merge without pushing: `push-all.sh <dest> --merge-only`, or run
`tools/merge-cluster-resources.py --out <dir> <workspace>...` directly
(needs `python3-pyyaml`).

### One set — `d2m-push.sh`

```bash
/mirror/oc-mirror/tools/d2m-push.sh /mirror/oc-mirror/additional-tools \
  quay.lab.example.com/mirror --authfile /mirror/auth.json
```

Before uploading anything it checks, in seconds:

- `STATUS` is `OK` (warns on `OK-UNREHEARSED`, refuses anything else unless
  `--force`), `sha256sum -c SHA256SUMS` passes;
- a ~300 KB probe push to `<org>/oc-mirror-probe/nested/pause` succeeds —
  catches a missing org (405), a robot with Creator instead of Admin,
  `FEATURE_EXTENDED_REPOSITORY_NAMES` unset, and TLS trust;
- free space for the d2m cache (~1.05× the archives) and, with
  `--quay-storage`, for Quay.

Then it runs d2m with the **same oc-mirror build** as the connected side
(extracted from `tools/<ocp_version>/`) and the same signature profile,
retries only transient failures, and finally verifies every image in
`IMAGES.txt` exists in the registry. A re-run after an interruption skips
blobs already pushed. Cache and logs go to `../.d2m-cache/<set>` and
`../d2m-logs/` — one level above the synced `oc-mirror/` tree, so a later
`rsync --delete` cannot remove them.

Each set uses its own cache and the same ISC as m2d. The default cache is
deleted after a clean push. It only exists to resume an interrupted push, and
it is ~1.05× the archives (`--keep-cache` keeps it).

---

## Upgrades

A snapshot is everything the clusters may pull until the next one. So each
month mirrors **from what the clusters run to where they should go**, never
just "the latest":

| | Running (from) | Target (to) | Setting |
| --- | --- | --- | --- |
| Platform | `ocp_upgrade_from` | `ocp_version` | `main.yml`. The platform set mirrors the upgrade path with `shortestPath` (running release, required hops, target) |
| Operators | installed version | channel head, or `maxVersion` | `minVersion` / `maxVersion` per package in `isc/*.yaml` |

`ocp_upgrade_from` empty means "already on `ocp_version`" (one release). Clients,
installer and `oc-mirror` always follow `ocp_version`.

### Why operators need `minVersion`

A package with only a channel (`stable`, `latest`, …) mirrors **only the
channel head**. The filtered catalog then holds one bundle. OLM upgrades
along each bundle's `replaces` / `skipRange` edges, so if the head can't
replace your installed version directly and the steps in between aren't
mirrored, the Subscription has no upgrade path and gets stuck. Most Red Hat
operators have a `skipRange` that covers this, but not all of them, and
partner operators often don't. `minVersion: <installed>` mirrors everything
from the installed version to the head in that channel. That makes the
snapshot complete for the running version and for the upgrade. It costs
more images. `maxVersion` holds the target still, so `stable` doesn't move
underneath you.

### Stable channels with automatic approval

With `installPlanApproval: Automatic`, applying a new snapshot's
CatalogSource **is** the upgrade. OLM installs the new head right away, on
every cluster that gets the files. Set every Subscription to **Manual**:
applying a snapshot then only creates InstallPlans, which you approve per
operator when you mean to. InstallPlans cover a whole namespace, so in
shared namespaces (`openshift-operators`) set *all* Subscriptions to Manual,
or a pending plan holds back the others.

```bash
oc patch subscription <name> -n <ns> --type merge -p '{"spec":{"installPlanApproval":"Manual"}}'
oc get installplan -A                   # pending after a new snapshot is applied
oc patch installplan <ip> -n <ns> --type merge -p '{"spec":{"approved":true}}'
```

### The monthly loop

1. **Disconnected side, per cluster:**

   ```bash
   /mirror/oc-mirror/tools/cluster-versions.py
   ```

   It prints the running release (the `ocp_upgrade_from` value), every
   Subscription's catalog, package, channel, approval and installed version
   (each package's `minVersion`), and warnings: Automatic approval, pending
   or failed installs, and `Upgradeable=False` (which operator blocks a
   minor upgrade). It's a short text report; bring it back through whatever
   route your process allows, retyping if needed. With several clusters,
   use the lowest version per package.
2. **Connected side:** set `ocp_upgrade_from` and `ocp_version`, and in
   `isc/*.yaml` each package's `minVersion` (plus `maxVersion` where you
   pin). Run `oc_mirror_check_only=true` first: the catalog preflight
   reports a channel or package that doesn't exist. Then the full run.
3. Transfer, `push-all.sh <new path> --previous <old path>`, then apply the
   merged output (see Monthly snapshots).
4. **Upgrade operators first:** approve their InstallPlans. Then the
   platform:
   - with the OpenShift Update Service: `oc adm upgrade --to=<ocp_version>`;
   - without it: `oc adm upgrade --allow-explicit-upgrade --to-image=<new path>/openshift/release-images@sha256:<digest>`.
     The merged `signature-configmap.yaml` lets the cluster verify the
     release, so no `--force`.
5. When every cluster runs the new snapshot's versions: `push-all.sh <new
   path> --merge-only`, apply, then `quay-drop-snapshot.py` the old snapshot. Next month the running
   versions become the new `ocp_upgrade_from` / `minVersion`.

With `ocp_upgrade_from` and `minVersion` set, the new path already holds what
the clusters run. The `--previous` fallback then only catches what was
missed (an operator nobody wrote down), so keep it until step 5.

### Minor upgrades (4.20 → 4.21)

The operator catalogs stay on the **running** minor until the platform has
moved. The catalog-tag check accepts either minor while `ocp_upgrade_from`
is set.

- **Month 1:** `ocp_version: 4.21.z`, `ocp_upgrade_from: 4.20.y`. Catalogs
  stay `v4.20`. Pick operator versions that support 4.21 (`maxVersion`
  where needed). On the cluster: upgrade operators until `cluster-versions.py`
  shows no `Upgradeable=False`, then `oc adm upgrade channel stable-4.21` and
  upgrade.
- **Month 2:** catalogs move to `v4.21` in `isc/*.yaml`. Channel names
  often change between catalog versions; the preflight reports which. Set
  `ocp_upgrade_from` to the 4.21 release that's running. Point
  Subscriptions at the new channels, approve, done.

Channel moves within a minor (e.g. `stable-3.18` → `stable-3.19`) work the
same way. For one month, list both channels for the package (the old one with
`minVersion`), switch the Subscription's channel, and drop the old channel
the month after.

---

## Destroy

Confirm with the cloud’s stack token. Transfer archives off the data disk first.

**Azure** (`confirm_destroy` = `azure_resource_group`):

```bash
# Remove mirror resources; keep the resource group
ansible-playbook playbooks/destroy.yml -e confirm_destroy=rg-ocp-mirror

# Wipe the whole resource group (opt-in)
ansible-playbook playbooks/destroy.yml \
  -e confirm_destroy=rg-ocp-mirror \
  -e azure_delete_resource_group=true
```

**AWS** (`confirm_destroy` = `aws_stack_name`):

```bash
# Terminate instance + EIP + SG + key; keep the VPC
ansible-playbook playbooks/destroy.yml -e confirm_destroy=ocp-mirror

# Also delete VPC / subnet / IGW (opt-in)
ansible-playbook playbooks/destroy.yml \
  -e confirm_destroy=ocp-mirror \
  -e aws_delete_vpc=true
```

---

## Decisions

- **Dual cloud, one product path.** IaaS differs (`azure_vm` / `aws_vm` +
  discover/destroy); configure and mirror target “a RHEL host with `/mirror`”.
- **Open SSH + host hardening.** Third parties need to pull archives off this
  host, so the NSG/SG defaults to `0.0.0.0/0`. Mitigation is key-only SSH
  (password auth disabled, `AllowUsers` locked to the admin user and
  `download`), fail2ban on sshd (soft defaults — agents offer many keys and
  each counts as a failure), and firewalld. All keys live in the vault:
  operators in `vault_admin_ssh_public_keys`, partners in
  `vault_download_ssh_public_keys`. Tune `ssh_max_auth_tries` /
  `fail2ban_sshd_*` in `inventory/group_vars/all/main.yml`.
- **One data disk, three redirects.** oc-mirror's per-ISC caches
  (`oc_mirror_cache_dir/<isc>/`), rootless podman storage (`podman_storage_dir`),
  and `TMPDIR` (`mirror_tmpdir`) each fill a small filesystem silently and fail
  with a misleading error. All three default under `mirror_root` (`/mirror`) on
  the data disk.
- **One ISC → one cache, one workspace, one d2m namespace.** oc-mirror v2 does
  not safely share state across ImageSetConfigurations. Connected side: per-ISC
  `--cache-dir` and `file://` workspace (already how `run-mirror.sh` runs).
  Disconnected side: same ISC, fresh cache for that set; all sets push to one
  registry path, and their IDMS/ITMS are merged into one of each afterwards.
- **fuse-overlayfs for podman.** Native rootless overlay fails its metacopy
  check on this XFS volume. Set before podman's first run as the user, since
  changing graphroot later requires `podman system reset`.
- **Disk identity is cloud-specific.** Azure uses LUN symlinks; AWS picks the
  largest non-root disk via `lsblk` (Nitro maps `/dev/sdf` to `nvme*`). Never
  format by `/dev/sdX` guess.
- **No sigstore attachments on `registry.connect.redhat.com`.** Partner images
  there usually lack `….sig` tags. oc-mirror still tries to read them and fails
  with `reading signatures: … name unknown` while plain `skopeo copy` works.
  `host_base` drops
  `~/.config/containers/registries.d/registry.connect.redhat.com.yaml` with
  `use-sigstore-attachments: false` for that registry only — Red Hat's own
  registries keep signature mirroring.
- **`auth.json` built, not logged into.** Deterministic and idempotent, then
  validated separately against a real image per registry. Always passed with
  `--authfile`, so a stray interactive `podman login` cannot shadow it.
- **Group-shared tree.** setgid + default ACL, `umask 022` during the run
  (the umask oc-mirror requires; 002 makes it warn on every call), then a
  per-set `chmod`/`setfacl` reconcile so `download` can read `working-dir/`
  (oc-mirror often creates 0600 files that blank the ACL mask).
- **Check everything before pulling anything.** Phase A dry-runs and
  inspects every image of every selected set first. Image-level faults
  (deleted tags, missing related images, auth gaps, missing platforms) cost
  minutes, not a failed multi-hour run.
- **Retry only what a retry can fix.** oc-mirror's per-image error file is
  kept and classified; deterministic failures stop the set immediately with a
  complete list instead of five identical attempts.
- **Prove the archive before shipping it.** The rehearsal d2m on the connected
  side catches an incomplete archive where re-running m2d is cheap; `IMAGES.txt`
  lets the disconnected side prove every image landed in Quay.
- **One oc-mirror build end to end.** Pinned to `ocp_version`'s clients
  tarball (not `latest`) and shipped across the gap; `d2m-push.sh` uses it.
- **Stable public address.** Azure static PIP / AWS Elastic IP survive
  stop/start — reclaim cost between runs and keep the same SSH target.

## License

Copyright 2026 Red Hat Consulting Services. Licensed under the Apache License 2.0;
see [LICENSE](LICENSE) and [NOTICE](NOTICE).
