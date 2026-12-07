# Geometry Dash web port

Geometry Dash 2.2091 with Geode 6, running in the browser. `index.html` is the whole page: it loads the game files from this repository through jsDelivr, falling back to raw.githack.com and raw.githubusercontent.com, so it can be hosted anywhere (GitHub Pages, Vercel, any static host) by copying that one file.

The game starts and plays offline levels without anything else. Online features (the level browser, song downloads, Geode's mod index, Globed) need a relay: a small server that forwards the game's network traffic, since a browser page cannot open raw connections itself.

## Running a relay

`relay.py` is the relay. It needs Python 3.9 or newer and nothing else.

On your own computer:

```
python relay.py
```

It listens on `http://127.0.0.1:8120/`, which is the relay the page uses by default, so the page plays online on that computer as soon as the relay is running.

On a hosting service, so other people can use it:

```
python relay.py --host 0.0.0.0 --allow-origin https://your-site.example
```

The service must give it an HTTPS address (Render, Railway, Fly.io, or a VPS behind Caddy or nginx all work). `PORT` from the environment is used when it is set.

| Option | Meaning |
| --- | --- |
| `--host` | address to listen on; `0.0.0.0` on a hosting service (default `127.0.0.1`, or `HOST`) |
| `--port` | port to listen on (default `8120`, or `PORT`) |
| `--allow-origin` | page address allowed to use the relay, repeatable; default is any page (also `GD_ALLOWED_ORIGINS`, comma separated) |
| `--players` | players expected at once, sets the connection limits (default `4`, or `GD_RELAY_PLAYERS`) |
| `--any-host` | let the game reach any public HTTPS host, not only Geometry Dash, Newgrounds, Geode and Globed |
| `--verbose` | log every request |

Check it with `https://your-relay.example/healthz`.

## Pointing the page at a relay

Edit `GD_SERVER` near the top of `index.html`. It is a list: the page uses the first relay that answers and moves to the next one if it stops answering.

```
const GD_SERVER = ["https://your-relay.example/", "http://127.0.0.1:8120/"];
```

To try a relay without editing the page, open it with `?server=https://your-relay.example/`.

If no relay answers, the page says so in the console and the game starts without online play.

## Hosting a copy

Copy `index.html` to your site. It reads the game files from a fixed commit of this repository, so update your copy when this one changes.

If you fork the repository and commit game files yourself, keep `.gitattributes`. Without it Git on Windows can rewrite line endings inside game files, and the game crashes with `RuntimeError: null function` when it loads them.
