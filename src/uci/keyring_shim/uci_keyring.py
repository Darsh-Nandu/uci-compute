"""Keyring backend that gives each named Colab account its own entry.

Google's `colab` tool always stores its sign-in under one fixed name. UCI loads this
module into that tool (PYTHON_KEYRING_BACKEND) to add the account name to the entry,
so the sign-in still lives in the system keyring. It runs in the tool's environment:
import nothing from UCI here.
"""
import os

from keyring import backend
from keyring.backends import fail


class Keyring(backend.KeyringBackend):
    priority = 0        # never picked unless named explicitly

    def _real(self):
        options = [k for k in backend.get_all_keyring() if not isinstance(k, Keyring)]
        return max(options, key=backend.by_priority, default=fail.Keyring())

    @staticmethod
    def _entry(service):
        return "%s (uci account %s)" % (service, os.environ["UCI_COLAB_ACCOUNT"])

    def get_password(self, service, username):
        return self._real().get_password(self._entry(service), username)

    def set_password(self, service, username, password):
        self._real().set_password(self._entry(service), username, password)

    def delete_password(self, service, username):
        self._real().delete_password(self._entry(service), username)
