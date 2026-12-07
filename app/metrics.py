"""Metriques Prometheus (hub 1.40.0) : GET /metrics, format texte. Pour le Prometheus / Grafana de TrueNAS :
file, debit, place gagnee et restante, disque des medias, hosts, echecs ouverts par cause, VMAF. Que des comptes,
aucun chemin ni secret ; jamais expose par le relais (seuls /api/agent/*, /enroll/* et /agent/agent.py le sont).
Reglage metrics.enabled (actif par defaut)."""
import json
import re
import time

from . import agents, config, db, jobs, space, vmaf


def _esc(v):
    return str(v).replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')


def render():
    out = []

    def m(name, help_, kind, samples):
        out.append('# HELP reencodearr_%s %s' % (name, help_))
        out.append('# TYPE reencodearr_%s %s' % (name, kind))
        for labels, v in samples:
            lab = ','.join('%s="%s"' % (k, _esc(x)) for k, x in labels.items())
            out.append('reencodearr_%s%s %s' % (name, '{%s}' % lab if lab else '', v if v is not None else 'NaN'))

    m('info', 'Version du hub', 'gauge', [({'version': config.VERSION}, 1)])
    st = {r['status']: r['n'] for r in db.q('SELECT status, COUNT(*) n FROM jobs GROUP BY status')}
    m('jobs', 'Fichiers par etat', 'gauge',
      [({'status': s}, st.get(s, 0)) for s in ('queued', 'claimed', 'encoding', 'uploading', 'verifying', 'done',
                                                'skipped', 'failed', 'canceled')])
    sp = space.info()
    m('saved_bytes', 'Place gagnee depuis le debut', 'gauge', [({}, sp['saved'])])
    m('left_bytes', 'Place encore a gagner (estimation)', 'gauge', [({}, sp['left'])])
    m('todo_bytes', 'Taille des fichiers encore a encoder', 'gauge', [({}, sp['todo'])])
    m('queue_bytes', 'Taille restante de la file', 'gauge', [({}, jobs.queue_remaining())])
    m('throughput_bytes_per_second', 'Debit de la ferme (6 h)', 'gauge', [({}, jobs.throughput() or 0)])
    m('disk_size_bytes', 'Taille du disque des medias', 'gauge', [({'disk': d['label']}, d['total']) for d in sp['disks']])
    m('disk_free_bytes', 'Place libre du disque des medias', 'gauge', [({'disk': d['label']}, d['free']) for d in sp['disks']])
    now = time.time()
    hosts = db.q('SELECT id, name, enabled, last_seen, info FROM hosts')
    per = {r['host_id']: r for r in db.q("SELECT host_id, COUNT(*) n, COALESCE(SUM(src_size-out_size),0) s FROM jobs "
                                         "WHERE status='done' AND out_size>0 GROUP BY host_id")}
    run = {r['host_id']: r['n'] for r in db.q("SELECT host_id, COUNT(*) n FROM jobs WHERE status IN %s GROUP BY host_id"
                                              % jobs.RUNNING_SQL)}
    m('host_online', 'Host en ligne (signe de vie < 45 s)', 'gauge',
      [({'host': h['name']}, int(bool(h['enabled']) and now - (h['last_seen'] or 0) < 45)) for h in hosts])
    m('host_running', 'Fichiers en cours par host', 'gauge', [({'host': h['name']}, run.get(h['id'], 0)) for h in hosts])
    m('host_done', 'Fichiers remplaces par host', 'counter',
      [({'host': h['name']}, per[h['id']]['n'] if h['id'] in per else 0) for h in hosts])
    m('host_saved_bytes', 'Place gagnee par host', 'counter',
      [({'host': h['name']}, per[h['id']]['s'] if h['id'] in per else 0) for h in hosts])
    late = {n for n, _, _ in agents.late_hosts()}
    m('host_agent_late', 'Agent en retard de version depuis plus de 2 h', 'gauge',
      [({'host': h['name'], 'version': json.loads(h['info'] or '{}').get('version') or ''}, int(h['name'] in late))
       for h in hosts])
    causes = {}
    for r in db.q("SELECT error FROM jobs WHERE status='failed' AND dismissed=0"):
        c = re.sub(r'\s*\(.*$', '', (r['error'] or 'inconnu'))[:60]
        causes[c] = causes.get(c, 0) + 1
    m('failures_open', 'Echecs ouverts par cause', 'gauge',
      [({'cause': c}, n) for c, n in sorted(causes.items(), key=lambda x: -x[1])[:15]])
    q = vmaf.summary(now - 7 * 86400)
    m('vmaf_avg_7d', 'Note VMAF moyenne des 7 derniers jours', 'gauge', [({}, q['avg'])])
    m('vmaf_samples_7d', 'Mesures VMAF des 7 derniers jours', 'gauge', [({}, q['n'])])
    return '\n'.join(out) + '\n'
