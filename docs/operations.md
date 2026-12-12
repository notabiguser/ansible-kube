# Operations and recovery

Use the inventory that created the cluster. Keep node names, the API VIP,
`kube_pod_cidr`, `kube_service_cidr` and `kube_dns_domain` stable on reruns.
Pass `-i path/to/inventory.ini` to select a different inventory file.
Only the upgrade playbook supports selecting individual hosts with `--limit`.

## Local access

The installer saves the administrator kubeconfig as `~/.kube/ansible-kuber.conf`
on the first control plane and preserves the user's existing `~/.kube/config`.
This file grants cluster administrator access. To use it on the controller,
replace the example SSH destination with your first control plane.

```bash
mkdir -p artifacts
chmod 700 artifacts
scp debian@192.168.1.101:.kube/ansible-kuber.conf artifacts/admin.kubeconfig
chmod 600 artifacts/admin.kubeconfig
KUBECONFIG=artifacts/admin.kubeconfig kubectl config get-contexts
KUBECONFIG=artifacts/admin.kubeconfig kubectl get nodes -o wide
```

The controller needs a route to the API VIP. For Flux, use the downloaded
kubeconfig and the context listed by `kubectl config get-contexts`.

## Diagnosing a failed installation

Check services and recent errors on the affected node.

```bash
sudo systemctl status containerd kubelet
sudo journalctl -u containerd -u kubelet --since '-15 minutes'
```

If containerd reports `container.Runtime.Name must be set`, check that the
`runc` runtime in `/etc/containerd/config.toml` has
`runtime_type = "io.containerd.runc.v2"`. The Debian configuration also sets
`SystemdCgroup = true` and points to Cilium's binaries in `/opt/cni/bin`.

On a reachable control plane, inspect the nodes and system pods.

```bash
sudo kubectl --kubeconfig=/etc/kubernetes/admin.conf get nodes -o wide
sudo kubectl --kubeconfig=/etc/kubernetes/admin.conf get pods -A -o wide
```

If the local API responds but the VIP fails, check the selected interface
and kube-vip pod. During [bootstrap](https://kube-vip.io/docs/installation/static/),
kube-vip uses `super-admin.conf`. The playbook switches it to `admin.conf`
after initialization.

Ansible skips `kubeadm init` when `/etc/kubernetes/admin.conf` exists and checks
the API, cluster configuration, registration and add-ons. If initialization
stopped midway, preserve the certificates and etcd data. Identify the failed
[kubeadm phase](https://kubernetes.io/docs/reference/setup-tools/kubeadm/kubeadm-init/#using-init-phases-with-kubeadm)
before resuming it. For a failed join, check that the node name and role match
the inventory before retrying.

## Kubernetes upgrade recovery

Review the [kubeadm upgrade guide](https://kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-upgrade/)
and check runtime and Cilium compatibility before choosing a target. The
playbook rejects downgrades and skipped minor releases. It upgrades the first
control plane, the other control planes, then workers, one node at a time.

If an upgrade fails after a drain, the node stays cordoned, so Kubernetes
will keep new workloads off it. Ansible restores the package holds. Check the
kubelet journal and the cluster state, fix the failure and rerun the same
`kube_upgrade_version`.

Even when the target packages are installed, reruns reconcile the configuration,
restart kubelet and wait for the node to be Ready at the target version.
Successful runs uncordon all selected nodes, including any you cordoned manually.

The first control plane records a completed `kubeadm upgrade apply` in the
`ansible-kuber/cluster-upgrade-version` node annotation. Reruns check this
marker and the cluster configuration before repeating that step.

With `--limit`, later control planes require the first one to have reached
the target. Workers require all control planes to have reached it. Keep those
API endpoints reachable.

If drain reports a PodDisruptionBudget or local `emptyDir` constraint, resolve
the workload/capacity issue before retrying. The playbook does not force eviction
or opt into deleting that local data.

## Cilium upgrades

Cilium is a cluster networking component with its own compatibility and upgrade
rules. The installer checks the agent version and leaves upgrades to the operator.

1. Read the [Cilium upgrade guide](https://docs.cilium.io/en/stable/operations/upgrade/)
   and check Kubernetes, kernel and CLI compatibility for both versions.
2. Record the installed chart values and version. Upgrade through consecutive
   minor releases, completing the target release's required preflight checks.
   Preserve the existing IPAM and datapath choices. Set `upgradeCompatibility`
   in the reviewed values when the upstream guide requires it.
3. Use Helm on the controller with the local kubeconfig. Export the current
   non-default values and check the target chart for renamed or removed settings.

```bash
helm --kubeconfig artifacts/admin.kubeconfig get values cilium \
  --namespace kube-system -o yaml > artifacts/cilium-values.previous.yaml
cp artifacts/cilium-values.previous.yaml artifacts/cilium-values.reviewed.yaml
```

4. Review `artifacts/cilium-values.reviewed.yaml` and replace the example
   version below with your target.

```bash
CILIUM_TARGET=1.20.4
helm --kubeconfig artifacts/admin.kubeconfig upgrade cilium \
  oci://quay.io/cilium/charts/cilium --namespace kube-system \
  --version "$CILIUM_TARGET" --values artifacts/cilium-values.reviewed.yaml \
  --wait --timeout 5m
```

Avoid `--reuse-values` when changing chart versions because it can omit new
defaults and break rendering.

5. Set `cilium_version` in `group_vars/kube_cluster.yml` to the installed version
   and run `ansible-playbook verify.yml -e kube_verify_connectivity=true`. Retain sanitized test
   results with the maintenance record.

New installations use Kubernetes IPAM and retain kube-proxy. The installer
stops if it finds incompatible settings, such as Cilium's cluster-pool IPAM.
Plan a separate migration or rebuild a disposable lab to change networking modes.

## Reset boundaries

Reset requires the complete inventory and explicit confirmation. Review
`ansible-playbook reset_kuber.yml --list-hosts` first. Only proceed on a
disposable cluster with `ansible-playbook reset_kuber.yml -e kube_reset_confirm=true`
or `make reset CONFIRM=true`.

Reset starts with workers, then processes the additional control planes one at
a time, leaving the first control plane for last. It invokes `kubeadm reset` when
kubeadm is installed and removes the managed kubeadm configuration, the project's
Cilium CNI configuration files, and the user's `~/.kube/ansible-kuber.conf` file.
It preserves installed packages, containerd, unrelated CNI configuration and
other kubeconfigs. Legacy `~/.kube/config` files created by older repository
versions are preserved. Remove or update obsolete cluster entries separately.

Cilium BPF state, network links/routes and kube-proxy rules can remain after
reset. The playbook does not flush all host firewall rules or broadly delete
network interfaces. Advanced host reuse may require Cilium's documented
[post-uninstall cleanup](https://docs.cilium.io/en/stable/cmdref/cilium-dbg_post-uninstall-cleanup/)
after the agent has been uninstalled. Review its scope before running it.

Record and perform the [reset/reinstall acceptance test](testing.md) on disposable
VMs before relying on host reuse. For an unknown or heavily modified network
state, recreating the lab VMs gives a known starting point.
