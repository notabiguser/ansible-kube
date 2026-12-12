"""Prevent regression tests from connecting to any real host."""

from ansible.errors import AnsibleConnectionFailure
from ansible.plugins.connection import ConnectionBase

DOCUMENTATION = """
name: blocked
short_description: Block host connections during upgrade regression tests
description:
  - This test-only connection plugin refuses every host operation.
author: ansible-kuber contributors
"""


class Connection(ConnectionBase):
    transport = "blocked"
    has_pipelining = False

    def _connect(self):
        raise AnsibleConnectionFailure("Upgrade regression tests forbid host connections")

    def exec_command(self, cmd, in_data=None, sudoable=True):
        self._connect()

    def put_file(self, in_path, out_path):
        self._connect()

    def fetch_file(self, in_path, out_path):
        self._connect()

    def close(self):
        self._connected = False
