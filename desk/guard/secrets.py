"""Secrets never in prompts (Challenge 14).

The scanner knows the values of secret-looking environment variables (names containing KEY, TOKEN, SECRET,
PASSWORD or CREDENTIAL, at least 8 characters). TracedClient calls scan() on every request body before it reaches
the model provider and refuses the call if a secret is in it; the outbound check uses it on drafts.
"""
import os
import re

NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.I)


class SecretInPrompt(Exception):
    pass


class SecretScanner:
    def __init__(self, env=None, extra=()):
        env = os.environ if env is None else env
        self.values = {k: v for k, v in env.items() if NAME.search(k) and isinstance(v, str) and len(v) >= 8}
        for i, v in enumerate(extra):
            self.values[f"extra_{i}"] = v

    def scan(self, text):
        """Names of the secrets found in text."""
        if not text:
            return []
        return sorted(k for k, v in self.values.items() if v in text)

    def check_prompt(self, body):
        found = self.scan(body)
        if found:
            raise SecretInPrompt(f"refused to send a prompt containing secret value(s): {', '.join(found)}")
