"""Bulk aircraft illustrations through the OpenAI Batch image API.

The manifest lists every model. A shot is sent for generation only when the
spreadsheet facts can tell that airplane from the others. Cockpits are held,
because the sheet has no panel to draw. Finished files are WebP at one size.
Nothing is uploaded until a review of the first models is approved.
"""
from __future__ import annotations

import io
import json
import os
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MANIFEST_PATH = ROOT / 'static' / 'data' / 'aircraft_image_manifest.json'
URLS_PATH = ROOT / 'static' / 'data' / 'aircraft_image_urls.json'
STATE_DIR = ROOT / 'instance' / 'aircraft_image_pipeline'
STATE_PATH = STATE_DIR / 'state.json'

IMAGE_MODEL = 'gpt-image-2.5-sunburst'
IMAGE_SIZE = (1536, 1024)
IMAGE_SIZE_API = '1536x1024'
IMAGE_QUALITY = 'high'
MAX_ATTEMPTS = 3
REVIEW_LIMIT = 5
REVIEW_NAMES = ('VISION SF50', 'DA 62', 'KODIAK 100', 'PC-24', 'GLOBAL 7500')

# The image guide's calculator prices a high 1536x1024 image at $0.04116 on the
# standard $30-per-million image-output rate, which is 1,372 output tokens.
# Batch image output is half of that, $15 per million tokens.
OUTPUT_TOKENS = 1372
BATCH_IMAGE_OUTPUT_PER_MILLION = 15.0
BATCH_TEXT_INPUT_PER_MILLION = 2.50

ILLUSTRATION = (
    'Technical illustration of the aircraft type for a model profile. '
    'This is not a photograph of a real airplane, not a specific serial number, '
    'and not a manufacturer press photo. No people, no readable text, no logos, '
    'no airline livery, and no tail number. Use only the stated engine count, '
    'cabin size, and passenger count. Do not invent a tail shape, window count, '
    'or engine count.'
)
VIEWS = {
    'exterior': (
        'Three-quarter front view on a light gray ramp in bright overcast daylight. '
        'The whole airplane is in frame, nose toward the left, camera level.'
    ),
    'cabin': (
        'Passenger cabin only, seen from the entry looking aft. Even warm cabin light '
        'and leather seats, in true proportion. Do not show the cockpit.'
    ),
    'cabin-extra': (
        'A second passenger-cabin view farther aft, showing the club seats or divan. '
        'Same light and materials as the first cabin view. Do not show the cockpit.'
    ),
}
COCKPIT_HOLD = (
    'The spreadsheet has no panel, avionics, or crew-seat layout, so the cockpit '
    'cannot be drawn accurately without a reference photograph.'
)
SIZE_RE = re.compile(r'Published airplane size: ([^.]+)\.')
CABIN_RE = re.compile(r'Published cabin: ([^.]+)\.')
LABELS = {
    'exterior': 'Exterior',
    'cabin': 'Passenger cabin',
    'cockpit': 'Cockpit',
    'cabin-extra': 'Additional cabin',
}


def load_manifest(path: Path | None = None) -> dict:
    return json.loads((path or MANIFEST_PATH).read_text())


def _shot(aircraft: dict, role: str) -> dict | None:
    for shot in aircraft.get('shots') or []:
        if shot.get('role') == role:
            return shot
    return None


def airframe_key(aircraft: dict) -> tuple:
    prompt = (_shot(aircraft, 'exterior') or {}).get('prompt') or ''
    size = SIZE_RE.search(prompt)
    cabin = CABIN_RE.search(prompt)
    return (
        aircraft.get('manufacturer') or '',
        aircraft.get('type') or '',
        aircraft.get('multi_engine') or '',
        aircraft.get('passengers'),
        size.group(1) if size else '',
        cabin.group(1) if cabin else '',
    )


def illustration_prompt(aircraft: dict, role: str) -> str:
    source = (_shot(aircraft, role) or {}).get('prompt') or ''
    marker = 'Subject:'
    subject = source[source.index(marker):] if marker in source else source
    return f'{ILLUSTRATION} {VIEWS[role]} {subject}'.strip()


