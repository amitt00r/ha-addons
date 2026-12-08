# Smart STT

One speech-to-text engine for Home Assistant made of two Wyoming servers.

- Every command goes to the **primary** live, and is kept in memory until it is answered.
- If the primary reports an error or is unreachable, the same recording goes to the **fallback**: nothing has to be said again.
  If the primary is just slow (`hedge_seconds`), the fallback starts too and the first answer wins.
- After a failure the primary rests for `retry_seconds` (doubling up to `retry_max_seconds`) and commands go straight to the
  fallback. The next command after that tries both; the first success makes the primary the normal choice again.
- If the fallback is down while the primary rests, the primary is asked anyway.
- A second command while the primary is still busy with another one goes to the fallback.

"Nothing was said" is an answer, not a failure. So the primary must report real errors with a Wyoming `error` event or by closing
the connection: **Microsoft STT (fixed)** does from 1.3.10.3, upstream Microsoft STT returns empty text instead.

Which server answered each command is in the log.
