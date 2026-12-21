# Security

The web UI is meant for one person on their own computer. It has no accounts and no password. This page says
what the server protects, and what it does not.

## Loopback only, by default

`novel-review serve` listens on `127.0.0.1:8000`. Only programs on the same computer can reach it. The desktop
app also listens on `127.0.0.1`, on a free port it picks.

Any host other than `127.0.0.1`, `localhost` or `::1` is refused:

```
refusing to serve on non-loopback host '0.0.0.0' without --allow-remote; the web UI has no authentication
```

`--allow-remote` serves it anyway, and prints a warning. Then **anyone who can reach the computer** can start runs
that spend your API money, change the config, and delete discarded files. There is still no password, and no
HTTPS. Only use it on a network you trust, or behind something that adds a login.

## What is checked

- **Host check.** On a loopback address, a request whose `Host` header is not `127.0.0.1`, `localhost` or `[::1]`
  is refused. This stops a web page from reaching the server through a DNS name it controls. The check is off with
  `--allow-remote`.
- **Cross-site requests.** Every page you have open in your browser could post a form to the server. A request
  that changes something (anything but GET, HEAD and OPTIONS) is refused with `403 cross-site request refused`
  when the browser says it came from another site, through the `Sec-Fetch-Site` or `Origin` header. Requests
  without those headers, such as `curl` or a script, pass: a web page cannot send them.
- **Paths.** **Open** and **Delete discarded files** act only on `.epub` files inside `library_dir`, and never
  follow a symbolic link. A book imported from outside the library can be opened only at the exact file it was
  imported from.
- **Sizes.** An uploaded book may be up to 200 MB, and so may a file downloaded from a Russian site. When an EPUB
  is read for its title, author or cover, its index files are capped at 1 MB and the cover at 15 MB.
- **Links.** The manual list links only to `http` and `https` addresses. Page text is escaped.
- **The config.** A config saved from the web UI is checked first, and the old file is kept as `.bak`.

## What is not protected

- Other programs and other users on the same computer can use the web UI, as you can.
- Nothing is encrypted. The database, the config and the books are plain files.
- `ANTHROPIC_API_KEY` is read from the environment. Anyone who can start runs on your server spends from it.

## The sites

On the Russian sites, anti-bot challenges, Cloudflare gates, 18+ login walls and `403` answers are detected, and that source is skipped; nothing tries to get past them.
