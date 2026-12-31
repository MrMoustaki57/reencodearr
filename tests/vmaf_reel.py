"""Vraie note VMAF par l'agent (CI, Linux et Windows), avec le ffmpeg que les agents installent. Sous Linux, comparee a
celle du hub sur les memes fichiers.

  python tests/vmaf_reel.py CHEMIN_FFMPEG
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-reel-')
FF = os.path.abspath(sys.argv[1])
sys.path[:0] = [ROOT, os.path.join(ROOT, 'agent')]
import agent  # noqa: E402

agent.CFG.update(dir=TMP, ffmpeg=FF)
assert agent.vmaf_ready(), 'libvmaf absent de ce ffmpeg'


def ff(*a):
    subprocess.run([FF, '-v', 'error', '-y'] + list(a), check=True)


p = lambda n: os.path.join(TMP, n)  # noqa: E731
ff('-f', 'lavfi', '-i', 'mandelbrot=s=1280x720:r=24000/1001,noise=alls=6:allf=t', '-t', '40', '-c:v', 'libx264', '-preset',
   'ultrafast', '-crf', '14', '-pix_fmt', 'yuv420p', p('a.mp4'))
for ext in ('mkv', 'ts'):
    ff('-i', p('a.mp4'), '-c', 'copy', p('o.' + ext))
good, bad = {}, {}
for ext in ('mkv', 'ts', 'mp4'):
    src = p('a.mp4') if ext == 'mp4' else p('o.' + ext)
    for crf, res in (('16', good), ('45', bad)):
        ff('-i', src, '-c:v', 'libx265', '-preset', 'ultrafast', '-crf', crf, '-pix_fmt', 'yuv420p10le', '-x265-params',
           'log-level=error', p('e.mkv'))
        t0 = time.time()
        res[ext] = agent.measure_vmaf(p('e.mkv'), src, 40, 12, lambda: '', TMP)
        line = '%s crf %s : agent %s (%.0f s)' % (ext, crf, res[ext], time.time() - t0)
        if os.name != 'nt':
            os.environ.update(DATA_DIR=p('data'), SERIES_DIR=p('s'), MOVIES_DIR=p('m'), FFMPEG_VMAF=FF)
            os.makedirs(p('data'), exist_ok=True)
            from app import vmaf
            hub = vmaf._score(src, p('e.mkv'), 40, {'seconds': 12})
            line += ', hub %s' % hub
            assert abs(hub - res[ext]) < 0.5, line
        print(line)
assert min(good.values()) > 88 and max(bad.values()) < 75, (good, bad)
print('TOUT EST BON')
shutil.rmtree(TMP, ignore_errors=True)
