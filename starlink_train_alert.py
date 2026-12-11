#!/usr/bin/env python3
"""
Starlink Train Alert
====================

Prévoit les passages *visibles* de "Starlink trains" (satellites d'un même
lancement récent encore groupés) au-dessus d'une position, et programme une
notification sur le téléphone via ntfy (https://ntfy.sh) environ 15 minutes
avant chaque passage.

Visible = au moins MIN_SATS satellites du même lancement, à la fois :
  * au-dessus de MIN_ELEV degrés d'élévation,
  * éclairés par le Soleil,
  * pendant que l'observateur est dans la nuit (Soleil sous SUN_MAX_ALT degrés).

Données orbitales : CelesTrak, groupe "last-30-days" au format OMM/JSON
(le format TLE ne gère plus les numéros de catalogue à 6 chiffres depuis 2026).

Les notifications sont *programmées côté serveur ntfy* (en-tête "At"), donc le
script n'a besoin de tourner que quelques fois par jour (GitHub Actions, cron…).
Chaque passage a un identifiant stable : une nouvelle exécution remplace la
notification programmée avec l'horaire recalculé au lieu de la dupliquer.

Configuration par variables d'environnement (ou arguments, voir --help) :
  LAT, LON            position en degrés décimaux (obligatoire)
  ALT_M               altitude en mètres (défaut 100)
  NTFY_TOPIC          sujet ntfy (obligatoire sauf --dry-run)
  NTFY_SERVER         défaut https://ntfy.sh
  NTFY_TOKEN          jeton d'accès ntfy (optionnel)
  LEAD_MIN            minutes d'avance de la notification (défaut 15)
  MIN_ELEV            élévation minimale en degrés (défaut 20)
  MIN_SATS            nombre minimal de satellites visibles en même temps (défaut 5)
  MAX_ALT_KM          altitude orbitale max des satellites retenus (défaut 450)
  SUN_MAX_ALT         hauteur max du Soleil pour l'observateur (défaut -6)
  HOURS               fenêtre de prévision en heures (défaut 30)
  TZ_NAME             fuseau pour l'affichage (défaut Europe/Paris)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import requests

warnings.filterwarnings("ignore", module="skyfield_data")
from skyfield.api import EarthSatellite, Loader, wgs84  # noqa: E402
from skyfield_data import get_skyfield_data_path  # noqa: E402

CELESTRAK_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=last-30-days&FORMAT=json"
CACHE_MAX_AGE_S = 2 * 3600  # CelesTrak ne met à jour que toutes les ~2 h
STEP_S = 20
MERGE_GAP_S = 180
MU_EARTH = 398600.4418  # km^3/s^2
R_EARTH = 6378.137
USER_AGENT = "starlink-train-alert/1.0 (personal use)"

COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]


def compass(az_deg: float) -> str:
    return COMPASS[int((az_deg % 360) / 22.5 + 0.5) % 16]


def circ_mean_deg(values) -> float:
    r = np.radians(np.asarray(values))
    return math.degrees(math.atan2(np.sin(r).mean(), np.cos(r).mean())) % 360


def mean_altitude_km(mean_motion_rev_day: float) -> float:
    n = mean_motion_rev_day * 2 * math.pi / 86400.0
    return (MU_EARTH / n**2) ** (1 / 3) - R_EARTH


# --------------------------------------------------------------------------- #
# Données orbitales
# --------------------------------------------------------------------------- #
def load_omm(cache_dir: Path, source_file: str | None = None) -> list[dict]:
    """Télécharge (ou relit le cache de) l'OMM des lancements des 30 derniers jours."""
    if source_file:
        return json.loads(Path(source_file).read_text())

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = cache_dir / "last-30-days.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < CACHE_MAX_AGE_S:
        return json.loads(cache.read_text())

    try:
        r = requests.get(CELESTRAK_URL, timeout=60, headers={"User-Agent": USER_AGENT})
        if r.status_code == 200:
            data = r.json()
            cache.write_text(json.dumps(data))
            return data
        print(f"[warn] CelesTrak a répondu HTTP {r.status_code}", file=sys.stderr)
    except (requests.RequestException, ValueError) as e:
        print(f"[warn] Téléchargement CelesTrak impossible : {e}", file=sys.stderr)

    if cache.exists():
        print("[warn] Utilisation du cache existant (plus ancien que 2 h).", file=sys.stderr)
        return json.loads(cache.read_text())
    # Sortie sans erreur : les notifications déjà programmées restent valables
    # et l'exécution suivante réessaiera.
    print("Aucune donnée orbitale disponible : exécution ignorée.", file=sys.stderr)
    sys.exit(0)


