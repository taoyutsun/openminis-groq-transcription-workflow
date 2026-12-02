"""Transcription only: fixed OpenAI origin, JSON text, validated checkpoints."""
import hashlib
import json
import math
import os
import pathlib
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid

MODEL = 'gpt-transcribe'
ENDPOINT = 'https://api.openai.com/v1/audio/transcriptions'
MAX_AUDIO_BYTES = 24_000_000
VERSION = 1

class ProviderError(RuntimeError):
    pass

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def atomic(path, data):
    path = pathlib.Path(path)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix='.tmp-') as f:
            tmp = pathlib.Path(f.name)
            f.write(data.encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def put_json(path, data):
    atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def sha256_file(path):
    out = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            out.update(block)
    return out.hexdigest()


def identity(source, language, chunk_seconds, backend, digest=None):
    return {'version': VERSION, 'provider': 'openai', 'model': MODEL,
            'source_path': str(source.resolve()), 'source_sha256': digest or sha256_file(source),
            'language': language, 'chunk_seconds': chunk_seconds, 'backend': backend,
            'format': 'flac-16000-mono/json-text', 'overlap_seconds': 0}


def output_stem(source):
    return source.stem.encode('utf-8')[:160].decode('utf-8', 'ignore')


def identify_folder(settings):
    encoded = json.dumps(settings, ensure_ascii=False, sort_keys=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()[:20]


def media_tool(name='auto'):
    if name in ('ffmpeg', 'auto') and shutil.which('ffmpeg') and shutil.which('ffprobe'):
        return 'ffmpeg'
    if name in ('sox', 'auto') and shutil.which('sox'):
        return 'sox'
    raise RuntimeError('缺少音訊工具，請安裝 sox 或 ffmpeg（含 ffprobe）。')


def media(command):
    try:
        return subprocess.check_output(command, stderr=subprocess.PIPE, text=True, timeout=1800)
    except (subprocess.SubprocessError, OSError):
        raise RuntimeError('音訊工具執行失敗；請確認檔案可讀及解碼器支援。') from None


def duration(source, backend):
    command = (['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries',
                'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(source)]
               if backend == 'ffmpeg' else ['sox', '--i', '-D', str(source)])
    try:
        result = float(media(command).strip())
        if not math.isfinite(result) or result <= 0:
            raise ValueError
        return result
    except ValueError:
        raise RuntimeError('無法取得有效音訊長度。') from None


def convert(source, target, start, length, backend):
    command = (['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', str(start),
                '-i', str(source), '-t', str(length), '-map', '0:a:0', '-ar', '16000',
                '-ac', '1', '-c:a', 'flac', str(target)] if backend == 'ffmpeg'
               else ['sox', str(source), '-r', '16000', '-c', '1', str(target),
                     'trim', str(start), str(length)])
    media(command)


def multipart(audio, language):
    boundary = uuid.uuid4().hex
    fields = {'model': MODEL, 'response_format': 'json'}
    if language != 'auto':
        fields['languages[]'] = language
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode('ascii')
             for k, v in fields.items()]
    parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="chunk.flac"\r\n'
                  'Content-Type: audio/flac\r\n\r\n'.encode('ascii'), audio,
                  f'\r\n--{boundary}--\r\n'.encode('ascii')])
    return f'multipart/form-data; boundary={boundary}', b''.join(parts)


def transcribe(path, language):
    key = os.environ.get('OPENAI_API_KEY', '').strip()
    if not key:
        raise ProviderError('缺少 OPENAI_API_KEY；請在 Open Minis 安全的環境變數設定中配置。')
    if not 0 < path.stat().st_size <= MAX_AUDIO_BYTES:
        raise ProviderError('片段為空或超過安全上傳大小；請縮短分段後重試。')
    ctype, body = multipart(path.read_bytes(), language)
    request = urllib.request.Request(ENDPOINT, data=body, method='POST', headers={
        'Content-Type': ctype, 'Authorization': f'Bearer {key}', 'Accept': 'application/json'})
    transport = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    # Some connection/time-out failures occur after processing. Do not automatically
    # resend ambiguous requests; checkpoints keep already acknowledged chunks.
    for attempt in range(3):
        try:
            with transport.open(request, timeout=180) as response:
                data = json.loads(response.read(8_000_001))
            break
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status == 429:
                delay = exc.headers.get('Retry-After', '')
                hold = f'，Retry-After: {delay} 秒' if delay.isdecimal() and len(delay) < 8 else ''
                raise ProviderError(f'OpenAI HTTP 429{hold}；已暫停批次，待用量恢復後重跑。') from None
            if status in (502, 503, 504) and attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            if status in (401, 403):
                raise ProviderError(f'OpenAI HTTP {status}；請確認金鑰、專案權限及模型可用性。') from None
            raise ProviderError(f'OpenAI HTTP {status}；已暫停批次。') from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError):
            raise ProviderError('OpenAI 連線失敗或回傳格式異常；已保存確認完成的片段，可重跑。') from None
    if not isinstance(data, dict) or not isinstance(data.get('text'), str):
        raise ProviderError('OpenAI 回應未包含文字欄位；此段未保存。')
    return data['text'].strip()


