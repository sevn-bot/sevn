"""Native Chrome DevTools Protocol browser for bots (spec §8.2, plan 0060).

A pure-Python async CDP engine, ported from the legacy ``sevn.browser``: one
browser-level connection (a pipe, or a WebSocket on 127.0.0.1) with flattened
``Target.setAutoAttach`` sessions, a dedicated Chrome profile per bot, and the
``browser.*`` tools in :mod:`sevn.browser.tools`.
"""
