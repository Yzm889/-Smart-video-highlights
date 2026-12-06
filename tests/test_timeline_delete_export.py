# -*- coding: utf-8 -*-
"""真实 FFmpeg 验收：删掉绿色中段，交付 MP4 只能剩红+蓝且总长缩短。"""
import json
import os
import subprocess

import pytest

import webui_server as _host  # noqa: F401  先加载宿主，解除循环导入
import movie_narrator as mn

imageio_ffmpeg = pytest.importorskip('imageio_ffmpeg')


def _run(cmd):
    result = subprocess.run(cmd, capture_output=True)
    assert result.returncode == 0, result.stderr.decode('utf-8', 'ignore')[-1500:]
    return result


def _mean_rgb(path, at, size=64):
    result = _run([imageio_ffmpeg.get_ffmpeg_exe(), '-ss', str(at), '-i', str(path),
                   '-frames:v', '1', '-vf', 'scale=%d:%d' % (size, size),
                   '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'])
    data = result.stdout
    assert len(data) == size * size * 3
    pixels = size * size
    return tuple(sum(data[channel::3]) / pixels for channel in range(3))


def test_deleted_middle_segment_is_absent_from_real_export(tmp_path, monkeypatch):
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    run = tmp_path / 'run-real-delete'
    run.mkdir()
    src = run / 'src.mp4'
    _run([exe, '-y',
          '-f', 'lavfi', '-i', 'color=c=red:s=320x240:r=10:d=3',
          '-f', 'lavfi', '-i', 'color=c=green:s=320x240:r=10:d=3',
          '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:r=10:d=3',
          '-f', 'lavfi', '-i', 'sine=frequency=330:duration=9',
          '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
          '-map', '[v]', '-map', '3:a', '-t', '9',
          '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(src)])

    audio = []
    for i, freq in enumerate((550, 660, 770)):
        path = run / ('narr%d.wav' % i)
        # 2.5 秒配音 + 默认 0.5 秒气口恰好装满 3 秒窗口，避免自动补长/裁长干扰删除验收。
        _run([exe, '-y', '-f', 'lavfi', '-i', 'sine=frequency=%d:duration=2.5' % freq, str(path)])
        audio.append(str(path))
    state = {
        'video_path': str(src),
        'segs': [[0, 3], [3, 6], [6, 9]],
        'narr': ['红色开头', '绿色中段', '蓝色结尾'],
        'narr_map': [0, 1, 2],
        'params': {'autoCut': True, 'snapShots': False, 'subtitle': {'burn': False}},
        'tts_results': [[i, audio[i]] for i in range(3)],
    }
    (run / 'tts_state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(mn, '_auto_verify_alignment', lambda *a, **kw: None)

    adjusted = [
        {'index': 0, 'text': '红色开头', 'audio': audio[0],
         'video_start': 0, 'video_end': 3, 'orig_volume': 20, 'narr_volume': 100},
        {'index': 2, 'text': '蓝色结尾', 'audio': audio[2],
         'video_start': 6, 'video_end': 9, 'orig_volume': 20, 'narr_volume': 100},
    ]
    final = mn.compose_movie_from_tts(
        str(run), progress={}, adjusted_items=adjusted, skip=[],
        user_params={'autoCut': True, 'snapShots': False,
                     'subtitle': {'burn': False}, 'autoVerify': False})
    assert os.path.isfile(final) and os.path.getsize(final) > 1024
    duration = mn.probe_audio_len(final) or 0
    assert 5.5 <= duration <= 6.5, '删掉 3 秒中段后，成片应约 6 秒，实际 %.3f' % duration

    red = _mean_rgb(final, 1.5)
    blue = _mean_rgb(final, 4.5)
    assert red[0] > 150 and red[1] < 100 and red[2] < 100, red
    assert blue[2] > 150 and blue[0] < 100 and blue[1] < 100, blue

    plan = json.loads((run / 'composed_plan.json').read_text(encoding='utf-8'))
    assert [r['source_index'] for r in plan['segments']] == [0, 2]
    assert [r['text'] for r in plan['segments']] == ['红色开头', '蓝色结尾']
