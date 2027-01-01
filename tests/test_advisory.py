"""Charter planning uses supplied aircraft and airport data. It does not invent rates."""
import unittest
from pathlib import Path

import advisory


def _airport(code, lat, lon, runway):
    return {'iata': code, 'icao': code, 'name': code, 'lat': lat, 'lon': lon, 'runway_ft': runway}


def _aircraft(**overrides):
    row = {
        'id': 1,
        'aircraft_name': 'Test Jet',
        'manufacturer': 'Test',
        'category': 'Jet',
        'passengers': 8,
        'range': 2000,
        'speed': 400,
        'runway_length': 3000,
        'total_hourly_cost': 1000,
        'hourly_variable_cost': 800,
        'price': 1000000,
    }
    row.update(overrides)
    return row


class CharterPlanTests(unittest.TestCase):
    def setUp(self):
        # About 400 nm at this latitude. Usable range is published range * 0.85.
        self.origin = _airport('AAA', 40.0, -100.0, 6000)
        self.near = _airport('BBB', 40.0, -92.0, 6000)
        self.mid = _airport('MMM', 40.0, -96.0, 6000)
        self.mid_two = _airport('NNN', 40.0, -94.0, 6000)
        self.close_a = _airport('CCC', 40.0, -98.2, 6000)
        self.close_b = _airport('DDD', 40.0, -95.4, 6000)
        self.runways = {'AAA': 6000, 'BBB': 6000, 'MMM': 6000, 'NNN': 6000, 'CCC': 6000, 'DDD': 6000, 'SHORT': 2000}

    def test_nonstop_when_range_covers_the_route(self):
        plan = advisory.plan_charter(
            self.origin, self.near, [_aircraft(range=2000)], [self.mid], self.runways, passengers=2,
        )
        self.assertTrue(plan['ok'])
        card = plan['suitable'][0]
        self.assertEqual(card['fuel_stops'], 0)
        self.assertEqual(card['stop_label'], 'Nonstop')
        self.assertEqual(len(card['points']), 2)
        self.assertTrue(card['confirmed_suitable'])
        self.assertEqual(card['hourly_charter_rate'], 1488)
        self.assertNotIn('commission_mid', card)
        self.assertNotIn('estimate_low', card)
        self.assertNotIn('estimate_high', card)
        self.assertIsNotNone(card['estimated_total'])
        self.assertEqual(plan['categories'][0]['name'], 'Test Jet')
        self.assertEqual(plan['categories'][0]['category_label'], 'Super light jet')
        self.assertTrue(plan['categories'][0]['best_available'])

    def test_one_fuel_stop_is_mapped(self):
        plan = advisory.plan_charter(
            self.origin, self.near, [_aircraft(range=450, id=2, aircraft_name='One Stop')],
            [self.mid], self.runways, passengers=2,
        )
        card = plan['suitable'][0]
        self.assertEqual(card['fuel_stops'], 1)
        self.assertEqual(card['stop_label'], '1 Fuel Stop Required')
        self.assertEqual([point['code'] for point in card['points']], ['AAA', 'MMM', 'BBB'])
        self.assertTrue(card['confirmed_suitable'])
        self.assertIn('fits the longest runway', card['runway_status'])

    def test_two_fuel_stops_are_mapped_and_three_are_excluded(self):
        airports = [self.close_a, self.close_b]
        two = advisory.plan_charter(
            self.origin, self.near, [_aircraft(range=200, id=3, aircraft_name='Two Stop')],
            airports, self.runways, passengers=2,
        )
        self.assertEqual(two['suitable'][0]['fuel_stops'], 2)
        self.assertEqual(len(two['suitable'][0]['points']), 4)
        too_far = advisory.plan_charter(
            self.origin, self.near, [_aircraft(range=90, id=4, aircraft_name='Too Far')],
            airports, self.runways, passengers=2,
        )
        self.assertEqual(too_far['unverified'], [])
        self.assertGreaterEqual(too_far['excluded']['stops'], 1)

    def test_too_few_seats_and_short_runway_are_not_suitable(self):
        plan = advisory.plan_charter(
            self.origin, self.near,
            [
                _aircraft(id=5, aircraft_name='Small', passengers=1),
                _aircraft(id=6, aircraft_name='Long Field', runway_length=9000),
            ],
            [self.mid], self.runways, passengers=4,
        )
        names = [row['name'] for row in plan['unverified']]
        self.assertNotIn('Small', names)
        self.assertNotIn('Long Field', names)
        self.assertEqual(plan['suitable'], [])
        self.assertGreaterEqual(plan['excluded']['seats'], 1)
        self.assertGreaterEqual(plan['excluded']['runway'], 1)

    def test_missing_class_is_not_priced(self):
        plan = advisory.plan_charter(
            self.origin, self.near, [_aircraft(category='Balloon', hourly_variable_cost=0, aircraft_name='No Rate')],
            [], self.runways, passengers=1,
        )
        self.assertIsNone(plan['suitable'][0]['estimated_total'])
        self.assertIn('not available for this aircraft', plan['suitable'][0]['price_note'])

    def test_price_is_variable_cost_times_class_factor_times_hours(self):
        import charter_pricing
        aircraft = _aircraft(category='Turboprop', hourly_variable_cost=2000, id=9)
        priced = charter_pricing.price_mission(aircraft, 2, fuel_stops=0, passengers=1, domestic=True)
        self.assertEqual(priced['hourly_rate'], 5500)
        self.assertEqual(priced['estimate_mid'], 11000)
        self.assertEqual(priced['status'], 'preliminary')

    def test_trip_price_uses_the_aircraft_speed_and_variable_cost(self):
        origin = {'iata': 'DFW', 'icao': 'KDFW', 'name': 'DFW', 'lat': 32.8968009949, 'lon': -97.0380020142, 'country': 'US', 'runway_ft': 13401}
        destination = {'iata': 'JFK', 'icao': 'KJFK', 'name': 'JFK', 'lat': 40.63980103, 'lon': -73.77890015, 'country': 'US', 'runway_ft': 14511}
        aircraft = _aircraft(id=21, aircraft_name='Sheet Jet', range=1900, speed=400, hourly_variable_cost=2500, passengers=7)
        plan = advisory.plan_charter(origin, destination, [aircraft], [], {'KDFW': 13401, 'KJFK': 14511}, passengers=1)
        card = plan['suitable'][0]
        hours = advisory._haversine(origin['lat'], origin['lon'], destination['lat'], destination['lon']) / 400
        self.assertAlmostEqual(card['flight_hours'], round(hours, 2), places=2)
        self.assertEqual(card['hourly_charter_rate'], 4650)
        self.assertEqual(card['estimated_total'], int(round((2500 * 1.86 * hours) / 100.0) * 100))

    def test_classes_follow_engine_and_range(self):
        import charter_pricing
        single = charter_pricing.charter_category({'category': 'Piston', 'multi_engine': 'No', 'range': 800})
        twin = charter_pricing.charter_category({'category': 'Turboprop', 'multi_engine': 'Yes', 'range': 1500})
        far = charter_pricing.charter_category({'category': 'Jet', 'range': 7500, 'passengers': 14})
        self.assertEqual(single, 'piston_single')
        self.assertEqual(twin, 'turboprop_multi')
        self.assertEqual(far, 'ultra_long')
        self.assertEqual(charter_pricing.CATEGORY_LABELS[far], 'Ultra-long range jet')
        known = {
            'PHENOM 100': 'very_light',
            'CITATION CJ3': 'light',
            'CITATION XLS+': 'super_light',
            'LEARJET 60': 'midsize',
            'CITATION X': 'super_midsize',
            'CHALLENGER 604': 'large',
            'FALCON 7X': 'ultra_long',
            'ERJ-145ER': 'large',
        }
        for name, expected in known.items():
            self.assertEqual(charter_pricing.charter_category({'category': 'Business Jet', 'aircraft_name': name, 'range': 1000, 'passengers': 8}), expected, name)

    def test_mission_score_uses_seats_speed_and_price(self):
        tight = _aircraft(id=11, aircraft_name='Tight', passengers=4, speed=400, hourly_variable_cost=800)
        loose = _aircraft(id=12, aircraft_name='Loose', passengers=14, speed=400, hourly_variable_cost=800)
        costly = _aircraft(id=13, aircraft_name='Costly', passengers=4, speed=400, hourly_variable_cost=2000)
        fast = _aircraft(id=14, aircraft_name='Fast', passengers=4, speed=500, hourly_variable_cost=1000)
        plan = advisory.plan_charter(
            self.origin, self.near, [tight, loose, costly, fast], [], self.runways, passengers=4,
        )
        scores = {card['name']: card['all_around_percent'] for card in plan['suitable']}
        self.assertGreater(scores['Tight'], scores['Loose'])
        self.assertGreater(scores['Tight'], scores['Costly'])
        self.assertGreater(scores['Fast'], scores['Tight'])

    def test_map_airports_keep_hover_labels_and_size(self):
        rows = advisory.map_airports(
            [
                {'iata': 'JFK', 'icao': 'KJFK', 'name': 'John F Kennedy International Airport', 'city': 'New York', 'country': 'US', 'lat': 40.64, 'lon': -73.78, 'size': 'L'},
                {'iata': 'TEB', 'icao': 'KTEB', 'name': 'Teterboro Airport', 'city': 'Teterboro', 'country': 'US', 'lat': 40.85, 'lon': -74.06, 'size': 'M'},
                {'iata': 'BAD', 'icao': 'KBAD', 'name': 'Missing point', 'city': 'Nowhere', 'country': 'US', 'size': 'M'},
            ],
            {
                'KJFK': {'state': 'New York'},
                'KTEB': {'state': 'New Jersey'},
            },
        )
        self.assertEqual(len(rows), 2)
        kennedy = next(row for row in rows if row['iata'] == 'JFK')
        teterboro = next(row for row in rows if row['iata'] == 'TEB')
        self.assertEqual(kennedy['size'], 'L')
        self.assertEqual(kennedy['state'], 'New York')
        self.assertEqual(kennedy['name'], 'John F Kennedy International Airport')
        self.assertEqual(teterboro['size'], 'M')
        self.assertEqual(teterboro['state'], 'New Jersey')
        self.assertEqual(teterboro['city'], 'Teterboro')
        page = (Path(__file__).resolve().parents[1] / 'templates' / 'charter_finder.html').read_text()
        self.assertIn('/api/charter/map-airports', page)
        self.assertIn('airportShown', page)
        self.assertIn('airportHover', page)
        self.assertIn('#F05545', page)
        self.assertIn("'L ' + length + ' × H ' + height + ' × W ' + width + ' ft'", page)
        self.assertIn('data-pick="departure"', page)
        self.assertIn('data-pick="arrival"', page)
        self.assertIn('fillAirport', page)
        self.assertIn('value="multi_leg"', page)
        self.assertIn('id="charter-legs"', page)
        self.assertIn('Next leg', page)
        self.assertIn('Next day', page)
        self.assertIn('id="ground-time"', page)
        self.assertIn('value="30"', page)
        self.assertIn('addDays', page)
        self.assertIn('previous.arrivalCode', page)
        self.assertIn("dayColors = ['#F05545', '#3B82F6'", page)
        self.assertIn('Day total', page)
        self.assertIn('Math.max(0, indexes.length - 1)', page)
        self.assertIn("trip: 'multi_leg'", page)
        self.assertIn('/api/charter/plan', page)

    def test_multi_leg_keeps_aircraft_that_fit_every_leg(self):
        third = _airport('CCC', 40.0, -80.0, 6000)
        runways = dict(self.runways)
        runways['CCC'] = 6000
        short = _aircraft(id=31, aircraft_name='Short', range=500, speed=400)
        long = _aircraft(id=32, aircraft_name='Long', range=2000, speed=400)
        plan = advisory.plan_itinerary(
            [(self.origin, self.near, 1), (self.near, third, 2)],
            [short, long],
            [],
            runways,
            passengers=1,
        )
        self.assertTrue(plan['ok'])
        self.assertTrue(plan['multi_leg'])
        names = [card['name'] for card in plan['suitable'] + plan['unverified']]
        self.assertIn('Long', names)
        self.assertNotIn('Short', names)
        card = next(row for row in plan['suitable'] + plan['unverified'] if row['name'] == 'Long')
        one = advisory.plan_charter(self.origin, self.near, [long], [], runways, passengers=1)
        two = advisory.plan_charter(self.near, third, [long], [], runways, passengers=1)
        first = one['suitable'][0]
        second = two['suitable'][0]
        self.assertEqual(card['estimated_total'], first['estimated_total'] + second['estimated_total'])
        self.assertEqual(card['flight_hours'], round(first['flight_hours'] + second['flight_hours'], 2))
        self.assertEqual([route['day'] for route in card['routes']], [1, 2])
        self.assertEqual(len(plan['categories']), 1)


if __name__ == '__main__':
    unittest.main()
