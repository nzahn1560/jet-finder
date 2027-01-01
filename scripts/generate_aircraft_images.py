"""Prepare, submit, and resume aircraft illustration batches.

The first command to run is plan. submit-review sends only five models.
Run it again to retry failed review shots. Completed shots are left alone.
The full fleet stays closed until that review is approved.

    python scripts/generate_aircraft_images.py plan
    python scripts/generate_aircraft_images.py submit-review
    python scripts/generate_aircraft_images.py status
    python scripts/generate_aircraft_images.py collect
    python scripts/generate_aircraft_images.py publish-review
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import aircraft_images


def _load_env() -> None:
    path = ROOT / '.env'
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        text = line.strip()
        if not text or text.startswith('#') or '=' not in text:
            continue
        key, value = text.split('=', 1)
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


def _api(method: str, path: str, payload: dict | None = None, body: bytes | None = None, content_type: str | None = None):
    key = os.environ.get('OPENAI_API_KEY') or ''
    if not key:
        raise RuntimeError('OPENAI_API_KEY is not set, so no images were requested.')
    data = body
    headers = {'Authorization': f'Bearer {key}'}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers['Content-Type'] = 'application/json'
    elif content_type:
        headers['Content-Type'] = content_type
    request = urllib.request.Request(f'https://api.openai.com/v1{path}', data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', errors='replace')[:500]
        raise RuntimeError(f'OpenAI returned {exc.code}: {detail}') from exc
    if not raw:
        return {}
    return json.loads(raw)


def _upload_jsonl(lines: list[dict]) -> str:
    content = ''.join(json.dumps(line) + '\n' for line in lines).encode()
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nbatch\r\n'.encode(),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="aircraft-images.jsonl"\r\n'
            f'Content-Type: application/jsonl\r\n\r\n'
        ).encode(),
        content,
        f'\r\n--{boundary}--\r\n'.encode(),
    ]
    uploaded = _api('POST', '/files', body=b''.join(parts), content_type=f'multipart/form-data; boundary={boundary}')
    file_id = uploaded.get('id') or ''
    if not file_id:
        raise RuntimeError('OpenAI did not return a file id for the batch.')
    return file_id


def _decode_image(body: dict) -> bytes:
    import base64

    data = (body.get('data') or [{}])[0]
    encoded = data.get('b64_json') or ''
    if encoded:
        return base64.b64decode(encoded)
    url = data.get('url') or ''
    if not url:
        raise RuntimeError('The image response had no image data.')
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def plan() -> dict:
    manifest = aircraft_images.load_manifest()
    aircraft = manifest.get('aircraft') or []
    jobs = aircraft_images.build_jobs(aircraft)
    chosen = aircraft_images.choose_review(aircraft, jobs)
    state = aircraft_images.merge_jobs(aircraft_images.load_state(), jobs)
    state['review_slugs'] = [item.get('slug') for item in chosen]
    state['review_names'] = [item.get('name') for item in chosen]
    if 'review_approved' not in state:
        state['review_approved'] = False
    aircraft_images.save_state(state)
    review = aircraft_images.review_jobs(jobs, chosen)
    held = [job for job in jobs if job['held']]
    cockpit = [job for job in held if job['role'] == 'cockpit']
    shared = [job for job in held if job['role'] != 'cockpit']
    print(f'{len(aircraft)} models in the manifest.')
    print(f'{len(held)} shots held. {len(cockpit)} cockpits have no panel facts. {len(shared)} other shots match another model exactly.')
    print(
        f'Full fleet, if the review is approved later: {aircraft_images.estimate_total(jobs)["images"]} images, '
        f'about ${aircraft_images.estimate_total(jobs)["usd"]:.2f} on the Batch rate.'
    )
    review_cost = aircraft_images.estimate_total(review)
    preferred_held = [
        name for name in aircraft_images.REVIEW_NAMES
        if any(job['name'] == name and job['held'] and job['role'] == 'exterior' for job in jobs)
    ]
    if preferred_held:
        print('Named models held for a reference photograph: ' + ', '.join(preferred_held) + '.')
    watched = ('SR22', 'KING AIR 350', 'PHENOM 300', 'CHALLENGER 350', 'G650')
    watched_held = [name for name in watched if any(job['name'] == name and job['held'] and job['role'] == 'exterior' for job in jobs)]
    if watched_held:
        print('Well-known models held because a sibling has the same published size: ' + ', '.join(watched_held) + '.')
    seen = set()
    shown = 0
    for job in jobs:
        if job['role'] != 'exterior' or not job['held'] or job['hold_reason'] in seen:
            continue
        if job['hold_reason'] == aircraft_images.COCKPIT_HOLD:
            continue
        seen.add(job['hold_reason'])
        names = [item['name'] for item in jobs if item['role'] == 'exterior' and item['hold_reason'] == job['hold_reason']]
        print('Same published airframe: ' + ', '.join(names[:8]))
        shown += 1
        if shown == 3:
            break
    print(f'Review set ({len(chosen)} models, {review_cost["images"]} images): about ${review_cost["usd"]:.2f}.')
    for item in chosen:
        shots = [job['role'] for job in review if job['slug'] == item.get('slug')]
        print(f"  {item.get('name')} — {', '.join(shots)}")
    print('The full batch was not submitted.')
    return state


def submit_review() -> None:
    state = aircraft_images.load_state()
    if not state.get('jobs'):
        state = plan()
    ready = aircraft_images.jobs_ready(state, 'review')
    if not ready:
        print('No review images are waiting. Completed shots are left as they are.')
        return
    lines = [aircraft_images.batch_line(job) for job in ready]
    cost = aircraft_images.estimate_total(ready)
    file_id = _upload_jsonl(lines)
    batch = _api('POST', '/batches', {
        'input_file_id': file_id,
        'endpoint': '/v1/images/generations',
        'completion_window': '24h',
        'metadata': {'purpose': 'aircraft-image-review'},
    })
    batch_id = batch.get('id') or ''
    for job in ready:
        stored = state['jobs'][job['custom_id']]
        stored['status'] = 'submitted'
        stored['batch_id'] = batch_id
        stored['attempts'] = int(stored.get('attempts') or 0) + 1
    state.setdefault('batches', []).append({
        'id': batch_id,
        'purpose': 'review',
        'status': batch.get('status') or 'validating',
        'input_file_id': file_id,
        'images': len(ready),
    })
    aircraft_images.save_state(state)
    print(f'Submitted {len(ready)} review images as {batch_id}. Estimated Batch cost about ${cost["usd"]:.2f}.')
    print('The rest of the fleet was not submitted.')


def collect() -> None:
    state = aircraft_images.load_state()
    open_batches = [item for item in state.get('batches') or [] if item.get('status') not in ('completed', 'failed', 'expired', 'cancelled')]
    for item in open_batches:
        batch = _api('GET', f"/batches/{item['id']}")
        item['status'] = batch.get('status') or item.get('status')
        output_id = batch.get('output_file_id') or ''
        error_id = batch.get('error_file_id') or ''
        if item['status'] != 'completed' or not output_id:
            print(f"{item['id']} is {item['status']}.")
            continue
        rows = [json.loads(line) for line in _download(output_id).splitlines() if line.strip()]
        _apply_rows(state, rows, item['id'])
        if error_id:
            for line in _download(error_id).splitlines():
                if line.strip():
                    _apply_rows(state, [json.loads(line)], item['id'])
    aircraft_images.save_state(state)
    counts = aircraft_images.progress(state)
    print('Progress: ' + ', '.join(f'{key} {value}' for key, value in sorted(counts.items())))


def _download(file_id: str) -> str:
    key = os.environ.get('OPENAI_API_KEY') or ''
    request = urllib.request.Request(
        f'https://api.openai.com/v1/files/{file_id}/content',
        headers={'Authorization': f'Bearer {key}'},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return response.read().decode('utf-8')


def _apply_rows(state: dict, rows: list[dict], batch_id: str) -> None:
    review_root = aircraft_images.STATE_DIR / 'review'
    for row in rows:
        custom_id = row.get('custom_id') or ''
        job = (state.get('jobs') or {}).get(custom_id)
        if not job or job.get('status') in ('completed', 'published'):
            continue
        response = row.get('response') or {}
        error = row.get('error') or (response.get('body') or {}).get('error')
        status_code = response.get('status_code') or 0
        if error or status_code >= 400:
            job['status'] = 'failed'
            job['batch_id'] = batch_id
            job['error'] = str(error or status_code)[:500]
            continue
        try:
            raw = _decode_image(response.get('body') or {})
            webp = aircraft_images.optimize_webp(raw)
        except Exception as exc:
            job['status'] = 'failed'
            job['error'] = str(exc)[:500]
            continue
        path = review_root / job['slug'] / f"{job['role']}.webp"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(webp)
        job['status'] = 'completed'
        job['local_path'] = str(path)
        job['error'] = ''
        job['batch_id'] = batch_id


def publish_review() -> None:
    state = aircraft_images.load_state()
    if not state.get('review_approved'):
        raise RuntimeError('Approve the five review models before uploading them.')
    uploaded = aircraft_images.upload_approved(state, 'review')
    print(f'Uploaded {len(uploaded)} approved illustrations to R2.')


def main() -> None:
    _load_env()
    command = sys.argv[1] if len(sys.argv) > 1 else 'plan'
    if command == 'plan':
        plan()
    elif command == 'submit-review':
        submit_review()
    elif command == 'status':
        state = aircraft_images.load_state()
        print(json.dumps({'progress': aircraft_images.progress(state), 'batches': state.get('batches') or [], 'review': state.get('review_names') or []}, indent=2))
    elif command == 'collect':
        collect()
    elif command == 'publish-review':
        publish_review()
    else:
        raise SystemExit('Use plan, submit-review, status, collect, or publish-review.')


if __name__ == '__main__':
    main()
