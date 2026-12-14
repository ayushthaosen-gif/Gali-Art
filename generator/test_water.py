import unittest

from shapely.geometry import LineString, Point, box

from cleanup import sea_from_coastline

FRAME = box(0, 0, 100, 100)


def covers(polys, x, y):
    return any(p.contains(Point(x, y)) for p in polys)


class SeaTest(unittest.TestCase):
    def test_water_is_on_the_right_of_the_coastline(self):
        sea = sea_from_coastline([LineString([(50, -10), (50, 110)])], FRAME)   # heading north: right = east
        self.assertTrue(covers(sea, 75, 50))
        self.assertFalse(covers(sea, 25, 50))

    def test_an_anticlockwise_island_stays_land(self):
        island = LineString([(40, 40), (60, 40), (60, 60), (40, 60), (40, 40)])
        sea = sea_from_coastline([island], FRAME)
        self.assertTrue(covers(sea, 10, 10))
        self.assertFalse(covers(sea, 50, 50))

    def test_no_coastline_means_no_sea(self):
        self.assertEqual(sea_from_coastline([], FRAME), [])


if __name__ == "__main__":
    unittest.main()
