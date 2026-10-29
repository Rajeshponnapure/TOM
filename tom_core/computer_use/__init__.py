"""Computer use: TOM reads the screen of any app and decides what to do next, the way a person would.

    uia       — what the window is made of (Windows UI Automation), read fast and safely
    observe   — one look at the screen: window, controls (UIA, else OCR) and a marked screenshot
    agent     — the loop: look → the vision model picks one action → act → look again; risky
                actions (send, pay, delete …) are approved by the owner on the exact payload first
    skills    — what worked before in each app, remembered and reused (TOM's learning)
"""
