# Session vectors

Sessions written by the two implementations of the shared session store, so each side's
tests prove it reads what the other wrote. The format: `session.enc` is a 12-byte nonce
followed by the AES-256-GCM sealing, without additional data, of the session JSON;
`session.key` is the 32-byte key in standard base64. Both vectors use the key bytes
`0x01..0x20` (`AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA=`).

- `from-desktop/`: written by the desktop app's Go store (canyoncode
  `apps/platform-desktop/internal/auth/testdata/vector/`, nonce `0x00..0x0b`), for
  `https://platform.example/api` and `vector@example.com`. `test_whoami.py` reads it.
  When the Go side writes a new vector, copy its `session.enc` and `session.key` here.
- `from-cli/`: written by the CLI's store (`canyonos/session.py`), with a random nonce, for
  `https://platform.example/api` and `cli-vector@example.com` (access token
  `cli-vector-access`, refresh token `cli-vector-refresh`); `session.json` is the exact
  plaintext it sealed. It goes into canyoncode's Go testdata, where the desktop app's
  tests read it.
