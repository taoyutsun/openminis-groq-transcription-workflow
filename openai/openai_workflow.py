#!/usr/bin/env python3
"""錄音機 Pro → OpenAI 逐字稿 TXT → Codex OAuth GPT 6.1 Sol 摘要。"""
import argparse
import contextlib
import os
import pathlib
import sys
import time

import minis_summary
import openai_transcribe as asr

SOURCE = pathlib.Path('/var/minis/shared/錄音輸入')
OUTPUT = pathlib.Path('/var/minis/shared/錄音逐字稿/OpenAI')
EXTENSIONS = {'.mp3', '.m4a', '.wav', '.flac', '.ogg', '.mp4', '.aac', '.webm'}


@contextlib.contextmanager
def lock(folder):
    # OS locks are released if the app/interpreter is interrupted.
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / '.workflow.lock').open('a+b') as file:
        file.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError('同一份錄音已在執行。') from None
        else:
            import fcntl
            try:
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('同一份錄音已在執行。') from None
        yield


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=pathlib.Path, default=SOURCE)
    p.add_argument('--output', type=pathlib.Path, default=OUTPUT)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--file', type=pathlib.Path, action='append')
    mode.add_argument('--all', action='store_true')
    p.add_argument('--limit', type=int, default=1)
    p.add_argument('--language', choices=['auto', 'en', 'zh', 'zh-tw'], default='auto')
    p.add_argument('--chunk-seconds', type=int, default=240)
    p.add_argument('--backend', choices=['auto', 'sox', 'ffmpeg'], default='auto')
    p.add_argument('--summary-style', choices=['original', 'cautious'], default='original')
    p.add_argument('--summary-model-entry', default=os.environ.get('MINIS_CODEX_SOL_ENTRY', ''))
    p.add_argument('--check-summary-model', action='store_true', help='唯讀確認模型列於 Agent Loop，不上傳或推論')
    p.add_argument('--dry-run', action='store_true')
    stage = p.add_mutually_exclusive_group()
    stage.add_argument('--summary-only', action='store_true', help='使用此版驗證過的 TXT；不重新上傳音檔')
    stage.add_argument('--transcribe-only', action='store_true', help='只輸出 TXT，不呼叫摘要')
    p.add_argument('--force', action='store_true', help='在新目錄重轉，不覆蓋舊結果')
    return p


def main(argv=None):
    p = parser()
    a = p.parse_args(argv)
    if a.limit < 1 or not 1 <= a.chunk_seconds <= 600:
        p.error('--limit 至少 1；--chunk-seconds 可為 1 至 600。')
    if a.force and a.summary_only:
        p.error('--force 不能與 --summary-only 併用。')
    entry = a.summary_model_entry
    if (a.check_summary_model or (not a.transcribe_only and not a.dry_run)) and not minis_summary.valid_entry(entry):
        p.error('請以 MINIS_CODEX_SOL_ENTRY 或 --summary-model-entry 指定自己的 Codex OAuth 項目（UUID/gpt-6.1-sol）。')
    try:
        if a.check_summary_model:
            minis_summary.preflight(entry)
            print('Agent Loop 模型及 OpenAI／文字能力配置檢查通過；未驗證 OAuth 登入、上游模型可用性或額度，未呼叫模型。', flush=True)
            return 0
        return process(a, entry)
    except (RuntimeError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print('已中斷；可用同一命令續跑。', file=sys.stderr, flush=True)
        return 130


def process(a, entry):
    root = a.source.expanduser()
    destination = a.output.expanduser()
    if a.file:
        files = list(dict.fromkeys((root / f.expanduser()).resolve() for f in a.file))
        if any(not f.is_file() or f.suffix.lower() not in EXTENSIONS for f in files):
            raise RuntimeError('指定音檔不存在或格式不支援。')
    else:
        if not root.is_dir():
            raise RuntimeError('來源資料夾不存在：' + str(root))
        files = sorted(f for f in root.iterdir() if f.is_file() and f.suffix.lower() in EXTENSIONS)
    if not files:
        raise RuntimeError('未找到音檔。')
    backend = asr.media_tool(a.backend)
    actions, skipped_unready, checked_bridge = 0, 0, False
    for src in files:
        if not (a.all or a.file) and actions >= a.limit:
            break
        settings = asr.identity(src, a.language, a.chunk_seconds, backend)
        stem = asr.output_stem(src)
        folder = destination / (stem + '__' + asr.identify_folder(settings))
        if a.force:
            folder = folder.with_name(folder.name + '__redo_' + str(time.time_ns()))
        is_complete = asr.completed(folder, src, settings)
        transcript = folder / f'{stem}_逐字稿.txt'
        if a.summary_only and not is_complete:
            skipped_unready += 1
            print(f'無可驗證的完整 TXT，未摘要：{src.name}', flush=True)
            continue
        if is_complete and (a.transcribe_only or minis_summary.ready(
                folder, stem, minis_summary.identity(transcript, a.summary_style, entry))):
            print('已完成，略過：' + src.name, flush=True)
            continue
        actions += 1
        print(('預覽：' if a.dry_run else '處理：') + src.name + ' → ' + str(folder), flush=True)
        if a.dry_run:
            continue
        if not a.transcribe_only and not checked_bridge:
            minis_summary.preflight(entry)
            checked_bridge = True
        with lock(folder):
            if not asr.completed(folder, src, settings):
                if a.summary_only:
                    raise RuntimeError('完整標記或逐字稿已改變；未呼叫摘要。')
                asr.run(src, folder, settings)
            if not asr.completed(folder, src, settings):
                raise RuntimeError('逐字稿未通過完整驗證；未呼叫摘要。')
            if not a.transcribe_only:
                minis_summary.run(folder, stem, a.summary_style, entry)
    if a.summary_only and skipped_unready and (a.file or not actions):
        return 1
    print(f'本次排入 {actions} 份；輸出 {destination}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
