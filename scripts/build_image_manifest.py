"""Write the aircraft photo manifest from the spreadsheet.

Each row is one model. The file names match the gallery slots in advisory.image_slots.
Cabin-extra is only for a large cabin: 8 or more passengers, or midsize and larger.
Missing sheet numbers stay blank. This script does not invent them.

    python scripts/build_image_manifest.py
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd

import advisory
import charter_pricing

CSV_PATH = ROOT / 'static' / 'data' / 'aircraft_data.csv'
OUT_PATH = ROOT / 'static' / 'data' / 'aircraft_image_manifest.csv'
LARGE_CABIN = {'midsize', 'super_midsize', 'large', 'ultra_long'}
STYLE = (
    'Representative type photo for a model profile, not a specific airplane. '
    'Soft overcast daylight, no people, no airline livery, no readable tail number, no logos, no text.'
)
FIELDS = [
    'id', 'slug', 'manufacturer', 'aircraft_name', 'type', 'multi_engine',
    'charter_class', 'charter_label', 'passengers', 'range_nm', 'speed_kts', 'min_crew',
    'cabin_height_ft', 'cabin_width_ft', 'cabin_length_ft', 'cabin_volume_cu_ft',
    'wingspan_ft', 'aircraft_length_ft', 'aircraft_height_ft', 'year_range',
    'cabin_extra', 'exterior_key', 'cabin_key', 'cockpit_key', 'cabin_extra_key',
    'style', 'exterior_prompt', 'cabin_prompt', 'cockpit_prompt', 'cabin_extra_prompt', 'status',
]


def _blank(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ''
    text = str(value).strip()
    if text.lower() in ('', 'nan', 'none', 'unknown'):
        return ''
    return text


def _number(value):
    text = _blank(value).replace(',', '').replace('$', '')
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if number <= 0:
        return None
    return number


def _shown(number):
    if number is None:
        return ''
    if float(number).is_integer():
        return str(int(number))
    return f'{number:.2f}'.rstrip('0').rstrip('.')


def _engine_phrase(multi):
    if multi == 'Yes':
        return 'multi-engine'
    if multi == 'No':
        return 'single-engine'
    return ''


def _subject(row):
    engine = _engine_phrase(row['multi_engine'])
    kind = row['type'].lower() if row['type'] else 'aircraft'
    lead = f'{engine} {kind}'.strip() or 'aircraft'
    return f"{row['manufacturer']} {row['aircraft_name']}, a {lead}"


def _cabin_facts(row):
    facts = []
    if row['cabin_height_ft'] and row['cabin_width_ft'] and row['cabin_length_ft']:
        facts.append(
            f"The cabin is {row['cabin_height_ft']} ft high, {row['cabin_width_ft']} ft wide, and {row['cabin_length_ft']} ft long."
        )
    elif row['cabin_volume_cu_ft']:
        facts.append(f"The cabin volume is {row['cabin_volume_cu_ft']} cubic ft.")
    if row['passengers']:
        facts.append(f"It has {row['passengers']} passenger seats.")
    return facts


def _rows():
    frame = pd.read_csv(CSV_PATH)
    out = []
    for index, source in frame.iterrows():
        aircraft_id = int(index) + 1
        name = _blank(source.get('316')) or 'Aircraft'
        manufacturer = _blank(source.get('Manufacturer'))
        kind = _blank(source.get('Type'))
        multi = _blank(source.get('Multi Engine'))
        passengers = _number(source.get('Passengers'))
        distance = _number(source.get('Range(NM)'))
        record = {
            'id': aircraft_id,
            'aircraft_name': name,
            'manufacturer': manufacturer,
            'category': kind,
            'multi_engine': multi,
            'passengers': passengers or 0,
            'range': distance or 0,
        }
        charter_class = charter_pricing.charter_category(record) or ''
        slug = advisory.slug_for(record | {'aircraft_name': name})
        extra = (passengers is not None and passengers >= 8) or charter_class in LARGE_CABIN
        shown = {
            'id': aircraft_id,
            'slug': slug,
            'manufacturer': manufacturer,
            'aircraft_name': name,
            'type': kind,
            'multi_engine': multi,
            'charter_class': charter_class,
            'charter_label': charter_pricing.CATEGORY_LABELS.get(charter_class, ''),
            'passengers': _shown(passengers),
            'range_nm': _shown(distance),
            'speed_kts': _shown(_number(source.get('Speed(KTS)'))),
            'min_crew': _shown(_number(source.get('Min Crew Required'))),
            'cabin_height_ft': _shown(_number(source.get('Cabin Height (ft)'))),
            'cabin_width_ft': _shown(_number(source.get('Cabin Width (ft)'))),
            'cabin_length_ft': _shown(_number(source.get('Cabin Length (ft)'))),
            'cabin_volume_cu_ft': _shown(_number(source.get('Cabin Volume (cubic ft)'))),
            'wingspan_ft': _shown(_number(source.get('Wingspan (ft)'))),
            'aircraft_length_ft': _shown(_number(source.get('Aircraft Length (ft)'))),
            'aircraft_height_ft': _shown(_number(source.get('Aircraft Height (ft)'))),
            'year_range': _blank(source.get('Date Range')),
            'cabin_extra': 'yes' if extra else 'no',
        }
        base = f'aircraft/{slug}'
        shown['exterior_key'] = f'{base}/exterior.webp'
        shown['cabin_key'] = f'{base}/cabin.webp'
        shown['cockpit_key'] = f'{base}/cockpit.webp'
        shown['cabin_extra_key'] = f'{base}/cabin-extra.webp' if extra else ''
        shown['style'] = STYLE
        subject = _subject(shown)
        cabin = _cabin_facts(shown)
        shown['exterior_prompt'] = (
            f'Exterior photograph of a {subject}. Three-quarter front view on a gray ramp. {STYLE}'
        )
        shown['cabin_prompt'] = (
            f"Passenger cabin of a {subject}. {' '.join(cabin) or 'Do not invent a seat count or cabin size.'} "
            f'Neutral leather, daylight through the windows. {STYLE}'
        )
        crew = f"{shown['min_crew']} crew seats. " if shown['min_crew'] else ''
        shown['cockpit_prompt'] = f'Cockpit of a {subject}. {crew}Forward view. {STYLE}'
        shown['cabin_extra_prompt'] = (
            f"Aft cabin of a {subject}, looking toward the rear. {' '.join(cabin)} {STYLE}"
            if extra else ''
        )
        shown['status'] = 'pending'
        out.append({key: shown.get(key, '') for key in FIELDS})
    return out


def main():
    rows = _rows()
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUT_PATH.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    extra = sum(1 for row in rows if row['cabin_extra'] == 'yes')
    shots = len(rows) * 3 + extra
    print(f'{len(rows)} models, {extra} with cabin-extra, {shots} files -> {OUT_PATH}')


if __name__ == '__main__':
    main()
