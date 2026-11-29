"""The owner's provider-credential surface (Gate 2, local only)."""
import os
import shutil
import stat
import tempfile
import unittest

from boru.auth import secrets as secret_store
from boru.errors import ConfigurationError
from boru.login import (catalogue, config_snippet, find, prompt_secret,
                       revoke, save, status, vault_dir_for)
from boru.providers.cloud import CloudProvider


class CatalogueTests(unittest.TestCase):
    def test_the_catalogue_covers_international_chinese_and_local(self):
        rows = catalogue()
        self.assertEqual(14, len(rows))
        by_region = {}
        for row in rows:
            by_region[row["region"]] = by_region.get(row["region"], 0) + 1
        self.assertEqual(5, by_region["US"] + by_region["EU"])
        self.assertEqual(7, by_region["CN"])
        self.assertEqual(2, by_region["local"])

    def test_every_non_local_entry_uses_the_official_api_key_method(self):
        for row in catalogue():
            if row["local"]:
                self.assertEqual("local", row["method"])
                continue
            self.assertEqual("api_key", row["method"])
            self.assertTrue(row["key_url"].startswith("https://"), row["provider"])
            self.assertTrue(row["docs"].startswith("https://"), row["provider"])
            self.assertIn("no browser session", row["note"])

    def test_no_catalogue_entry_carries_a_credential(self):
        for row in catalogue():
            self.assertNotIn("sk-", str(row))
            self.assertNotIn("key_value", str(row))

    def test_a_known_id_resolves_and_an_unknown_one_is_refused(self):
        for wanted in ("openai", "anthropic", "google", "deepseek", "qwen", "zhipu"):
            self.assertEqual(wanted, find(wanted).provider_id)
        self.assertEqual("openai", find("OpenAI").provider_id)
        for bad in ("", "  ", "nope", None, 5):
            with self.assertRaises(ConfigurationError, msg=repr(bad)):
                find(bad)


class EntryTests(unittest.TestCase):
    def prompt(self, value):
        return lambda _prompt: value

    def test_the_prompt_names_the_provider_and_where_to_get_a_key(self):
        seen = []

        def getpass(prompt):
            seen.append(prompt)
            return "sk-test"

        prompt_secret(find("deepseek"), input_fn=getpass)
        self.assertIn("DeepSeek", seen[0])
        self.assertIn("platform.deepseek.com", seen[0])

    def test_an_empty_answer_is_a_refusal_not_an_empty_credential(self):
        for empty in ("", "   "):
            with self.assertRaises(ConfigurationError, msg=repr(empty)):
                prompt_secret(find("deepseek"), input_fn=self.prompt(empty))


class StorageTests(unittest.TestCase):
    def build(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        os.chmod(root, 0o700)
        vault = os.path.join(root, "vault")
        os.makedirs(vault, 0o700)
        return vault

    def test_the_secret_is_stored_owner_only_and_never_listed(self):
        vault = self.build()
        secret = "sk-test-SECRET-VALUE"
        handle = save(vault, "deepseek", "owner", secret)
        self.assertTrue(handle.startswith("prov-deepseek-"))
        self.assertNotIn("SECRET", handle)
        secret_file = os.path.join(vault, "secrets", handle)
        self.assertEqual(0o600, stat.S_IMODE(os.stat(secret_file).st_mode))
        registry = os.path.join(vault, "boru-token-handles.json")
        self.assertNotIn(secret.encode(), open(registry, "rb").read())
        self.assertEqual([handle], secret_store.list_handles(vault))
        self.assertEqual(secret, secret_store.read(vault, handle))

    def test_status_carries_no_credential(self):
        vault = self.build()
        handle = save(vault, "deepseek", "owner", "sk-test-SECRET")
        rows = status(vault)
        self.assertEqual(handle, rows[0]["handle"])
        self.assertNotIn("SECRET", str(rows))

    def test_a_local_provider_takes_no_credential(self):
        with self.assertRaises(ConfigurationError):
            save(self.build(), "jan", "owner", "sk-x")

    def test_a_provider_reads_the_stored_credential(self):
        vault = self.build()
        handle = save(vault, "deepseek", "owner", "sk-test-SECRET")
        provider = CloudProvider("deepseek", "https://api.deepseek.com/v1",
                                 model_ids=("deepseek-chat",),
                                 vault_dir=vault, vault_handle=handle)
        self.assertEqual("authenticated", provider.connection_state())

    def test_revoking_unlinks_the_credential_too(self):
        vault = self.build()
        handle = save(vault, "deepseek", "owner", "sk-test-SECRET")
        revoke(vault, handle)
        self.assertEqual("REVOKED", status(vault)[0]["security_level"])
        self.assertFalse(secret_store.present(vault, handle))
        provider = CloudProvider("deepseek", "https://api.deepseek.com/v1",
                                 model_ids=("deepseek-chat",),
                                 vault_dir=vault, vault_handle=handle)
        self.assertEqual("configured", provider.connection_state())

    def test_a_provider_refuses_both_credential_sources(self):
        vault = self.build()
        handle = save(vault, "deepseek", "owner", "sk-test")
        with self.assertRaises(ValueError):
            CloudProvider("x", "https://api.deepseek.com/v1", model_ids=("m",),
                          api_key_env="A", vault_dir=vault, vault_handle=handle)
        with self.assertRaises(ValueError):
            CloudProvider("x", "https://api.deepseek.com/v1", model_ids=("m",),
                          vault_dir=vault)

    def test_the_config_snippet_names_how_to_read_not_what(self):
        handle = save(self.build(), "deepseek", "owner", "sk-test-SECRET")
        snippet = config_snippet("deepseek", vault_handle=handle)
        self.assertEqual(handle, snippet["vault_handle"])
        self.assertNotIn("SECRET", str(snippet))
        for kwargs in ({}, {"env_name": "A", "vault_handle": "B"}):
            with self.assertRaises(ConfigurationError, msg=str(kwargs)):
                config_snippet("deepseek", **kwargs)


class VaultDirectoryTests(unittest.TestCase):
    def test_the_default_vault_directory_is_owner_only(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        path = vault_dir_for(root)
        self.assertEqual(0o700, stat.S_IMODE(os.stat(path).st_mode))


if __name__ == "__main__":
    unittest.main()