def valid_chunk(record, settings, index, start, seconds):
    return (isinstance(record, dict) and record.get('settings') == settings
            and record.get('index') == index and record.get('start_seconds') == start
            and record.get('length_seconds') == seconds and isinstance(record.get('text'), str)
            and record.get('text_sha256') == hashlib.sha256(record['text'].encode('utf-8')).hexdigest())


def plan(length, seconds):
    return [(i, i * seconds, min(seconds, length - i * seconds))
            for i in range(math.ceil(length / seconds))]


def get_records(folder, settings, length):
    for i, start, size in plan(length, settings['chunk_seconds']):
        record = read_json(folder / f'chunk_{i:03d}.json')
        if not valid_chunk(record, settings, i, start, size):
            return
        yield record


def quality_report(folder, meta, empty):
    warning = 'ASR 回傳空文字；無法據此判定靜音，可能漏辨識，請人工核對原音檔。'
    meta['empty_chunks'] = empty
    meta['warnings'] = [warning] if empty else []
    meta['quality_report'] = 'quality_report.json'
    put_json(folder / 'quality_report.json', {
        'schema_version': 1, 'empty_chunks': empty, 'warnings': meta['warnings'],
        'range_basis': '音訊分段起點與長度；不是辨識文字的時間碼',
        'review_required': bool(empty)})
    put_json(folder / 'metadata.json', meta)


def completed(folder, source, settings):
    meta = read_json(folder / 'metadata.json')
    if not isinstance(meta, dict) or meta.get('complete') is not True or meta.get('settings') != settings:
        return False
    try:
        length = float(meta['duration_seconds'])
        if not math.isfinite(length) or length <= 0:
            return False
        valid = list(get_records(folder, settings, length))
        expected = math.ceil(length / settings['chunk_seconds'])
        empty = [{'index': r['index'], 'start_seconds': r['start_seconds'],
                  'end_seconds': r['start_seconds'] + r['length_seconds']}
                 for r in valid if not r['text'].strip()]
        quality = read_json(folder / 'quality_report.json')
        return (any(r['text'].strip() for r in valid) and meta.get('empty_chunks') == empty
                and isinstance(quality, dict) and quality.get('empty_chunks') == empty
                and quality.get('warnings') == meta.get('warnings')
                and len(valid) == expected == meta['chunks'] and meta['transcript_sha256'] ==
                sha256_file(folder / f'{output_stem(source)}_逐字稿.txt'))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def run(source, folder, settings):
    backend = settings['backend']
    length = duration(source, backend)
    chunks = plan(length, settings['chunk_seconds'])
    meta = {'source': source.name, 'settings': settings, 'duration_seconds': length,
            'chunks': len(chunks), 'complete': False}
    empty = []
    quality_report(folder, meta, empty)
    result = []
    initial = source.stat()
    for index, start, size in chunks:
        current = source.stat()
        if (initial.st_size, initial.st_mtime_ns) != (current.st_size, current.st_mtime_ns):
            raise RuntimeError('來源音檔在轉錄中改變，未發佈逐字稿。')
        dest = folder / f'chunk_{index:03d}.json'
        cached = read_json(dest)
        if valid_chunk(cached, settings, index, start, size):
            text = cached['text']
            print(f'[{index + 1}/{len(chunks)}] 使用已驗證片段', flush=True)
        else:
            with tempfile.TemporaryDirectory() as temp:
                audio = pathlib.Path(temp) / 'chunk.flac'
                convert(source, audio, start, size, backend)
                post_conversion = source.stat()
                if (initial.st_size, initial.st_mtime_ns) != (post_conversion.st_size, post_conversion.st_mtime_ns):
                    raise RuntimeError('來源音檔在轉換中改變，請重新執行。')
                text = transcribe(audio, settings['language'])
            put_json(dest, {'settings': settings, 'index': index, 'start_seconds': start,
                            'length_seconds': size, 'text': text,
                            'text_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest()})
            print(f'[{index + 1}/{len(chunks)}] 已保存', flush=True)
        if not text.strip():
            empty.append({'index': index, 'start_seconds': start, 'end_seconds': start + size})
            quality_report(folder, meta, empty)
            print(f'警告：片段 {index} 回傳空文字，請核對 quality_report.json。', flush=True)
        if text.strip():
            result.append(text.strip())
    if not result:
        raise RuntimeError('所有片段均無辨識文字，未標記完整，不產生摘要。')
    if sha256_file(source) != settings['source_sha256']:
        raise RuntimeError('來源音檔在轉錄中改變，未發佈逐字稿。')
    output = folder / f'{output_stem(source)}_逐字稿.txt'
    atomic(output, '\n\n'.join(result) + '\n')
    meta.update(complete=True, transcript_sha256=sha256_file(output))
    put_json(folder / 'metadata.json', meta)