def launch_of(object_id: str) -> str:
    m = re.match(r"^(\d{4}-\d{3})", object_id or "")
    return m.group(1) if m else "inconnu"


# --------------------------------------------------------------------------- #
# Calcul des passages
# --------------------------------------------------------------------------- #
@dataclass
class TrainPass:
    launch: str
    start: datetime
    end: datetime
    n_sats_total: int
    n_sats_max: int
    max_elev: float
    az_start: float
    az_peak: float
    az_end: float
    elev_peak: float

    @property
    def duration_min(self) -> float:
        return (self.end - self.start).total_seconds() / 60


def find_train_passes(omm: list[dict], lat: float, lon: float, alt_m: float,
                      start: datetime, hours: float, min_elev: float,
                      min_sats: int, max_alt_km: float, sun_max_alt: float,
                      verbose: bool = False) -> list[TrainPass]:
    load = Loader(get_skyfield_data_path(), expire=False, verbose=False)
    ts = load.timescale(builtin=True)
    eph = load("de421.bsp")
    earth, sun = eph["earth"], eph["sun"]
    observer = wgs84.latlon(lat, lon, elevation_m=alt_m)

    n_steps = int(hours * 3600 / STEP_S) + 1
    t0 = ts.from_datetime(start)
    t_all = ts.tt_jd(t0.tt + np.arange(n_steps) * STEP_S / 86400.0)

    # 1) Instants où l'observateur est dans la nuit
    sun_alt = (earth + observer).at(t_all).observe(sun).apparent().altaz()[0].degrees
    dark_idx = np.nonzero(sun_alt <= sun_max_alt)[0]
    if dark_idx.size == 0:
        return []
    t = ts.tt_jd(t_all.tt[dark_idx])
    times_utc = [start + timedelta(seconds=int(i) * STEP_S) for i in dark_idx]

    # 2) Regroupement des satellites Starlink par lancement
    groups: dict[str, list[dict]] = {}
    for rec in omm:
        if not str(rec.get("OBJECT_NAME", "")).upper().startswith("STARLINK"):
            continue
        try:
            if mean_altitude_km(float(rec["MEAN_MOTION"])) > max_alt_km:
                continue
        except (KeyError, ValueError):
            continue
        groups.setdefault(launch_of(rec.get("OBJECT_ID", "")), []).append(rec)

    passes: list[TrainPass] = []
    for launch, recs in sorted(groups.items()):
        if len(recs) < min_sats:
            continue
        vis_rows, el_rows, az_rows = [], [], []
        for rec in recs:
            try:
                sat = EarthSatellite.from_omm(ts, rec)
            except Exception as e:  # noqa: BLE001
                if verbose:
                    print(f"[warn] {rec.get('OBJECT_NAME')}: {e}", file=sys.stderr)
                continue
            el, az, _ = (sat - observer).at(t).altaz()
            el, az = el.degrees, az.degrees
            above = el >= min_elev
            vis = np.zeros_like(above)
            if above.any():
                idx = np.nonzero(above)[0]
                lit = sat.at(ts.tt_jd(t.tt[idx])).is_sunlit(eph)
                vis[idx] = lit
            vis_rows.append(vis)
            el_rows.append(el)
            az_rows.append(az)
        if not vis_rows:
            continue
        vis_m = np.array(vis_rows)
        el_m = np.array(el_rows)
        az_m = np.array(az_rows)
        count = vis_m.sum(axis=0)
        any_vis = count >= 1

        # 3) Segments où au moins un satellite du lancement est visible (trous de
        #    moins de 3 min fusionnés), retenus si MIN_SATS sont visibles ensemble.
        k = 0
        while k < len(any_vis):
            if not any_vis[k]:
                k += 1
                continue
            j = k
            while True:
                nxt = j + 1
                while nxt < len(any_vis) and not any_vis[nxt]:
                    nxt += 1
                if (nxt < len(any_vis)
                        and dark_idx[nxt] - dark_idx[j] <= MERGE_GAP_S // STEP_S):
                    j = nxt
                else:
                    break
            if count[k:j + 1].max() < min_sats:
                k = j + 1
                continue
            seg = slice(k, j + 1)
            seg_vis = vis_m[:, seg]
            el_masked = np.where(seg_vis, el_m[:, seg], -90)
            peak_col = int(np.argmax(el_masked.max(axis=0)))
            sats_seen = seg_vis.any(axis=1)
            passes.append(TrainPass(
                launch=launch,
                start=times_utc[k],
                end=times_utc[j] + timedelta(seconds=STEP_S),
                n_sats_total=int(sats_seen.sum()),
                n_sats_max=int(count[seg].max()),
                max_elev=float(el_masked.max()),
                az_start=circ_mean_deg(az_m[vis_m[:, k], k]),
                az_peak=circ_mean_deg(az_m[seg_vis[:, peak_col], k + peak_col]),
                az_end=circ_mean_deg(az_m[vis_m[:, j], j]),
                elev_peak=float(el_masked[:, peak_col].max()),
            ))
            k = j + 1
    passes.sort(key=lambda p: p.start)
    return passes


# --------------------------------------------------------------------------- #
# Notifications ntfy
# --------------------------------------------------------------------------- #
def sequence_id(p: TrainPass) -> str:
    # Identifiant stable par passage : arrondi à l'heure (les passages d'un même
    # train sont espacés d'~95 min), pour remplacer et non dupliquer.
    rounded = (p.start + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    return f"starlink-{p.launch}-{rounded:%Y%m%d%H}"


def format_message(p: TrainPass, tz: ZoneInfo, lead_min: int) -> tuple[str, str]:
    s, e = p.start.astimezone(tz), p.end.astimezone(tz)
    title = f"Starlink train à {s:%H:%M} (dans ~{lead_min} min)"
    body = (
        f"Lancement {p.launch} : jusqu'à {p.n_sats_max} satellites visibles en même temps "
        f"({p.n_sats_total} au total).\n"
        f"Apparition {s:%H:%M} vers le {compass(p.az_start)} ({p.az_start:.0f}°), "
        f"hauteur max {p.max_elev:.0f}° vers le {compass(p.az_peak)}, "
        f"fin {e:%H:%M} vers le {compass(p.az_end)}.\n"
        f"Durée ~{max(1, round(p.duration_min))} min."
    )
    return title, body


def schedule(p: TrainPass, server: str, topic: str, token: str | None,
             tz: ZoneInfo, lead_min: int, now: datetime) -> str:
    title, body = format_message(p, tz, lead_min)
    fire = p.start - timedelta(minutes=lead_min)
    params = {"title": title}  # paramètre d'URL : gère les accents sans souci
    headers = {
        "Tags": "satellite,stars",
        "Priority": "high",
        "Click": "https://www.heavens-above.com/",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if fire > now + timedelta(seconds=30):
        headers["At"] = str(int(fire.timestamp()))
        when = f"programmée pour {fire.astimezone(tz):%d/%m %H:%M}"
    else:
        when = "envoyée immédiatement"
    url = f"{server.rstrip('/')}/{topic}/{sequence_id(p)}"
    r = requests.post(url, params=params, data=body.encode("utf-8"), headers=headers, timeout=30)
    r.raise_for_status()
    return when


def send_test(server: str, topic: str, token: str | None) -> None:
    headers = {"Tags": "satellite", "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = requests.post(f"{server.rstrip('/')}/{topic}",
                      params={"title": "Starlink Train Alert : test OK"},
                      data="Les notifications arrivent bien sur ce téléphone.".encode("utf-8"),
                      headers=headers, timeout=30)
    r.raise_for_status()


# --------------------------------------------------------------------------- #
def main() -> None:
    env = os.environ.get
    ap = argparse.ArgumentParser(description="Alerte de passage de Starlink trains visibles.")
    ap.add_argument("--lat", type=float, default=env("LAT"))
    ap.add_argument("--lon", type=float, default=env("LON"))
    ap.add_argument("--alt-m", type=float, default=float(env("ALT_M", 100)))
    ap.add_argument("--topic", default=env("NTFY_TOPIC"))
    ap.add_argument("--server", default=env("NTFY_SERVER", "https://ntfy.sh"))
    ap.add_argument("--token", default=env("NTFY_TOKEN") or None)
    ap.add_argument("--lead-min", type=int, default=int(env("LEAD_MIN", 15)))
    ap.add_argument("--min-elev", type=float, default=float(env("MIN_ELEV", 20)))
    ap.add_argument("--min-sats", type=int, default=int(env("MIN_SATS", 5)))
    ap.add_argument("--max-alt-km", type=float, default=float(env("MAX_ALT_KM", 450)))
    ap.add_argument("--sun-max-alt", type=float, default=float(env("SUN_MAX_ALT", -6)))
    ap.add_argument("--hours", type=float, default=float(env("HOURS", 30)))
    ap.add_argument("--tz", default=env("TZ_NAME", "Europe/Paris"))
    ap.add_argument("--cache-dir", default=env("CACHE_DIR", ".cache"))
    ap.add_argument("--omm-file", help="fichier OMM JSON local (au lieu de CelesTrak)")
    ap.add_argument("--start", help="début de la fenêtre, ISO 8601 UTC (défaut : maintenant)")
    ap.add_argument("--dry-run", action="store_true", help="affiche les passages sans notifier")
    ap.add_argument("--test-notification", action="store_true", help="envoie une notification de test")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    tz = ZoneInfo(a.tz)
    if a.test_notification:
        if not a.topic:
            sys.exit("NTFY_TOPIC manquant.")
        send_test(a.server, a.topic, a.token)
        print("Notification de test envoyée.")
        return
    if a.lat is None or a.lon is None:
        sys.exit("Position manquante : définir LAT et LON (ou --lat/--lon).")
    if not a.dry_run and not a.topic:
        sys.exit("NTFY_TOPIC manquant (ou utiliser --dry-run).")

    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc) if a.start else now

    omm = load_omm(Path(a.cache_dir), a.omm_file)
    passes = find_train_passes(omm, a.lat, a.lon, a.alt_m, start, a.hours, a.min_elev,
                               a.min_sats, a.max_alt_km, a.sun_max_alt, a.verbose)

    n_starlink = sum(1 for r in omm if str(r.get("OBJECT_NAME", "")).upper().startswith("STARLINK"))
    print(f"{n_starlink} satellites Starlink lancés ces 30 derniers jours analysés, "
          f"{len(passes)} passage(s) de train visible(s) dans les {a.hours:.0f} h.")
    for p in passes:
        title, body = format_message(p, tz, a.lead_min)
        status = ""
        if not a.dry_run:
            try:
                status = " -> notification " + schedule(p, a.server, a.topic, a.token,
                                                        tz, a.lead_min, now)
            except requests.RequestException as e:
                status = f" -> ÉCHEC de l'envoi ntfy : {e}"
        print(f"\n* {title}{status}\n  " + body.replace("\n", "\n  "))


if __name__ == "__main__":
    main()
