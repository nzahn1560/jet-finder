"""Upload generated aircraft photos to Cloudflare R2 and publish the finder catalog.

Reads the completed JPEGs in instance/aircraft_image_batch/images and the batch
manifest. Each file is stored at aircraft/models/{aircraft_id}/{shot}.jpg and
served from https://media.jetschoolusa.com. The catalog written to
static/data/aircraft_model_photos.json is what the Jet Finder cards use.

R2 credentials stay in the environment. This script never prints them.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import aircraft_model_photos  # noqa: E402
import r2_storage  # noqa: E402

MANIFEST_PATH = ROOT / 'instance' / 'aircraft_image_batch' / 'manifest.json'
IMAGE_DIR = ROOT / 'instance' / 'aircraft_image_batch' / 'images'


def _jobs() -> list[dict]:
    manifest = json.loads(MANIFEST_PATH.read_text())
    jobs = []
    for row in manifest.get('images') or []:
        if row.get('status') != 'completed':
            raise SystemExit(f"{row.get('filename')} is not completed.")
        path = IMAGE_DIR / row['filename']
        if not path.is_file():
            raise SystemExit(f"Missing photo {row['filename']}.")
        jobs.append({
            'name': row['name'],
            'aircraft_id': int(row['aircraft_id']),
            'shot': int(row['shot']),
            'path': path,
            'key': aircraft_model_photos.object_key(row['aircraft_id'], row['shot']),
        })
    jobs.sort(key=lambda job: (job['aircraft_id'], job['shot']))
    return jobs


def _upload(job: dict) -> dict:
    with job['path'].open('rb') as handle:
        url = r2_storage.upload_fileobj(handle, job['key'], 'image/jpeg')
    expected = aircraft_model_photos.public_url(job['aircraft_id'], job['shot'])
    if url != expected:
        raise RuntimeError(f"{job['key']} published as {url}, expected {expected}")
    return {**job, 'url': url}


def write_catalog(uploaded: list[dict]) -> dict:
    catalog = {}
    for job in sorted(uploaded, key=lambda item: (item['name'], item['shot'])):
        entry = catalog.setdefault(job['name'], {'aircraft_id': job['aircraft_id'], 'photos': []})
        if job['url'] not in entry['photos']:
            entry['photos'].append(job['url'])
    aircraft_model_photos.CATALOG_PATH.write_text(json.dumps(catalog, indent=2, sort_keys=True) + '\n')
    return catalog


def main() -> None:
    parser = argparse.ArgumentParser(description='Upload aircraft model photos to Cloudflare R2.')
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--limit', type=int, default=0, help='Upload only the first N photos. 0 means all.')
    args = parser.parse_args()

    if not r2_storage.is_configured():
        raise SystemExit(
            'R2 is not configured. Set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, '
            'R2_SECRET_ACCESS_KEY, and R2_BUCKET_NAME.'
        )
    os.environ.setdefault('R2_PUBLIC_BASE_URL', aircraft_model_photos.PUBLIC_BASE_URL)
    public_base = (os.environ.get('R2_PUBLIC_BASE_URL') or '').rstrip('/')
    if public_base != aircraft_model_photos.PUBLIC_BASE_URL:
        raise SystemExit(
            f'R2_PUBLIC_BASE_URL must be {aircraft_model_photos.PUBLIC_BASE_URL} so finder cards use the public media host.'
        )
    r2_storage._get_client()

    jobs = _jobs()
    if args.limit:
        jobs = jobs[: args.limit]
    print(f'Uploading {len(jobs)} photos to R2.', flush=True)
    uploaded = []
    failures = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(_upload, job): job for job in jobs}
        for index, future in enumerate(as_completed(futures), start=1):
            job = futures[future]
            try:
                uploaded.append(future.result())
            except Exception as exc:
                failures.append(f"{job['key']}: {exc}")
            if index % 50 == 0 or index == len(jobs):
                print(f'Uploaded {len(uploaded)} of {len(jobs)}.', flush=True)
    if failures:
        for line in failures[:20]:
            print(line, file=sys.stderr)
        raise SystemExit(f'{len(failures)} uploads failed. Catalog was not written.')
    if args.limit:
        print('Partial upload finished. Catalog was not written.')
        return
    catalog = write_catalog(uploaded)
    photo_count = sum(len(entry['photos']) for entry in catalog.values())
    print(f'Published {photo_count} photos for {len(catalog)} aircraft.')


if __name__ == '__main__':
    main()
