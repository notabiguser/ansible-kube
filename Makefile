INVENTORY ?= inventory/hosts.local.ini
ANSIBLE_PLAYBOOK ?= ansible-playbook
EXTRA_ARGS ?=
CONFIRM ?= false

.PHONY: help deps lint test check install verify upgrade reset

help:
	@echo "deps             Install pinned controller dependencies and collections"
	@echo "check            Run lint and local regression tests"
	@echo "install          Install the configured cluster"
	@echo "verify           Check the configured cluster"
	@echo "upgrade VERSION=x.y.z  Upgrade to an exact Kubernetes version"
	@echo "reset CONFIRM=true     Destroy the configured cluster"
	@echo "Override INVENTORY and EXTRA_ARGS when needed."

deps:
	python3 -m pip install -r requirements-dev.txt
	ansible-galaxy collection install -r requirements.yml

lint:
	ansible-lint --offline .

test:
	python3 -m unittest discover -s tests -v

check: lint test

install:
	$(ANSIBLE_PLAYBOOK) -i "$(INVENTORY)" install_kuber.yml $(EXTRA_ARGS)

verify:
	$(ANSIBLE_PLAYBOOK) -i "$(INVENTORY)" verify.yml $(EXTRA_ARGS)

upgrade:
	@test -n "$(VERSION)" || { echo "Set VERSION to an exact x.y.z target." >&2; exit 1; }
	$(ANSIBLE_PLAYBOOK) -i "$(INVENTORY)" upgrade_kuber.yml -e "kube_upgrade_version=$(VERSION)" $(EXTRA_ARGS)

reset:
	$(ANSIBLE_PLAYBOOK) -i "$(INVENTORY)" reset_kuber.yml -e "kube_reset_confirm=$(CONFIRM)" $(EXTRA_ARGS)
