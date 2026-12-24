# guia-tv

A small programme guide for a home TV app: what is on now and next on about thirty Mexican channels.

Every 30 minutes a GitHub Actions job runs `build.py`, which reads public XMLTV guides and two broadcasters' own
schedules, keeps only the channels listed in `canales.json`, and publishes `guia.json` on the `data` branch:

```
https://raw.githubusercontent.com/jgavila01/guia-tv/data/guia.json
```

```json
{"updated": 1798150000000, "status": {"roku": "ok 11/11"}, "ch": {"tres-marias": [[start_ms, end_ms, "title", "episode", "description"]]}}
```

- Channels are matched by **name** in each guide, so a guide that changes its ids is followed automatically.
- A guide that does not answer keeps what it published last time, while those programmes last.
- Each programme carries its own start and end, so the TV picks the current one by its clock.

The schedules come from unofficial public guides and may sometimes be wrong. For personal use only.
