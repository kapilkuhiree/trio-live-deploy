"""TRIO ops agent - a phone-first operator assistant for the trading server.

Design rules (deliberate, do not relax without thinking):

* stdlib only - no pip installs, nothing to rebuild, survives a venv change.
* runs as the unprivileged ``agent`` user; the only privileged things it can
  do are the exact commands listed in /etc/sudoers.d/trio-agent.
* never touches the broker. Orders, arming and flattening all go through the
  existing ``trio-*`` operator scripts, which keep their own checks.
* destructive tools need an explicit ``YES`` from the allow-listed chat, and
  the YES is bound to a stored pending row - the model cannot invent it.
* slash commands answer without any LLM provider, so the bot stays useful
  with zero API keys configured.
"""

__version__ = "1.0.0"
