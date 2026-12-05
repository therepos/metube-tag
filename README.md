## Usage

Deploy via docker compose. Settings come from environment variables; fill in
`stack.env` and load it in Portainer (Stack → Environment variables → Load
variables from .env file). Never commit real keys to this public repo.

### Auto-fill

Each new download gets its title, artist and album filled in automatically
(nothing is written until you press Apply). Sources, first confident match wins:

1. **AcoustID** audio fingerprint (needs `ACOUSTID_KEY`)
2. **iTunes** search (Chinese/Japanese/Korean names search the TW/HK, JP or KR store first)
3. **Local LLM** (llama.cpp) splits messy filenames; it may only copy names that are in the filename and never supplies the album
4. **MusicBrainz** search
5. "Artist - Title" split of the filename

The wand button looks a song up again. Covers become "Title (Cover)" by the
cover singer; a version in the filename (remix, live…) must match.

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_PIN` | *(blank)* | PIN required to Move to library or Delete. Blank = anyone can. |
| `ACOUSTID_KEY` | *(blank)* | Application key from acoustid.org/new-application. Blank = no fingerprinting. |
| `LLM_URL` | *(blank)* | llama.cpp server, e.g. `http://192.168.0.222:8080`. Blank = no LLM. |
| `LLM_API_KEY` | *(blank)* | llama-server `--api-key`, if set. |
| `LLM_MODEL` | *(blank)* | Model name/alias, if the server hosts several. |
| `LLM_TIMEOUT` | `20` | Seconds to wait for the LLM. |
| `LOOKUP_COUNTRIES` | `us,sg` | iTunes storefronts to search, in order. |
| `ITUNES_INTERVAL` | `3` | Seconds between iTunes searches (limit is ~20/min). |
| `MUSICBRAINZ` | `true` | Use MusicBrainz. |
| `AUTO_LOOKUP` | `true` | Auto-fill new downloads at all. |

## Structure

```
├── app/
│   ├── server.py               # Proxy + tagger API + file watcher
│   ├── index.html              # Unified wrapper UI
│   ├── metadata.py             # Audio metadata processor
│   ├── lookup.py               # Auto-fills title/artist/album (AcoustID, iTunes, MusicBrainz, local LLM)
│   └── default_cover.png       # Default cover art
├── static/
│   └── img/
│       └── default_cover.png   # Default cover art
├── Dockerfile
├── docker-compose.yml
├── stack.env               # Portainer environment variables template
└── README.md
```

## Resources

- [alexta69/metube](https://github.com/alexta69/metube)


