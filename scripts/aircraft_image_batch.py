"""Standalone batch pipeline for aircraft photographs.

Reads every row of static/data/aircraft_data.csv. Does not touch the website,
the old illustration pipeline, or static image files.

    python scripts/aircraft_image_batch.py plan
    python scripts/aircraft_image_batch.py verify
    python scripts/aircraft_image_batch.py submit-sample
    python scripts/aircraft_image_batch.py retest
    python scripts/aircraft_image_batch.py examples
    python scripts/aircraft_image_batch.py status
    python scripts/aircraft_image_batch.py collect
    python scripts/aircraft_image_batch.py retry
    python scripts/aircraft_image_batch.py approve
    python scripts/aircraft_image_batch.py submit-rest
    python scripts/aircraft_image_batch.py zip

submit-rest stays closed until the sample is approved. Completed JPEGs are
never sent again. OPENAI_API_KEY is read from the environment and is not written
to disk.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import charter_pricing

CSV_PATH = ROOT / 'static' / 'data' / 'aircraft_data.csv'
STATE_DIR = ROOT / 'instance' / 'aircraft_image_batch'
STATE_PATH = STATE_DIR / 'state.json'
IMAGE_DIR = STATE_DIR / 'images'
TEST_DIR = STATE_DIR / 'test-dimensions'
EXAMPLE_DIR = STATE_DIR / 'test-entrance'
PREVIOUS_DIR = STATE_DIR / 'test-previous'
MANIFEST_PATH = STATE_DIR / 'manifest.json'
ZIP_PATH = STATE_DIR / 'aircraft-images.zip'

MODEL = 'gpt-image-2.5-sunburst'
SIZE = '1536x1024'
QUALITY = 'high'
# Official GPT-Image-2.5 calculator: high, 1536x1024 = 1,372 image output tokens.
# Batch image output is $15 per million tokens. Batch text input is $2.50 per million.
OUTPUT_TOKENS = 1372
BATCH_OUTPUT_PER_MILLION = 15.0
BATCH_TEXT_PER_MILLION = 2.50
MAX_ATTEMPTS = 3

SAMPLE = (
    ('172R', 'small piston'),
    ('421C', 'larger piston'),
    ('KING AIR 350', 'turboprop'),
    ('CITATION CJ3', 'light jet'),
    ('GLOBAL 7500', 'ultra-long-range jet'),
)

# Seat-count examples: two photos at 6 seats or fewer, extra cabin photos above 6.
EXAMPLES = (
    ('172R', '3 seats'),
    ('CITATION M2', '6 seats'),
    ('421C', '7 seats'),
    ('GLOBAL 7500', '17 seats'),
)

# Facts checked against the type certificate, the manufacturer description, or a
# contemporary specification. Window counts are included only when a source stated them.
RESEARCH = {
    '172R': {
        'sources': 'Cessna 172R specification, March 2011; EASA type certificate IM.A.051',
        'exterior': (
            'Cessna 172R Skyhawk: one piston engine in the nose, a two-blade fixed-pitch propeller, '
            'a strut-braced high wing, fixed tricycle landing gear, a conventional tail, and a rear cabin window. '
            'It is a four-place airplane including the pilot.'
        ),
        'interior': (
            'Small four-place cabin, two front seats and a rear bench, cloth or simple leather of a 172R from its model years, '
            'not a business-jet cabin.'
        ),
    },
    '421C': {
        'sources': 'Cessna Flyer Association 421C description; FAA type certificate notes summarized by Flying411',
        'exterior': (
            'Cessna 421C Golden Eagle: two piston engines on a low wing, three-blade propellers, no tip tanks '
            '(the 421C uses a wet wing, unlike the earlier 421B), retractable tricycle gear, and a conventional tail. '
            'Do not draw the tip-tank 421B.'
        ),
        'interior': (
            'Pressurized cabin with an airstair door, a club seating area, and a lavatory seat. '
            'Late-1970s to mid-1980s cabinetry, not a modern jet interior.'
        ),
        'cabin_extra': 'Aft cabin looking toward the club seats and the lavatory area.',
    },
    'KING AIR 350': {
        'sources': 'Beech King Air 350 specification; Flying Magazine pilot report',
        'exterior': (
            'Beechcraft King Air 350: two wing-mounted turboprops, four-blade propellers, a low wing with winglets, '
            'a swept T-tail, and retractable gear with dual main wheels. Seven round cabin windows on each side. '
            'Do not draw a King Air 200 or 300, which lack this winglet and stretch.'
        ),
        'interior': (
            'Stand-up cabin about 4.9 ft high, double-club seats for eight, round windows, light gray side panels. '
            '1990s to 2000s King Air interior, not a jet cabin.'
        ),
        'cabin_extra': 'Aft cabin toward the belted lavatory seat and the baggage area.',
    },
    'CITATION CJ3': {
        'sources': 'Cessna Citation CJ3 specification and description, July 2008',
        'exterior': (
            'Cessna Citation CJ3: two Williams turbofans on the rear fuselage, a straight low wing with no factory winglets, '
            'a T-tail, retractable tricycle gear, and seven oval windows along the cabin. '
            'Do not add the aftermarket Tamarack winglets, and do not draw a CJ2 or CJ4.'
        ),
        'interior': (
            'Cabin about 4.9 ft high and 4.9 ft wide, a dropped aisle, six-seat club as the standard layout, '
            'a refreshment center opposite the door, and an aft lavatory. Mid-2000s Citation interior.'
        ),
        'cabin_extra': 'Looking aft from the club seats toward the lavatory divider.',
    },
    'GLOBAL 7500': {
        'sources': 'Bombardier Global 7500 brochure, February 2021; Key Aero cabin description',
        'exterior': (
            'Bombardier Global 7500: two GE Passport turbofans on the rear fuselage, a swept wing with canted winglets, '
            'a T-tail, and retractable gear. Long fuselage, about 111 ft. Do not draw a Global 6000 or a G650.'
        ),
        'interior': (
            'Forward club suite with four seats and large windows. Cabin about 6.2 ft high and 8 ft wide. '
            'Current Global interior, restrained, not a gold palace.'
        ),
        'cabin_extra': 'Conference suite with a dining table, the second living space.',
        'cabin_section': 'Aft private suite with the bed, or the forward galley. Show one of those spaces, not both.',
    },
}

TRIJETS = {
    'FALCON 50', 'FALCON 50EX',
    'FALCON 900', 'FALCON 900B', 'FALCON 900C', 'FALCON 900DX',
    'FALCON 900EX', 'FALCON 900EX EASy', 'FALCON 900LX',
    'FALCON 7X', 'FALCON 8X',
}

STYLE = (
    'Photorealistic aviation photograph, one single image filling the whole frame. '
    'Not a collage, not a split view, not a before-and-after, and no second scene above, below, or beside the photograph. '
    'Natural daylight. No people, no registration number, no readable text, no logo, no watermark, no airline livery. '
    'Ordinary white paint with subtle neutral stripes. Do not exaggerate luxury. '
    'Do not paint dimensions, years, or other labels onto the airplane or the cabin.'
)


def _num(value) -> float | None:
    text = str(value or '').replace(',', '').replace('$', '').strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if number > 0 else None


def load_fleet(path: Path | None = None) -> list[dict]:
    rows = []
    with (path or CSV_PATH).open(newline='') as handle:
        for index, row in enumerate(csv.DictReader(handle), start=1):
            name = (row.get('316') or '').strip()
            if not name:
                continue
            rows.append({
                'id': index,
                'name': name,
                'manufacturer': (row.get('Manufacturer') or '').strip(),
                'type': (row.get('Type') or '').strip(),
                'multi_engine': (row.get('Multi Engine') or '').strip(),
                'years': (row.get('Date Range') or '').strip(),
                'year_low': int(_num(row.get('Lowest Year')) or 0) or None,
                'year_high': int(_num(row.get('Highest Year')) or 0) or None,
                'crew': int(_num(row.get('Min Crew Required')) or 0) or None,
                'ceiling_ft': _num(row.get('Max Operating Altitude (ft)')),
                'field_ft': _num(row.get('Balanced Field Length (ft)')),
                'passengers': int(_num(row.get('Passengers')) or 0),
                'height_ft': _num(row.get('Aircraft Height (ft)')),
                'wingspan_ft': _num(row.get('Wingspan (ft)')),
                'length_ft': _num(row.get('Aircraft Length (ft)')),
                'aircraft_volume_cuft': _num(row.get('Aircraft Volume (cubic ft)')),
                'cabin_height_ft': _num(row.get('Cabin Height (ft)')),
                'cabin_width_ft': _num(row.get('Cabin Width (ft)')),
                'cabin_length_ft': _num(row.get('Cabin Length (ft)')),
                'cabin_volume_cuft': _num(row.get('Cabin Volume (cubic ft)')),
                'baggage_cuft': _num(row.get('Baggage Volume (cubic ft)')),
                'range_nm': _num(row.get('Range(NM)')),
                'speed_kts': _num(row.get('Speed(KTS)')),
            })
    return rows


def file_stem(name: str) -> str:
    """Keep the database name. Replace only characters a file name cannot hold."""
    cleaned = name
    for char in '/\\:*?"<>|':
        cleaned = cleaned.replace(char, '-')
    return cleaned


def photo_count(aircraft: dict) -> int:
    """Two photographs unless the spreadsheet shows more than 6 passenger seats."""
    passengers = int(aircraft.get('passengers') or 0)
    if passengers <= 6:
        return 2
    kind = aircraft.get('type') or ''
    category = charter_pricing.charter_category({
        'aircraft_name': aircraft.get('name'),
        'category': 'Business Jet' if kind == 'Business Jet' else kind,
        'range': aircraft.get('range_nm'),
        'passengers': passengers,
    })
    if category in ('large', 'ultra_long'):
        return 4
    return 3


def engine_phrase(aircraft: dict) -> str:
    name = aircraft.get('name') or ''
    if name in TRIJETS:
        return 'three jet engines, two on the rear fuselage and one in the tail, which is the Falcon trijet layout'
    if aircraft.get('multi_engine') == 'Yes':
        if aircraft.get('type') == 'Business Jet':
            return 'two engines'
        return 'two engines'
    return 'one engine'


def _shot_role(index: int, count: int) -> str:
    if index == 1:
        return 'exterior'
    if index == 2:
        return 'interior'
    if index == 3:
        return 'cabin_extra'
    return 'cabin_section'


def _feet(value) -> str:
    return f'{value:g} ft' if value else 'not published'


def _volume(value) -> str:
    return f'{value:g} cubic ft' if value else 'not published'


def spreadsheet_facts(aircraft: dict) -> str:
    """Physical and identity fields from the spreadsheet, including columns N through U."""
    years = aircraft.get('years') or 'not published'
    if aircraft.get('year_low') and aircraft.get('year_high'):
        years = f"{aircraft['year_low']}-{aircraft['year_high']}"
    bits = [
        f"Subject: the {aircraft.get('manufacturer')} {aircraft.get('name')}, model years {years}.",
        'This exact variant, not a similar model.',
        f"Type: {aircraft.get('type') or 'not published'}.",
        f"Multi engine: {aircraft.get('multi_engine') or 'not published'}.",
        engine_phrase(aircraft) + '.',
        f"Minimum crew: {aircraft.get('crew') or 'not published'}.",
        f"Passenger seats: {aircraft.get('passengers')}.",
        f"Spreadsheet column N, aircraft height: {_feet(aircraft.get('height_ft'))}.",
        f"Column O, wingspan: {_feet(aircraft.get('wingspan_ft'))}.",
        f"Column P, aircraft length: {_feet(aircraft.get('length_ft'))}.",
        f"Column Q, aircraft volume: {_volume(aircraft.get('aircraft_volume_cuft'))}.",
        f"Column R, cabin height: {_feet(aircraft.get('cabin_height_ft'))}.",
        f"Column S, cabin width: {_feet(aircraft.get('cabin_width_ft'))}.",
        f"Column T, cabin length: {_feet(aircraft.get('cabin_length_ft'))}.",
        f"Column U, cabin volume: {_volume(aircraft.get('cabin_volume_cuft'))}.",
        f"Baggage volume: {_volume(aircraft.get('baggage_cuft'))}.",
        f"Maximum operating altitude: {_feet(aircraft.get('ceiling_ft'))}.",
        f"Balanced field length: {_feet(aircraft.get('field_ft'))}.",
        f"Range: {aircraft['range_nm']:g} NM." if aircraft.get('range_nm') else 'Range: not published.',
        f"Speed: {aircraft['speed_kts']:g} knots." if aircraft.get('speed_kts') else 'Speed: not published.',
    ]
    return ' '.join(bits)


def exterior_scale(aircraft: dict) -> str:
    length = aircraft.get('length_ft')
    span = aircraft.get('wingspan_ft')
    height = aircraft.get('height_ft')
    parts = [
        'Draw the airplane to these spreadsheet proportions.',
        f"It is {_feet(length)} long, with a {_feet(span)} wingspan and a height of {_feet(height)}.",
    ]
    if aircraft.get('aircraft_volume_cuft'):
        parts.append(f"Aircraft volume is {_volume(aircraft.get('aircraft_volume_cuft'))}.")
    if length and span:
        if span > length * 1.15:
            parts.append('The wingspan is clearly longer than the fuselage.')
        elif length > span * 1.02:
            parts.append('The fuselage is longer than the wingspan.')
        else:
            parts.append('Fuselage length and wingspan are nearly the same.')
    if length and height:
        parts.append(f'Tail height is {height / length:.2f} of the fuselage length.')
    parts.append('Do not stretch it into a larger or smaller size class.')
    return ' '.join(parts)


def cabin_scale(aircraft: dict) -> str:
    height = aircraft.get('cabin_height_ft')
    width = aircraft.get('cabin_width_ft')
    length = aircraft.get('cabin_length_ft')
    parts = [
        'The cabin must match the spreadsheet, not a generic cabin of this type.',
        f"Cabin height {_feet(height)}, width {_feet(width)}, length {_feet(length)}, volume {_volume(aircraft.get('cabin_volume_cuft'))}.",
    ]
    if height:
        if height < 4.2:
            parts.append(f'The ceiling is only {height:g} ft, just above the seats. Nobody can stand.')
        elif height < 5.2:
            parts.append(f'The ceiling is {height:g} ft. An adult must stoop. Do not draw a stand-up cabin.')
        elif height < 5.8:
            parts.append(f'The ceiling is {height:g} ft, just under stand-up height.')
        else:
            parts.append(f'The ceiling is {height:g} ft, a stand-up cabin.')
    if width:
        parts.append(f'The cabin is {width:g} ft wide.')
    if length and aircraft.get('passengers'):
        parts.append(
            f"{aircraft['passengers']} passenger seats have to fit in {length:g} ft of cabin length, "
            'so the seat spacing and cabin depth must look that short or that long.'
        )
    if aircraft.get('baggage_cuft'):
        parts.append(f"Baggage volume is {_volume(aircraft.get('baggage_cuft'))}.")
    return ' '.join(parts)


def interior_era(aircraft: dict) -> str:
    """Match the cabin age to the model years in the spreadsheet."""
    low = aircraft.get('year_low')
    high = aircraft.get('year_high')
    span = aircraft.get('years') or 'the published model years'
    if low and high:
        span = f'{low}-{high}'
    if high and high <= 1989:
        return (
            f'Model years {span}. Use a dated interior from those years: period seats, older plastics, wood, or cloth, '
            'and cabin fittings of that era. Do not install a modern refurbishment or a current business-jet cabin.'
        )
    if high and high <= 2005:
        return (
            f'Model years {span}. Use an interior typical of the late 1990s to early 2000s. '
            'It should not look like a current redesign, and it should not look like a 1970s cabin.'
        )
    if low and high and low >= 2000 and high <= 2016:
        return (
            f'Model years {span}. Use an interior from those years, with the seats and cabin fittings of that period. '
            'Do not make it look like a 1970s cabin, and do not make it look like a brand-new redesign from a later decade.'
        )
    if low and low >= 2015:
        return (
            f'Model years {span}. Use a current interior for this model, with materials from those years. '
            'Do not make it look like a 1980s or 1990s cabin.'
        )
    if low and high and low < 2000 <= high:
        return (
            f'Model years {span}. Match the interior to this model line across those years, '
            f'using fittings no older than {low} and no newer than {high}.'
        )
    return f'Model years {span}. Match the interior age, seats, and materials to those years.'


def build_prompt(aircraft: dict, shot: int, count: int) -> str:
    name = aircraft['name']
    research = RESEARCH.get(name) or {}
    role = _shot_role(shot, count)
    facts = spreadsheet_facts(aircraft)
    if role == 'exterior':
        view = (
            'Exterior, front three-quarter view, the whole airplane parked on an airport ramp. '
            'Show the correct wing position, tail, engines, propellers if it has them, winglets if this model has them, '
            'and landing gear. '
        )
        detail = ' '.join(filter(None, [
            exterior_scale(aircraft),
            research.get('exterior') or 'Use the named model and the spreadsheet dimensions. Do not copy the shape of a neighboring model.',
        ]))
    elif role == 'interior':
        view = (
            'Representative passenger interior of the cabin. '
            'Choose a natural photographic viewpoint that shows the seats, windows, and cabin proportions clearly. '
            'One cabin photograph only. '
        )
        detail = ' '.join(filter(None, [
            cabin_scale(aircraft),
            interior_era(aircraft),
            research.get('interior') or (
                'Cabin proportions must match the spreadsheet cabin size and passenger count. '
                'Interior materials should match the years this variant was built.'
            ),
        ]))
    elif role == 'cabin_extra':
        view = 'A second, different cabin perspective of the same airplane. One photograph only. '
        detail = ' '.join(filter(None, [
            cabin_scale(aircraft),
            interior_era(aircraft),
            research.get('cabin_extra') or 'Show the seating farther aft, in the same cabin.',
        ]))
    else:
        view = 'One additional cabin section of the same airplane: galley, bedroom, or lavatory, whichever this model actually has. One photograph only. '
        detail = ' '.join(filter(None, [
            cabin_scale(aircraft),
            interior_era(aircraft),
            research.get('cabin_section') or 'Show one real cabin section, not a montage.',
        ]))
    return f'{STYLE} {view}{facts} {detail}'.strip()


def build_jobs(fleet: list[dict] | None = None) -> list[dict]:
    jobs = []
    for aircraft in fleet or load_fleet():
        count = photo_count(aircraft)
        stem = file_stem(aircraft['name'])
        for shot in range(1, count + 1):
            filename = f'{stem}({shot}).jpg'
            prompt = build_prompt(aircraft, shot, count)
            jobs.append({
                'custom_id': filename,
                'filename': filename,
                'aircraft_id': aircraft['id'],
                'name': aircraft['name'],
                'manufacturer': aircraft['manufacturer'],
                'shot': shot,
                'shot_count': count,
                'role': _shot_role(shot, count),
                'prompt': prompt,
                'researched': aircraft['name'] in RESEARCH,
                'status': 'pending',
                'attempts': 0,
                'batch_id': '',
                'error': '',
                'flags': [],
            })
    return jobs


def estimate_usd(job: dict) -> float:
    text_tokens = max(1, len(job.get('prompt') or '') // 4)
    image = OUTPUT_TOKENS * BATCH_OUTPUT_PER_MILLION / 1_000_000
    text = text_tokens * BATCH_TEXT_PER_MILLION / 1_000_000
    return image + text


def estimate_total(jobs: list[dict]) -> dict:
    return {
        'images': len(jobs),
        'usd': round(sum(estimate_usd(job) for job in jobs), 2),
        'per_image_usd': round(OUTPUT_TOKENS * BATCH_OUTPUT_PER_MILLION / 1_000_000, 5),
    }


def batch_line(job: dict) -> dict:
    return {
        'custom_id': job['custom_id'],
        'method': 'POST',
        'url': '/v1/images/generations',
        'body': {
            'model': MODEL,
            'prompt': job['prompt'],
            'size': SIZE,
            'quality': QUALITY,
            'output_format': 'jpeg',
            'n': 1,
        },
    }


def load_state() -> dict:
    if not STATE_PATH.is_file():
        return {'sample_approved': False, 'batches': [], 'jobs': {}}
    return json.loads(STATE_PATH.read_text())


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary = STATE_PATH.with_suffix('.tmp')
    temporary.write_text(json.dumps(state, indent=2))
    temporary.replace(STATE_PATH)


def merge_jobs(state: dict, jobs: list[dict]) -> dict:
    stored = state.setdefault('jobs', {})
    for job in jobs:
        previous = stored.get(job['custom_id']) or {}
        if previous.get('status') in ('completed', 'submitted'):
            job['status'] = previous['status']
            job['attempts'] = previous.get('attempts') or 0
            job['batch_id'] = previous.get('batch_id') or ''
            job['error'] = previous.get('error') or ''
            job['flags'] = previous.get('flags') or []
        elif previous.get('status') == 'failed':
            job['status'] = 'failed'
            job['attempts'] = previous.get('attempts') or 0
            job['error'] = previous.get('error') or ''
            job['flags'] = previous.get('flags') or []
        stored[job['custom_id']] = job
    planned = {job['custom_id'] for job in jobs}
    for custom_id in list(stored):
        if custom_id not in planned:
            del stored[custom_id]
    return state


def write_manifest(state: dict) -> None:
    rows = []
    for job in (state.get('jobs') or {}).values():
        rows.append({
            'filename': job['filename'],
            'aircraft_id': job['aircraft_id'],
            'name': job['name'],
            'manufacturer': job['manufacturer'],
            'shot': job['shot'],
            'role': job['role'],
            'status': job.get('status'),
            'flags': job.get('flags') or [],
            'researched': job.get('researched'),
        })
    rows.sort(key=lambda row: (row['aircraft_id'], row['shot']))
    MANIFEST_PATH.write_text(json.dumps({'aircraft_count': len({row['aircraft_id'] for row in rows}), 'images': rows}, indent=2))


def sample_jobs(jobs: list[dict]) -> list[dict]:
    names = {name for name, _label in SAMPLE}
    return [job for job in jobs if job['name'] in names]


def ready_jobs(state: dict, scope: str) -> list[dict]:
    if scope == 'rest' and not state.get('sample_approved'):
        raise RuntimeError('The sample images have not been approved, so the rest of the fleet stays closed.')
    names = {name for name, _label in SAMPLE}
    ready = []
    for job in (state.get('jobs') or {}).values():
        if scope == 'sample' and job['name'] not in names:
            continue
        if scope == 'rest' and job['name'] in names:
            continue
        if job.get('status') in ('completed', 'submitted'):
            continue
        if int(job.get('attempts') or 0) >= MAX_ATTEMPTS:
            continue
        ready.append(job)
    ready.sort(key=lambda job: (job['aircraft_id'], job['shot']))
    return ready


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
    return json.loads(raw) if raw else {}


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


def _download(file_id: str) -> str:
    key = os.environ.get('OPENAI_API_KEY') or ''
    request = urllib.request.Request(
        f'https://api.openai.com/v1/files/{file_id}/content',
        headers={'Authorization': f'Bearer {key}'},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return response.read().decode('utf-8')


def _decode_image(body: dict) -> bytes:
    data = (body.get('data') or [{}])[0]
    encoded = data.get('b64_json') or ''
    if encoded:
        return base64.b64decode(encoded)
    url = data.get('url') or ''
    if not url:
        raise RuntimeError('The image response had no image data.')
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def save_jpeg(raw: bytes, path: Path) -> list[str]:
    """Write one JPEG at 1536x1024. Flag a source that was not already that size."""
    from PIL import Image

    flags = []
    image = Image.open(io.BytesIO(raw))
    image = image.convert('RGB')
    if image.size != (1536, 1024):
        flags.append(f'Source size was {image.size[0]}x{image.size[1]}, saved at 1536x1024.')
        image = image.resize((1536, 1024), Image.Resampling.LANCZOS)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format='JPEG', quality=92, optimize=True)
    return flags


def quality_flags(job: dict, path: Path) -> list[str]:
    """File checks, plus a hold when the variant was not independently researched."""
    from PIL import Image

    flags = list(job.get('flags') or [])
    if not path.is_file():
        return flags + ['The JPEG file is missing.']
    with Image.open(path) as image:
        if image.format != 'JPEG':
            flags.append(f'File format is {image.format}, not JPEG.')
        if image.size != (1536, 1024):
            flags.append(f'File size is {image.size[0]}x{image.size[1]}, not 1536x1024.')
    if not job.get('researched'):
        flags.append('Configuration for this variant was not independently researched. Review the airframe before accepting it.')
    # A collage or a wrong engine count cannot be proven from the file alone.
    flags.append('Manual review: confirm this is one photograph of the named model, with the spreadsheet dimensions, model-year interior, engines, wing, tail, and cabin.')
    return flags


def verify() -> None:
    """Check the key, the image model, and Batch support. Does not generate an image."""
    if not (os.environ.get('OPENAI_API_KEY') or ''):
        raise RuntimeError('OPENAI_API_KEY is not set.')
    print('OPENAI_API_KEY is set.')
    listing = _api('GET', '/models')
    names = sorted(item.get('id') or '' for item in listing.get('data') or [])
    image_models = [name for name in names if 'image' in name]
    print('Image models on this key:')
    for name in image_models:
        print(f'  {name}')
    if MODEL not in names:
        raise RuntimeError(f'{MODEL} is not available on this key.')
    detail = _api('GET', f'/models/{MODEL}')
    print(f'{MODEL} is available. Owned by {detail.get("owned_by") or "openai"}.')
    print('Batch endpoint for this pipeline: /v1/images/generations.')
    print(
        f'Estimate basis: {OUTPUT_TOKENS} image output tokens at the Batch rate of '
        f'${BATCH_OUTPUT_PER_MILLION:.2f} per million, plus prompt text at ${BATCH_TEXT_PER_MILLION:.2f} per million.'
    )
    print('No image was generated.')


def plan() -> dict:
    fleet = load_fleet()
    jobs = build_jobs(fleet)
    state = merge_jobs(load_state(), jobs)
    if 'sample_approved' not in state:
        state['sample_approved'] = False
    save_state(state)
    write_manifest(state)
    sample = sample_jobs(jobs)
    full = estimate_total(jobs)
    review = estimate_total(sample)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / 'sample.jsonl').write_text(''.join(json.dumps(batch_line(job)) + '\n' for job in sample))
    (STATE_DIR / 'fleet.jsonl').write_text(''.join(json.dumps(batch_line(job)) + '\n' for job in jobs))
    print(f'{len(fleet)} aircraft in the database. None skipped.')
    print(f'{full["images"]} photographs planned. Batch estimate about ${full["usd"]:.2f}.')
    print(f'Sample: {review["images"]} photographs of {len(SAMPLE)} aircraft, about ${review["usd"]:.2f}.')
    for name, label in SAMPLE:
        shots = [job['filename'] for job in sample if job['name'] == name]
        print(f'  {label}: {name} — {", ".join(shots)}')
    print('The full batch was not submitted.')
    return state


def _submit(scope: str) -> None:
    state = load_state()
    if not state.get('jobs'):
        state = plan()
    ready = ready_jobs(state, scope)
    if not ready:
        print('No images are waiting. Completed images are left as they are.')
        return
    cost = estimate_total(ready)
    print(f'{len(ready)} images, estimated Batch cost about ${cost["usd"]:.2f}.')
    file_id = _upload_jsonl([batch_line(job) for job in ready])
    batch = _api('POST', '/batches', {
        'input_file_id': file_id,
        'endpoint': '/v1/images/generations',
        'completion_window': '24h',
        'metadata': {'purpose': f'aircraft-image-{scope}'},
    })
    batch_id = batch.get('id') or ''
    for job in ready:
        stored = state['jobs'][job['custom_id']]
        stored['status'] = 'submitted'
        stored['batch_id'] = batch_id
        stored['attempts'] = int(stored.get('attempts') or 0) + 1
    state.setdefault('batches', []).append({
        'id': batch_id,
        'purpose': scope,
        'status': batch.get('status') or 'validating',
        'input_file_id': file_id,
        'images': len(ready),
    })
    save_state(state)
    print(f'Submitted {len(ready)} images as {batch_id}.')
    if scope == 'sample':
        print('The rest of the fleet was not submitted.')


def submit_retest() -> None:
    """Generate the five sample aircraft again with the dimension and year prompts. Leaves the first sample files in place."""
    jobs = sample_jobs(build_jobs())
    cost = estimate_total(jobs)
    print(f'{len(jobs)} retest images, estimated Batch cost about ${cost["usd"]:.2f}.')
    file_id = _upload_jsonl([batch_line(job) for job in jobs])
    batch = _api('POST', '/batches', {
        'input_file_id': file_id,
        'endpoint': '/v1/images/generations',
        'completion_window': '24h',
        'metadata': {'purpose': 'aircraft-image-retest'},
    })
    batch_id = batch.get('id') or ''
    state = load_state()
    state['retest_jobs'] = {}
    for job in jobs:
        stored = dict(job)
        stored['status'] = 'submitted'
        stored['batch_id'] = batch_id
        stored['attempts'] = 1
        state['retest_jobs'][job['custom_id']] = stored
    state.setdefault('batches', []).append({
        'id': batch_id,
        'purpose': 'retest',
        'status': batch.get('status') or 'validating',
        'input_file_id': file_id,
        'images': len(jobs),
    })
    save_state(state)
    print(f'Submitted {len(jobs)} retest images as {batch_id}.')
    print('The first sample files were left in place. The rest of the fleet was not submitted.')


def example_jobs(jobs: list[dict]) -> list[dict]:
    names = {name for name, _label in EXAMPLES}
    return [job for job in jobs if job['name'] in names]


def submit_examples() -> None:
    """Generate the seat-count examples. Does not submit the rest of the fleet."""
    jobs = example_jobs(build_jobs())
    cost = estimate_total(jobs)
    print(f'{len(jobs)} example images, estimated Batch cost about ${cost["usd"]:.2f}.')
    for name, label in EXAMPLES:
        shots = [job['filename'] for job in jobs if job['name'] == name]
        print(f'  {label}: {name} — {", ".join(shots)}')
    file_id = _upload_jsonl([batch_line(job) for job in jobs])
    batch = _api('POST', '/batches', {
        'input_file_id': file_id,
        'endpoint': '/v1/images/generations',
        'completion_window': '24h',
        'metadata': {'purpose': 'aircraft-image-examples'},
    })
    batch_id = batch.get('id') or ''
    state = load_state()
    state['example_jobs'] = {}
    for job in jobs:
        stored = dict(job)
        stored['status'] = 'submitted'
        stored['batch_id'] = batch_id
        stored['attempts'] = 1
        state['example_jobs'][job['custom_id']] = stored
    state.setdefault('batches', []).append({
        'id': batch_id,
        'purpose': 'examples',
        'status': batch.get('status') or 'validating',
        'input_file_id': file_id,
        'images': len(jobs),
    })
    save_state(state)
    print(f'Submitted {len(jobs)} example images as {batch_id}.')
    print('The rest of the fleet was not submitted.')


def submit_previous() -> None:
    """Regenerate the five sample aircraft in the earlier photo style. Leaves earlier test files in place."""
    jobs = sample_jobs(build_jobs())
    cost = estimate_total(jobs)
    print(f'{len(jobs)} images, estimated Batch cost about ${cost["usd"]:.2f}.')
    file_id = _upload_jsonl([batch_line(job) for job in jobs])
    batch = _api('POST', '/batches', {
        'input_file_id': file_id,
        'endpoint': '/v1/images/generations',
        'completion_window': '24h',
        'metadata': {'purpose': 'aircraft-image-previous'},
    })
    batch_id = batch.get('id') or ''
    state = load_state()
    state['previous_jobs'] = {}
    for job in jobs:
        stored = dict(job)
        stored['status'] = 'submitted'
        stored['batch_id'] = batch_id
        stored['attempts'] = 1
        state['previous_jobs'][job['custom_id']] = stored
    state.setdefault('batches', []).append({
        'id': batch_id,
        'purpose': 'previous',
        'status': batch.get('status') or 'validating',
        'input_file_id': file_id,
        'images': len(jobs),
    })
    save_state(state)
    print(f'Submitted {len(jobs)} images as {batch_id}.')
    print('Earlier test files were left in place. The rest of the fleet was not submitted.')


def collect() -> None:
    state = load_state()
    open_batches = [
        item for item in state.get('batches') or []
        if item.get('status') not in ('completed', 'failed', 'expired', 'cancelled')
    ]
    for item in open_batches:
        batch = _api('GET', f"/batches/{item['id']}")
        item['status'] = batch.get('status') or item.get('status')
        output_id = batch.get('output_file_id') or ''
        error_id = batch.get('error_file_id') or ''
        if item['status'] not in ('completed', 'expired', 'cancelled') or not output_id:
            print(f"{item['id']} is {item['status']}.")
            continue
        rows = [json.loads(line) for line in _download(output_id).splitlines() if line.strip()]
        if item.get('purpose') == 'retest':
            _apply_rows(state, rows, item['id'], jobs=state.setdefault('retest_jobs', {}), folder=TEST_DIR)
        elif item.get('purpose') == 'examples':
            _apply_rows(state, rows, item['id'], jobs=state.setdefault('example_jobs', {}), folder=EXAMPLE_DIR)
        elif item.get('purpose') == 'previous':
            _apply_rows(state, rows, item['id'], jobs=state.setdefault('previous_jobs', {}), folder=PREVIOUS_DIR)
        else:
            _apply_rows(state, rows, item['id'])
        if error_id:
            for line in _download(error_id).splitlines():
                if line.strip():
                    if item.get('purpose') == 'retest':
                        _apply_rows(state, [json.loads(line)], item['id'], jobs=state.setdefault('retest_jobs', {}), folder=TEST_DIR)
                    elif item.get('purpose') == 'examples':
                        _apply_rows(state, [json.loads(line)], item['id'], jobs=state.setdefault('example_jobs', {}), folder=EXAMPLE_DIR)
                    elif item.get('purpose') == 'previous':
                        _apply_rows(state, [json.loads(line)], item['id'], jobs=state.setdefault('previous_jobs', {}), folder=PREVIOUS_DIR)
                    else:
                        _apply_rows(state, [json.loads(line)], item['id'])
    # A submitted job with no file after its batch closed is missing and can be retried.
    closed = {item['id'] for item in state.get('batches') or [] if item.get('status') in ('completed', 'failed', 'expired', 'cancelled')}
    for job in (state.get('jobs') or {}).values():
        if job.get('status') == 'submitted' and job.get('batch_id') in closed:
            path = IMAGE_DIR / job['filename']
            if not path.is_file():
                job['status'] = 'failed'
                job['error'] = 'The batch finished without this image.'
    save_state(state)
    write_manifest(state)
    print_progress(state)


def _apply_rows(state: dict, rows: list[dict], batch_id: str, jobs: dict | None = None, folder: Path | None = None) -> None:
    jobs = state.get('jobs') or {} if jobs is None else jobs
    folder = IMAGE_DIR if folder is None else folder
    for row in rows:
        custom_id = row.get('custom_id') or ''
        job = jobs.get(custom_id)
        if not job or job.get('status') == 'completed':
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
            path = folder / job['filename']
            job['flags'] = save_jpeg(raw, path)
            job['flags'] = quality_flags(job, path)
        except Exception as exc:
            job['status'] = 'failed'
            job['error'] = str(exc)[:500]
            continue
        job['status'] = 'completed'
        job['error'] = ''
        job['batch_id'] = batch_id


def print_progress(state: dict) -> None:
    counts: dict[str, int] = {}
    flagged = 0
    for job in (state.get('jobs') or {}).values():
        status = job.get('status') or 'pending'
        counts[status] = counts.get(status, 0) + 1
        if job.get('flags'):
            flagged += 1
    print('Progress: ' + ', '.join(f'{key} {value}' for key, value in sorted(counts.items())))
    print(f'Flagged for review: {flagged}.')
    missing = [
        job['filename'] for job in (state.get('jobs') or {}).values()
        if job.get('status') == 'completed' and not (IMAGE_DIR / job['filename']).is_file()
    ]
    if missing:
        print(f'Missing files: {len(missing)}.')


def approve() -> None:
    state = load_state()
    names = {name for name, _label in SAMPLE}
    sample = [job for job in (state.get('jobs') or {}).values() if job['name'] in names]
    unfinished = [job['filename'] for job in sample if job.get('status') != 'completed']
    if unfinished:
        raise RuntimeError('Sample images are not all collected yet: ' + ', '.join(unfinished[:8]))
    state['sample_approved'] = True
    save_state(state)
    print('Sample approved. submit-rest can send the remaining aircraft.')


def package() -> None:
    state = load_state()
    write_manifest(state)
    ZIP_PATH.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(ZIP_PATH, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        if MANIFEST_PATH.is_file():
            archive.write(MANIFEST_PATH, 'manifest.json')
        for job in (state.get('jobs') or {}).values():
            path = IMAGE_DIR / job['filename']
            if job.get('status') == 'completed' and path.is_file():
                archive.write(path, job['filename'])
    print(f'Wrote {ZIP_PATH}.')


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else 'plan'
    if command == 'plan':
        plan()
    elif command == 'verify':
        verify()
    elif command == 'submit-sample':
        _submit('sample')
    elif command == 'retest':
        submit_retest()
    elif command == 'examples':
        submit_examples()
    elif command == 'previous':
        submit_previous()
    elif command == 'submit-rest':
        _submit('rest')
    elif command == 'retry':
        state = load_state()
        scope = 'rest' if state.get('sample_approved') else 'sample'
        _submit(scope)
    elif command == 'status':
        print_progress(load_state())
    elif command == 'collect':
        collect()
    elif command == 'approve':
        approve()
    elif command == 'zip':
        package()
    else:
        raise SystemExit('Use plan, verify, submit-sample, retest, examples, previous, status, collect, retry, approve, submit-rest, or zip.')


if __name__ == '__main__':
    main()
