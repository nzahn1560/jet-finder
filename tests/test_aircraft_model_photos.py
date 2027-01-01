"""Finder cards use each model's published R2 photos, exterior first."""
import unittest
from pathlib import Path

import aircraft_model_photos


class AircraftModelPhotoTests(unittest.TestCase):
    def test_object_key_keeps_plus_models_apart(self):
        self.assertEqual(aircraft_model_photos.object_key(12, 1), 'aircraft/models/12/1.jpg')
        self.assertEqual(
            aircraft_model_photos.public_url(12, 2),
            'https://media.jetschoolusa.com/aircraft/models/12/2.jpg',
        )

    def test_attach_uses_that_aircraft_and_keeps_exterior_first(self):
        catalog = {
            'CITATION CJ3': {
                'aircraft_id': 40,
                'photos': [
                    'https://media.jetschoolusa.com/aircraft/models/40/1.jpg',
                    'https://media.jetschoolusa.com/aircraft/models/40/2.jpg',
                ],
            },
            'CITATION CJ3+': {
                'aircraft_id': 41,
                'photos': [
                    'https://media.jetschoolusa.com/aircraft/models/41/1.jpg',
                ],
            },
        }
        row = {'aircraft_name': 'CITATION CJ3', 'image': aircraft_model_photos.PLACEHOLDER}
        aircraft_model_photos.attach(row, catalog)
        self.assertEqual(row['image'], 'https://media.jetschoolusa.com/aircraft/models/40/1.jpg')
        self.assertEqual(row['photos'][0], row['image'])
        self.assertEqual(len(row['photos']), 2)

        other = {'aircraft_name': 'citation cj3+', 'image': aircraft_model_photos.PLACEHOLDER}
        aircraft_model_photos.attach(other, catalog)
        self.assertEqual(other['photos'], ['https://media.jetschoolusa.com/aircraft/models/41/1.jpg'])

    def test_charter_card_name_gets_the_same_exterior_and_interior_photos(self):
        catalog = {
            'HONDAJET': {
                'aircraft_id': 132,
                'photos': [
                    'https://media.jetschoolusa.com/aircraft/models/132/1.jpg',
                    'https://media.jetschoolusa.com/aircraft/models/132/2.jpg',
                ],
            },
        }
        row = {'name': 'HONDAJET', 'image': ''}
        aircraft_model_photos.attach(row, catalog)
        self.assertEqual(row['image'], 'https://media.jetschoolusa.com/aircraft/models/132/1.jpg')
        self.assertEqual(row['photos'], [
            'https://media.jetschoolusa.com/aircraft/models/132/1.jpg',
            'https://media.jetschoolusa.com/aircraft/models/132/2.jpg',
        ])
        page = (Path(__file__).resolve().parents[1] / 'templates' / 'charter_finder.html').read_text()
        self.assertIn('card.photos', page)
        self.assertIn('listing-photo-nav--next', page)
        self.assertIn('cardPhotoUrls', page)
        self.assertIn('article.innerHTML = photoHtml(card, false)', page)
        self.assertGreaterEqual(page.count('bindPhotoNav(article)'), 2)

    def test_unknown_aircraft_keeps_its_existing_image(self):
        row = {'aircraft_name': 'NOT IN CATALOG', 'image': aircraft_model_photos.PLACEHOLDER}
        aircraft_model_photos.attach(row, {})
        self.assertEqual(row['image'], aircraft_model_photos.PLACEHOLDER)
        self.assertNotIn('photos', row)
