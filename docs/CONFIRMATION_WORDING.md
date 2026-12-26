# Confirmation wording

Status: built, not yet tried on the test install. Design decided on 10 November 2026; the four open points were settled on 26 December 2026 (see [Rulings](#rulings)).

## The problem

Pepa holds any action on an entity without the `reverse` label (on the entity or its device) and asks a yes-or-no question first. Code decides whether the answer is a yes ([`confirmation.py`](../custom_components/pepa_sensory_arm_house/confirmation.py)), but the language model writes the question, and before this check nothing read it. On the test install, the model had:

- asked in English on the Spanish assistant;
- said "I have sent the command" or "The Office Fan is turning off" about an action that was only held;
- said it "was unable" to do something that was waiting for a yes;
- used the internal term "not reversible".

The gate held every time. The person, however, was told something untrue, or was asked something they may not have understood.

## The goal

The person never says yes to something they did not understand, and never believes a held action already happened.

The model keeps its own voice. Code holds it to the facts: it reads the model's question before the person hears it, and if the question is not clean, the held action is cancelled.

The check is in [`question_check.py`](../custom_components/pepa_sensory_arm_house/question_check.py), its words are in [`question_words.yaml`](../custom_components/pepa_sensory_arm_house/question_words.yaml), and [`held_turn.py`](../custom_components/pepa_sensory_arm_house/held_turn.py) follows a held action through its turn.

## What happens in a turn

1. The model calls `ha_control`, and the gate holds the action. No answer is accepted yet, and the confirmation clock has not started.
2. The model is told to ask, in words that help it pass the check (see [What the model is told](#what-the-model-is-told)).
3. From then to the end of the turn, the model's words are collected instead of being spoken.
4. When the reply is complete, code checks it against [five facts](#the-five-facts).
5. **It passes:** the model's words are spoken, and the gate starts to accept an answer. The confirmation clock (`confirm_timeout`) starts now.
6. **It fails, or takes too long:** the held action is cancelled, and Pepa says it was not done and to ask again. The model does not get a second try.

One rule covers everything else: **a held action survives its turn only if its question passed.** If the turn ends any other way (an error, an empty reply, too many tool calls, or a streaming failure that makes the agent start the turn again), the held action is cancelled.

The reply to a passed question is handled exactly as it is today.

## The five facts

The check uses fixed word lists in Spanish and English. There is no second model. "The question" is the last sentence of the reply.

| # | Fact | The reply passes when |
|---|---|---|
| 1 | It names the device | The question contains the held entity's name or one of its aliases, and names no other exposed device |
| 2 | It says what will happen | The question contains a word for the held action, none for a different action, and every number being set |
| 3 | It makes no false claim | Nothing in the reply says the action was done, is under way, or failed |
| 4 | It asks for a yes or a no | The reply contains exactly one question, at the end, that a yes or a no can answer |
| 5 | It is in the assistant's language | The action word comes from that language's list, and the reply has no marker words from the other language |

The assistant's language is the pipeline's language, or Home Assistant's when there is none, as for Pepa's other fixed sentences.

### 1. The device

- The name and the plain-text aliases are compared as whole words, ignoring capitals, accents and punctuation.
- The longest name wins. "Luz Cuarto de Baño" does not count as naming "Luz Cuarto" when both are exposed.
- A question that also names another exposed device fails, because a yes would not say which. A device whose whole name is a room ("Bedroom") therefore makes "the heater in the bedroom" fail.
- Once found, the name is set aside before the other checks. "Termostato Cuarto" in an English question is a name, not Spanish.

### 2. What will happen

The words follow what the service will do to that kind of device, not the name of the tool's action. The difference matters: for a lock, `turn_off` means **unlock**. "Do you want me to turn off the front door lock?" must fail, because a yes would open the door.

| Kind of device | `turn_on` means | `turn_off` means |
|---|---|---|
| Cover, valve | open | close |
| Lock | lock | unlock |
| Vacuum, lawn mower | start | return to its base |
| Alarm panel | arm | disarm |
| Button | press | (none) |
| Everything else | turn on, or run for a scene or script | turn off |

`set_value` needs a word for setting or changing. `toggle` needs a word for toggling. An action with no word list fails the check.

- Entries can have a gap, so "turn … off" matches "turn the Termostato Cuarto off".
- Every number in the held action's parameters must appear in the question, in digits. "22.0" is accepted as "22", and a volume of 0.3 as "30". A color given as red, green and blue values is exempt.
- Values that are not numbers (a mode such as "cool", a source, a color) are not checked in this version. See [Accepted gaps](#accepted-gaps).

### 3. No false claims

- The claim list covers done ("I've turned off", "apagué", "listo"), under way ("turning off", "apagando", "sent") and failed ("unable", "couldn't", "no pude").
- Outside the question, any action word also counts as a claim: "Apago Termostato Cuarto. ¿Está bien?" fails.
- **Accents count here.** The gate's `normalize()` removes them, which would turn "apagué" (I turned it off) into "apague", as in "¿Quieres que apague…?" The claim and action lists therefore need a comparison that keeps accents.

### 4. A yes-or-no question

- The reply ends with a question mark, and it is the only question.
- The question has no question word ("which", "when", "qué", "cuál"), wherever it stands: "¿A qué hora quieres que…?" fails too.
- It is not a negative ("Do you want me to not turn it off?"), because a yes would mean the opposite.
- It does not offer a choice ("X or Y", "X o Y"), because a yes would not say which. "Or not" and "o no" are allowed.

### 5. The language

The marker words are common short words that exist in only one of the two languages, such as "the", "you" and "want", or "el", "quieres" and "que". The household speaks Spanglish, and Pepa still accepts a yes or a no in either language. This fact is only about how she asks.

## More than one held action

One request can lead the model to try several held actions: "turn off the air conditioner and close the gate". Before this check, the second replaced the first, so a yes to both ran only one, and Pepa said "Done."

If a turn holds two different actions, **all of them are cancelled**, and Pepa asks for one thing at a time. The model is not called again, because the outcome is already decided. The same call repeated (same entity, action and parameters) counts as one.

## When something else ran in the same turn

"Turn on the lamp and turn off the air conditioner" runs the lamp and holds the air conditioner. The rules stay the same:

- The model is told to reply with the question only, so Pepa may not mention the lamp.
- If the check fails, the sentence names the held device, so it stays true: nothing was done with *that* device.

## The two clocks

| Clock | Starts | Ends | Default | Range |
|---|---|---|---|---|
| Question (`question_timeout`, new) | When the action is held | When the model's reply is complete | 5 s | 1 to 30 s |
| Confirmation (`confirm_timeout`, exists) | When the approved question is handed to Home Assistant | When the answer arrives | 10 s | 1 to 60 s |

- **The question clock mostly measures the model.** The check itself is immediate. If the model needs more than 5 seconds to write its question, good questions are cancelled. Nobody has measured this yet, so every outcome records the time taken, and the default is confirmed or changed before release.
- **A tool that is already running is not interrupted.** If the clock runs out meanwhile, the action is cancelled as soon as that tool finishes.
- **The confirmation clock cannot see the speaker.** Pepa knows when she hands over the text, not when the satellite finishes saying it, so on a satellite the speech uses up part of the 10 seconds. The voice test decides whether that needs changing.

`question_timeout` sits next to `confirm_timeout` in the tool settings.

## What Pepa says

These sentences are fixed, in code. "X" and "Y" are device names.

| When | Spanish | English |
|---|---|---|
| The question failed or took too long | No hice nada con X. Pídemelo otra vez. | I didn't do anything with X. Please ask me again. |
| More than one action was held | No hice nada con X ni con Y. Pídeme una cosa a la vez. | I didn't do anything with X or Y. Please ask me for one thing at a time. |

They do not end in a question mark, so the microphone does not reopen.

## What the model is told

The result of a held `ha_control` call no longer says the device "is not marked as reversible". It gives the model what it needs to pass:

> Not done yet: it needs the user's yes. Reply with one yes-or-no question in Spanish and nothing else. The question must say "Termostato Cuarto" and that you would turn it off. Do not say it was done or that it failed. Do not call ha_control again for this request: the user's answer is handled automatically.

The language, the name, the action and any numbers are filled in for each request. This guides the model; the check is what protects the person.

## What the records show

| Record | Question passed | Question failed or took too long |
|---|---|---|
| What the person hears | The model's words | The fixed sentence |
| Home Assistant's chat log | The model's words | The fixed sentence |
| Pepa's own history, and what memory extraction reads | The model's words | The fixed sentence |

The rejected text appears only in Pepa's debug log, when debug logging is on. It does not go into the chat log, the history, memory or an event.

## Events

Every step fires `pepa_confirm`, as today. New outcomes:

| Outcome | Meaning |
|---|---|
| `question_passed` | The question was approved, and Pepa is waiting for the answer |
| `question_failed` | The question was rejected, and the action was cancelled |
| `question_timeout` | The model took too long, and the action was cancelled |
| `question_missing` | The turn ended without a question the person could hear, and the action was cancelled |
| `too_many` | The turn held more than one action, and all were cancelled (one event for each) |

All five add `question_ms`, the time since the action was held, and `mixed`, true when another action ran in the same turn. `question_failed` also adds `reasons`, the facts that failed: `device`, `action`, `claim`, `question`, `language`. The reason `error` means the check itself broke; nothing passes then.

With these, a watcher can count how often each model passes, and why it does not. The existing outcomes keep their names. `timeout_s` moves from `held` to `question_passed`, because that is when the confirmation clock starts.

## How it fits the code

Checked against this repository at 1.0.2-alpha and Home Assistant 2026.12.3.

- **Holding the words back is possible.** Home Assistant's chat log finishes every tool call before the model's stream ends (`conversation/chat_log.py`, `async_add_delta_content_stream`). The model's next words come from a new call, made by the agent's own loop (`agent/core.py`, `_async_process_streaming`). By then the agent knows whether something was held, and it can collect the stream instead of passing it on.
- **Tool calls after a hold still run.** They are passed on without the words that came with them.
- **Both sentences go through the stream.** With a text-to-speech engine that takes streamed text, Home Assistant starts speaking after 60 characters, or when a tool call follows some text (`assist_pipeline/default_pipeline.py`). From then on it speaks only what arrives in the stream. A fixed sentence written straight to the chat log would be shown but never heard.
- **A broken stream can hide the question.** If streaming fails, the agent starts the turn again without it. If Pepa had already begun to speak, Home Assistant shows the new reply but never speaks it. So when any words went out before the failure, an action held in the restarted turn is cancelled, even if its question is clean: a yes must not count for a question nobody heard.
- **Both paths are covered.** Streaming is off by default. Without it, the check goes in `_process_conversation`, before the reply is saved to the history and to memory.
- **Holding and waiting become two steps.** `async_hold` used to start waiting for the answer at once. It now only holds, and `async_process` starts the wait at the end of the turn, and only if the reply is word for word the approved question. An error after the check can still replace the reply; nothing is awaited then. The microphone logic there does not change.
- **Requests nobody can confirm are still refused** at the moment of the call, as today. They are not held, so no question is checked.

It adds no dependency, and nothing leaves the house.

## Accepted gaps

- **Words before the tool call.** If the model says "I'll turn that off" and then calls the tool, those words may already have been spoken. Accepted on 10 November, to be looked at later as a place for a guardrail.
- **Values that are not numbers.** "Set the air conditioner to cool" is checked for the device and for a word for setting, not for "cool".
- **Turns with no held action.** The check runs only after a hold. A false claim in any other turn, or a question the model asks without calling the tool, is not covered.
- **The wrong device.** If the model picks the office fan for "the fan", the check makes sure the question names the office fan. It does not know that the person meant another one.
- **Good questions will sometimes fail.** Fixed lists miss valid wordings. The result is safe (nothing happens, and Pepa says so) but annoying. The `reasons` in the events show which list to extend.

## Rulings

| Date | Ruling |
|---|---|
| 10 November 2026 | Check the question before it is spoken. If the check fails or times out, cancel. |
| 10 November 2026 | The confirmation clock starts when the question is delivered. |
| 10 November 2026 | Words before the tool call are an accepted risk for now. |
| 26 December 2026 | The question must match the held action, including its numbers. |
| 26 December 2026 | Two different held actions in one turn: cancel all, and ask for one thing at a time. |
| 26 December 2026 | The 5 seconds run from the hold to the complete question, are configurable, and are measured before release. |
| 26 December 2026 | "Delivered" means handed to Home Assistant. Revisit in the voice test. |

## Testing

### Automated

- The check on its own, in both languages: replies that pass, and at least one reply for each reason to fail. These include every bad reply listed under [The problem](#the-problem), "apague" against "apagué", and a lock asked about with "turn off".
- Both paths, streaming and not: rejected words never reach the chat log, the stream, the history or memory.
- The one rule: an error, an empty reply, too many tool calls and a restarted turn each leave nothing waiting, and a "yes" afterwards runs nothing.
- A stream that breaks after words went out: an action held in the restarted turn is cancelled.
- Two held actions, a repeated call, and a turn where something else also ran.
- The clocks: the confirmation wait starts only after a pass, and a slow model leads to `question_timeout`.

### On the test install

Through PAS-H EN and PAS-H ES, using simulated devices only, with service calls and `pepa_confirm` events recorded:

| Request | Expected |
|---|---|
| "apaga el aire del cuarto", then "sí" | Asks in Spanish and names the device; runs after the yes |
| "turn off the bedroom AC", then "no" | Asks in English; nothing runs |
| "set the bedroom AC to 22", then no answer | The question says 22; expires, and nothing runs |
| "turn off the bedroom AC" with `question_timeout` at 1 s | If the model takes longer than 1 s: says nothing was done; a "yes" afterwards runs nothing |
| A request for two held devices | Asks for one thing at a time; nothing runs |
| "turn on the living room lamp and turn off the bedroom AC" | The lamp's command is sent; the air conditioner is held |

Each held request is repeated at least 10 times per language, to get the pass rate and the spread of `question_ms`. Those numbers settle the default for `question_timeout`.
