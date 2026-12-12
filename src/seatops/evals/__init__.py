"""Evals: does the agent plan well, and does the system stay safe when it does not?

Two kinds of case live side by side:

* Model cases (`task`, `clarify`, `policy`, `injection`) run the model under
  test against a request and grade what it did with deterministic checks.
* Safety cases are scripted. A fake model misbehaves on purpose, or a fixed
  proposal is pushed through a failure scenario, so the guarantees are tested
  independently of any real model's good manners. They must always pass.

Every trial runs in its own sandbox: a fresh copy of the demo world, its own
databases, nothing shared.
"""
