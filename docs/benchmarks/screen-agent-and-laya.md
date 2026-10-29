# Screen agent, Laya and per-task models — measurements (2026-10-29)

Hardware: RTX 5060 8 GB, 32 GB RAM, torch 2.14 **CPU** build (Laya runs on the CPU, the GPU stays free for
the vision models), Ollama, WhatsApp Desktop 2.26xx.

## Why TOM couldn't send WhatsApp messages or play games (root causes found live)

| Symptom | Cause | Fix |
|---|---|---|
| WhatsApp send "automation failed", then WhatsApp Web failed too | UI Automation raised `COMError -2147220991` while WhatsApp's page re-rendered; not handled as a UIA failure | `tom_core/computer_use/uia.py` retries, raises `UIAError` only |
| Chat "opened" but text went nowhere | Selecting a result row through SelectionItem / LegacyIAccessible is a **silent no-op** in this WhatsApp | real click on the row, then the message box must read "Type a message to <name>" |
| Search worked once, then failed | the search box loses its name once text is in it (the name was the placeholder) | found by position |
| UIA reads took 5.5 s | WhatsApp exposes ~80 identical copies of its page (19,159 elements) | one cached tree walk, duplicate documents skipped: ~1.5 s |
| Game autopilot never acted on what it saw | qwen3.5 thinks by default; with `num_predict: 8` the visible answer was **empty** → every decision "NONE" (21.8 s) | `think: false` for vision calls: correct answer in 0.4 s |

Live proof: one message to the owner's own self-chat, sent by `send_message_native`, read back by TOM
(`"verified": true`) and seen on screen.

## Vision model per screen step (WhatsApp window, control list + marked screenshot)

| Screenshot width | qwen3.5:4b per decision | choice |
|---|---|---|
| 1280 px | 9.9 s | click [47] |
| 896 px | 7.1 s | click [46] |
| 640 px | 7.1 s | click [47] |
| none (list only) | 5.2 s | click [48] |

896 px is used. qwen3.5:9b was slower (18–22 s with other load) and usually over the GPU budget, so 4b is first
for game, screen and messaging work (`model_router.VISION_PREFERENCES`).

## OCR on every look

Chrome window: UI Automation alone 0.24 s / 24 controls; with Tesseract OCR merged 1.56 s / 90 items (page text,
address bar, bookmarks that UIA doesn't name). OCR lines drawn on a button/tab are dropped as duplicates.

## Laya (laya 0.4.17, default English checkpoint, zero-shot)

| Decision | Result | Time (warm, CPU) |
|---|---|---|
| Task kind of a command (5-way choice) | 6/14 — leans to "chat" | ~190 ms |
| Which WhatsApp control to click | 2/5, confidence 0.11–0.28 (low when wrong) | 100–180 ms |
| Minecraft menu button | 2/3; the confident one (0.78) right | ~35 ms |
| "Will this send/pay/delete…?" (yes/no) | **5/5** | ~100 ms |
| Free-form build → buildable structure | lookout→tower, cross the river→bridge, fountain→pool, watchtower→stone-brick tower | 0.3–1 s |

How it is used, because its confidence is calibrated:
* **acts alone only when ≥ 0.6 sure** (screen clicks, `TOM_LAYA_FAST_CONF`), otherwise the vision model decides;
* risk: a second opinion that can only **add** an approval (≥ 0.75), never remove one;
* "done" check: the result is marked verified only if Laya agrees the screen shows the goal (≥ 0.7);
* games: menu/pause/death button choice, turn-based taps, unknown Minecraft screens, borderline world-name
  matches, and mapping a build request onto TOM's build catalog — always with the old rule as fallback;
* never for **who** gets a message: contact choice stays exact (one match, or ask).

Every decision is appended to `tom_brain/decisions.jsonl` — the data for fine-tuning Laya on the owner's own apps
and games (Laya's RLCD recipe; its authors report 0.36 → 0.77 accuracy after fine-tuning on typed decisions).

## Token limits and thinking

Local models: no answer cap (`num_predict` −1; `TOM_LOCAL_MAX_TOKENS` sets one). Thinking is on for reasoning and
code (`TOM_THINK_<CATEGORY>` overrides), off for chat, extraction, games and screen control — thinking tokens
come before the first visible word, so they cost seconds where seconds matter. Thinking calls get 3× the model
timeout.
