"""The board's security modules in one place: who is asking and what they may do.

actor, drivers, peers, relay, tailnet, keyhole, capabilities. Each is also importable from its old place (board/<name>.py),
a shim that stands for the very same module object, so `from board import peers`, `board.keyhole.x` and a test's patch of
either name reach one module and one state. New code imports from `board.security`.
"""
