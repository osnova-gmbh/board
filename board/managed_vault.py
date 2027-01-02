"""Resolve Board secret references with the container's user-assigned identity."""
import os
import re

from . import fleet_secrets


class ManagedVault:
    def __init__(self, vault: str) -> None:
        self.name = vault.lower()

    def get(self, secret_name: str) -> fleet_secrets.Secret:
        if (self.name != os.environ.get("BOARD_MANAGED_VAULT", "").lower()
                or not re.fullmatch(r"[a-z][a-z0-9-]{1,22}[a-z0-9]", self.name)
                or "--" in self.name or not fleet_secrets.SECRET_NAME_RE.fullmatch(secret_name)):
            raise fleet_secrets.FleetSecretsError("reference outside the managed vault configuration")
        client_id = os.environ.get("AZURE_CLIENT_ID")
        if not client_id or not os.environ.get("IDENTITY_ENDPOINT") or not os.environ.get("IDENTITY_HEADER"):
            raise fleet_secrets.FleetSecretsError("container identity configuration is incomplete")

        # Keep the optional SDK out of local controller startup. Never surface response bodies or headers.
        try:
            from azure.identity import ManagedIdentityCredential
            from azure.keyvault.secrets import SecretClient
        except ImportError:
            raise fleet_secrets.FleetSecretsError("install the managed-identity extra") from None
        try:
            with ManagedIdentityCredential(client_id=client_id) as credential, SecretClient(
                vault_url=f"https://{self.name}.vault.azure.net", credential=credential,
                connection_timeout=5, read_timeout=10, retry_total=1,
            ) as client:
                value = client.get_secret(secret_name).value
        except Exception as exc:
            raise fleet_secrets.FleetSecretsError(f"managed vault lookup failed ({type(exc).__name__})") from None
        if not value:
            raise fleet_secrets.FleetSecretsError("managed vault returned an empty secret")
        return fleet_secrets.Secret(value)
