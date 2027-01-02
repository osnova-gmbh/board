"""The board's security modules in one place: who is asking and what they may do.

actor, drivers, peers, relay, tailnet, keyhole, capabilities and mobile_auth (the opt-in native credentials). Each is also
importable from its old place (board/<name>.py), a shim that delegates every read, write and delete to the module here, so
`from board import peers`, `board.keyhole.x` and a test's patch of either name reach one module and one state. New code
imports from `board.security`.
"""
