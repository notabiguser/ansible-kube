# ansible-kuber

Build a Kubernetes lab on Debian 13 with Ansible and kubeadm. The
[example inventory](inventory/hosts.ini.example) has three control plane nodes
with stacked etcd and three workers. kube-vip provides a stable API address.
Cilium connects pods and kube-proxy handles Services.

All six VMs share one Proxmox host. If that host goes down, so does the cluster.
In a smaller lab, keep at least two workers to test workload availability
during a drain.

## Before you start

- Install Python 3.14 on the controller and check that you can SSH into each VM.
- Use Debian 13 amd64 with Python 3 on each node. The SSH user needs passwordless
  sudo. Each VM in the example has 4 vCPUs, 4 GiB of RAM and 20 GiB of disk.
- Reserve an unused virtual IP (VIP) on the network shared by the control planes.
  Keep the node, pod and Service networks separate.
- Make sure the nodes can reach the Debian and Kubernetes package repositories,
  GitHub releases and the container registries.

For the example infrastructure, [ansible-proxmox](https://github.com/notabiguser/ansible-proxmox)
prepares the host and [terraform-proxmox](https://github.com/notabiguser/terraform-proxmox)
creates the VMs. You can also supply your own Debian VMs.

## Install

Run these commands from the repository root on the controller.

```bash
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
ansible-galaxy collection install -r requirements.yml
cp inventory/hosts.ini.example inventory/hosts.local.ini
```

1. Edit `inventory/hosts.local.ini` with your SSH user and VM addresses. The first
   host in `kube_control_planes` initializes the cluster. Git ignores the local inventory.
2. Review [group_vars/kube_cluster.yml](group_vars/kube_cluster.yml). Set
   `kube_vip_address` to your reserved VIP and check the network ranges. Set
   `kube_vip_interface` per control plane if the default interface is unsuitable.
3. Check that the VM hostnames are unique. Set `kube_node_name` per host to
   override the name Kubernetes uses.

```bash
ansible-playbook install_kuber.yml
```

Ansible validates the inventory, prepares [containerd 1.7](https://packages.debian.org/trixie/containerd)
and installs the pinned Kubernetes packages. It initializes the first control
plane, installs Cilium, joins the remaining control planes one at a time, then
joins workers and checks cluster health.

Use the complete inventory for installation, verification and reset. To add
a worker, add its address to `kube_workers` and rerun the install playbook.

## Verify

```bash
ansible-playbook verify.yml
```

Verification checks node roles, readiness, Kubernetes versions, Cilium, CoreDNS,
kube-proxy and the API through both the VIP and each control plane. To also
test DNS and pod traffic with temporary workloads, run
`ansible-playbook verify.yml -e kube_verify_connectivity=true`.

On the first control plane, the SSH user can inspect the nodes with
`kubectl --kubeconfig="$HOME/.kube/ansible-kuber.conf" get nodes -o wide`.
See [local access](docs/operations.md#local-access) to use kubectl or
[Flux](https://github.com/notabiguser/flux-infra-layer) from the controller.

## Maintenance

Back up cluster and application data before maintenance. Choose a newer patch
in the current minor release or a version from the next minor release.

This example upgrades Kubernetes from `1.36.7` to `1.36.8`. Skip it if your
cluster already runs `1.36.8` or later.

```bash
ansible-playbook upgrade_kuber.yml -e kube_upgrade_version=1.36.8
```

Rerunning `upgrade_kuber.yml` with the same target still drains nodes and
restarts kubelet. Use the same target to
[resume an interrupted upgrade](docs/operations.md#kubernetes-upgrade-recovery).

After a successful upgrade, set `kube_version` in `group_vars/kube_cluster.yml`
to the new version and run `ansible-playbook verify.yml`.
Upgrade [Cilium separately](docs/operations.md#cilium-upgrades).

**Reset destroys the cluster.** Review [what reset removes](docs/operations.md#reset-boundaries)
and confirm the target inventory before running this command on a disposable lab.

```bash
ansible-playbook reset_kuber.yml -e kube_reset_confirm=true
```

## Development

```bash
ansible-lint --offline .
python3 -m unittest discover -s tests -v
```

The [testing guide](docs/testing.md) covers local checks and disposable VM
tests. `make help` lists optional shortcuts.

## License

Licensed under [MIT](LICENSE).
