This bridge handles authorized outbound WeChat messages and the local SendGuard dashboard.

- No unified verify command. Run `make test` and `make sanitize`. The latter checks sensitive patterns and prohibited tracked artifacts.
- On macOS, `make wxsend` builds the Objective-C helper. It drives the signed WeChat app with keyboard and mouse events.
- Keep the dashboard on loopback. Read `SAFETY.md` before live use and require explicit recipient and content authorization for sends.
