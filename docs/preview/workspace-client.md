# Desktop/Web preview: workspace collections and inference settings

This paired Core and Client source candidate adds ten opt-in C-05 1.17 methods. It does not change the release UI, migrate private chat data or require new credentials. A compatible Client selects the preview; absence of the new methods means unsupported, not demo data. The two capabilities are independent:

* [Workspace membership, visibility, selection and explicit assistant-document capture](../rfc/preview-workspace-collections.md)
* [Model-specific reasoning options, operator configuration and next-turn behavior](session-reasoning.md)

## Offline acceptance

In a clean Core checkout with the pinned development dependencies already available, run:

```sh
PYTHONPATH=core:sdk/python python tools/check_contracts.py
PYTHONPATH=core:sdk/python python -m pytest -q core/tests/model/test_session_reasoning.py core/tests/session/test_workspaces.py
```

The fixtures use temporary SQLite databases, scripted providers and synthetic UI principals. Workspace tests traverse the actual in-process ASGI browser WebSocket entry, not a deployed service. No real model API, installer, user data, live account, Windows compositor or IME is exercised. The stock beta.1 Core lacks these additive features; pair the exact Client and Core trees for the tests. Do not change a production deployment to evaluate this preview.
