# ansible-kubernetes

Ansible playbooks for HA Kubernetes on Proxmox

- 3 control planes and 1 worker on Ubuntu 26.04
- kube-vip keeps the API on `192.168.1.100`
- Cilium without kube-proxy
- local-path-provisioner for volumes
- VMs are made with [terraform-proxmox](https://github.com/notabiguser/terraform-proxmox), Proxmox is set up with [ansible-proxmox](https://github.com/notabiguser/ansible-proxmox)

### Usage

Edit `inventory/hosts.ini` and `group_vars/kube_cluster.yml`

```bash
ansible-galaxy collection install -r requirements.yml
ansible-playbook install_kuber.yml
```

kubectl is set up for the `ubuntu` user on control-plane-1

### Upgrade

Change `kube_version` to the next minor version and run:

```bash
ansible-playbook upgrade_kuber.yml
```

Upgraded nodes are skipped

### Reset

```bash
ansible-playbook reset_kuber.yml
```

### Notes

The signing key is in `roles/node/files`
