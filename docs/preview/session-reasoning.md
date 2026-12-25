# Session reasoning effort (preview)

The builtin OpenAI-compatible Chat Completions adapter sends the documented
[`reasoning_effort` field](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).
Support and defaults vary by **endpoint, API and model**. A models-list result is not a declaration.
An operator who verified the exact endpoint/model can enable only its supported values:

```toml
[llm.reasoning_efforts_by_model]
"builtin/example-model" = ["low", "high"]
```

Use the actual canonical catalog ID instead of the example. Restart after changing capabilities.
Without explicit configuration, in mock/module mode or with a malformed declaration, the list is empty.
There is no guessed default, background provider probe, credential request or fallback retry at another effort.

After attaching, call `session/reasoning.get` with `session_id`. It returns the same ID, current
effective `model_id` (null when unresolved), `options`, `effort` (null = provider default), and
`effective_at: "next_turn"`. Only offer server-returned options. To set/clear, call
`session/reasoning.set` with the exact same session and model ID, plus `effort` (string or null).
Both reads and writes require the same live paired UI grant and current attachment. A read-only browser grant cannot claim that proof.
A current writable attachment is required for changes; browser calls require the current double-submit `csrf`.
Refetch after acknowledgement. If the model/attachment changes or a response is lost, do not resubmit.
Old cores without these methods have no such control.

The selection is stored per session and bound to one exact model; explicitly setting or clearing the
session model resets its effort. At dequeue, snapshot the validated setting along with the model;
all provider calls of that running turn use it. Null omits the provider field altogether. An idle
session selection survives reopening its SQLite store. This does not record or expose reasoning text.
