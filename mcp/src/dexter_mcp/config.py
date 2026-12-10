SERVER_NAME = "dexter"
DISTRIBUTION = "dexter-mcp"
SETUP_FROM_ENVIRONMENT = (
    "DEXTER_SERVER_URL is set in the environment of this MCP, so setup is off. "
    "Change DEXTER_SERVER_URL and DEXTER_API_KEY there and restart the MCP."
)
NO_FORMS = (
    "Dexter-1 is not set up, and this MCP client cannot show setup forms. Set DEXTER_SERVER_URL, and DEXTER_API_KEY when it "
    "is needed, in the environment of the dexter-mcp command. Then restart the MCP."
)
THIS_MAC_UNSUPPORTED = (
    "The saved setup runs Dexter-1 on this Mac, and this Mac cannot run it. It needs Apple silicon and macOS 14 or later. "
    "Call setup to pick another server."
)
THIS_MAC_DONE = (
    "Dexter-1 is set up to run on this Mac. The first act installs the server and downloads the model, about 6 GB. "
    "That can take several minutes. Later starts take seconds."
)
LOGGER_NAMES = ("dexter_client", "dexter_mcp", "vla_client")

SWITCHED_FORM = {
    "type": "object",
    "properties": {"switched_on": {"type": "boolean", "title": "I switched it on", "default": True}},
    "required": ["switched_on"],
}
JOIN_CHOICE = "Join the waitlist"
NO_THANKS_CHOICE = "No thanks"
HAVE_KEY_CHOICE = "I have a key"
HOSTED_CHOICE = "Steelman hosted API, Dexter-1 4B"
OWN_CHOICE = "My own server"
THIS_MAC_CHOICE = "This Mac"
HOSTED_ACCESS_FORM = {
    "type": "object",
    "properties": {
        "access": {
            "type": "string",
            "title": "Steelman API key",
            "enum": [HAVE_KEY_CHOICE, JOIN_CHOICE],
            "default": HAVE_KEY_CHOICE,
        }
    },
    "required": ["access"],
}
WAITLIST_OFFER_FORM = {
    "type": "object",
    "properties": {
        "waitlist": {
            "type": "string",
            "title": "Waitlist",
            "enum": [JOIN_CHOICE, NO_THANKS_CHOICE],
            "default": JOIN_CHOICE,
        }
    },
    "required": ["waitlist"],
}
WAITLIST_FORM = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "title": "Name"},
        "work_email": {"type": "string", "title": "Work email"},
        "use_case": {"type": "string", "title": "What do you want to test?"},
    },
    "required": ["name", "work_email", "use_case"],
}
KEY_FORM = {
    "type": "object",
    "properties": {"key": {"type": "string", "title": "Key"}},
    "required": ["key"],
}
CONNECT_FORM = {
    "type": "object",
    "properties": {"connect": {"type": "boolean", "title": "Connect to it", "default": True}},
    "required": ["connect"],
}
URL_FORM = {
    "type": "object",
    "properties": {"url": {"type": "string", "title": "Server URL"}},
    "required": ["url"],
}
HOSTED_ACCESS_TEXT = (
    "The Steelman hosted API runs Dexter-1 4B. It needs a Steelman API key, and keys go out through a waitlist. "
    f"Do you have a key? Pick {HAVE_KEY_CHOICE!r} or {JOIN_CHOICE!r}."
)
WAITLIST_OFFER_TEXT = (
    "You have tried Dexter-1. Steelman runs a waitlist for the bigger Dexter-1 4B API. Join it? "
    f"Pick {JOIN_CHOICE!r} or {NO_THANKS_CHOICE!r}."
)
WAITLIST_OFFER_AFTER_POINTERS = 15
WAITLIST_TEXT = "Tell us who you are. We will reply by email."
CHOICE_TEXT = "Set up Dexter-1. Where does the Dexter-1 model run?"
HOSTED_KEY_TEXT = "Paste your Steelman API key. It goes to the Dexter-1 MCP and the macOS Keychain, not to Claude."
EMPTY_FIELD = "Fill in every field."
URL_TEXT = "Enter the URL of your Dexter-1 server, such as ws://host:8765/ws."
EMPTY_KEY = "The key is empty."
CANCELLED = "Setup was cancelled. Nothing was saved."

