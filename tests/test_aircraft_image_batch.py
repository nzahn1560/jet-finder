"""The image batch plans every spreadsheet model and does not resubmit a finished file."""
import unittest

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import aircraft_image_batch as batch


class AircraftImageBatchTests(unittest.TestCase):
    def test_every_database_aircraft_is_planned(self):
        fleet = batch.load_fleet()
        jobs = batch.build_jobs(fleet)
        self.assertEqual(len(fleet), 316)
        self.assertEqual(len({job['aircraft_id'] for job in jobs}), 316)
        self.assertEqual(len({job['name'] for job in jobs}), 316)
        counts = {}
        for job in jobs:
            counts[job['name']] = counts.get(job['name'], 0) + 1
            self.assertLessEqual(job['shot_count'], 4)
            self.assertEqual(counts[job['name']], job['shot'])
        self.assertEqual(batch.photo_count(next(row for row in fleet if row['name'] == '172R')), 2)
        self.assertEqual(batch.photo_count(next(row for row in fleet if row['name'] == 'CITATION M2')), 2)
        self.assertEqual(batch.photo_count(next(row for row in fleet if row['name'] == '421C')), 3)
        self.assertEqual(batch.photo_count(next(row for row in fleet if row['name'] == 'GLOBAL 7500')), 4)
        six = next(row for row in fleet if row['passengers'] == 6)
        self.assertEqual(batch.photo_count(six), 2)
        over = next(row for row in fleet if row['passengers'] == 7)
        self.assertGreaterEqual(batch.photo_count(over), 3)
        self.assertIn('CITATION II-IISP(1).jpg', {job['filename'] for job in jobs})
        citation = next(job for job in jobs if job['name'] == 'CITATION II/IISP')
        self.assertEqual(citation['name'], 'CITATION II/IISP')

    def test_sample_prompts_name_the_researched_variant(self):
        jobs = batch.build_jobs()
        sample = batch.sample_jobs(jobs)
        self.assertEqual({job['name'] for job in sample}, {name for name, _label in batch.SAMPLE})
        cj3 = next(job for job in sample if job['name'] == 'CITATION CJ3' and job['shot'] == 1)
        self.assertIn('no factory winglets', cj3['prompt'])
        self.assertIn('Not a collage', cj3['prompt'])
        eagle = next(job for job in sample if job['name'] == '421C' and job['shot'] == 1)
        self.assertIn('no tip tanks', eagle['prompt'])
        falcon = next(job for job in jobs if job['name'] == 'FALCON 7X' and job['shot'] == 1)
        self.assertIn('three jet engines', falcon['prompt'])
        eagle_cabin = next(job for job in sample if job['name'] == '421C' and job['shot'] == 2)
        self.assertIn('Column R, cabin height: 4.3 ft', eagle_cabin['prompt'])
        self.assertIn('Column T, cabin length: 11.3 ft', eagle_cabin['prompt'])
        self.assertIn('Column U, cabin volume: 228.37 cubic ft', eagle_cabin['prompt'])
        self.assertIn('dated interior', eagle_cabin['prompt'])
        self.assertIn('1976-1985', eagle_cabin['prompt'])
        skyhawk = next(job for job in sample if job['name'] == '172R' and job['shot'] == 1)
        self.assertIn('Column O, wingspan: 36.1 ft', skyhawk['prompt'])
        self.assertIn('Column P, aircraft length: 27.2 ft', skyhawk['prompt'])
        self.assertIn('Column Q, aircraft volume: 8759 cubic ft', skyhawk['prompt'])
        global_cabin = next(job for job in sample if job['name'] == 'GLOBAL 7500' and job['shot'] == 2)
        self.assertIn('stand-up cabin', global_cabin['prompt'])
        self.assertIn('current interior', global_cabin['prompt'])
        self.assertIn('2018-2024', global_cabin['prompt'])
        cj3_cabin = next(job for job in sample if job['name'] == 'CITATION CJ3' and job['shot'] == 2)
        self.assertIn('2004-2015', cj3_cabin['prompt'])
        self.assertIn('interior from those years', cj3_cabin['prompt'])
        self.assertIn('natural photographic viewpoint', cj3_cabin['prompt'])
        self.assertNotIn('standing in the doorway', cj3_cabin['prompt'])

    def test_finished_images_are_not_queued_again(self):
        state = {
            'sample_approved': False,
            'jobs': {
                '172R(1).jpg': {'custom_id': '172R(1).jpg', 'filename': '172R(1).jpg', 'name': '172R', 'aircraft_id': 1, 'shot': 1, 'status': 'completed', 'attempts': 1},
                '172R(2).jpg': {'custom_id': '172R(2).jpg', 'filename': '172R(2).jpg', 'name': '172R', 'aircraft_id': 1, 'shot': 2, 'status': 'failed', 'attempts': 1},
                'PHENOM 100(1).jpg': {'custom_id': 'PHENOM 100(1).jpg', 'filename': 'PHENOM 100(1).jpg', 'name': 'PHENOM 100', 'aircraft_id': 2, 'shot': 1, 'status': 'pending', 'attempts': 0},
            },
        }
        ready = batch.ready_jobs(state, 'sample')
        self.assertEqual([job['custom_id'] for job in ready], ['172R(2).jpg'])
        with self.assertRaises(RuntimeError):
            batch.ready_jobs(state, 'rest')

    def test_batch_line_uses_the_image_endpoint(self):
        job = {'custom_id': '172R(1).jpg', 'prompt': 'A white airplane.'}
        line = batch.batch_line(job)
        self.assertEqual(line['url'], '/v1/images/generations')
        self.assertEqual(line['body']['model'], 'gpt-image-2.5-sunburst')
        self.assertEqual(line['body']['size'], '1536x1024')
        self.assertEqual(line['body']['quality'], 'high')
        self.assertEqual(line['body']['output_format'], 'jpeg')
        cost = batch.estimate_usd(job)
        self.assertGreater(cost, 0.02)
        self.assertLess(cost, 0.03)


if __name__ == '__main__':
    unittest.main()