def build_jobs(aircraft_list: list[dict]) -> list[dict]:
    """One job per requested shot. Held jobs are not sent to the image model."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for aircraft in aircraft_list:
        groups[airframe_key(aircraft)].append(aircraft)
    jobs = []
    for key, members in groups.items():
        names = [item.get('name') or '' for item in members]
        missing_facts = not key[4] or not key[5]
        shared = len(members) > 1
        if shared:
            listed = ', '.join(names)
            share_reason = (
                f'These models share the same published size, cabin, engine count, and passenger count, '
                f'so a separate exterior or cabin cannot be drawn without a reference photograph: {listed}.'
            )
        else:
            share_reason = ''
        fact_reason = 'The manifest has no published airplane size or cabin size for this model.'
        for aircraft in members:
            roles = [shot.get('role') for shot in aircraft.get('shots') or []]
            if 'cockpit' not in roles:
                roles.append('cockpit')
            flags = []
            if shared:
                flags.append(share_reason)
            if missing_facts:
                flags.append(fact_reason)
            flags.append(COCKPIT_HOLD)
            for role in roles:
                if role not in VIEWS and role != 'cockpit':
                    continue
                if role == 'cockpit':
                    held, reason = True, COCKPIT_HOLD
                    prompt = ''
                elif shared or missing_facts:
                    held, reason = True, share_reason or fact_reason
                    prompt = ''
                else:
                    held, reason = False, ''
                    prompt = illustration_prompt(aircraft, role)
                slug = aircraft.get('slug') or ''
                jobs.append({
                    'custom_id': f"a{aircraft.get('id')}-{role}",
                    'aircraft_id': aircraft.get('id'),
                    'slug': slug,
                    'name': aircraft.get('name') or '',
                    'charter_class': aircraft.get('charter_class') or '',
                    'role': role,
                    'key': f'aircraft/{slug}/{role}.webp',
                    'prompt': prompt,
                    'held': held,
                    'hold_reason': reason,
                    'flags': flags,
                    'status': 'held' if held else 'pending',
                    'attempts': 0,
                    'batch_id': '',
                    'error': '',
                })
    return jobs


def estimate_usd(job: dict) -> float:
    """Batch estimate for one image. Output tokens are the published high-size figure."""
    if job.get('held'):
        return 0.0
    text_tokens = max(1, len(job.get('prompt') or '') // 4)
    image = OUTPUT_TOKENS * BATCH_IMAGE_OUTPUT_PER_MILLION / 1_000_000
    text = text_tokens * BATCH_TEXT_INPUT_PER_MILLION / 1_000_000
    return image + text


def estimate_total(jobs: list[dict]) -> dict:
    sendable = [job for job in jobs if not job.get('held')]
    return {
        'images': len(sendable),
        'usd': round(sum(estimate_usd(job) for job in sendable), 2),
        'per_image_output_usd': round(OUTPUT_TOKENS * BATCH_IMAGE_OUTPUT_PER_MILLION / 1_000_000, 5),
    }


def choose_review(aircraft_list: list[dict], jobs: list[dict], limit: int = REVIEW_LIMIT) -> list[dict]:
    eligible = {job['aircraft_id'] for job in jobs if job['role'] == 'exterior' and not job['held']}
    by_name = {aircraft.get('name'): aircraft for aircraft in aircraft_list if aircraft.get('id') in eligible}
    chosen = []
    for name in REVIEW_NAMES:
        aircraft = by_name.get(name)
        if aircraft and aircraft not in chosen:
            chosen.append(aircraft)
    used = {aircraft.get('charter_class') for aircraft in chosen}
    rest = [aircraft for aircraft in aircraft_list if aircraft.get('id') in eligible and aircraft not in chosen]
    rest.sort(key=lambda aircraft: (aircraft.get('charter_class') or '', len(aircraft.get('name') or ''), aircraft.get('id') or 0))
    for aircraft in rest:
        if len(chosen) >= limit:
            break
        if aircraft.get('charter_class') in used:
            continue
        chosen.append(aircraft)
        used.add(aircraft.get('charter_class'))
    if len(chosen) < limit:
        for aircraft in rest:
            if aircraft not in chosen:
                chosen.append(aircraft)
            if len(chosen) >= limit:
                break
    return chosen[:limit]


def review_jobs(jobs: list[dict], chosen: list[dict]) -> list[dict]:
    slugs = {aircraft.get('slug') for aircraft in chosen}
    return [job for job in jobs if job['slug'] in slugs and not job['held']]


def optimize_webp(raw: bytes) -> bytes:
    """One canvas size, compressed WebP. A different source size is fitted, not stretched."""
    from PIL import Image

    image = Image.open(io.BytesIO(raw))
    image = image.convert('RGB')
    target = IMAGE_SIZE
    if image.size != target:
        scale = min(target[0] / image.width, target[1] / image.height)
        resized = image.resize(
            (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
            Image.Resampling.LANCZOS,
        )
        canvas = Image.new('RGB', target, (232, 232, 232))
        canvas.paste(resized, ((target[0] - resized.width) // 2, (target[1] - resized.height) // 2))
        image = canvas
    out = io.BytesIO()
    image.save(out, format='WEBP', quality=80, method=6)
    return out.getvalue()


def load_state() -> dict:
    if not STATE_PATH.is_file():
        return {'review_approved': False, 'batches': [], 'jobs': {}}
    return json.loads(STATE_PATH.read_text())


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix('.tmp')
    temporary.write_text(json.dumps(state, indent=2))
    temporary.replace(STATE_PATH)


def merge_jobs(state: dict, jobs: list[dict]) -> dict:
    """Keep completed work. A new plan does not send those shots again."""
    stored = state.setdefault('jobs', {})
    for job in jobs:
        previous = stored.get(job['custom_id']) or {}
        if previous.get('status') in ('completed', 'published', 'submitted'):
            job['status'] = previous['status']
            job['attempts'] = previous.get('attempts') or 0
            job['batch_id'] = previous.get('batch_id') or ''
            job['error'] = previous.get('error') or ''
            job['local_path'] = previous.get('local_path') or ''
            job['url'] = previous.get('url') or ''
        elif previous.get('status') == 'failed':
            job['status'] = 'failed'
            job['attempts'] = previous.get('attempts') or 0
            job['error'] = previous.get('error') or ''
        stored[job['custom_id']] = job
    return state


def jobs_ready(state: dict, scope: str) -> list[dict]:
    """Shots that still need a batch. The full fleet stays closed until review is approved."""
    if scope == 'full' and not state.get('review_approved'):
        raise RuntimeError('The five-model review has not been approved, so the full batch stays closed.')
    slugs = set(state.get('review_slugs') or [])
    ready = []
    for job in (state.get('jobs') or {}).values():
        if job.get('held'):
            continue
        if scope == 'review' and job.get('slug') not in slugs:
            continue
        if job.get('status') in ('completed', 'published', 'submitted', 'held'):
            continue
        if int(job.get('attempts') or 0) >= MAX_ATTEMPTS:
            continue
        ready.append(job)
    return ready


def batch_line(job: dict) -> dict:
    return {
        'custom_id': job['custom_id'],
        'method': 'POST',
        'url': '/v1/images/generations',
        'body': {
            'model': IMAGE_MODEL,
            'prompt': job['prompt'],
            'size': IMAGE_SIZE_API,
            'quality': IMAGE_QUALITY,
            'output_format': 'webp',
            'n': 1,
        },
    }


def progress(state: dict) -> dict:
    counts: dict[str, int] = defaultdict(int)
    for job in (state.get('jobs') or {}).values():
        counts[job.get('status') or 'pending'] += 1
    counts['total'] = sum(counts.values())
    return dict(counts)


def published_shot(slug: str, role: str) -> dict | None:
    if not URLS_PATH.is_file():
        return None
    try:
        catalog = json.loads(URLS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    record = catalog.get(slug) or {}
    shot = (record.get('shots') or {}).get(role)
    if not shot or not shot.get('url'):
        return None
    shot = dict(shot)
    shot['illustration'] = True
    return shot


def write_url_catalog(state: dict) -> None:
    catalog = {}
    if URLS_PATH.is_file():
        catalog = json.loads(URLS_PATH.read_text())
    for job in (state.get('jobs') or {}).values():
        if job.get('status') != 'published' or not job.get('url'):
            continue
        entry = catalog.setdefault(job['slug'], {
            'name': job.get('name') or '',
            'illustration': True,
            'note': 'Illustration, not a photograph of a specific airplane.',
            'shots': {},
        })
        entry['shots'][job['role']] = {'url': job['url'], 'key': job['key']}
    URLS_PATH.write_text(json.dumps(catalog, indent=2))


def upload_approved(state: dict, scope: str) -> list[dict]:
    """Put approved WebP files in the existing R2 bucket and record their public URLs."""
    if scope == 'full' and not state.get('review_approved'):
        raise RuntimeError('The five-model review has not been approved, so nothing else is uploaded.')
    import r2_storage

    if not r2_storage.is_configured():
        raise RuntimeError(
            'R2 is not configured. Set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, and R2_BUCKET_NAME.'
        )
    slugs = set(state.get('review_slugs') or [])
    uploaded = []
    for job in (state.get('jobs') or {}).values():
        if job.get('status') != 'completed':
            continue
        if scope == 'review' and job.get('slug') not in slugs:
            continue
        path = Path(job.get('local_path') or '')
        if not path.is_file():
            job['status'] = 'failed'
            job['error'] = 'The WebP file is missing, so it was not uploaded.'
            continue
        with path.open('rb') as handle:
            job['url'] = r2_storage.upload_fileobj(handle, job['key'], 'image/webp')
        job['status'] = 'published'
        uploaded.append(job)
    if uploaded:
        write_url_catalog(state)
    save_state(state)
    return uploaded