DEFAULT_WAIT_S = 10.0
INSTRUCTIONS = """Use the act tool to click, drag, type and scroll on this Mac's real screen. You plan and watch. A GUI VLA
model moves the real mouse for pointer actions, and you can also click, drag, move and scroll by pixel yourself.

The first act opens the session. Send it with no actions, because it refuses them: no frame came yet. It returns at
the first news, or after wait_s, with the displays, the visible windows with their numbers and a frame. Plan the first
batch from that frame and send it in the next act. It plays the moment the session is ready. The news "session ready"
names the model when the server reports it. If the session ends before it is ready, the news says so and lists the
queued steps that did not play.

Work in batches. One act holds every action the next part of the task needs, in order. A batch can cross screens:
name a control that an earlier action of the batch opens by its visible label. Give every action an id that is new in
the session. The next action plays as soon as the previous one ends.

Action kinds:
- pointer: the VLA model plays one short instruction until the first button release or timeout_s. Use it for clicks,
drags and scrolls on targets you name by their visible text. One target per instruction works best. A pointer action
with end "status" plays until the model says its task is complete or impossible, so it can hold up to about 3 targets.
- click, drag, move, scroll: raw mouse input at x and y, which are pixels of the frame in the last result you got. Use
the pointer first. Use raw actions only for a target where a pointer action failed. click takes button left or right
and count 1 to 3. scroll takes notches, and negative notches scroll down.
- type: types text into the app in front.
- key: presses keys together, such as ["cmd", "a"] for a shortcut or ["enter"] for one key.
- wait: holds the batch for some seconds, such as while a page loads.

act returns at the first action that ends, or after wait_s. Then call act with no actions again and again until the
queue is empty. Each result brings the result of each action that ended, what plays, the queue and the newest frame.
The batch plays on while you read it. The frame shows what you name as watch: a window number or a screen area in
points. It is the whole main display when you name none. A pointer action's view is what the model sees and does not
change your frame. A small window or area comes back enlarged, so watch a small area to check a small detail, such as
whether a checkbox is checked. Do not stop to check a frame before you queue the next action of the batch.

Steer the batch with act:
- An action with a queued id rewrites that action. An action with a new id is added after the queue.
- remove drops queued ids. stop empties the queue and stops the playing action.
- An action that started cannot be rewritten or removed. To play it again, send it with a new id.

A failed action holds the batch at itself, and the actions after it wait. Look at the frame. An act with no actions
and no remove keeps the hold. The next act with actions or remove lets the batch go on from the head of its queue: send
the failed action again by its id to retry or rewrite it, or remove it to skip it. A new action you add then plays after
the failed one.

macOS can end the screen capture when another app stops its own screen recording. The news then says "screen capture
restarted", and the session goes on. A pointer action that played then fails with "screen capture restarted" and holds
the batch: send it again by its id. If it fails that way on every try, tell the user that another app keeps
recording the screen. When the capture cannot come back, the session fails with "screen capture lost".
Call close, then act to start a new session. If the text says Screen Recording is off, ask the user to switch it on
first.

type and key go to the app in front. Check the app name in the menu bar of the last frame before them. A click on the
target window gives it focus first.

Call close when done. A session that ends, for example at the server's idle time, stays until you call close. Then the
next act opens a new session. When the user moves the mouse for a second while a batch plays, the session ends and
the news says the user took control. Ask the user before you close it and act again.

The first call opens setup forms when none is set up. They ask where the model runs. A user who picks the hosted API
and has no key can join the waitlist for the Dexter-1 4B API there. Call setup when the server refuses the key or the
user wants another server or the waitlist. The act that opens a session walks the user through the macOS permissions
in forms when one is off. No restart is needed. Once the user has played enough pointer actions, one close asks the
user in a form whether to join the waitlist.
"""
ID_PATTERN = r"^[A-Za-z0-9_-]{1,40}$"
WATCH_DESCRIPTION = (
    "What the frame shows: a window number or a screen area in points. The whole main display when omitted. A "
    "pointer action's view does not change it."
)
OPENING_TAKES_NO_ACTIONS = (
    "the first act opens the session and takes no actions, because no frame came yet. Send act with no actions, then "
    "plan the batch from its frame"
)
NO_FRAME = "click, drag, move and scroll take pixels of the last frame, and no frame came yet. Send act without them first"
PIXEL_X = "x in pixels of the last frame."
PIXEL_Y = "y in pixels of the last frame."
NAMED_KEYS = ("enter", "esc", "tab", "backspace", "delete", "space", "up", "down", "left", "right", "cmd", "shift", "ctrl", "alt")
KEYS_DESCRIPTION = f'Such as ["cmd", "a"]. A key is one character or a pynput Key name, such as {", ".join(NAMED_KEYS)}.'
