---
name: dexter-gui-vla
description: How to prompt the Dexter-1 VLA to plan, verify and execute mouse work. Use when a task needs computer use - clicking, draging, scrolling, typing, navigating nested menus. Use when high speed and reaction times are required. 
---

# Plan and execute desktop actions with Dexter-1

Plan the task, send a batch through `act`, then check the screen and correct missed steps. Dexter-1 controls the mouse from a stream of screen images. You choose the steps and verify the result.

## Capabilities

Dexter-1 can click, hold, double-click, right-click, drag, move sliders, hover, and scroll. It works from visible targets without element identifiers. A batch can cross menus and pages that earlier actions reveal.

Use Dexter-1 for sequences of mouse actions, moving targets, maps, canvases, and other visual controls. Include steps to close popups or clear obstacles when needed. Its completion reports still need visual checks.

The tools are `act`, `close`, and `setup`. Send each Dexter-1 instruction inside `act.actions` with `"tool": "pointer"`. This field selects the action type inside the batch.

Use Dexter-1 first for mouse work. Use raw `click`, `drag`, `move`, or `scroll` actions to correct a missed step. Use `key` for a known keyboard shortcut and `type` for text.

## Prompting

Start each instruction with the action, such as `Click`, `Hold`, `Double-click`, `Right-click`, `Drag`, or `Scroll`. Name the target by its visible text in double quotes, followed by its kind and location. Write instructions without a final period.

For example: `Click the "Apply" button in the "Filters" panel`.

Give each instruction one target or gesture. Split `Click "Sort" and select "Price"` into `Click the "Sort" button` and `Click "Price" in the menu`. Put both actions in the same batch.

By default, a Dexter-1 action ends at the first button release or its timeout. This does not mean the target was reached. Use `"end": "status"` when the action must continue until Dexter-1 reports complete or impossible; the timeout still applies.

Keep instructions specific:

- Name a drag's item and destination, such as `Drag the card "Candle" to the red column on the right`.
- Name a slider and its desired value, such as `Drag the "Price" slider to $200`.
- Distinguish similar targets with a nearby label, such as `Click the "Play" button to the right of "Drag race"`.
- Identify repeated items by position, such as `Click the "Strike" card on the far left of the hand`.
- Prefer visible labels and nearby landmarks over grid coordinates such as "second row, third column".
- Name an unknown target by kind and position, such as `Click the first item in the list`.
- Make conditional choices yourself from the screen instead of adding "if available" or "if needed" to an instruction.
- Keep typing in a separate `type` action after the action that focuses the field.

For scrolling, name the direction and quote the exact text that should become visible: `Scroll down until "Nordic cabinet" is visible`. Use `up` to scroll up.

You can name the scroll area: `Scroll the "Category" list until "Cable Splitters" shows`. Avoid vague targets such as "until the product prices show" or a bare `Scroll down`. Use a raw `scroll` action when there is no target text to name.

A vague scroll instruction can be read as a click.

## Execution

Call `act` with `{}` to open the session. This first call rejects actions and returns the available displays, window numbers, and a frame. Plan the first batch from that frame.

Actions queued while the session opens start when it becomes ready. The "session ready" message names the model when the server supplies its name. If opening fails, read which queued actions did not run.

Batch the known path across screens. Inspect a new frame when the next decision needs information you cannot name ahead. In timed tasks, queue the known steps before starting the timer.

For a shop with a visible search field and filters inside menus, send this batch to `act`:

```json
{
  "actions": [
    {"id": "search_focus", "tool": "pointer", "instruction": "Click the search field"},
    {"id": "search_text", "tool": "type", "text": "Rustic bread"},
    {"id": "filters_open", "tool": "pointer", "instruction": "Click the \"filters\" button"},
    {"id": "category_open", "tool": "pointer", "instruction": "Click the \"category\" menu"},
    {"id": "category_select", "tool": "pointer", "instruction": "Click the \"fresh\" option"},
    {"id": "search_submit", "tool": "pointer", "instruction": "Click the \"search\" button"}
  ]
}
```

Give each new action a unique `id` within the session. Use a `wait` action for a known loading delay between steps. It waits for the specified seconds without checking page readiness.

Check the active app in the latest frame before sending text or keys. Click the intended window or field to focus it, then place `type` or `key` immediately after that click. A `key` action presses its keys together, such as `["cmd", "a"]` or `["enter"]`.

Keep the target window visible and in front. Use a Dexter-1 action's `view` to focus on its window for small targets. The server can expand the capture area to fit its image shape, which can include nearby windows.

Use `watch` to choose the frame returned to you. Both `watch` and `view` accept a returned window number or an area in screen points. Changing `view` does not change `watch`.

Do not send mouse or keyboard input outside the batch while it plays. Call `act` with `{"stop": true}` to stop the playing action and clear the queue.

## Verification

The batch continues after `act` returns. Call `act` with `{}` to receive updates and the newest frame. Handle a held batch or ended session before polling again.

Check the screen after important actions. Neither "released" nor "complete" proves that Dexter-1 reached the correct target. Stop and correct the batch if later actions would use the wrong state.

A stalled drag can keep the mouse button pressed until its timeout. Check missed gestures carefully:

- Check whether a brief drag moved the item instead of treating its duration as proof of success.
- Set `timeout_s` to a duration suited to the gesture to limit a stalled drag.
- Check the current state before retrying a toggle because a second click reverses the first.
- Replace vague repeated instructions such as `Drag a card` with a specific item and destination.
- Use `watch` to inspect a small area when the full frame does not show enough detail.

Finish only when nothing is playing, the queue is empty, and the visible result matches the request. Call `close` and report the verified result. State any unfinished work.

## Recovery

A failed action holds the batch at that action. Empty `act` calls preserve the hold. Inspect the screen before retrying or replacing the failed action with the same `id`.

If `search_focus` failed and the frame shows the field at the top, send:

```json
{
  "actions": [
    {"id": "search_focus", "tool": "pointer", "instruction": "Click the search field at the top of the window"}
  ]
}
```

If Dexter-1 missed the target, replace that step with a raw mouse action. Its coordinates are pixels of the last returned frame. Raw actions can share a batch with Dexter-1 actions.

For raw `click`, use `button` as `left` or `right` and `count: 2` for a double-click. A raw `scroll` uses `notches`; negative values scroll down.

Change the queue through `act`:

- Reuse a queued `id` to rewrite that action.
- Use a new `id` to append an action.
- Use `remove` to drop queued actions that should not run.
- Send actions or removals to resume a held batch from its head.
- Use `stop` to stop the playing action and empty the queue before replanning.

Adding a new action alone leaves the failed action ahead of it. Playing actions cannot be rewritten or removed. Use a new `id` to repeat an action that has ended and is no longer queued.

If screen capture restarts and an action fails, inspect the frame and retry that action by its `id`. If this repeats, stop and report the capture error. If capture is lost, resolve any reported permission error, then call `close` and open a new session.

The first call opens setup forms when no server is configured. Call `setup` when the server refuses the key.

Follow returned permission instructions for the app they name. If macOS offers Quit & Reopen after enabling screen recording, choose Later. Call `act` again after enabling the permission.

If instructed to reconnect Dexter, use the host's connection controls. In Claude Code, run `/mcp`, select Dexter, and choose Reconnect.

A session that ends remains held until `close`. If the user took control, ask before closing it and opening another session. Otherwise, close an ended session before starting a new one.
