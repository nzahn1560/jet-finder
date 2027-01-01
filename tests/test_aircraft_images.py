"""Aircraft illustrations are held when the sheet cannot tell the models apart."""
import io
import json
import tempfile
import unittest
from pathlib import Path

import aircraft_images
import advisory


def _model(model_id, name, size='26 ft long, 36 ft wingspan, 8 ft high', cabin='4 ft high, 4 ft wide, 10 ft long'):
    subject = f'Subject: TEST {name}. Published airplane size: {size}. Published cabin: {cabin}.'
    return {
        'id': model_id,
        'slug': f'{name.lower()}-{model_id}',
        'name': name,
        'manufacturer': 'TEST',
        'type': 'Piston',
        'multi_engine': 'No',
        'passengers': 3,
        'charter_class': 'piston_single',
        'shots': [
            {'role': 'exterior', 'prompt': f'Photorealistic photograph, natural color. {subject}'},
            {'role': 'cabin', 'prompt': subject},
        ],
    }


class AircraftImageTests(unittest.TestCase):
    def test_duplicate_airframes_and_cockpits_are_held(self):
        jobs = aircraft_images.build_jobs([
            _model(1, 'ALPHA'),
            _model(2, 'ALPHA TWO'),
            _model(3, 'UNIQUE', size='40 ft long, 50 ft wingspan, 12 ft high'),
        ])
        by_id = {}
        for job in jobs:
            by_id.setdefault(job['custom_id'], job)
        self.assertTrue(by_id['a1-exterior']['held'])
        self.assertTrue(by_id['a2-cabin']['held'])
        self.assertFalse(by_id['a3-exterior']['held'])
        self.assertTrue(by_id['a3-cockpit']['held'])
        self.assertIn('reference photograph', by_id['a3-cockpit']['hold_reason'])
        self.assertIn('not a photograph', by_id['a3-exterior']['prompt'])
        self.assertNotIn('Photorealistic', by_id['a3-exterior']['prompt'])

    def test_full_batch_stays_closed_and_completed_shots_are_skipped(self):
        state = {
            'review_approved': False,
            'review_slugs': ['unique-3'],
            'jobs': {
                'a3-exterior': {'custom_id': 'a3-exterior', 'slug': 'unique-3', 'held': False, 'status': 'completed', 'attempts': 1},
                'a3-cabin': {'custom_id': 'a3-cabin', 'slug': 'unique-3', 'held': False, 'status': 'failed', 'attempts': 1},
                'a3-cockpit': {'custom_id': 'a3-cockpit', 'slug': 'unique-3', 'held': True, 'status': 'held', 'attempts': 0},
            },
        }
        ready = aircraft_images.jobs_ready(state, 'review')
        self.assertEqual([job['custom_id'] for job in ready], ['a3-cabin'])
        with self.assertRaises(RuntimeError):
            aircraft_images.jobs_ready(state, 'full')

    def test_estimate_uses_the_batch_image_rate(self):
        job = {'held': False, 'prompt': 'x' * 400}
        cost = aircraft_images.estimate_usd(job)
        output = 1372 * 15 / 1_000_000
        text = 100 * 2.50 / 1_000_000
        self.assertAlmostEqual(cost, output + text, places=6)
        self.assertEqual(aircraft_images.estimate_usd({'held': True, 'prompt': ''}), 0)

    def test_webp_is_saved_at_the_shared_size(self):
        from PIL import Image

        source = io.BytesIO()
        Image.new('RGB', (32, 16), (10, 20, 30)).save(source, format='PNG')
        saved = aircraft_images.optimize_webp(source.getvalue())
        opened = Image.open(io.BytesIO(saved))
        self.assertEqual(opened.format, 'WEBP')
        self.assertEqual(opened.size, (1536, 1024))

    def test_profile_uses_the_published_r2_url(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'urls.json'
            path.write_text(json.dumps({
                'foo-9': {'shots': {'exterior': {'url': 'https://media.example/aircraft/foo-9/exterior.webp', 'key': 'aircraft/foo-9/exterior.webp'}}},
            }))
            original = aircraft_images.URLS_PATH
            aircraft_images.URLS_PATH = path
            try:
                slots = advisory.image_slots({'id': 9, 'aircraft_name': 'Foo'})
            finally:
                aircraft_images.URLS_PATH = original
        exterior = next(slot for slot in slots if slot['role'] == 'exterior')
        cockpit = next(slot for slot in slots if slot['role'] == 'cockpit')
        self.assertTrue(exterior['present'])
        self.assertTrue(exterior['illustration'])
        self.assertEqual(exterior['url'], 'https://media.example/aircraft/foo-9/exterior.webp')
        self.assertFalse(cockpit['present'])


if __name__ == '__main__':
    unittest.main()
