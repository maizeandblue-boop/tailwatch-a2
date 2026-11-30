# Tail Watch A2

Unofficial fan site logging arrivals and departures at Ann Arbor Municipal (KARB)
and Willow Run (KYIP), with a route map and a live anonymous comment feed.
Not affiliated with or endorsed by any university, athletic program or team.

- `collector.py` polls the free adsb.lol API every ~5 minutes (GitHub Actions), logs
  planes landing/taking off, follows departures until they land to find the destination,
  and asks OpenSky Network for arrival origins. Output: `data/flights.json`.
- `index.html` is the GitHub Pages site. It reads `data/flights.json` and shows comments
  from Firebase Firestore (`firebase-config.js`, rules in `firestore.rules`).
- Optional: add repository secrets `OPENSKY_CLIENT_ID` / `OPENSKY_CLIENT_SECRET` (free
  OpenSky account, API client) for more reliable origin lookups.
- Moderation: delete comments in the Firebase console under Firestore > Data > comments.

Data: adsb.lol (ODbL), OpenSky Network, airport list from OurAirports (public domain).
