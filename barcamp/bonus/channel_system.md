# Channel system history

- multiple channels: agent can select where to send their message
- first: mandatory header like `channel: {"type":"matrix","room":"<some_room>"}`
- not good, small models messed up a lot
- especially after a while
- more lenient: missing header means last used channel
- separate `send_message` tool (see 77af7f47a1127cf2f5fee6a3361a3db415d639d8)
- also not good, agents just forgot where they were
- now: explicit chat switching (c863e12dcae4a366777143b7d34ec94940e7920e)
