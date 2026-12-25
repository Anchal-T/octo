Small example apps for the app-check tests. Each has one planted bug and is
built a different way, so nothing in octo may depend on one of them.

- `recipes`: Flask, no Docker files. The photo you upload is never saved.
- `guestbook`: Node and Postgres in Docker Compose. Notes with an apostrophe fail.
- `todo`: plain HTML and JavaScript. Finished to-dos come back after a reload.
