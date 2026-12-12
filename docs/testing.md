# Testing and acceptance

Run the local checks before changing a cluster. Use disposable VMs for the
live scenarios and record results against the revision you tested.

## Local checks

Install [the development dependencies](../requirements-dev.txt) and the
collection versions in [requirements.yml](../requirements.yml). Run these
commands from the repository root or use `make check`.

```bash
ansible-lint --offline .
python3 -m unittest discover -s tests -v
```

The tests run the playbooks against simulated hosts. A connection plugin
blocks real host access. The suite checks join order, credential handling,
node identity and roles, upgrade recovery and reset confirmation. Live checks
are still needed for package downloads, kubeadm, networking and VIP failover.

## Disposable VM acceptance procedure

Use fresh Debian 13 amd64 VMs. Start with three control planes and at least
one worker. Add a second worker before testing uninterrupted workload service
during a worker drain. Use dedicated addresses and an unused API VIP.

For each run, record the Git revision, Debian image/build, kernel, controller
Python and Ansible versions, containerd version, Kubernetes version, kube-vip
version, Cilium version, node resources, network layout and test date.

- [ ] Run `ansible-playbook install_kuber.yml`, then `ansible-playbook verify.yml`.
  Confirm every inventory node has the expected role, reports the configured
  version and becomes Ready.
  Confirm kube-vip uses `admin.conf` after bootstrap and all system workloads
  reach their expected availability. Confirm the user receives
  `~/.kube/ansible-kuber.conf` without replacing an existing `~/.kube/config`.
- [ ] Run installation again with the same inputs. Check for unexpected
  package replacements, runtime restarts or duplicate joins.
- [ ] Run `ansible-playbook verify.yml -e kube_verify_connectivity=true` and
  record the Cilium test result. Confirm pod DNS and service communication.
- [ ] Add a fresh worker to the inventory, rerun installation,
  and verify that the new node joins without disrupting existing nodes.
- [ ] Select an available later patch in the same minor, run
  `upgrade_kuber.yml` with the exact target, and verify every node's package,
  API-reported kubelet version and readiness.
- [ ] Review the release notes and select the next supported minor. Confirm
  the first control plane upgrades first and all control planes are healthy
  before workers upgrade.
- [ ] Interrupt an upgrade after package installation but before the node is
  uncordoned. Diagnose the node, rerun the same target and record the result.
- [ ] Block a drain with a PodDisruptionBudget.
  Confirm drain times out, later nodes are not upgraded, package holds are
  retained/restored, and the failed node is not uncordoned automatically.
- [ ] Observe API requests through the VIP, stop the VM
  holding it, and record the interruption and reassignment. Restore the VM and
  verify the cluster again. This tests VM failure tolerance on the shared host.
- [ ] On the disposable lab, run `ansible-playbook reset_kuber.yml` without
  confirmation and verify it stops before changing any hosts. Then run
  `ansible-playbook reset_kuber.yml -e kube_reset_confirm=true`. Confirm
  workers reset first and the first control plane resets last. Inspect residual
  Cilium and kube-proxy state and check unrelated kubeconfigs were preserved.
  Record any manual cleanup, reinstall and rerun verification.

The Kubernetes control plane and application workloads have different failure
domains. One hypervisor remains a single point of failure. A single worker
cannot demonstrate redundant workload scheduling.

## Results record

Replace pending entries only after performing the relevant checks. Attach
sanitized logs or a short recording. Exclude kubeconfigs, tokens and private keys.

| Scenario | Revision and versions | Date | Result/evidence |
| --- | --- | --- | --- |
| Fresh install and rerun | Pending | Pending | Not run |
| Cilium connectivity | Pending | Pending | Not run |
| Patch/minor upgrade | Pending | Pending | Not run |
| Interrupted upgrade recovery | Pending | Pending | Not run |
| VIP failover | Pending | Pending | Not run |
| Reset and reinstall | Pending | Pending | Not run |
