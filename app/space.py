"""Place sur le disque des medias (hub 1.40.0) : un seul pool chez Sylvain (DATA2, series et films ; DATA1 = les
applications, sans video). Occupation, Go deja gagnes, Go encore a gagner (estimation, hors series « jamais »), et
date de fin estimee au debit des dernieres 24 h. Alerte au-dela de space.alert_pct (95 % par defaut)."""
import os
import time

from . import config, db, jobs, originals

_CACHE = {'t': 0, 'v': None}


def usage():
    """[(etiquette, total, libre)] des disques des series et des films. Deux points de montage du meme pool (meme
    place libre, a quelques Mo pres) ne comptent qu'une fois : on garde la plus grande taille annoncee."""
    out = []
    label = (db.get_settings().get('space') or {}).get('label') or 'Médias'
    for path in (config.SERIES_DIR, config.MOVIES_DIR):
        try:
            st = os.statvfs(path)
        except OSError:
            continue
        if not st.f_blocks:
            continue
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        same = next((i for i, (_, _, f) in enumerate(out) if abs(f - free) <= max(1 << 30, free // 1000)), None)
        if same is not None:
            if total > out[same][1]:
                out[same] = (out[same][0], total, free)
            continue
        out.append((label if not out else '%s (%s)' % (label, os.path.basename(path.rstrip('/'))), total, free))
    return out


def info(force=False):
    now = time.time()
    if not force and _CACHE['v'] and now - _CACHE['t'] < 120:
        return _CACHE['v']
    saved = db.one("SELECT COALESCE(SUM(src_size-out_size),0) s FROM jobs WHERE status='done' AND out_size>0 "
                   "AND src_size>0")['s']
    never = set(k for k, m in jobs.group_modes().items() if m == 'never')
    g = jobs.gain_estimates()
    left = sum(v for k, v in g['by'].items() if k not in never)
    kept = config.kept_codecs(db.get_settings())
    rows = db.q("SELECT series, SUM(size) s FROM episodes WHERE probe IS NOT NULL AND codec NOT IN (%s) "
                "GROUP BY series" % ','.join('?' * len(kept | set(config.HEVC_CODECS))),
                tuple(kept | set(config.HEVC_CODECS)))
    todo = sum(r['s'] or 0 for r in rows if r['series'] not in never)
    rate = jobs.throughput(24 * 3600)
    disks = [{'label': l, 'total': t, 'free': f, 'pct': round(100 * (t - f) / t, 1)} for l, t, f in usage()]
    v = {'disks': disks, 'saved': int(saved or 0), 'left': int(left), 'todo': int(todo),
         'eta_s': int(todo / rate) if rate and todo else None,
         'alert_pct': (db.get_settings().get('space') or {}).get('alert_pct', 95)}
    _CACHE.update(t=now, v=v)
    return v


def alert():
    """Texte d'alerte si un disque des medias depasse le seuil, sinon None."""
    v = info()
    # les originaux gardes quelques jours s'effacent seuls (et plus tot si la place manque) : ils ne comptent pas ;
    # retires du premier disque seulement, celui de l'alerte
    kept = originals.kept_size() if originals.days() else 0
    full = [d for i, d in enumerate(v['disks']) if v['alert_pct']
            and d['pct'] - (100 * kept / d['total'] if i == 0 else 0) >= v['alert_pct']]
    if not full:
        return None
    d = full[0]
    return '%s plein à %.0f %% (%.0f Go libres) : ≈ %.1f To encore à gagner en réencodant' % (
        d['label'], d['pct'], d['free'] / 1e9, v['left'] / 1e12)
